"""Tier 1: TelomereLifecycleOperator (task-level tracking) with a mocked hook."""

import hashlib
import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from airflow.sdk import DAG

from telomere_provider.hooks.telomere import TelomereHook
from telomere_provider.operators.telomere import TelomereLifecycleOperator
from telomere_provider.utils.keys import dag_lifecycle_name

try:
    from airflow.sdk.exceptions import AirflowTaskTimeout
except ImportError:  # Airflow 3.0.x
    from airflow.exceptions import AirflowTaskTimeout

TELOMERE_NAME_RULE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


@pytest.fixture
def hook(monkeypatch):
    instance = MagicMock(spec=TelomereHook)
    # An unkeyed start: the server uses the run id as the key.
    instance.start_run.return_value = {"id": "tlm-task-run-1", "key": "tlm-task-run-1"}
    monkeypatch.setattr(
        "telomere_provider.operators.telomere.TelomereHook", MagicMock(return_value=instance)
    )
    return instance


def make_context(
    dag_id="my_dag", task_id="my_task", execution_timeout=None, try_number=1, map_index=-1
):
    ti = MagicMock()
    ti.dag_id = dag_id
    ti.task_id = task_id
    ti.run_id = "manual__2026-01-01"
    ti.try_number = try_number
    ti.map_index = map_index
    return {
        "dag": SimpleNamespace(dag_id=dag_id),
        "task": SimpleNamespace(task_id=task_id, execution_timeout=execution_timeout),
        "run_id": "manual__2026-01-01",
        "ti": ti,
    }


class TestLifecycleName:
    def test_defaults_to_dag_and_task_id(self, hook):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: None)
        op.execute(make_context(task_id="t"))
        assert hook.start_run.call_args.kwargs["lifecycle_name"] == "my_dag.t"

    def test_custom_name_namespaced(self, hook):
        op = TelomereLifecycleOperator(
            task_id="t", lifecycle_name="payments", python_callable=lambda: None
        )
        op.execute(make_context())
        assert hook.start_run.call_args.kwargs["lifecycle_name"] == "my_dag.payments"

    def test_callable_name(self, hook):
        op = TelomereLifecycleOperator(
            task_id="t",
            lifecycle_name=lambda **ctx: f"dyn_{ctx['task'].task_id}",
            python_callable=lambda: None,
        )
        op.execute(make_context(task_id="t"))
        assert hook.start_run.call_args.kwargs["lifecycle_name"] == "my_dag.dyn_t"


class TestStart:
    def test_starts_unkeyed_without_a_lifecycle_call(self, hook):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: None)
        op.execute(make_context(task_id="t"))
        start = hook.start_run.call_args.kwargs
        assert "key" not in start
        assert start["name"] == "manual__2026-01-01"
        # The start carries timeout_seconds, which creates the lifecycle.
        assert start["timeout_seconds"] == 3600
        assert [c[0] for c in hook.method_calls] == ["start_run", "end_run"]

    def test_mapped_task_name_carries_map_index(self, hook):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: None)
        op.execute(make_context(map_index=2))
        assert hook.start_run.call_args.kwargs["name"] == "manual__2026-01-01[2]"


class TestTimeout:
    def test_explicit(self, hook):
        op = TelomereLifecycleOperator(task_id="t", timeout_seconds=99, python_callable=lambda: 1)
        op.execute(make_context())
        assert hook.start_run.call_args.kwargs["timeout_seconds"] == 99

    def test_from_execution_timeout(self, hook):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: 1)
        op.execute(make_context(execution_timeout=timedelta(minutes=5)))
        assert hook.start_run.call_args.kwargs["timeout_seconds"] == 300

    def test_default_one_hour(self, hook):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: 1)
        op.execute(make_context())
        assert hook.start_run.call_args.kwargs["timeout_seconds"] == 3600

    def test_callable_timeout(self, hook):
        op = TelomereLifecycleOperator(
            task_id="t", timeout_seconds=lambda **ctx: 123, python_callable=lambda: 1
        )
        op.execute(make_context())
        assert hook.start_run.call_args.kwargs["timeout_seconds"] == 123


class TestTags:
    def test_base_tags(self, hook):
        op = TelomereLifecycleOperator(task_id="t", tags={"x": "y"}, python_callable=lambda: 1)
        op.execute(make_context(task_id="t", try_number=2))
        tags = hook.start_run.call_args.kwargs["tags"]
        assert tags == {
            "dag_id": "my_dag",
            "task_id": "t",
            "run_id": "manual__2026-01-01",
            "try_number": "2",
            "x": "y",
        }

    def test_callable_tags(self, hook):
        op = TelomereLifecycleOperator(
            task_id="t", tags=lambda **ctx: {"dyn": "1"}, python_callable=lambda: 1
        )
        op.execute(make_context())
        assert hook.start_run.call_args.kwargs["tags"]["dyn"] == "1"


class TestExecution:
    def test_callable_result_returned_and_run_ended(self, hook):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: "result")
        assert op.execute(make_context()) == "result"
        hook.end_run.assert_called_once_with(
            "my_dag.my_task", "tlm-task-run-1", message="Task completed successfully"
        )
        assert not hook.fail_run.called

    def test_callable_with_kwargs_receives_context(self, hook):
        seen = {}

        def fn(**kwargs):
            seen.update(kwargs)
            return "ok"

        op = TelomereLifecycleOperator(
            task_id="t", python_callable=fn, op_kwargs={"extra": "arg"}
        )
        op.execute(make_context())
        assert seen["extra"] == "arg"
        assert "run_id" in seen  # context merged in

    def test_callable_without_kwargs_gets_op_args_only(self, hook):
        def fn(a, b):
            return a + b

        op = TelomereLifecycleOperator(task_id="t", python_callable=fn, op_args=[1, 2])
        assert op.execute(make_context()) == 3

    def test_failure_reports_fail_run_and_reraises(self, hook):
        # Row 18: callable raises -> failed
        def boom():
            raise ValueError("task exploded")

        op = TelomereLifecycleOperator(task_id="t", python_callable=boom)
        with pytest.raises(ValueError, match="task exploded"):
            op.execute(make_context())
        hook.fail_run.assert_called_once()
        assert hook.fail_run.call_args.args == ("my_dag.my_task", "tlm-task-run-1")
        assert "task exploded" in hook.fail_run.call_args.kwargs["message"]
        assert not hook.end_run.called

    def test_execution_timeout_reports_fail_run(self, hook):
        # Row 19: AirflowTaskTimeout inherits BaseException, not Exception —
        # it must still be reported as a failed run before propagating.
        try:
            from airflow.sdk.exceptions import AirflowTaskTimeout
        except ImportError:  # Airflow 3.0.x
            from airflow.exceptions import AirflowTaskTimeout

        def timeout():
            raise AirflowTaskTimeout("timed out")

        op = TelomereLifecycleOperator(task_id="t", python_callable=timeout)
        with pytest.raises(AirflowTaskTimeout):
            op.execute(make_context())
        hook.fail_run.assert_called_once()

    def test_failure_message_truncated(self, hook):
        def boom():
            raise ValueError("x" * 5000)

        op = TelomereLifecycleOperator(task_id="t", python_callable=boom)
        with pytest.raises(ValueError):
            op.execute(make_context())
        assert len(hook.fail_run.call_args.kwargs["message"]) == 1000

    def test_subclass_execute_hook(self, hook):
        class MyOp(TelomereLifecycleOperator):
            def _execute(self, context):
                return "sub"

        assert MyOp(task_id="t").execute(make_context()) == "sub"
        hook.end_run.assert_called_once()

    def test_no_callable_and_no_subclass_raises(self, hook):
        op = TelomereLifecycleOperator(task_id="t")
        with pytest.raises(NotImplementedError):
            op.execute(make_context())


class TestErrorHandling:
    def test_start_failure_swallowed_by_default(self, hook):
        hook.start_run.side_effect = RuntimeError("api down")
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: "ok")
        assert op.execute(make_context()) == "ok"

    def test_start_failure_raises_when_flagged(self, hook):
        hook.start_run.side_effect = RuntimeError("api down")
        op = TelomereLifecycleOperator(
            task_id="t", python_callable=lambda: "ok", fail_on_telomere_error=True
        )
        with pytest.raises(RuntimeError, match="api down"):
            op.execute(make_context())

    def test_end_failure_swallowed_by_default(self, hook):
        hook.end_run.side_effect = RuntimeError("api down")
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: "ok")
        assert op.execute(make_context()) == "ok"


class TestOnKill:
    def test_on_kill_fails_run(self, hook):
        # Row 20: externally stopped task reports failure instead of dangling
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: 1)
        op._telomere_run = ("my_dag.t", "tlm-task-run-1")
        op.on_kill()
        hook.fail_run.assert_called_once_with(
            "my_dag.t", "tlm-task-run-1", message="Task was externally stopped (killed)"
        )

    def test_on_kill_after_execute_started_uses_started_key(self, hook):
        # on_kill gets no context: it must use what the start recorded.
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: 1)
        op._start_telomere_run(make_context(task_id="t"))
        op.on_kill()
        assert hook.fail_run.call_args.args == ("my_dag.t", "tlm-task-run-1")

    def test_on_kill_noop_without_run(self, hook):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: 1)
        op.on_kill()
        assert not hook.fail_run.called

    def test_on_kill_swallows_api_errors(self, hook):
        hook.fail_run.side_effect = RuntimeError("api down")
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: 1)
        op._telomere_run = ("my_dag.t", "r")
        op.on_kill()  # must not raise


def task_fallback(hint, candidate):
    """The task fallback, derived by hand: hint given, digest of the candidate."""
    return f"task-{hint}-{hashlib.sha256(candidate.encode()).hexdigest()[:32]}"


def sent_name(hook):
    return hook.start_run.call_args.kwargs["lifecycle_name"]


class TestSentNameLimits:
    @pytest.mark.parametrize(
        ("dag_id", "task_id", "expected"),
        [
            # 98 + ".t" is 100 characters: still literal.
            ("d" * 98, "t", "d" * 98 + ".t"),
            # 99 + ".t" is 101: Telomere would refuse it.
            ("d" * 99, "t", task_fallback("d" * 58, "d" * 99 + ".t")),
            # A task group's dotted id joins in whole.
            ("my_dag", "grp.sub", "my_dag.grp.sub"),
            (
                "d" * 90,
                "grp.sub_task",
                task_fallback("d" * 58, "d" * 90 + ".grp.sub_task"),
            ),
            ("my_dag", "café", task_fallback("my-dag-caf", "my_dag.café")),
            ("_daily", "pay", "task-daily-pay-68aaed7f3aa0288d437d87060af56c8d"),
            ("東京", "t", task_fallback("t", "東京.t")),
        ],
    )
    def test_default_name_sent(self, hook, dag_id, task_id, expected):
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: None)
        op.execute(make_context(dag_id=dag_id, task_id=task_id))
        assert sent_name(hook) == expected
        assert TELOMERE_NAME_RULE.match(sent_name(hook))
        # Tags keep the original IDs.
        tags = hook.start_run.call_args.kwargs["tags"]
        assert (tags["dag_id"], tags["task_id"]) == (dag_id, task_id)

    def test_long_common_prefix_differs_by_final_character(self, hook):
        dag_id = "d" * 90
        names = []
        for task_id in ("task_long_suffix_1", "task_long_suffix_2"):
            op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: None)
            op.execute(make_context(dag_id=dag_id, task_id=task_id))
            names.append(sent_name(hook))
        assert names[0] != names[1]
        assert names[0].rsplit("-", 1)[0] == names[1].rsplit("-", 1)[0]

    @pytest.mark.parametrize("kind", ["dag", "schedule"])
    def test_task_named_like_a_listener_suffix_gets_its_own_lifecycle(self, hook, kind):
        # On "_daily", task "dag" builds the same candidate "_daily.dag" as
        # the listener; the task fallback must still be a different address.
        op = TelomereLifecycleOperator(task_id="t", python_callable=lambda: None)
        op.execute(make_context(dag_id="_daily", task_id=kind))
        assert sent_name(hook) == task_fallback(f"daily-{kind}", f"_daily.{kind}")
        assert sent_name(hook) != dag_lifecycle_name("_daily", kind)

    @pytest.mark.parametrize(
        ("lifecycle_name", "expected"),
        [("payments", "my_dag.payments"), ("my_dag.payments", "my_dag.payments")],
    )
    def test_valid_custom_name_sent_verbatim(self, hook, lifecycle_name, expected):
        op = TelomereLifecycleOperator(
            task_id="t", lifecycle_name=lifecycle_name, python_callable=lambda: None
        )
        op.execute(make_context())
        assert sent_name(hook) == expected

    def test_custom_name_too_long_after_prefixing(self, hook):
        custom = "n" * 95  # valid alone, 102 characters after "my_dag."
        op = TelomereLifecycleOperator(
            task_id="t", lifecycle_name=custom, python_callable=lambda: None
        )
        op.execute(make_context())
        assert sent_name(hook) == task_fallback(f"my-dag-{'n' * 51}", f"my_dag.{custom}")


# Every spelling of the sales report's name addresses one lifecycle.
SALES_REPORT = task_fallback("sales-US-report", "sales.US report")


def _sales_dag():
    return DAG("sales", schedule=None, start_date=datetime(2026, 1, 1))


def _sales_context(op, dag):
    context = make_context(dag_id="sales", task_id="report")
    context["dag"] = dag
    context["params"] = {"region": "US"}
    return context


class TestSalesReportName:
    """One custom name, spelled four ways, through rendering and direct calls."""

    def _build(self, spelling, calls):
        def named(**kwargs):
            calls.append(sorted(kwargs))
            return "US report"

        value = {
            "relative": "US report",
            "prefixed": "sales.US report",
            "jinja": "{{ params.region }} report",
            "callable": named,
            "slash": "US/report",
        }[spelling]
        dag = _sales_dag()
        with dag:
            op = TelomereLifecycleOperator(
                task_id="report", lifecycle_name=value, python_callable=lambda: "done"
            )
        return op, dag

    @pytest.mark.parametrize("spelling", ["relative", "prefixed", "jinja", "callable"])
    def test_rendered_spellings_share_one_address(self, hook, spelling):
        calls = []
        op, dag = self._build(spelling, calls)
        context = _sales_context(op, dag)
        op.render_template_fields(context)
        assert op.execute(context) == "done"
        assert sent_name(hook) == SALES_REPORT
        # Rendering leaves the operator's field alone: the readable name.
        assert op.lifecycle_name in {"US report", "sales.US report"}
        assert len(calls) == (1 if spelling == "callable" else 0)

    def test_callable_called_directly_shares_the_address(self, hook):
        calls = []
        op, dag = self._build("callable", calls)
        assert op.execute(_sales_context(op, dag)) == "done"
        assert sent_name(hook) == SALES_REPORT
        assert len(calls) == 1

    def test_slash_is_a_different_lifecycle(self, hook):
        op, dag = self._build("slash", [])
        op.execute(_sales_context(op, dag))
        assert sent_name(hook) == task_fallback("sales-US-report", "sales.US/report")
        assert sent_name(hook) != SALES_REPORT


class TestFallbackRunLifecycle:
    """Start, then each way a try ends, on a fallback name."""

    @pytest.fixture
    def url(self, monkeypatch):
        url = MagicMock(return_value="http://airflow/task")
        monkeypatch.setattr("telomere_provider.operators.telomere.build_airflow_url", url)
        return url

    def _operator(self, calls, python_callable):
        def named(**kwargs):
            calls.append(1)
            return "US report"

        return TelomereLifecycleOperator(
            task_id="report", lifecycle_name=named, python_callable=python_callable
        )

    def _assert_start(self, hook, url, calls):
        start = hook.start_run.call_args.kwargs
        assert start["lifecycle_name"] == SALES_REPORT
        assert "key" not in start
        assert start["tags"]["dag_id"] == "sales"
        assert start["tags"]["task_id"] == "report"
        assert start["url"] == "http://airflow/task"
        url.assert_called_once_with("sales", "manual__2026-01-01", task_id="report")
        assert calls == [1]

    def test_success_ends_the_sent_run(self, hook, url):
        calls = []
        op = self._operator(calls, lambda: "result")
        assert op.execute(make_context(dag_id="sales", task_id="report")) == "result"
        self._assert_start(hook, url, calls)
        hook.end_run.assert_called_once_with(
            SALES_REPORT, "tlm-task-run-1", message="Task completed successfully"
        )

    @pytest.mark.parametrize(
        "error", [ValueError("task exploded"), AirflowTaskTimeout("timed out")]
    )
    def test_failure_fails_the_sent_run(self, hook, url, error):
        calls = []

        def raises():
            raise error

        op = self._operator(calls, raises)
        with pytest.raises(type(error)) as raised:
            op.execute(make_context(dag_id="sales", task_id="report"))
        assert raised.value is error
        self._assert_start(hook, url, calls)
        assert hook.fail_run.call_args.args == (SALES_REPORT, "tlm-task-run-1")
        assert not hook.end_run.called

    def test_kill_fails_the_sent_run_without_naming_again(self, hook, url):
        calls = []
        op = self._operator(calls, lambda: None)
        op._start_telomere_run(make_context(dag_id="sales", task_id="report"))
        op.on_kill()
        self._assert_start(hook, url, calls)
        hook.fail_run.assert_called_once_with(
            SALES_REPORT, "tlm-task-run-1", message="Task was externally stopped (killed)"
        )

    @pytest.mark.parametrize("fail_on_telomere_error", [False, True])
    def test_fallback_start_proceeds_under_either_error_policy(
        self, hook, url, fail_on_telomere_error
    ):
        calls = []
        op = self._operator(calls, lambda: "result")
        op.fail_on_telomere_error = fail_on_telomere_error
        assert op.execute(make_context(dag_id="sales", task_id="report")) == "result"
        self._assert_start(hook, url, calls)
        hook.end_run.assert_called_once()

    @pytest.mark.parametrize("fail_on_telomere_error", [False, True])
    def test_raising_name_callable_keeps_its_error_policy(self, hook, fail_on_telomere_error):
        def broken(**kwargs):
            raise KeyError("no region")

        op = TelomereLifecycleOperator(
            task_id="t",
            lifecycle_name=broken,
            python_callable=lambda: "result",
            fail_on_telomere_error=fail_on_telomere_error,
        )
        if fail_on_telomere_error:
            with pytest.raises(KeyError):
                op.execute(make_context())
        else:
            assert op.execute(make_context()) == "result"
        assert not hook.start_run.called
        assert not hook.end_run.called
