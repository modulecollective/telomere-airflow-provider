"""
Hook for interacting with Telomere API.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import requests
from airflow.exceptions import AirflowException

try:
    from airflow.sdk.bases.hook import BaseHook
except ImportError:  # Airflow 3.0.x, before airflow.sdk.bases existed
    from airflow.hooks.base import BaseHook
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


class TelomereConnectionError(AirflowException):
    """Exception raised when unable to connect to Telomere."""


class TelomereApiError(AirflowException):
    """Exception raised when Telomere returns an HTTP error status."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TelomereHook(BaseHook):
    """
    Hook for interacting with Telomere API.

    Connection fields:
    - password: API key
    - extra: JSON with additional config (timeout, retry settings)

    :param telomere_conn_id: Connection ID for Telomere
    """

    conn_name_attr = "telomere_conn_id"
    default_conn_name = "telomere_default"
    conn_type = "telomere"
    hook_name = "Telomere"

    BASE_URL = "https://telomere.modulecollective.com"
    DEFAULT_TIMEOUT = 30

    def __init__(self, telomere_conn_id: str = default_conn_name) -> None:
        super().__init__()
        self.telomere_conn_id = telomere_conn_id
        self.timeout: int = self.DEFAULT_TIMEOUT
        self._session: requests.Session | None = None

    @property
    def session(self) -> requests.Session:
        """Get configured requests session with auth and retries."""
        if self._session is None:
            self._session = self._create_session()
        return self._session

    def _create_session(self) -> requests.Session:
        """Create a requests session with proper configuration."""
        conn = self.get_connection(self.telomere_conn_id)

        # Parse extra config
        extra_config = {}
        if conn.extra:
            try:
                extra_config = json.loads(conn.extra)
            except json.JSONDecodeError:
                self.log.warning("Failed to parse extra config as JSON")

        # Create session
        session = requests.Session()

        # Set up authentication
        if conn.password:
            session.headers["Authorization"] = f"Bearer {conn.password}"
        else:
            raise TelomereConnectionError("No API key found in connection")

        # Set up retries. POST is deliberately not retried at this layer: a POST
        # that reached the server but returned 5xx could otherwise be replayed
        # and double-start runs. Callers handle idempotency instead (retried
        # end/fail is safe: the server returns 409 once the key's run is
        # resolved, which the hook treats as success).
        retry_strategy = Retry(
            total=extra_config.get("max_retries", 3),
            backoff_factor=extra_config.get("backoff_factor", 0.3),
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["HEAD", "GET", "PUT", "DELETE", "OPTIONS", "TRACE"],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("https://", adapter)

        self.timeout = extra_config.get("timeout", self.DEFAULT_TIMEOUT)

        return session

    def _request(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Make a request to the Telomere API.

        :param method: HTTP method
        :param endpoint: API endpoint (starting with /)
        :param data: JSON body
        :param params: Query parameters
        :return: Parsed JSON response ({} for 204 No Content)
        """
        url = f"{self.BASE_URL}{endpoint}"

        try:
            response = self.session.request(
                method=method,
                url=url,
                json=data,
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()

            # Return empty dict for 204 No Content
            if response.status_code == 204:
                return {}

            return response.json()
        except requests.exceptions.ConnectionError as e:
            raise TelomereConnectionError(f"Failed to connect to Telomere: {e}")
        except requests.exceptions.Timeout as e:
            raise TelomereConnectionError(f"Request to Telomere timed out: {e}")
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code if e.response is not None else None
            error_msg = f"HTTP error from Telomere: {e}"
            try:
                error_detail = e.response.json()
                if "error" in error_detail:
                    error_msg = f"Telomere API error: {error_detail['error']}"
            except (ValueError, AttributeError):
                pass
            raise TelomereApiError(error_msg, status_code=status_code)

    def start_run(
        self,
        lifecycle_name: str,
        timeout_seconds: int | None = None,
        tags: dict[str, str] | None = None,
        url: str | None = None,
        *,
        key: str | None = None,
        name: str | None = None,
        on_replace: str | None = None,
    ) -> dict[str, Any]:
        """
        Start a run on a lifecycle.

        A start that carries ``timeout_seconds`` creates the lifecycle if it
        does not exist yet; without it, an unknown lifecycle is a 404.

        :param lifecycle_name: Name of the lifecycle
        :param timeout_seconds: Timeout for this run
        :param tags: Tags for this run
        :param url: Optional URL for this run
        :param key: Caller-chosen run key; the server uses the run id when unset
        :param name: Display name for the run
        :param on_replace: How to resolve a run still running on ``key``
            (``complete``, ``fail`` or ``timeout``; the server default is
            ``complete``)
        :return: Run details, including ``key``
        """
        data: dict[str, Any] = {}
        if key is not None:
            data["key"] = key
        if name is not None:
            data["name"] = name
        if timeout_seconds is not None:
            data["timeoutSeconds"] = timeout_seconds
        if on_replace is not None:
            data["onReplace"] = on_replace
        if tags:
            data["tags"] = tags
        if url:
            data["url"] = url

        return self._request("POST", f"{self._lifecycle_path(lifecycle_name)}/runs", data=data)

    def end_run(self, lifecycle_name: str, key: str, message: str | None = None) -> dict[str, Any]:
        """
        Mark the key's running run as completed.

        The server answers 409 when the key's most recent run is already
        completed or failed. That 409 is treated as success so retried
        finalize calls stay idempotent: the first resolution wins. A 404 (no
        run on the key) raises ``TelomereApiError`` with ``status_code`` 404.

        :param lifecycle_name: Name of the lifecycle
        :param key: Run key
        :param message: Optional completion message
        :return: Updated run details ({} on a tolerated 409)
        """
        return self._resolve_run(lifecycle_name, key, "end", message)

    def fail_run(self, lifecycle_name: str, key: str, message: str | None = None) -> dict[str, Any]:
        """
        Mark the key's running run as failed.

        The server answers 409 when the key's most recent run is not running.
        That 409 is treated as success so retried finalize calls stay
        idempotent: the first resolution wins. A 404 (no run on the key)
        raises ``TelomereApiError`` with ``status_code`` 404.

        :param lifecycle_name: Name of the lifecycle
        :param key: Run key
        :param message: Optional failure message
        :return: Updated run details ({} on a tolerated 409)
        """
        return self._resolve_run(lifecycle_name, key, "fail", message)

    @staticmethod
    def _lifecycle_path(lifecycle_name: str, key: str | None = None) -> str:
        """Build ``/api/lifecycles/<name>[/runs/<key>]`` with each segment percent-encoded."""
        path = f"/api/lifecycles/{quote(lifecycle_name, safe='')}"
        if key is not None:
            path += f"/runs/{quote(key, safe='')}"
        return path

    def _resolve_run(
        self, lifecycle_name: str, key: str, action: str, message: str | None
    ) -> dict[str, Any]:
        """POST /api/lifecycles/{name}/runs/{key}/{action}; a 409 is tolerated as success."""
        data = {}
        if message:
            data["message"] = message
        try:
            return self._request(
                "POST", f"{self._lifecycle_path(lifecycle_name, key)}/{action}", data=data
            )
        except TelomereApiError as e:
            if e.status_code == 409:
                self.log.info(
                    "Run %s/%s not running (already resolved); treating %s as success",
                    lifecycle_name,
                    key,
                    action,
                )
                return {}
            raise

    def get_run(self, run_id: str) -> dict[str, Any]:
        """
        Get run details.

        :param run_id: ID of the run
        :return: Run details
        """
        return self._request("GET", f"/api/runs/{run_id}")

    def list_runs(
        self,
        lifecycle_name: str,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List all runs for a lifecycle, optionally filtered by status."""
        page = 1
        page_size = 100
        runs: list[dict[str, Any]] = []

        while True:
            params: dict[str, Any] = {
                "lifecycleIdOrName": lifecycle_name,
                "page": page,
                "pageSize": page_size,
            }
            if status is not None:
                params["status"] = status

            result = self._request("GET", "/api/runs", params=params)
            items = result["items"]
            runs.extend(items)

            if len(runs) >= result["total"]:
                return runs
            page += 1

    def test_connection(self) -> tuple[bool, str]:
        """Test Telomere connection."""
        try:
            self._request("GET", "/api/lifecycles", params={"pageSize": 1})
            return True, "Connection successful"
        except Exception as e:
            return False, str(e)

    @staticmethod
    def get_ui_field_behaviour() -> dict[str, Any]:
        """Return custom UI field behaviour for Telomere connection."""
        return {
            "hidden_fields": ["schema", "login", "port", "host", "extra"],
            "relabeling": {
                "password": "API Key",
            },
            "placeholders": {
                "password": "your-api-key-here",
            },
        }
