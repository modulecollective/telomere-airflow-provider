"""
Track opted-in DAG runs from Airflow's scheduler-computed state.

Every DAG-run event addresses its Telomere run as lifecycle
``dag_lifecycle_name(dag_id, "dag")`` (``<dag_id>.dag`` whenever Telomere
accepts that name), key ``run_key(run_id, start_date)``: one key per
execution attempt, because a cleared DAG run keeps its ``run_id`` but gets a
new ``start_date``. The schedule monitor lives on
``dag_lifecycle_name(dag_id, "schedule")``. Nothing is remembered between
events, so a terminal event in another process, concurrent runs of one DAG,
and a cleared DAG run that runs again all find the right run, and a re-run
never resolves an earlier attempt's record.

A failure whose attempt has no record (its start was lost) is still
reported: the listener starts the attempt's run late and fails it at once.
A success with no record is only logged.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from airflow.exceptions import AirflowException
from airflow.listeners import hookimpl
from airflow.models.dag import DagModel, DagTag
from airflow.utils.session import create_session
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session
from sqlalchemy.orm.exc import UnmappedInstanceError

from telomere_provider.hooks.telomere import TelomereApiError, TelomereHook
from telomere_provider.utils.dag_tracker import TELOMERE_DAG_TAG
from telomere_provider.utils.keys import dag_lifecycle_name, run_key
from telomere_provider.utils.urls import build_airflow_url

DEFAULT_TIMEOUT_SECONDS = 3600
SCHEDULE_GRACE_SECONDS = 300
# The schedule monitor has one slot: each DAG run start completes the
# previous run on it, which is what the previous run was waiting for.
SCHEDULE_KEY = "schedule"

log = logging.getLogger(__name__)


def _read_dag_model(session: Session, dag_id: str) -> tuple[set[str], datetime | None]:
    tags = set(session.scalars(select(DagTag.name).where(DagTag.dag_id == dag_id)).all())
    next_run = session.scalar(
        select(DagModel.next_dagrun_create_after).where(DagModel.dag_id == dag_id)
    )
    return tags, next_run


def _dag_model_metadata(dag_run: Any) -> tuple[set[str], datetime | None]:
    """
    Read the DAG's tags and next run time from the metadata DB, never committing.

    Listener events run inside the caller's transaction. The scheduler fires
    them while holding a guard that raises on any commit of its scoped
    session, and a commit there crashes the scheduler loop; ``provide_session``
    and ``create_session()`` would commit exactly that session. So read
    through the session the DagRun is bound to (which also sees the caller's
    uncommitted updates), and give a detached DagRun a separate, non-scoped
    session.
    """
    try:
        session = object_session(dag_run)
    except UnmappedInstanceError:
        session = None
    if session is not None:
        return _read_dag_model(session, dag_run.dag_id)
    with create_session(scoped=False) as own_session:
        return _read_dag_model(own_session, dag_run.dag_id)


def _attached_dag(dag_run: Any) -> Any | None:
    dag = getattr(dag_run, "dag", None)
    if dag is not None:
        return dag
    try:
        return dag_run.get_dag()
    except AirflowException:
        return None


def _is_tracked(dag_run: Any) -> bool:
    dag = _attached_dag(dag_run)
    if dag is not None:
        return TELOMERE_DAG_TAG in dag.tags
    tags, _ = _dag_model_metadata(dag_run)
    return TELOMERE_DAG_TAG in tags


def _run_timeout(dag_run: Any, dag: Any | None) -> int:
    if dag is not None and dag.dagrun_timeout is not None:
        return int(dag.dagrun_timeout.total_seconds())
    if (
        dag_run.data_interval_start is not None
        and dag_run.data_interval_end is not None
        and dag_run.data_interval_end > dag_run.data_interval_start
    ):
        return int((dag_run.data_interval_end - dag_run.data_interval_start).total_seconds())
    return DEFAULT_TIMEOUT_SECONDS


def _run_tags(dag_run: Any) -> dict[str, str]:
    tags = {
        "dag_id": dag_run.dag_id,
        "run_id": dag_run.run_id,
        "run_type": str(dag_run.run_type),
    }
    if dag_run.logical_date is not None:
        tags["logical_date"] = dag_run.logical_date.isoformat()
    return tags


def _schedule_timeout(dag_run: Any, fallback: int, next_run: datetime | None) -> int:
    now = datetime.now(timezone.utc)
    deadline = next_run
    if deadline is None:
        deadline = dag_run.data_interval_end
    if deadline is not None and deadline > now:
        return int((deadline - now).total_seconds()) + SCHEDULE_GRACE_SECONDS
    return fallback + SCHEDULE_GRACE_SECONDS


def _start_schedule(
    hook: TelomereHook,
    dag_run: Any,
    timeout_seconds: int,
    tags: dict[str, str],
    url: str | None,
) -> None:
    """Start the schedule monitor's run, completing the one the previous DAG run started."""
    _, next_run = _dag_model_metadata(dag_run)
    hook.start_run(
        lifecycle_name=dag_lifecycle_name(dag_run.dag_id, "schedule"),
        timeout_seconds=_schedule_timeout(dag_run, timeout_seconds, next_run),
        tags={**tags, "type": "schedule"},
        url=url,
        key=SCHEDULE_KEY,
        name=f"after {dag_run.run_id}",
    )


def _attempt_key(dag_run: Any) -> str | None:
    """
    Return the Telomere key of this execution attempt, or None to skip the event.

    Only ``DagRun.start_date`` tells one attempt of a run id from the next.
    Without a timezone-aware one there is no key to guess: not the clock, the
    logical date or a 3.x key.
    """
    start_date = getattr(dag_run, "start_date", None)
    try:
        return run_key(dag_run.run_id, start_date)
    except ValueError:
        log.warning(
            "Not tracking %s/%s in Telomere: no timezone-aware start date (%r) identifies "
            "this attempt",
            dag_run.dag_id,
            dag_run.run_id,
            start_date,
        )
        return None


def _start_execution(hook: TelomereHook, dag_run: Any, key: str, dag: Any | None) -> dict[str, Any]:
    """
    Start the attempt's run on the DAG's execution lifecycle.

    Every start carries a timeout, so it also creates the lifecycle on first
    use. A run still running on this very key belongs to the same attempt
    (its start was sent twice); how that one ends is unknown, so it is
    replaced as timed out, never as completed.
    """
    return hook.start_run(
        lifecycle_name=dag_lifecycle_name(dag_run.dag_id, "dag"),
        timeout_seconds=_run_timeout(dag_run, dag),
        tags=_run_tags(dag_run),
        url=build_airflow_url(dag_run.dag_id, dag_run.run_id),
        key=key,
        name=dag_run.run_id,
        on_replace="timeout",
    )


@hookimpl
def on_dag_run_running(dag_run: Any, msg: str) -> None:
    """Start Telomere execution and schedule runs for an opted-in DAG."""
    dag = dag_run.get_dag()
    if TELOMERE_DAG_TAG not in dag.tags:
        return
    key = _attempt_key(dag_run)
    if key is None:
        return

    hook = TelomereHook()
    run = _start_execution(hook, dag_run, key, dag)
    log.info("Started Telomere run %s for DAG %s", run["id"], dag_run.dag_id)

    if dag.timetable.can_be_scheduled:
        _start_schedule(
            hook,
            dag_run,
            _run_timeout(dag_run, dag),
            _run_tags(dag_run),
            build_airflow_url(dag_run.dag_id, dag_run.run_id),
        )


def _resolve_terminal_run(dag_run: Any, msg: str, *, succeeded: bool) -> None:
    if not _is_tracked(dag_run):
        return
    key = _attempt_key(dag_run)
    if key is None:
        return

    lifecycle_name = dag_lifecycle_name(dag_run.dag_id, "dag")
    hook = TelomereHook()
    message = f"Airflow DAG run {'succeeded' if succeeded else 'failed'}: {msg}"
    resolve = hook.end_run if succeeded else hook.fail_run
    try:
        resolve(lifecycle_name, key, message=message)
        return
    except TelomereApiError as e:
        if e.status_code != 404:
            raise
    # 404: Telomere had no run on this attempt's key, so its start was lost.
    if succeeded:
        log.warning("No running Telomere run found for %s/%s", dag_run.dag_id, dag_run.run_id)
        return
    # A failure must not go unrecorded: start the attempt's run now and fail
    # it with the same message. Once, with no retry; an error from either
    # call goes to Airflow's listener manager, and a start that landed keeps
    # its timeout. The schedule monitor is not touched from a terminal event.
    log.warning(
        "No Telomere run found for failed DAG run %s/%s; starting one to record the failure",
        dag_run.dag_id,
        dag_run.run_id,
    )
    _start_execution(hook, dag_run, key, _attached_dag(dag_run))
    hook.fail_run(lifecycle_name, key, message=message)


@hookimpl
def on_dag_run_success(dag_run: Any, msg: str) -> None:
    """Resolve the DAG run's Telomere run as completed."""
    _resolve_terminal_run(dag_run, msg, succeeded=True)


@hookimpl
def on_dag_run_failed(dag_run: Any, msg: str) -> None:
    """Resolve the attempt's Telomere run as failed, recording it late if its start was lost."""
    _resolve_terminal_run(dag_run, msg, succeeded=False)
