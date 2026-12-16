"""Tier 1: TelomereHook against a mocked HTTP layer (no Airflow runtime)."""

import json
from types import SimpleNamespace

import pytest
import requests

from telomere_provider.hooks.telomere import (
    TelomereApiError,
    TelomereConnectionError,
    TelomereHook,
)

BASE = TelomereHook.BASE_URL


@pytest.fixture
def hook():
    return TelomereHook()


class TestSessionConfiguration:
    def test_auth_header_from_connection_password(self, hook):
        assert hook.session.headers["Authorization"] == "Bearer test-api-key"

    def test_missing_api_key_raises(self, monkeypatch):
        monkeypatch.setenv("AIRFLOW_CONN_TELOMERE_NOKEY", json.dumps({"conn_type": "telomere"}))
        with pytest.raises(TelomereConnectionError, match="No API key"):
            TelomereHook("telomere_nokey").session

    def test_retry_and_timeout_from_extra(self, monkeypatch):
        monkeypatch.setenv(
            "AIRFLOW_CONN_TELOMERE_EXTRA",
            json.dumps(
                {
                    "conn_type": "telomere",
                    "password": "key",
                    "extra": {"timeout": 5, "max_retries": 7, "backoff_factor": 1.5},
                }
            ),
        )
        hook = TelomereHook("telomere_extra")
        adapter = hook.session.get_adapter(BASE)
        assert hook.timeout == 5
        assert adapter.max_retries.total == 7
        assert adapter.max_retries.backoff_factor == 1.5

    def test_post_is_never_retried(self, hook):
        # A POST that reached the server but 5xx'd must not be replayed:
        # replaying start_run would double-start runs.
        adapter = hook.session.get_adapter(BASE)
        assert "POST" not in adapter.max_retries.allowed_methods
        assert "GET" in adapter.max_retries.allowed_methods

    def test_invalid_extra_json_tolerated(self, monkeypatch):
        # Stubbed connection: Airflow versions disagree on whether a non-JSON
        # __extra__ URI even parses; what we care about is the hook shrugging
        # off a non-JSON extra field.
        conn = SimpleNamespace(password="key", extra="notjson")
        hook = TelomereHook()
        monkeypatch.setattr(hook, "get_connection", lambda conn_id: conn)
        assert hook.session.headers["Authorization"] == "Bearer key"
        assert hook.timeout == TelomereHook.DEFAULT_TIMEOUT


class TestRequest:
    def test_returns_json(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/runs/r1", json={"id": "r1"})
        assert hook._request("GET", "/api/runs/r1") == {"id": "r1"}

    def test_204_returns_empty_dict(self, hook, requests_mock):
        requests_mock.post(f"{BASE}/api/lifecycles/foo/runs/k/end", status_code=204)
        assert hook._request("POST", "/api/lifecycles/foo/runs/k/end") == {}

    def test_404_raises_by_default(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/runs/nope", status_code=404)
        with pytest.raises(TelomereApiError) as exc_info:
            hook._request("GET", "/api/runs/nope")
        assert exc_info.value.status_code == 404

    def test_api_error_message_extracted(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/runs/r1", status_code=400, json={"error": "bad input"})
        with pytest.raises(TelomereApiError, match="Telomere API error: bad input") as exc_info:
            hook._request("GET", "/api/runs/r1")
        assert exc_info.value.status_code == 400

    def test_non_json_error_body_tolerated(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/runs/r1", status_code=500, text="oops")
        with pytest.raises(TelomereApiError, match="HTTP error") as exc_info:
            hook._request("GET", "/api/runs/r1")
        assert exc_info.value.status_code == 500

    def test_connection_error(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/runs/r1", exc=requests.exceptions.ConnectionError)
        with pytest.raises(TelomereConnectionError, match="Failed to connect"):
            hook._request("GET", "/api/runs/r1")

    def test_timeout_error(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/runs/r1", exc=requests.exceptions.ReadTimeout)
        with pytest.raises(TelomereConnectionError, match="timed out"):
            hook._request("GET", "/api/runs/r1")


# A generated Airflow run id: ":" and "+" must reach the server percent-encoded.
RUN_KEY = "scheduled__2026-12-15T00:00:00+00:00"
ENCODED_KEY = "scheduled__2026-12-15T00%3A00%3A00%2B00%3A00"
KEYED = f"{BASE}/api/lifecycles/foo.dag/runs/{ENCODED_KEY}"


class TestStartRun:
    def test_body_without_new_fields(self, hook, requests_mock):
        post = requests_mock.post(f"{BASE}/api/lifecycles/foo/runs", json={"id": "r1"})
        run = hook.start_run("foo", timeout_seconds=120, tags={"k": "v"}, url="http://x")
        assert run == {"id": "r1"}
        assert post.last_request.json() == {
            "timeoutSeconds": 120,
            "tags": {"k": "v"},
            "url": "http://x",
        }

    def test_body_with_key_name_and_on_replace(self, hook, requests_mock):
        post = requests_mock.post(
            f"{BASE}/api/lifecycles/foo.dag/runs", json={"id": "r1", "key": RUN_KEY}
        )
        hook.start_run(
            "foo.dag",
            timeout_seconds=60,
            key=RUN_KEY,
            name=RUN_KEY,
            on_replace="timeout",
        )
        assert post.last_request.json() == {
            "key": RUN_KEY,
            "name": RUN_KEY,
            "timeoutSeconds": 60,
            "onReplace": "timeout",
        }

    def test_lifecycle_name_is_percent_encoded(self, hook, requests_mock):
        post = requests_mock.post(f"{BASE}/api/lifecycles/a%2Fb/runs", json={"id": "r1"})
        hook.start_run("a/b", timeout_seconds=60)
        assert post.called


class TestResolveRun:
    @pytest.mark.parametrize("action", ["end", "fail"])
    def test_keyed_path_and_message(self, hook, requests_mock, action):
        post = requests_mock.post(f"{KEYED}/{action}", json={"key": RUN_KEY})
        method = hook.end_run if action == "end" else hook.fail_run
        assert method("foo.dag", RUN_KEY, message="msg") == {"key": RUN_KEY}
        # requests-mock matches case-insensitively; check the exact bytes sent.
        assert post.last_request.path_url.endswith(f"/runs/{ENCODED_KEY}/{action}")
        assert post.last_request.json() == {"message": "msg"}

    @pytest.mark.parametrize("action", ["end", "fail"])
    def test_attempt_key_is_percent_encoded(self, hook, requests_mock, action):
        # A 4.0 attempt key carries "@" besides ":" and "+".
        key = "manual__1@2026-12-16T03:01:30.123456+00:00"
        encoded = "manual__1%402026-12-16T03%3A01%3A30.123456%2B00%3A00"
        post = requests_mock.post(
            f"{BASE}/api/lifecycles/foo.dag/runs/{encoded}/{action}", json={"key": key}
        )
        method = hook.end_run if action == "end" else hook.fail_run
        method("foo.dag", key)
        assert post.last_request.path_url == f"/api/lifecycles/foo.dag/runs/{encoded}/{action}"

    @pytest.mark.parametrize("action", ["end", "fail"])
    def test_409_is_success(self, hook, requests_mock, action):
        # 409: the key's run is already completed or failed. A retried
        # finalize treats that as success rather than raising.
        requests_mock.post(
            f"{KEYED}/{action}",
            status_code=409,
            json={"error": 'Only runs in "running" status can be ended'},
        )
        method = hook.end_run if action == "end" else hook.fail_run
        assert method("foo.dag", RUN_KEY) == {}

    @pytest.mark.parametrize("action", ["end", "fail"])
    def test_404_raises_with_status(self, hook, requests_mock, action):
        requests_mock.post(f"{KEYED}/{action}", status_code=404, json={"error": "No run"})
        method = hook.end_run if action == "end" else hook.fail_run
        with pytest.raises(TelomereApiError) as exc_info:
            method("foo.dag", RUN_KEY)
        assert exc_info.value.status_code == 404

    @pytest.mark.parametrize("action", ["end", "fail"])
    def test_other_error_raises(self, hook, requests_mock, action):
        requests_mock.post(f"{KEYED}/{action}", status_code=500)
        method = hook.end_run if action == "end" else hook.fail_run
        with pytest.raises(TelomereApiError):
            method("foo.dag", RUN_KEY)


class TestReads:
    def test_get_run(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/runs/r1", json={"id": "r1", "status": "running"})
        assert hook.get_run("r1")["status"] == "running"

    def test_list_runs_filters_and_paginates(self, hook, requests_mock):
        get = requests_mock.get(
            f"{BASE}/api/runs",
            [
                {"json": {"items": [{"id": "r1"}], "total": 2, "page": 1, "pageSize": 100}},
                {"json": {"items": [{"id": "r2"}], "total": 2, "page": 2, "pageSize": 100}},
            ],
        )

        assert hook.list_runs("foo", status="running") == [{"id": "r1"}, {"id": "r2"}]
        assert get.request_history[0].qs == {
            "lifecycleidorname": ["foo"],
            "page": ["1"],
            "pagesize": ["100"],
            "status": ["running"],
        }
        assert get.request_history[1].qs["page"] == ["2"]


@pytest.mark.parametrize("method", ["respawn", "unspawn", "ensure_lifecycle"])
def test_methods_for_removed_routes_are_gone(method):
    assert not hasattr(TelomereHook, method)


class TestConnection:
    def test_test_connection_success(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/lifecycles", json={"lifecycles": []})
        ok, msg = hook.test_connection()
        assert ok
        assert msg == "Connection successful"

    def test_test_connection_failure(self, hook, requests_mock):
        requests_mock.get(f"{BASE}/api/lifecycles", status_code=401, json={"error": "no auth"})
        ok, msg = hook.test_connection()
        assert not ok
        assert "no auth" in msg

    def test_ui_field_behaviour(self):
        behaviour = TelomereHook.get_ui_field_behaviour()
        assert behaviour["relabeling"]["password"] == "API Key"
