"""
Telomere operator for task-level lifecycle tracking.
"""

from __future__ import annotations

from typing import Any, Callable

from airflow.sdk import BaseOperator, Context

from telomere_provider.hooks.telomere import TelomereHook
from telomere_provider.utils.keys import safe_lifecycle_name
from telomere_provider.utils.urls import build_airflow_url


class TelomereLifecycleOperator(BaseOperator):
    """
    Tracks task execution as a Telomere lifecycle.

    This operator wraps task execution with Telomere lifecycle tracking,
    automatically starting a run when the task begins and ending it when
    the task completes or fails. Perfect for monitoring critical tasks
    that must complete within specific timeframes.

    :param lifecycle_name: Name for the lifecycle (default: {dag_id}.{task_id}).
        A name not already starting with ``<dag_id>.`` gets that prefix. When
        the prefixed name breaks Telomere's lifecycle name rule (over 100
        characters, or characters other than ASCII letters, digits, ``.``,
        ``_`` and ``-``, or a first character that is not a letter or digit),
        the run goes to ``task-<readable part>-<digest>`` instead; see
        ``safe_lifecycle_name``. Base tags keep the original DAG and task IDs.
    :param timeout_seconds: Override timeout (default: task timeout or 3600)
    :param tags: Additional tags for the run
    :param telomere_conn_id: Connection ID for Telomere
    :param fail_on_telomere_error: Whether to fail the task if Telomere operations fail
    :param python_callable: The callable to execute (for PythonOperator compatibility)
    :param op_args: Arguments for python_callable
    :param op_kwargs: Keyword arguments for python_callable

    Example:
        critical_task = TelomereLifecycleOperator(
            task_id="process_payments",
            python_callable=process_payment_batch,
            lifecycle_name="payment_processing",
            timeout_seconds=300,  # 5 minutes
            tags={"priority": "critical"},
            dag=dag
        )
    """

    template_fields = ["lifecycle_name", "tags", "timeout_seconds"]
    template_fields_renderers = {"tags": "json"}

    def __init__(
        self,
        lifecycle_name: str | Callable | None = None,
        timeout_seconds: int | Callable | None = None,
        tags: dict[str, str] | Callable | None = None,
        telomere_conn_id: str = TelomereHook.default_conn_name,
        fail_on_telomere_error: bool = False,
        python_callable: Callable | None = None,
        op_args: list | None = None,
        op_kwargs: dict | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.lifecycle_name = lifecycle_name
        self.timeout_seconds = timeout_seconds
        self.tags = tags
        self.telomere_conn_id = telomere_conn_id
        self.fail_on_telomere_error = fail_on_telomere_error
        self.python_callable = python_callable
        self.op_args = op_args or []
        self.op_kwargs = op_kwargs or {}
        # The started Telomere run, as (lifecycle name, run key).
        self._telomere_run: tuple[str, str] | None = None

    def _get_lifecycle_name(self, context: Context) -> str:
        """
        Build the qualified lifecycle candidate, evaluating a callable if needed.

        This is the name 3.0.0 sent. ``_start_telomere_run`` passes it through
        ``safe_lifecycle_name`` before sending, once per try.
        """
        dag_id = context["dag"].dag_id

        if self.lifecycle_name is None:
            # Default to dag_id.task_id
            return f"{dag_id}.{context['task'].task_id}"
        elif callable(self.lifecycle_name):
            name = self.lifecycle_name(**context)
        else:
            name = str(self.lifecycle_name)

        # Always namespace with DAG ID if not already present
        if not name.startswith(f"{dag_id}."):
            name = f"{dag_id}.{name}"

        return name

    def _get_timeout_seconds(self, context: Context) -> int:
        """Get timeout in seconds, evaluating callable if needed."""
        if self.timeout_seconds is not None:
            if callable(self.timeout_seconds):
                return int(self.timeout_seconds(**context))
            else:
                return int(self.timeout_seconds)

        # Try to get from task configuration
        task = context["task"]
        if getattr(task, "execution_timeout", None):
            return int(task.execution_timeout.total_seconds())

        # Default to 1 hour
        return 3600

    def _get_tags(self, context: Context) -> dict[str, str]:
        """Get tags, evaluating callable if needed."""
        base_tags = {
            "dag_id": context["dag"].dag_id,
            "task_id": context["task"].task_id,
            "run_id": context["run_id"],
            "try_number": str(context["ti"].try_number),
        }

        if self.tags:
            if callable(self.tags):
                additional_tags = self.tags(**context)
            else:
                additional_tags = self.tags
            base_tags.update(additional_tags)

        return base_tags

    def _start_telomere_run(self, context: Context) -> None:
        """Start Telomere run for this task."""
        try:
            hook = TelomereHook(self.telomere_conn_id)

            # A candidate Telomere would refuse (too long, or characters
            # outside its name rule) maps to a stable task-<hint>-<digest>.
            lifecycle_name = safe_lifecycle_name(self._get_lifecycle_name(context), "task")
            timeout_seconds = self._get_timeout_seconds(context)
            tags = self._get_tags(context)
            ti = context["ti"]
            url = build_airflow_url(ti.dag_id, ti.run_id, task_id=ti.task_id)

            name = context["run_id"]
            map_index = getattr(ti, "map_index", -1)
            if isinstance(map_index, int) and map_index >= 0:
                name = f"{name}[{map_index}]"

            # The start carries timeout_seconds, so it creates the lifecycle
            # if needed. No key is sent: the server keys the run by its id.
            run = hook.start_run(
                lifecycle_name=lifecycle_name,
                timeout_seconds=timeout_seconds,
                tags=tags,
                url=url,
                name=name,
            )

            self._telomere_run = (lifecycle_name, run["key"])
            self.log.info("Started Telomere run %s for lifecycle %s", run["key"], lifecycle_name)

        except Exception as e:
            self.log.error("Failed to start Telomere run: %s", e)
            if self.fail_on_telomere_error:
                raise

    def _end_telomere_run(
        self, context: Context, success: bool, error: Exception | None = None
    ) -> None:
        """End Telomere run for this task."""
        if not self._telomere_run:
            return
        lifecycle_name, key = self._telomere_run

        try:
            hook = TelomereHook(self.telomere_conn_id)

            if success:
                hook.end_run(lifecycle_name, key, message="Task completed successfully")
                self.log.info("Ended Telomere run %s as completed", key)
            else:
                message = f"Task failed: {str(error)}" if error else "Task failed"
                # Truncate message to reasonable length
                if len(message) > 1000:
                    message = message[:997] + "..."
                hook.fail_run(lifecycle_name, key, message=message)
                self.log.info("Ended Telomere run %s as failed", key)

        except Exception as e:
            self.log.error("Failed to end Telomere run: %s", e)
            if self.fail_on_telomere_error:
                raise

    def execute(self, context: Context) -> Any:
        """Execute the task with Telomere lifecycle tracking."""
        # Start Telomere run
        self._start_telomere_run(context)

        try:
            # Execute the actual task
            if self.python_callable:
                # Check if callable expects kwargs (like Airflow's PythonOperator)
                import inspect

                sig = inspect.signature(self.python_callable)

                # If the function accepts **kwargs, pass the context
                if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                    kwargs = self.op_kwargs.copy()
                    kwargs.update(context)
                    result = self.python_callable(*self.op_args, **kwargs)
                else:
                    # Otherwise just pass the provided kwargs
                    result = self.python_callable(*self.op_args, **self.op_kwargs)
            else:
                # Subclasses should override this
                result = self._execute(context)

            # Mark as successful
            self._end_telomere_run(context, success=True)
            return result

        except BaseException as e:
            # BaseException, not Exception: AirflowTaskTimeout (raised when
            # execution_timeout expires) inherits BaseException directly, and
            # it must land as a failed run, not dangle to the timeout net.
            self._end_telomere_run(context, success=False, error=e)
            raise

    def on_kill(self) -> None:
        """
        Report the run as failed when the task is externally stopped.

        Airflow calls this on SIGTERM / UI mark-failed while the task is
        running. Without it the Telomere run would dangle until its timeout;
        with it the failure is reported immediately. Best-effort: a SIGKILL
        (no Python teardown) still falls back to the run timeout.
        """
        if not self._telomere_run:
            return
        lifecycle_name, key = self._telomere_run
        try:
            hook = TelomereHook(self.telomere_conn_id)
            hook.fail_run(lifecycle_name, key, message="Task was externally stopped (killed)")
            self.log.info("Marked Telomere run %s as failed after task kill", key)
        except Exception as e:
            self.log.error("Failed to mark Telomere run as failed on kill: %s", e)

    def _execute(self, context: Context) -> Any:
        """Override this method in subclasses to provide task logic."""
        raise NotImplementedError("Subclasses must implement _execute method")
