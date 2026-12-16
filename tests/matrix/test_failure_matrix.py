"""
Tier 2: the failure-mode matrix, end to end through Airflow's own machinery.

Each test is one row of the failure-mode matrix: build the row's DAG shape,
induce the row's failure, run it through dag.test() (real trigger-rule
engine, real skip propagation, real retries — only the Telomere HTTP layer is
faked), and assert the exact Telomere resolutions AND that they mirror
Airflow's own dag-run final state.

The invariant every row protects: Telomere never reports "completed" for a
dag run whose Airflow final state is failed. Anything that prevents explicit
reporting after the start was recorded must leave the run dangling (timeout
alert), never resolve it wrongly. Each execution attempt has its own key, so a
re-run never resolves an earlier attempt's record (rows 11, 12, 17, 22). A
failure whose start never reached Telomere is recorded late (rows 17-25); a
success with a lost start leaves nothing to time out, and rows 9 and 9b pin
that gap (README.md#tracking-guarantee).
"""

import hashlib
import importlib.util
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import requests
from airflow import settings
from airflow.models.dagrun import DagRun
from airflow.utils.sqlalchemy import prohibit_commit
from airflow.utils.state import DagRunState, TaskInstanceState
from sqlalchemy import select

from telomere_provider.hooks.telomere import TelomereHook
from telomere_provider.plugins import listener
from telomere_provider.utils.keys import run_key

_DAGS_PATH = Path(__file__).parent / "dags" / "matrix_dags.py"
_spec = importlib.util.spec_from_file_location("matrix_dags", _DAGS_PATH)
dags = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dags)


def ti_states(dr):
    return {ti.task_id: ti.state for ti in dr.get_task_instances()}


def run_dag(dag, start_date=None, **test_kwargs):
    """
    Run dag.test(), supplying the scheduler transition it bypasses.

    The scheduler sets a new ``start_date`` on every attempt before it fires
    the running event. dag.test() gives a re-run a fresh start date on
    Airflow 3.4 but reuses the logical date as the start date on 3.0, so a
    row that reruns one run id passes distinct ``start_date`` values.
    """
    real_update_state = DagRun.update_state
    notified_running = False

    def update_state(dag_run, *args, **kwargs):
        nonlocal notified_running
        if not notified_running:
            notified_running = True
            if start_date is not None:
                dag_run.start_date = start_date
            dag_run.notify_dagrun_state_changed("started")
        return real_update_state(dag_run, *args, **kwargs)

    with patch.object(DagRun, "update_state", update_state):
        return dag.test(**test_kwargs)


def key_of(dr):
    """The Telomere key of a DagRun's attempt, as the listener derives it."""
    return run_key(dr.run_id, dr.start_date)


def outcomes(exchanges):
    return [(e["action"], e["key"], e["outcome"]) for e in exchanges]


# Three distinct manual runs of the scheduled DAG for row 9b.
GAP_DATES = [datetime(2026, 12, 14, hour, tzinfo=timezone.utc) for hour in (1, 2, 3)]


class TestLayer1Explicit:
    def test_row1_all_tasks_succeed(self, telomere):
        dr = run_dag(dags.dag_success)
        assert dr.state == DagRunState.SUCCESS
        assert telomere.resolutions() == [("end", key_of(dr))]

    def test_row2_leaf_task_fails(self, telomere):
        dr = run_dag(dags.dag_leaf_fails)
        assert dr.state == DagRunState.FAILED
        assert telomere.resolutions() == [("fail", key_of(dr))]

    def test_row3_midgraph_task_fails(self, telomere):
        # 0.0.1 missed this: the leaf goes upstream_failed (not failed), so a
        # one_failed fail-operator on the leaves never fired.
        dr = run_dag(dags.dag_midgraph_fails)
        assert dr.state == DagRunState.FAILED
        states = ti_states(dr)
        assert states["c"] == TaskInstanceState.UPSTREAM_FAILED
        assert telomere.resolutions() == [("fail", key_of(dr))]

    def test_row4_branch_skips_tolerated(self, telomere):
        dr = run_dag(dags.dag_branch_skip)
        assert dr.state == DagRunState.SUCCESS
        states = ti_states(dr)
        assert states["right"] == TaskInstanceState.SKIPPED
        assert telomere.resolutions() == [("end", key_of(dr))]

    def test_row5_all_leaves_skipped(self, telomere):
        # Fully short-circuited run is an Airflow success; must not alert.
        dr = run_dag(dags.dag_all_skipped)
        assert dr.state == DagRunState.SUCCESS
        assert ti_states(dr)["t"] == TaskInstanceState.SKIPPED
        assert telomere.resolutions() == [("end", key_of(dr))]

    def test_row5b_force_skip_still_reports_completed(self, telomere):
        # A default ShortCircuitOperator force-skips all downstream tasks.
        # Airflow still calls the DAG run successful, and the listener reports
        # that scheduler-computed verdict directly.
        dr = run_dag(dags.dag_force_skip)
        assert dr.state == DagRunState.SUCCESS
        assert ti_states(dr)["t"] == TaskInstanceState.SKIPPED
        assert telomere.resolutions() == [("end", key_of(dr))]

    def test_row6_recovery_leaf_mirrors_airflow_success(self, telomere):
        # Mid-graph failure + all_done recovery leaf that succeeds: Airflow
        # calls the run a success, so must Telomere (operator-confirmed:
        # recovered runs must not alert).
        dr = run_dag(dags.dag_recovery_leaf)
        assert dr.state == DagRunState.SUCCESS
        states = ti_states(dr)
        assert states["a"] == TaskInstanceState.FAILED
        assert states["recover"] == TaskInstanceState.SUCCESS
        assert telomere.resolutions() == [("end", key_of(dr))]

    def test_row7_task_retry_success_no_premature_fail(self, telomere):
        # Trigger rules see final states only: a fail-then-retry-success run
        # is completed, with no fail call in between.
        dr = run_dag(dags.dag_task_retry)
        assert dr.state == DagRunState.SUCCESS
        assert telomere.resolutions() == [("end", key_of(dr))]

    def test_row8_mapped_instance_fails(self, telomere):
        dr = run_dag(dags.dag_mapped_fail)
        assert dr.state == DagRunState.FAILED
        assert telomere.resolutions() == [("fail", key_of(dr))]

    def test_row9_api_down_at_start(self, telomere):
        # No run was ever started, so there is nothing to resolve: the
        # terminal end finds no run on the key (404) and the listener no-ops
        # rather than inventing a report. This DAG has no schedule monitor, so
        # nothing alerts: the known gap in README.md#tracking-guarantee.
        telomere.starts_down = True
        dr = run_dag(dags.dag_success)
        assert dr.state == DagRunState.SUCCESS  # tracking failure never fails the DAG
        assert telomere.attempted_resolutions() == [("end", key_of(dr))]
        assert telomere.resolutions() == []

    def test_row9b_missed_start_on_a_scheduled_dag_goes_unrecorded(self, telomere):
        # The gap is not limited to unscheduled DAGs. A manual run during a
        # brief outage loses its start, and the listener then skips the
        # schedule update, so the monitor keeps its earlier deadline. When the
        # next run's start renews the monitor before that deadline, the old
        # monitor completes without alerting and the missed run is never
        # recorded. The fake models the renewal; it has no clock or alerts.
        lifecycle = "matrix_scheduled.dag"
        monitor = ("matrix_scheduled.schedule", "schedule")

        first = run_dag(dags.dag_scheduled, logical_date=GAP_DATES[0], run_after=GAP_DATES[0])
        (armed,) = telomere.runs_on(*monitor)
        assert armed["status"] == "running"

        telomere.starts_down = True
        seen = len(telomere.m.request_history)
        missed = run_dag(dags.dag_scheduled, logical_date=GAP_DATES[1], run_after=GAP_DATES[1])
        during = telomere.m.request_history[seen:]
        telomere.starts_down = False

        missed_key = key_of(missed)
        assert missed.state == DagRunState.SUCCESS  # tracking failure never fails the DAG
        assert len({first.run_id, missed.run_id}) == 2
        # Paths, not accepted writes: starts_down would also reject a schedule
        # start, so only the attempted requests show it was skipped.
        assert [(r.method, unquote(urlsplit(r.url).path)) for r in during] == [
            ("POST", f"/api/lifecycles/{lifecycle}/runs"),
            ("POST", f"/api/lifecycles/{lifecycle}/runs/{missed_key}/end"),
        ]
        assert telomere.runs_on(lifecycle, missed_key) == []
        assert telomere.attempted_resolutions()[-1] == ("end", missed_key)
        assert ("end", missed_key) not in telomere.resolutions()
        assert telomere.runs_on(*monitor) == [armed]
        assert armed["status"] == "running"  # same monitor, earlier deadline

        recovered = run_dag(dags.dag_scheduled, logical_date=GAP_DATES[2], run_after=GAP_DATES[2])
        assert recovered.state == DagRunState.SUCCESS
        renewed = telomere.runs_on(*monitor)
        assert [run["id"] for run in renewed][0] == armed["id"]
        assert [run["status"] for run in renewed] == ["completed", "running"]
        assert telomere.runs_on(lifecycle, missed_key) == []
        assert telomere.resolutions() == [
            ("end", key_of(first)),
            ("end", key_of(recovered)),
        ]

    def test_row10_api_down_at_terminal_event(self, telomere):
        # The report attempt errors; the run dangles server-side and the
        # Telomere timeout (Layer 2) raises the alert. Locally we assert no
        # resolution succeeded and the DAG itself was not failed by it.
        telomere.resolves_down = True
        dr = run_dag(dags.dag_success)
        assert dr.state == DagRunState.SUCCESS
        # end was attempted (and blew up) — but never succeeded
        assert telomere.attempted_resolutions() == [("end", key_of(dr))]
        assert telomere.resolutions() == []
        assert [run["status"] for run in telomere.runs] == ["running"]


# One date for both attempts: dag.test() replaces the earlier DagRun
# and starts the same run id again, which is what Telomere sees when a
# finished DAG run is cleared and runs again. The scheduler gives each
# attempt its own start date; these two are one microsecond apart.
RERUN_DATE = datetime(2026, 12, 15, tzinfo=timezone.utc)
RERUN_STARTS = (
    datetime(2026, 12, 15, 1, 0, 0, tzinfo=timezone.utc),
    datetime(2026, 12, 15, 1, 0, 0, 1, tzinfo=timezone.utc),
)
# The two attempt keys' suffixes, written out.
RERUN_STAMPS = ("@2026-12-15T01:00:00.000000+00:00", "@2026-12-15T01:00:00.000001+00:00")


def rerun(dag, attempt, **test_kwargs):
    """Attempt 0 or 1 of the one run id that RERUN_DATE gives ``dag``."""
    return run_dag(
        dag,
        start_date=RERUN_STARTS[attempt],
        logical_date=RERUN_DATE,
        run_after=RERUN_DATE,
        **test_kwargs,
    )


class TestKeyedSlots:
    def test_row11_cleared_and_rerun_gives_one_run_per_attempt(self, telomere):
        first = rerun(dags.dag_success, 0)
        second = rerun(dags.dag_success, 1)
        assert first.run_id == second.run_id
        keys = [first.run_id + RERUN_STAMPS[0], second.run_id + RERUN_STAMPS[1]]
        assert [key_of(first), key_of(second)] == keys

        runs = [run for key in keys for run in telomere.runs_on("matrix_success.dag", key)]
        assert [run["status"] for run in runs] == ["completed", "completed"]
        assert runs[0]["id"] != runs[1]["id"]
        assert telomere.resolutions() == [("end", keys[0]), ("end", keys[1])]

    def test_row12_lost_end_then_rerun_leaves_the_earlier_run_to_time_out(self, telomere):
        # The first attempt's verdict never reached Telomere; how it ended is
        # unknown. The re-run has its own key, so it does not touch that run:
        # it stays running and times out at its own deadline.
        telomere.resolves_down = True
        first = rerun(dags.dag_success, 0)
        telomere.resolves_down = False
        second = rerun(dags.dag_success, 1)
        assert second.state == DagRunState.SUCCESS

        (earlier,) = telomere.runs_on("matrix_success.dag", key_of(first))
        assert earlier["status"] == "running"
        assert earlier["timeoutSeconds"] == 3600
        (later,) = telomere.runs_on("matrix_success.dag", key_of(second))
        assert later["status"] == "completed"
        assert telomere.resolutions() == [("end", key_of(second))]

    def test_row13_start_carries_name_timeout_and_tags(self, telomere):
        dr = run_dag(dags.dag_success)
        (run,) = telomere.runs
        assert run["lifecycle"] == "matrix_success.dag"
        assert run["name"] == dr.run_id
        assert run["tags"]["run_id"] == dr.run_id
        assert run["timeoutSeconds"] == 3600  # no dagrun_timeout, no data interval

    def test_row13b_repeated_start_on_one_attempt_replaces_as_timed_out(self, telomere):
        # The same attempt started twice (same run id, same start date): the
        # earlier record's outcome is unknown, so it is replaced as timed out,
        # never completed.
        telomere.resolves_down = True
        dr = run_dag(dags.dag_success)
        telomere.resolves_down = False
        session = settings.Session()
        try:
            dag_run = session.scalar(
                select(DagRun).where(DagRun.dag_id == "matrix_success", DagRun.run_id == dr.run_id)
            )
            dag_run.dag = dags.dag_success
            listener.on_dag_run_running(dag_run, "started")
        finally:
            session.rollback()

        runs = telomere.runs_on("matrix_success.dag", key_of(dr))
        assert [run["status"] for run in runs] == ["timeout", "running"]


LATE_WARNING = "starting one to record the failure"


class TestMissingFailureRecord:
    """A failure whose attempt has no Telomere record is recorded late."""

    def test_row17_cleared_rerun_with_lost_start_records_its_failure(self, telomere, caplog):
        # The reported bug. Attempt 1 succeeds; the DAG run is cleared;
        # attempt 2's start is lost and attempt 2 fails. 3.0.0 sent that fail
        # to attempt 1's completed record, got 409, and recorded nothing.
        lifecycle = "matrix_leaf_fails.dag"
        first = rerun(dags.dag_leaf_fails, 0, mark_success_pattern="^fail_leaf$")
        assert first.state == DagRunState.SUCCESS
        (original,) = telomere.runs
        recorded = dict(original)
        assert recorded["status"] == "completed"

        telomere.lose_next_start(lifecycle)
        seen = len(telomere.exchanges)
        with caplog.at_level(logging.WARNING, logger=listener.__name__):
            second = rerun(dags.dag_leaf_fails, 1)
        assert second.state == DagRunState.FAILED
        assert second.run_id == first.run_id
        rerun_key = second.run_id + RERUN_STAMPS[1]

        sent = telomere.exchanges[seen:]
        # Key-agnostic first, so the row also runs against 3.0.0's listener,
        # where this is [("start", "lost"), ("fail", 409)].
        assert [(e["action"], e["outcome"]) for e in sent] == [
            ("start", "lost"),
            ("fail", 404),
            ("start", 201),
            ("fail", 200),
        ]
        assert original["key"] == first.run_id + RERUN_STAMPS[0]
        assert {e["key"] for e in sent} == {rerun_key}
        lost, refused, late, accepted = sent
        # The late start is the start that was lost: name, tags, link, timeout.
        assert late["body"] == lost["body"]
        assert late["body"]["timeoutSeconds"] == 3600
        assert late["body"]["onReplace"] == "timeout"
        # The late fail carries Airflow's original failure message.
        assert accepted["body"] == refused["body"]
        assert accepted["body"]["message"].startswith("Airflow DAG run failed: ")

        assert original == recorded  # attempt 1's record is untouched
        (late_run,) = telomere.runs_on(lifecycle, rerun_key)
        assert [original["status"], late_run["status"]] == ["completed", "failed"]
        assert late_run["message"] == accepted["body"]["message"]
        assert f"{lifecycle.removesuffix('.dag')}/{second.run_id}; {LATE_WARNING}" in caplog.text

    def test_row18_recorded_start_with_lost_reply_fails_its_one_run(self, telomere):
        lifecycle = "matrix_leaf_fails.dag"
        telomere.lose_next_start_reply(lifecycle)
        dr = run_dag(dags.dag_leaf_fails)
        assert dr.state == DagRunState.FAILED
        key = key_of(dr)
        assert outcomes(telomere.exchanges) == [("start", key, "lost"), ("fail", key, 200)]
        (run,) = telomere.runs_on(lifecycle, key)
        assert run["status"] == "failed"

    def test_row19_first_failure_with_no_lifecycle_creates_it_late(self, telomere):
        # Nothing exists in Telomere yet: the late start carries the timeout,
        # so it creates the lifecycle.
        lifecycle = "matrix_leaf_fails.dag"
        telomere.lose_next_start(lifecycle)
        dr = run_dag(dags.dag_leaf_fails)
        assert dr.state == DagRunState.FAILED
        assert telomere.lifecycles == {lifecycle}
        (run,) = telomere.runs
        assert (run["lifecycle"], run["key"], run["status"]) == (lifecycle, key_of(dr), "failed")
        assert run["timeoutSeconds"] == 3600
        assert run["name"] == dr.run_id

    def test_row20_duplicate_failure_starts_nothing(self, telomere):
        lifecycle = "matrix_leaf_fails.dag"
        telomere.lose_next_start(lifecycle)
        dr = run_dag(dags.dag_leaf_fails)
        seen = len(telomere.exchanges)
        dr.dag = dags.dag_leaf_fails
        listener.on_dag_run_failed(dr, "reported again")

        assert outcomes(telomere.exchanges[seen:]) == [("fail", key_of(dr), 409)]
        (run,) = telomere.runs
        assert run["status"] == "failed"

    def test_row21_failure_after_timeout_stays_timed_out(self, telomere):
        lifecycle = "matrix_leaf_fails.dag"
        telomere.time_out_next_start(lifecycle)
        dr = run_dag(dags.dag_leaf_fails)
        assert dr.state == DagRunState.FAILED
        key = key_of(dr)
        assert outcomes(telomere.exchanges) == [("start", key, 201), ("fail", key, 409)]
        (run,) = telomere.runs
        assert run["status"] == "timeout"

    def test_row22_successful_rerun_with_lost_start_leaves_timed_out_predecessor(
        self, telomere, caplog
    ):
        # 3.0.0 sent this end to the predecessor's timed-out record and
        # completed it ("finished after all") for an attempt that failed.
        lifecycle = "matrix_leaf_fails.dag"
        telomere.time_out_next_start(lifecycle)
        first = rerun(dags.dag_leaf_fails, 0)
        assert first.state == DagRunState.FAILED
        (predecessor,) = telomere.runs
        assert predecessor["status"] == "timeout"

        telomere.lose_next_start(lifecycle)
        seen = len(telomere.exchanges)
        with caplog.at_level(logging.WARNING, logger=listener.__name__):
            second = rerun(dags.dag_leaf_fails, 1, mark_success_pattern="^fail_leaf$")
        assert second.state == DagRunState.SUCCESS
        sent = telomere.exchanges[seen:]
        # Key-agnostic first: 3.0.0's listener gets ("end", 200) here.
        assert [(e["action"], e["outcome"]) for e in sent] == [("start", "lost"), ("end", 404)]
        assert predecessor["status"] == "timeout"
        rerun_key = second.run_id + RERUN_STAMPS[1]
        assert predecessor["key"] == first.run_id + RERUN_STAMPS[0]
        assert {e["key"] for e in sent} == {rerun_key}
        assert telomere.runs_on(lifecycle, rerun_key) == []
        assert f"No running Telomere run found for matrix_leaf_fails/{second.run_id}" in (
            caplog.text
        )

    def test_row23_late_record_leaves_the_schedule_monitor_alone(self, telomere):
        lifecycle = "matrix_scheduled_fails.dag"
        monitor = ("matrix_scheduled_fails.schedule", "schedule")
        first = run_dag(dags.dag_scheduled_fails, logical_date=GAP_DATES[0], run_after=GAP_DATES[0])
        assert first.state == DagRunState.FAILED
        (armed,) = telomere.runs_on(*monitor)

        telomere.lose_next_start(lifecycle)
        seen = len(telomere.exchanges)
        second = run_dag(
            dags.dag_scheduled_fails, logical_date=GAP_DATES[1], run_after=GAP_DATES[1]
        )
        assert second.state == DagRunState.FAILED
        key = key_of(second)
        sent = telomere.exchanges[seen:]
        # The lost start skips the monitor renewal; the late pair renews
        # nothing and sends no terminal POST to the monitor.
        assert [e["lifecycle"] for e in sent] == [lifecycle] * 4
        assert outcomes(sent) == [
            ("start", key, "lost"),
            ("fail", key, 404),
            ("start", key, 201),
            ("fail", key, 200),
        ]
        assert telomere.runs_on(*monitor) == [armed]
        assert armed["status"] == "running"

    def test_row24_late_start_error_leaves_airflow_failed_and_no_record(self, telomere):
        lifecycle = "matrix_leaf_fails.dag"
        telomere.lose_next_start(lifecycle, times=2)
        dr = run_dag(dags.dag_leaf_fails)
        assert dr.state == DagRunState.FAILED  # listener errors never change the verdict
        key = key_of(dr)
        assert outcomes(telomere.exchanges) == [
            ("start", key, "lost"),
            ("fail", key, 404),
            ("start", key, "lost"),
        ]
        assert telomere.runs == []

    def test_row25_late_fail_error_leaves_the_late_run_timed(self, telomere):
        lifecycle = "matrix_leaf_fails.dag"
        telomere.lose_next_start(lifecycle)
        telomere.resolve_fault = lambda action, key, run: run is not None
        dr = run_dag(dags.dag_leaf_fails)
        assert dr.state == DagRunState.FAILED
        key = key_of(dr)
        assert outcomes(telomere.exchanges) == [
            ("start", key, "lost"),
            ("fail", key, 404),
            ("start", key, 201),
            ("fail", key, "lost"),
        ]
        # The late start landed: its timer alerts if nothing else resolves it.
        (run,) = telomere.runs
        assert (run["status"], run["timeoutSeconds"]) == ("running", 3600)

    def test_row26_terminal_api_down_on_failure_writes_nothing_more(self, telomere):
        # A connection error is not a 404: it cannot show the key was empty.
        lifecycle = "matrix_leaf_fails.dag"
        telomere.resolves_down = True
        recorded = rerun(dags.dag_leaf_fails, 0)
        assert recorded.state == DagRunState.FAILED
        recorded_key = key_of(recorded)
        assert outcomes(telomere.exchanges) == [
            ("start", recorded_key, 201),
            ("fail", recorded_key, "lost"),
        ]
        (run,) = telomere.runs
        assert run["status"] == "running"  # the timeout net alerts

        telomere.lose_next_start(lifecycle)
        seen = len(telomere.exchanges)
        unrecorded = rerun(dags.dag_leaf_fails, 1)
        assert unrecorded.state == DagRunState.FAILED
        unrecorded_key = key_of(unrecorded)
        assert outcomes(telomere.exchanges[seen:]) == [
            ("start", unrecorded_key, "lost"),
            ("fail", unrecorded_key, "lost"),
        ]
        assert telomere.runs == [run]


class TestSchedulerTransaction:
    def test_row14_running_event_never_commits_the_schedulers_session(self, telomere):
        # The scheduler fires on_dag_run_running from _start_queued_dagruns,
        # inside its own transaction on the scoped session and under a guard
        # that raises on any commit ("UNEXPECTED COMMIT - THIS WILL BREAK HA
        # LOCKS!"). A listener that commits that session crashes the
        # scheduler loop. Reproduce the guard around a bound DagRun.
        dr = run_dag(dags.dag_scheduled)
        session = settings.Session()
        try:
            dag_run = session.scalar(
                select(DagRun).where(
                    DagRun.dag_id == "matrix_scheduled", DagRun.run_id == dr.run_id
                )
            )
            dag_run.dag = dags.dag_scheduled
            with prohibit_commit(session):
                listener.on_dag_run_running(dag_run, "started")
        finally:
            session.rollback()

        (_, schedule) = telomere.runs_on("matrix_scheduled.schedule", "schedule")
        assert schedule["status"] == "running"
        assert schedule["tags"]["type"] == "schedule"


class TestLifecycleNameLimits:
    def test_fake_refuses_to_create_an_invalid_lifecycle(self, telomere):
        # Telomere checks a missing lifecycle's name before creating it: 400,
        # nothing created. Without timeoutSeconds it is still the 404.
        base = f"{TelomereHook.BASE_URL}/api/lifecycles"
        long_name = "a" * 101
        resp = requests.post(f"{base}/{long_name}/runs", json={"timeoutSeconds": 60})
        assert resp.status_code == 400
        resp = requests.post(f"{base}/_daily.dag/runs", json={"timeoutSeconds": 60})
        assert resp.status_code == 400
        resp = requests.post(f"{base}/{long_name}/runs", json={})
        assert resp.status_code == 404
        assert telomere.lifecycles == set()
        assert telomere.runs == []
        resp = requests.post(f"{base}/{'a' * 100}/runs", json={"timeoutSeconds": 60})
        assert resp.status_code == 201

    def test_row15_long_scheduled_dag_keeps_its_schedule_monitor(self, telomere):
        # A 92-letter DAG ID: "<id>.dag" is 96 characters and stays literal;
        # "<id>.schedule" is 101 and Telomere refuses it. 3.0.0 lost the
        # monitor silently; the fallback lifecycle keeps it.
        dag_id = dags.LONG_SCHEDULED_DAG_ID
        assert len(dag_id) == 92
        execution = f"{dag_id}.dag"
        candidate = f"{dag_id}.schedule"
        monitor = "schedule-{}-{}".format(
            dag_id[:58], hashlib.sha256(candidate.encode()).hexdigest()[:32]
        )

        first_date = datetime(2026, 12, 15, tzinfo=timezone.utc)
        first = run_dag(dags.dag_long_scheduled, logical_date=first_date, run_after=first_date)
        assert first.state == DagRunState.SUCCESS
        (execution_run,) = telomere.runs_on(execution, key_of(first))
        assert execution_run["status"] == "completed"
        assert telomere.resolutions() == [("end", key_of(first))]
        (monitor_run,) = telomere.runs_on(monitor, "schedule")
        assert monitor_run["status"] == "running"
        assert monitor_run["name"] == f"after {first.run_id}"
        assert monitor_run["tags"]["dag_id"] == dag_id
        assert monitor_run["tags"]["type"] == "schedule"
        assert telomere.lifecycles == {execution, monitor}

        second_date = first_date + timedelta(hours=1)
        second = run_dag(dags.dag_long_scheduled, logical_date=second_date, run_after=second_date)
        assert second.state == DagRunState.SUCCESS
        assert second.run_id != first.run_id
        monitor_runs = telomere.runs_on(monitor, "schedule")
        assert [run["status"] for run in monitor_runs] == ["completed", "running"]
        assert monitor_runs[1]["name"] == f"after {second.run_id}"
        (second_execution,) = telomere.runs_on(execution, key_of(second))
        assert second_execution["status"] == "completed"

    def test_row16_long_dag_task_operator_runs_on_fallback_lifecycles(self, telomere):
        dag_id = dags.LONG_TASK_DAG_ID
        assert len(dag_id) == 99

        def fallback(candidate):
            hint = candidate[:58]
            return f"task-{hint}-{hashlib.sha256(candidate.encode()).hexdigest()[:32]}"

        default = fallback(f"{dag_id}.t")
        report = fallback(f"{dag_id}.US report")

        dr = run_dag(dags.dag_long_task)
        states = ti_states(dr)
        assert states["t"] == TaskInstanceState.SUCCESS
        assert states["report"] == TaskInstanceState.FAILED  # its own callable
        assert telomere.lifecycles == {default, report}
        (t_run,) = [run for run in telomere.runs if run["lifecycle"] == default]
        (report_run,) = [run for run in telomere.runs if run["lifecycle"] == report]
        assert t_run["status"] == "completed"
        assert report_run["status"] == "failed"
        assert (t_run["tags"]["dag_id"], t_run["tags"]["task_id"]) == (dag_id, "t")
        assert report_run["tags"]["task_id"] == "report"
        # Unkeyed starts: each run is resolved on the key the server issued.
        assert sorted(telomere.resolutions()) == sorted(
            [("end", t_run["id"]), ("fail", report_run["id"])]
        )
