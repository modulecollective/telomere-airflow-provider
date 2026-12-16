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
alert), never resolve it wrongly. A start that never reached Telomere leaves
nothing to time out; rows 9 and 9b pin that gap (README.md#tracking-guarantee).
"""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from airflow import settings
from airflow.models.dagrun import DagRun
from airflow.utils.sqlalchemy import prohibit_commit
from airflow.utils.state import DagRunState, TaskInstanceState
from sqlalchemy import select

from telomere_provider.plugins import listener
from telomere_provider.utils.keys import run_key

_DAGS_PATH = Path(__file__).parent / "dags" / "matrix_dags.py"
_spec = importlib.util.spec_from_file_location("matrix_dags", _DAGS_PATH)
dags = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dags)


def ti_states(dr):
    return {ti.task_id: ti.state for ti in dr.get_task_instances()}


def run_dag(dag, **test_kwargs):
    """Run dag.test(), supplying the scheduler transition it bypasses."""
    real_update_state = DagRun.update_state
    notified_running = False

    def update_state(dag_run, *args, **kwargs):
        nonlocal notified_running
        if not notified_running:
            notified_running = True
            dag_run.notify_dagrun_state_changed("started")
        return real_update_state(dag_run, *args, **kwargs)

    with patch.object(DagRun, "update_state", update_state):
        return dag.test(**test_kwargs)


# Three distinct manual runs of the scheduled DAG for row 9b.
GAP_DATES = [datetime(2026, 12, 14, hour, tzinfo=timezone.utc) for hour in (1, 2, 3)]


class TestLayer1Explicit:
    def test_row1_all_tasks_succeed(self, telomere):
        dr = run_dag(dags.dag_success)
        assert dr.state == DagRunState.SUCCESS
        assert telomere.resolutions() == [("end", run_key(dr.run_id))]

    def test_row2_leaf_task_fails(self, telomere):
        dr = run_dag(dags.dag_leaf_fails)
        assert dr.state == DagRunState.FAILED
        assert telomere.resolutions() == [("fail", run_key(dr.run_id))]

    def test_row3_midgraph_task_fails(self, telomere):
        # 0.0.1 missed this: the leaf goes upstream_failed (not failed), so a
        # one_failed fail-operator on the leaves never fired.
        dr = run_dag(dags.dag_midgraph_fails)
        assert dr.state == DagRunState.FAILED
        states = ti_states(dr)
        assert states["c"] == TaskInstanceState.UPSTREAM_FAILED
        assert telomere.resolutions() == [("fail", run_key(dr.run_id))]

    def test_row4_branch_skips_tolerated(self, telomere):
        dr = run_dag(dags.dag_branch_skip)
        assert dr.state == DagRunState.SUCCESS
        states = ti_states(dr)
        assert states["right"] == TaskInstanceState.SKIPPED
        assert telomere.resolutions() == [("end", run_key(dr.run_id))]

    def test_row5_all_leaves_skipped(self, telomere):
        # Fully short-circuited run is an Airflow success; must not alert.
        dr = run_dag(dags.dag_all_skipped)
        assert dr.state == DagRunState.SUCCESS
        assert ti_states(dr)["t"] == TaskInstanceState.SKIPPED
        assert telomere.resolutions() == [("end", run_key(dr.run_id))]

    def test_row5b_force_skip_still_reports_completed(self, telomere):
        # A default ShortCircuitOperator force-skips all downstream tasks.
        # Airflow still calls the DAG run successful, and the listener reports
        # that scheduler-computed verdict directly.
        dr = run_dag(dags.dag_force_skip)
        assert dr.state == DagRunState.SUCCESS
        assert ti_states(dr)["t"] == TaskInstanceState.SKIPPED
        assert telomere.resolutions() == [("end", run_key(dr.run_id))]

    def test_row6_recovery_leaf_mirrors_airflow_success(self, telomere):
        # Mid-graph failure + all_done recovery leaf that succeeds: Airflow
        # calls the run a success, so must Telomere (operator-confirmed:
        # recovered runs must not alert).
        dr = run_dag(dags.dag_recovery_leaf)
        assert dr.state == DagRunState.SUCCESS
        states = ti_states(dr)
        assert states["a"] == TaskInstanceState.FAILED
        assert states["recover"] == TaskInstanceState.SUCCESS
        assert telomere.resolutions() == [("end", run_key(dr.run_id))]

    def test_row7_task_retry_success_no_premature_fail(self, telomere):
        # Trigger rules see final states only: a fail-then-retry-success run
        # is completed, with no fail call in between.
        dr = run_dag(dags.dag_task_retry)
        assert dr.state == DagRunState.SUCCESS
        assert telomere.resolutions() == [("end", run_key(dr.run_id))]

    def test_row8_mapped_instance_fails(self, telomere):
        dr = run_dag(dags.dag_mapped_fail)
        assert dr.state == DagRunState.FAILED
        assert telomere.resolutions() == [("fail", run_key(dr.run_id))]

    def test_row9_api_down_at_start(self, telomere):
        # No run was ever started, so there is nothing to resolve: the
        # terminal end finds no run on the key (404) and the listener no-ops
        # rather than inventing a report. This DAG has no schedule monitor, so
        # nothing alerts: the known gap in README.md#tracking-guarantee.
        telomere.starts_down = True
        dr = run_dag(dags.dag_success)
        assert dr.state == DagRunState.SUCCESS  # tracking failure never fails the DAG
        assert telomere.attempted_resolutions() == [("end", run_key(dr.run_id))]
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

        missed_key = run_key(missed.run_id)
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
            ("end", run_key(first.run_id)),
            ("end", run_key(recovered.run_id)),
        ]

    def test_row10_api_down_at_terminal_event(self, telomere):
        # The report attempt errors; the run dangles server-side and the
        # Telomere timeout (Layer 2) raises the alert. Locally we assert no
        # resolution succeeded and the DAG itself was not failed by it.
        telomere.resolves_down = True
        dr = run_dag(dags.dag_success)
        assert dr.state == DagRunState.SUCCESS
        # end was attempted (and blew up) — but never succeeded
        assert telomere.attempted_resolutions() == [("end", run_key(dr.run_id))]
        assert telomere.resolutions() == []
        assert [run["status"] for run in telomere.runs] == ["running"]


# One date for both attempts: dag.test() replaces the earlier DagRun
# and starts the same run id again, which is what Telomere sees when a
# finished DAG run is cleared and runs again.
RERUN_DATE = datetime(2026, 12, 15, tzinfo=timezone.utc)


class TestKeyedSlots:
    def test_row11_cleared_and_rerun_gives_two_runs_on_one_key(self, telomere):
        first = run_dag(dags.dag_success, logical_date=RERUN_DATE, run_after=RERUN_DATE)
        second = run_dag(dags.dag_success, logical_date=RERUN_DATE, run_after=RERUN_DATE)
        assert first.run_id == second.run_id
        key = run_key(first.run_id)
        assert key == first.run_id  # a generated id passes through unchanged

        runs = telomere.runs_on("matrix_success.dag", key)
        assert [run["status"] for run in runs] == ["completed", "completed"]
        assert runs[0]["id"] != runs[1]["id"]
        assert telomere.resolutions() == [("end", key), ("end", key)]

    def test_row12_lost_end_then_rerun_replaces_as_timed_out(self, telomere):
        # The first attempt's verdict never reached Telomere; how it ended is
        # unknown, so the re-run's start must not record it as completed.
        telomere.resolves_down = True
        first = run_dag(dags.dag_success, logical_date=RERUN_DATE, run_after=RERUN_DATE)
        telomere.resolves_down = False
        second = run_dag(dags.dag_success, logical_date=RERUN_DATE, run_after=RERUN_DATE)
        assert second.state == DagRunState.SUCCESS

        runs = telomere.runs_on("matrix_success.dag", run_key(first.run_id))
        assert [run["status"] for run in runs] == ["timeout", "completed"]
        assert telomere.resolutions() == [("end", run_key(second.run_id))]

    def test_row13_start_carries_name_timeout_and_tags(self, telomere):
        dr = run_dag(dags.dag_success)
        (run,) = telomere.runs
        assert run["lifecycle"] == "matrix_success.dag"
        assert run["name"] == dr.run_id
        assert run["tags"]["run_id"] == dr.run_id
        assert run["timeoutSeconds"] == 3600  # no dagrun_timeout, no data interval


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
