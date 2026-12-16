"""
Tier 3: real Airflow scheduler, provider listener, and Telomere API.

Pure HTTP: these tests import neither Airflow nor the provider. A DAG run's
Telomere run is found by key: lifecycle ``<dag_id>.dag``, key the Airflow run
id. Run ids the REST API generates (``manual__<timestamp>``) satisfy
Telomere's key rule, so the provider uses them unchanged.
"""

import os
import time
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

    def runs_on_key(self, lifecycle, key):
        resp = self.session.get(
            f"{TELOMERE_BASE_URL}/api/runs",
            params={"lifecycleIdOrName": lifecycle, "pageSize": 100},
            timeout=30,
        )
        resp.raise_for_status()
        return [run for run in resp.json()["items"] if run.get("key") == key]

    def wait_for_key(self, lifecycle, key, *, not_id=None, timeout=120):
        """Wait until the key's most recent run exists and is not ``not_id``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            run = self.get_by_key(lifecycle, key)
            if run is not None and run["id"] != not_id:
                return run
            time.sleep(3)
        raise TimeoutError(f"no new Telomere run on {lifecycle} / {key}")

    def find_dag_run(self, dag_id, airflow_run_id, timeout=120):
        return self.wait_for_key(f"{dag_id}.dag", airflow_run_id, timeout=timeout)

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
    telomere_run_id = telomere.find_dag_run("e2e_success", airflow_run_id)["id"]
    assert telomere.wait_for_run_state(telomere_run_id, COMPLETED_STATES, timeout=60)


def test_midgraph_failure_reports_failed(airflow, telomere):
    airflow_run_id = airflow.trigger("e2e_midgraph_fail")
    assert airflow.wait_for_dagrun("e2e_midgraph_fail", airflow_run_id) == "failed"
    telomere_run_id = telomere.find_dag_run("e2e_midgraph_fail", airflow_run_id)["id"]
    state = telomere.wait_for_run_state(telomere_run_id, ALERTING_STATES, timeout=60)
    assert state not in COMPLETED_STATES


def test_dagrun_timeout_reports_failed(airflow, telomere):
    airflow_run_id = airflow.trigger("e2e_timeout_net")
    telomere_run_id = telomere.find_dag_run("e2e_timeout_net", airflow_run_id)["id"]
    assert airflow.wait_for_dagrun("e2e_timeout_net", airflow_run_id) == "failed"
    state = telomere.wait_for_run_state(telomere_run_id, ALERTING_STATES, timeout=60)
    assert state not in COMPLETED_STATES


def test_concurrent_runs_resolve_their_own_runs(airflow, telomere):
    first = airflow.trigger("e2e_success")
    second = airflow.trigger("e2e_success")
    assert airflow.wait_for_dagrun("e2e_success", first) == "success"
    assert airflow.wait_for_dagrun("e2e_success", second) == "success"

    telomere_first = telomere.find_dag_run("e2e_success", first)["id"]
    telomere_second = telomere.find_dag_run("e2e_success", second)["id"]
    assert telomere_first != telomere_second
    assert telomere.wait_for_run_state(telomere_first, COMPLETED_STATES, timeout=60)
    assert telomere.wait_for_run_state(telomere_second, COMPLETED_STATES, timeout=60)


def test_cleared_dagrun_reruns_on_the_same_key(airflow, telomere):
    airflow_run_id = airflow.trigger("e2e_success")
    assert airflow.wait_for_dagrun("e2e_success", airflow_run_id) == "success"
    first = telomere.find_dag_run("e2e_success", airflow_run_id)
    assert first["name"] == airflow_run_id
    assert telomere.wait_for_run_state(first["id"], COMPLETED_STATES, timeout=60)

    airflow.clear("e2e_success", airflow_run_id)
    second = telomere.wait_for_key("e2e_success.dag", airflow_run_id, not_id=first["id"])
    assert airflow.wait_for_dagrun("e2e_success", airflow_run_id) == "success"
    assert telomere.wait_for_run_state(second["id"], COMPLETED_STATES, timeout=60)

    # The earlier attempt stays as recorded; the lifecycle holds both.
    assert _run_state(telomere.get_run(first["id"])) == "completed"
    runs = telomere.runs_on_key("e2e_success.dag", airflow_run_id)
    assert sorted(run["id"] for run in runs) == sorted([first["id"], second["id"]])
    assert {_run_state(run) for run in runs} == {"completed"}


def test_schedule_monitor_moves_along_one_key(airflow, telomere):
    lifecycle, key = "e2e_scheduled.schedule", "schedule"
    before = telomere.get_by_key(lifecycle, key)
    airflow.wait_for_dag("e2e_scheduled")
    airflow.unpause("e2e_scheduled")
    try:
        first = telomere.wait_for_key(lifecycle, key, not_id=before and before["id"], timeout=240)
        assert _run_state(first) == "running"
        assert first["tags"]["type"] == "schedule"
        assert first["name"].startswith("after ")

        second = telomere.wait_for_key(lifecycle, key, not_id=first["id"], timeout=240)
        assert _run_state(second) == "running"
        assert second["tags"]["type"] == "schedule"
        assert _run_state(telomere.get_run(first["id"])) == "completed"
    finally:
        # Stop the schedule and close its slot, so the teardown raises no
        # timeout alert. Wait out a dag run already queued, or its start
        # would reopen the slot after the end.
        airflow.set_paused("e2e_scheduled", True)
        try:
            airflow.wait_for_no_active_dagruns("e2e_scheduled")
        finally:
            telomere.end_by_key(lifecycle, key, "e2e teardown")
