"""
Tier 3: real Airflow scheduler, provider listener, and Telomere API.

Pure HTTP: these tests import neither Airflow nor the provider. A DAG run's
Telomere run is found by key: lifecycle ``<dag_id>.dag``, key
``<run_id>@<start_date>`` for the attempt, with the start date Airflow's REST
API reports, in UTC with six fractional digits. For run ids the REST API
generates (``manual__<timestamp>``) that candidate satisfies Telomere's key
rule, so it is the key. Keys and the fallback lifecycle names for a long DAG
ID are derived here by hand, independently of the provider.
"""

import hashlib
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

import pytest
import requests

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not os.environ.get("TELOMERE_API_KEY"),
        reason="TELOMERE_API_KEY not set",
    ),
]

AIRFLOW_BASE_URL = os.environ.get("AIRFLOW_BASE_URL", "http://localhost:8080")
TELOMERE_BASE_URL = "https://telomere.modulecollective.com"

TERMINAL_DAGRUN_STATES = {"success", "failed"}
TELOMERE_KEY_RULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+~=,-]{0,199}")


def attempt_key(run_id, start_date):
    """Telomere key of one attempt: ``<run_id>@<UTC start>``, else its SHA-256."""
    instant = datetime.fromisoformat(start_date).astimezone(timezone.utc)
    candidate = f"{run_id}@{instant.strftime('%Y-%m-%dT%H:%M:%S.%f')}+00:00"
    if TELOMERE_KEY_RULE.fullmatch(candidate):
        return candidate
    return "sha256-" + hashlib.sha256(candidate.encode()).hexdigest()


COMPLETED_STATES = {"completed"}
ALERTING_STATES = {"failed", "timedout", "timed_out", "timeout"}


class AirflowClient:
    def __init__(self, base_url):
        self.base_url = base_url
        resp = requests.post(
            f"{base_url}/auth/token",
            json={"username": "airflow", "password": "airflow"},
            timeout=30,
        )
        resp.raise_for_status()
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"

    def _url(self, path):
        return f"{self.base_url}/api/v2{path}"

    def wait_for_dag(self, dag_id, timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.session.get(self._url(f"/dags/{dag_id}"), timeout=30).status_code == 200:
                return
            time.sleep(3)
        raise TimeoutError(f"DAG {dag_id} never appeared in the API")

    def unpause(self, dag_id):
        self.set_paused(dag_id, False)

    def set_paused(self, dag_id, paused):
        resp = self.session.patch(
            self._url(f"/dags/{dag_id}"), json={"is_paused": paused}, timeout=30
        )
        resp.raise_for_status()

    def clear(self, dag_id, run_id):
        resp = self.session.post(
            self._url(f"/dags/{dag_id}/dagRuns/{run_id}/clear"),
            json={"dry_run": False},
            timeout=30,
        )
        resp.raise_for_status()

    def active_dagruns(self, dag_id):
        resp = self.session.get(
            self._url(f"/dags/{dag_id}/dagRuns"),
            params=[("state", "queued"), ("state", "running")],
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["dag_runs"]

    def wait_for_no_active_dagruns(self, dag_id, timeout=300):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.active_dagruns(dag_id):
                return
            time.sleep(3)
        raise TimeoutError(f"{dag_id} still has queued or running dag runs")

    def trigger(self, dag_id):
        resp = self.session.post(
            self._url(f"/dags/{dag_id}/dagRuns"), json={"logical_date": None}, timeout=30
        )
        resp.raise_for_status()
        return resp.json()["dag_run_id"]

    def wait_for_start(self, dag_id, run_id, *, not_start=None, timeout=300):
        """Wait until the DAG run has a start date other than ``not_start``; return it."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            resp = self.session.get(self._url(f"/dags/{dag_id}/dagRuns/{run_id}"), timeout=30)
            resp.raise_for_status()
            start_date = resp.json()["start_date"]
            if start_date is not None and start_date != not_start:
                return start_date
            time.sleep(1)
        raise TimeoutError(f"dag run {dag_id}/{run_id} never got a new start date")

    def attempt_key(self, dag_id, run_id):
        """The Telomere key of the DAG run's current attempt."""
        return attempt_key(run_id, self.wait_for_start(dag_id, run_id))

    def wait_for_dagrun(self, dag_id, run_id, timeout=300):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            resp = self.session.get(self._url(f"/dags/{dag_id}/dagRuns/{run_id}"), timeout=30)
            resp.raise_for_status()
            state = resp.json()["state"]
            if state in TERMINAL_DAGRUN_STATES:
                return state
            time.sleep(3)
        raise TimeoutError(f"dag run {dag_id}/{run_id} never reached a terminal state")


class TelomereClient:
    def __init__(self, api_key):
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {api_key}"

    def get_run(self, run_id):
        resp = self.session.get(f"{TELOMERE_BASE_URL}/api/runs/{run_id}", timeout=30)
        resp.raise_for_status()
        return resp.json()

    def _keyed(self, lifecycle, key):
        return (
            f"{TELOMERE_BASE_URL}/api/lifecycles/{quote(lifecycle, safe='')}"
            f"/runs/{quote(key, safe='')}"
        )

    def get_by_key(self, lifecycle, key):
        """The key's most recent run, or None."""
        resp = self.session.get(self._keyed(lifecycle, key), timeout=30)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def end_by_key(self, lifecycle, key, message):
        resp = self.session.post(
            f"{self._keyed(lifecycle, key)}/end", json={"message": message}, timeout=30
        )
        if resp.status_code not in (200, 409):
            resp.raise_for_status()

    def runs_on_lifecycle(self, lifecycle):
        resp = self.session.get(
            f"{TELOMERE_BASE_URL}/api/runs",
            params={"lifecycleIdOrName": lifecycle, "pageSize": 100},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["items"]

    def runs_on_key(self, lifecycle, key):
        return [run for run in self.runs_on_lifecycle(lifecycle) if run.get("key") == key]

    def wait_for_key(self, lifecycle, key, *, not_id=None, timeout=120):
        """Wait until the key's most recent run exists and is not ``not_id``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            run = self.get_by_key(lifecycle, key)
            if run is not None and run["id"] != not_id:
                return run
            time.sleep(3)
        raise TimeoutError(f"no new Telomere run on {lifecycle} / {key}")

    def find_dag_run(self, dag_id, key, timeout=120):
        return self.wait_for_key(f"{dag_id}.dag", key, timeout=timeout)

    def wait_for_run_state(self, run_id, states, timeout=120):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = _run_state(self.get_run(run_id))
            if last in states:
                return last
            time.sleep(5)
        raise TimeoutError(f"run {run_id} stuck in state {last!r}, wanted one of {states}")


def _run_state(run):
    for key in ("state", "status"):
        if key in run:
            return str(run[key]).strip().lower()
    raise KeyError(f"no state field in Telomere run payload: {sorted(run)}")


@pytest.fixture(scope="session")
def airflow():
    client = AirflowClient(AIRFLOW_BASE_URL)
    for dag_id in ("e2e_success", "e2e_midgraph_fail", "e2e_timeout_net"):
        client.wait_for_dag(dag_id)
        client.unpause(dag_id)
    return client


@pytest.fixture(scope="session")
def telomere():
    return TelomereClient(os.environ["TELOMERE_API_KEY"])


def test_success_reports_completed(airflow, telomere):
    airflow_run_id = airflow.trigger("e2e_success")
    assert airflow.wait_for_dagrun("e2e_success", airflow_run_id) == "success"
    key = airflow.attempt_key("e2e_success", airflow_run_id)
    telomere_run_id = telomere.find_dag_run("e2e_success", key)["id"]
    assert telomere.wait_for_run_state(telomere_run_id, COMPLETED_STATES, timeout=60)


def test_midgraph_failure_reports_failed(airflow, telomere):
    airflow_run_id = airflow.trigger("e2e_midgraph_fail")
    assert airflow.wait_for_dagrun("e2e_midgraph_fail", airflow_run_id) == "failed"
    key = airflow.attempt_key("e2e_midgraph_fail", airflow_run_id)
    telomere_run_id = telomere.find_dag_run("e2e_midgraph_fail", key)["id"]
    state = telomere.wait_for_run_state(telomere_run_id, ALERTING_STATES, timeout=60)
    assert state not in COMPLETED_STATES


def test_dagrun_timeout_reports_failed(airflow, telomere):
    airflow_run_id = airflow.trigger("e2e_timeout_net")
    key = airflow.attempt_key("e2e_timeout_net", airflow_run_id)
    telomere_run_id = telomere.find_dag_run("e2e_timeout_net", key)["id"]
    assert airflow.wait_for_dagrun("e2e_timeout_net", airflow_run_id) == "failed"
    state = telomere.wait_for_run_state(telomere_run_id, ALERTING_STATES, timeout=60)
    assert state not in COMPLETED_STATES


def test_concurrent_runs_resolve_their_own_runs(airflow, telomere):
    first = airflow.trigger("e2e_success")
    second = airflow.trigger("e2e_success")
    assert airflow.wait_for_dagrun("e2e_success", first) == "success"
    assert airflow.wait_for_dagrun("e2e_success", second) == "success"

    telomere_first = telomere.find_dag_run(
        "e2e_success", airflow.attempt_key("e2e_success", first)
    )["id"]
    telomere_second = telomere.find_dag_run(
        "e2e_success", airflow.attempt_key("e2e_success", second)
    )["id"]
    assert telomere_first != telomere_second
    assert telomere.wait_for_run_state(telomere_first, COMPLETED_STATES, timeout=60)
    assert telomere.wait_for_run_state(telomere_second, COMPLETED_STATES, timeout=60)


def test_cleared_dagrun_reruns_on_its_own_key(airflow, telomere):
    lifecycle = "e2e_success.dag"
    airflow_run_id = airflow.trigger("e2e_success")
    assert airflow.wait_for_dagrun("e2e_success", airflow_run_id) == "success"
    first_start = airflow.wait_for_start("e2e_success", airflow_run_id)
    first_key = attempt_key(airflow_run_id, first_start)
    first = telomere.find_dag_run("e2e_success", first_key)
    assert first["name"] == airflow_run_id
    assert telomere.wait_for_run_state(first["id"], COMPLETED_STATES, timeout=60)

    # The re-run keeps the run id; the scheduler gives it a new start date.
    airflow.clear("e2e_success", airflow_run_id)
    second_start = airflow.wait_for_start("e2e_success", airflow_run_id, not_start=first_start)
    second_key = attempt_key(airflow_run_id, second_start)
    assert second_key != first_key
    second = telomere.wait_for_key(lifecycle, second_key)
    assert second["id"] != first["id"]
    assert second["name"] == airflow_run_id
    assert airflow.wait_for_dagrun("e2e_success", airflow_run_id) == "success"
    assert telomere.wait_for_run_state(second["id"], COMPLETED_STATES, timeout=60)

    # Each attempt is the only run on its own key, the earlier one as recorded.
    after = telomere.get_by_key(lifecycle, first_key)
    assert (after["id"], _run_state(after)) == (first["id"], "completed")
    assert [run["id"] for run in telomere.runs_on_key(lifecycle, first_key)] == [first["id"]]
    assert [run["id"] for run in telomere.runs_on_key(lifecycle, second_key)] == [second["id"]]


def _fallback(kind, candidate):
    """Telomere name for a candidate it refuses: <kind>-<hint>-<digest>."""
    label = candidate if kind == "task" else candidate.removesuffix(f".{kind}")
    hint = "".join(c if c.isascii() and c.isalnum() else "-" for c in label)
    while "--" in hint:
        hint = hint.replace("--", "-")
    hint = hint[:58].strip("-") or "airflow"
    return f"{kind}-{hint}-{hashlib.sha256(candidate.encode()).hexdigest()[:32]}"


LONG_DAG_ID = "e2e_" + "x" * 93
SCHEDULED_SCENARIOS = {
    "literal": ("e2e_scheduled", "e2e_scheduled.dag", "e2e_scheduled.schedule", None),
    "fallback": (
        LONG_DAG_ID,
        _fallback("dag", f"{LONG_DAG_ID}.dag"),
        _fallback("schedule", f"{LONG_DAG_ID}.schedule"),
        _fallback("task", f"{LONG_DAG_ID}.work"),
    ),
}


def test_fallback_names_are_valid_and_dot_free():
    for name in SCHEDULED_SCENARIOS["fallback"][1:]:
        assert len(name) <= 100 and "." not in name
        assert name.split("-", 1)[1].startswith("e2e-" + "x" * 54)


@pytest.mark.parametrize("scenario", sorted(SCHEDULED_SCENARIOS))
def test_schedule_monitor_moves_along_one_key(airflow, telomere, scenario):
    dag_id, execution, lifecycle, task_lifecycle = SCHEDULED_SCENARIOS[scenario]
    key = "schedule"
    before = telomere.get_by_key(lifecycle, key)
    airflow.wait_for_dag(dag_id)
    airflow.unpause(dag_id)
    try:
        first = telomere.wait_for_key(lifecycle, key, not_id=before and before["id"], timeout=240)
        assert _run_state(first) == "running"
        assert first["tags"]["type"] == "schedule"
        assert first["name"].startswith("after ")

        second = telomere.wait_for_key(lifecycle, key, not_id=first["id"], timeout=240)
        assert _run_state(second) == "running"
        assert second["tags"]["type"] == "schedule"
        assert _run_state(telomere.get_run(first["id"])) == "completed"

        # The DAG run the first monitor run follows completed on its own
        # execution lifecycle, keyed by the Airflow run id.
        first_run_id = first["name"].removeprefix("after ")
        assert airflow.wait_for_dagrun(dag_id, first_run_id) == "success"
        execution_run = telomere.wait_for_key(execution, airflow.attempt_key(dag_id, first_run_id))
        assert execution_run["tags"]["dag_id"] == dag_id
        assert telomere.wait_for_run_state(execution_run["id"], COMPLETED_STATES, timeout=60)

        if task_lifecycle is not None:
            # Unkeyed task runs: find this DAG run's by its original tags.
            task_runs = [
                run
                for run in telomere.runs_on_lifecycle(task_lifecycle)
                if run.get("tags", {}).get("dag_id") == dag_id
                and run["tags"].get("run_id") == first_run_id
                and run["tags"].get("task_id") == "work"
            ]
            assert len(task_runs) == 1
            assert telomere.wait_for_run_state(task_runs[0]["id"], COMPLETED_STATES, timeout=60)
    finally:
        # Stop the schedule and close its slot, so the teardown raises no
        # timeout alert. Wait out a dag run already queued, or its start
        # would reopen the slot after the end.
        airflow.set_paused(dag_id, True)
        try:
            airflow.wait_for_no_active_dagruns(dag_id)
        finally:
            telomere.end_by_key(lifecycle, key, "e2e teardown")
