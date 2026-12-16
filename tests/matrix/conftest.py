"""Fixtures for the failure-mode matrix: metadata DB + a fake Telomere API."""

import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import requests
import requests_mock as rm

from telomere_provider.hooks.telomere import TelomereHook

BASE = TelomereHook.BASE_URL


@pytest.fixture(scope="session", autouse=True)
def airflow_db():
    """dag.test() needs a migrated metadata DB; migrate once per Airflow version."""
    db_path = Path(os.environ["AIRFLOW_HOME"]) / "airflow.db"
    if not db_path.exists():
        subprocess.run(
            [sys.executable, "-m", "airflow", "db", "migrate"],
            check=True,
            capture_output=True,
        )


# Telomere's key rule; the fake rejects a start whose key breaks it, as the
# server does with 400.
KEY_RULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+~=,-]{0,199}")
# Telomere's lifecycle name rule (validateLifecycleName); the fake refuses to
# create a lifecycle whose name breaks it, as the server does with 400.
LIFECYCLE_NAME_RULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
START = re.compile(rf"{re.escape(BASE)}/api/lifecycles/[^/]+/runs$")
RESOLVE = re.compile(rf"{re.escape(BASE)}/api/lifecycles/[^/]+/runs/[^/]+/(end|fail)$")
RESOLVE_PATH = re.compile(r"/api/lifecycles/([^/]+)/runs/([^/]+)/(end|fail)")


class FakeTelomere:
    """
    Telomere's keyed run slots, over requests-mock.

    Only the routes the provider is meant to use are registered: a start on a
    lifecycle, and end or fail on a lifecycle and key. Any other request
    (the removed respawn and by-id routes, the run listing) is recorded in
    ``unexpected`` and fails the test at teardown.

    The slot rules follow Telomere's documented contract:

    - start creates the lifecycle when it carries ``timeoutSeconds`` (404
      otherwise) and the name meets Telomere's lifecycle name rule (400
      otherwise, nothing created); without a key, the run's id is its key; a run still running
      on the key is resolved per ``onReplace`` (default ``complete``).
    - end: 200 when the key's most recent run is running or timed out, 409
      when it is completed or failed, 404 when there is none.
    - fail: 200 when it is running, 409 otherwise, 404 when there is none.

    Starts or resolutions can be taken "down" (ConnectionError) to simulate
    API outages. The next start(s) on one lifecycle can be lost before the
    fake stores them (``lose_next_start``), stored with the reply lost
    (``lose_next_start_reply``), or stored and timed out before any verdict
    arrives (``time_out_next_start``; the fake has no clock). A
    ``resolve_fault(action, key, latest_run)`` returning True turns that end
    or fail into a ConnectionError. ``exchanges`` logs every start and
    resolution with its outcome: the HTTP status, or "lost".
    """

    def __init__(self, requests_mock):
        self.m = requests_mock
        self.lifecycles: set[str] = set()
        self.runs: list[dict] = []
        self.unexpected: list[str] = []
        self.starts_down = False
        self.resolves_down = False
        self._lose_start: Counter[str] = Counter()
        self._lose_reply: Counter[str] = Counter()
        self._time_out: Counter[str] = Counter()
        self.resolve_fault = None
        self.exchanges: list[dict] = []
        self._next_run = 0
        self._resolved: list[tuple[str, str]] = []
        self._attempted: list[tuple[str, str]] = []
        # Registered first, so matched last: anything no route below claims.
        self.m.register_uri(rm.ANY, rm.ANY, status_code=599, json=self._unexpected)
        self.m.post(START, json=self._start_run)
        self.m.post(RESOLVE, json=self._resolve_run)

    @staticmethod
    def _segments(request):
        # request.path is lower-cased by requests-mock; keys are case-sensitive.
        return [unquote(part) for part in urlsplit(request.url).path.split("/")]

    def _unexpected(self, request, context):
        self.unexpected.append(f"{request.method} {request.url}")
        return {"error": "route not registered in FakeTelomere"}

    def _latest(self, lifecycle, key):
        matches = [run for run in self.runs if run["lifecycle"] == lifecycle and run["key"] == key]
        return matches[-1] if matches else None

    def lose_next_start(self, lifecycle, times=1):
        self._lose_start[lifecycle] += times

    def lose_next_start_reply(self, lifecycle):
        self._lose_reply[lifecycle] += 1

    def time_out_next_start(self, lifecycle):
        self._time_out[lifecycle] += 1

    @staticmethod
    def _take(counter, lifecycle):
        if counter[lifecycle] > 0:
            counter[lifecycle] -= 1
            return True
        return False

    def _log(self, lifecycle, key, action, outcome, body):
        self.exchanges.append(
            {"lifecycle": lifecycle, "key": key, "action": action, "outcome": outcome, "body": body}
        )

    def _start_run(self, request, context):
        lifecycle = self._segments(request)[3]
        body = request.json()
        if self.starts_down or self._take(self._lose_start, lifecycle):
            self._log(lifecycle, body.get("key"), "start", "lost", body)
            raise requests.exceptions.ConnectionError("induced: start down")
        response = self._store_start(lifecycle, body, context)
        if context.status_code == 201 and self._take(self._lose_reply, lifecycle):
            self._log(lifecycle, body.get("key"), "start", "lost", body)
            raise requests.exceptions.ConnectionError("induced: start reply lost")
        self._log(lifecycle, body.get("key"), "start", context.status_code, body)
        return response

    def _store_start(self, lifecycle, body, context):
        if lifecycle not in self.lifecycles:
            if "timeoutSeconds" not in body:
                context.status_code = 404
                return {"error": "Pass timeoutSeconds to create it with this run"}
            if not LIFECYCLE_NAME_RULE.fullmatch(lifecycle):
                context.status_code = 400
                return {"error": f"invalid lifecycle name {lifecycle!r}"}
            self.lifecycles.add(lifecycle)
        self._next_run += 1
        run_id = f"tlm-run-{self._next_run}"
        key = body.get("key", run_id)
        if not KEY_RULE.fullmatch(key):
            context.status_code = 400
            return {"error": f"invalid key {key!r}"}

        replaced = None
        previous = self._latest(lifecycle, key)
        if previous is not None and previous["status"] == "running":
            previous["status"] = {"complete": "completed", "fail": "failed", "timeout": "timeout"}[
                body.get("onReplace", "complete")
            ]
            replaced = {"id": previous["id"], "status": previous["status"]}

        run = {
            "id": run_id,
            "lifecycle": lifecycle,
            "key": key,
            "name": body.get("name"),
            "status": "running",
            "timeoutSeconds": body.get("timeoutSeconds"),
            "startedAt": datetime.now(timezone.utc).isoformat(),
            "tags": body.get("tags", {}),
        }
        self.runs.append(run)
        if self._take(self._time_out, lifecycle):
            run["status"] = "timeout"
        context.status_code = 201
        return {**run, "replaced": replaced}

    def _resolve_run(self, request, context):
        lifecycle, key, action = RESOLVE_PATH.fullmatch(urlsplit(request.url).path).groups()
        lifecycle, key = unquote(lifecycle), unquote(key)
        body = request.json() if request.body else {}
        self._attempted.append((action, key))
        run = self._latest(lifecycle, key)
        if self.resolves_down or (self.resolve_fault and self.resolve_fault(action, key, run)):
            self._log(lifecycle, key, action, "lost", body)
            raise requests.exceptions.ConnectionError("induced: resolve down")
        if run is None:
            context.status_code = 404
            self._log(lifecycle, key, action, 404, body)
            return {"error": "No run with this key"}
        allowed = {"running", "timeout"} if action == "end" else {"running"}
        if run["status"] not in allowed:
            context.status_code = 409
            self._log(lifecycle, key, action, 409, body)
            return {"error": f"Run is {run['status']}"}
        run["status"] = "completed" if action == "end" else "failed"
        run["message"] = body.get("message")
        self._resolved.append((action, key))
        self._log(lifecycle, key, action, 200, body)
        return run

    def runs_on(self, lifecycle, key):
        """Every run started on a lifecycle and key, oldest first."""
        return [run for run in self.runs if run["lifecycle"] == lifecycle and run["key"] == key]

    def resolutions(self):
        """Ordered ("end"|"fail", key) resolutions the API *accepted*."""
        return list(self._resolved)

    def attempted_resolutions(self):
        """Like resolutions(), but including requests that errored or were refused."""
        return list(self._attempted)


@pytest.fixture
def telomere(requests_mock):
    fake = FakeTelomere(requests_mock)
    yield fake
    assert fake.unexpected == [], "provider called routes Telomere does not serve"
