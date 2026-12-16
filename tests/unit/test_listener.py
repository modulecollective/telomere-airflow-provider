"""Tier 1: listener event handling without an Airflow scheduler."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from importlib.metadata import entry_points
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from airflow.exceptions import AirflowException
from airflow.listeners.listener import get_listener_manager
from airflow.sdk import DAG
from airflow.serialization import serialized_objects

from telomere_provider import get_provider_info
from telomere_provider.hooks.telomere import TelomereApiError, TelomereHook
from telomere_provider.plugins import listener
from telomere_provider.plugins.plugin import TelomerePlugin
from telomere_provider.utils.keys import run_key


def make_dag(*, tracked=True, timeout=None, scheduled=False):
    return SimpleNamespace(
        tags=["telomere"] if tracked else [],
        dagrun_timeout=timeout,
        timetable=SimpleNamespace(can_be_scheduled=scheduled),
    )


def make_dag_run(dag=None, **overrides):
    values = {
        "dag_id": "example",
        "run_id": "manual__1",
        "run_type": "manual",
        "logical_date": datetime(2026, 1, 2, tzinfo=timezone.utc),
        "data_interval_start": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "data_interval_end": datetime(2026, 1, 2, tzinfo=timezone.utc),
    }
    values.update(overrides)
    dag_run = SimpleNamespace(**values)
    dag_run.dag = dag
    dag_run.get_dag = (
        Mock(return_value=dag) if dag is not None else Mock(side_effect=AirflowException)
    )
    return dag_run


@pytest.fixture
def hook(monkeypatch):
    hook = Mock(spec=TelomereHook)
    hook.start_run.return_value = {"id": "run-1", "key": "manual__1"}
    monkeypatch.setattr(listener, "TelomereHook", Mock(return_value=hook))
    monkeypatch.setattr(listener, "build_airflow_url", Mock(return_value="http://airflow/run"))
    return hook


def test_untracked_running_event_costs_no_http(monkeypatch):
    hook_class = Mock()
    monkeypatch.setattr(listener, "TelomereHook", hook_class)

    listener.on_dag_run_running(make_dag_run(make_dag(tracked=False)), "started")

    hook_class.assert_not_called()


@pytest.mark.parametrize(
    ("dag_timeout", "interval_start", "interval_end", "expected"),
    [
        (
            timedelta(seconds=90),
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 2, tzinfo=timezone.utc),
            90,
        ),
        (
            None,
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 2, tzinfo=timezone.utc),
            86400,
        ),
        (None, None, None, 3600),
    ],
)
def test_running_event_timeout_precedence(
    hook, dag_timeout, interval_start, interval_end, expected
):
    dag_run = make_dag_run(
        make_dag(timeout=dag_timeout),
        data_interval_start=interval_start,
        data_interval_end=interval_end,
    )

    listener.on_dag_run_running(dag_run, "started")

    hook.start_run.assert_called_once_with(
        lifecycle_name="example.dag",
        timeout_seconds=expected,
        tags={
            "dag_id": "example",
            "run_id": "manual__1",
            "run_type": "manual",
            "logical_date": "2026-01-02T00:00:00+00:00",
        },
        url="http://airflow/run",
        key="manual__1",
        name="manual__1",
        on_replace="timeout",
    )


def test_running_event_keys_a_nonconforming_run_id_by_digest(hook):
    dag_run = make_dag_run(make_dag(), run_id="_custom run")

    listener.on_dag_run_running(dag_run, "started")

    start = hook.start_run.call_args.kwargs
    assert start["key"] == run_key("_custom run")
    assert start["key"].startswith("sha256-")
    assert start["name"] == "_custom run"
    assert start["tags"]["run_id"] == "_custom run"


def test_running_event_starts_schedule_slot_from_airflow_deadline(hook, monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(
        listener,
        "_dag_model_metadata",
        Mock(return_value=({"telomere"}, now + timedelta(seconds=120))),
    )
    dag_run = make_dag_run(make_dag(scheduled=True, timeout=timedelta(seconds=60)))

    listener.on_dag_run_running(dag_run, "started")

    # Two POSTs and nothing else: the DAG run's start, then the schedule's.
    assert [c[0] for c in hook.method_calls] == ["start_run", "start_run"]
    schedule = hook.start_run.call_args_list[1].kwargs
    assert schedule["lifecycle_name"] == "example.schedule"
    assert schedule["key"] == "schedule"
    assert schedule["name"] == "after manual__1"
    assert 418 <= schedule["timeout_seconds"] <= 420
    assert schedule["tags"]["type"] == "schedule"
    assert schedule["tags"]["run_id"] == "manual__1"
    # The default onReplace (complete): the next run started, which is what
    # the previous schedule run was waiting for.
    assert "on_replace" not in schedule


def test_unschedulable_dag_starts_no_schedule_slot(hook):
    listener.on_dag_run_running(make_dag_run(make_dag(scheduled=False)), "started")

    assert hook.start_run.call_count == 1


def test_schedule_timeout_falls_back_to_interval_then_run_timeout():
    now = datetime.now(timezone.utc)
    dag_run = make_dag_run(data_interval_end=now + timedelta(seconds=60))
    assert 358 <= listener._schedule_timeout(dag_run, 100, None) <= 360

    dag_run.data_interval_end = now - timedelta(seconds=1)
    assert listener._schedule_timeout(dag_run, 100, None) == 400


@pytest.mark.parametrize(
    ("event", "action", "verdict"),
    [("on_dag_run_success", "end_run", "succeeded"), ("on_dag_run_failed", "fail_run", "failed")],
)
def test_terminal_event_resolves_by_key(hook, monkeypatch, event, action, verdict):
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    dag_run = make_dag_run(make_dag(), run_id="scheduled__2026-12-15T00:00:00+00:00")

    getattr(listener, event)(dag_run, "reason")

    # One POST by key: no list-and-match lookup.
    assert [c[0] for c in hook.method_calls] == [action]
    getattr(hook, action).assert_called_once_with(
        "example.dag",
        "scheduled__2026-12-15T00:00:00+00:00",
        message=f"Airflow DAG run {verdict}: reason",
    )
    hook.list_runs.assert_not_called()


def test_terminal_event_with_no_run_on_key_warns_and_returns(hook, monkeypatch, caplog):
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.fail_run.side_effect = TelomereApiError("No run", status_code=404)

    listener.on_dag_run_failed(make_dag_run(make_dag()), "task_failure")

    assert "No running Telomere run found for example/manual__1" in caplog.text


def test_terminal_event_other_api_error_propagates(hook, monkeypatch):
    # Airflow's listener manager isolates the error; the listener itself
    # does not hide anything but the no-run 404.
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.end_run.side_effect = TelomereApiError("boom", status_code=500)

    with pytest.raises(TelomereApiError):
        listener.on_dag_run_success(make_dag_run(make_dag()), "success")


def test_terminal_event_without_attached_dag_uses_model_tags(monkeypatch):
    monkeypatch.setattr(listener, "_dag_model_metadata", Mock(return_value=({"telomere"}, None)))

    assert listener._is_tracked(make_dag_run())


def test_dag_model_read_for_detached_dag_run_uses_its_own_unscoped_session(monkeypatch):
    # A scoped session here could be the caller's own; committing it is what
    # crashed the scheduler. A detached DagRun gets a session of its own.
    scopes = []

    @contextmanager
    def fake_create_session(scoped=True):
        scopes.append(scoped)
        yield "own-session"

    monkeypatch.setattr(listener, "create_session", fake_create_session)
    monkeypatch.setattr(listener, "_read_dag_model", lambda session, dag_id: (session, dag_id))

    assert listener._dag_model_metadata(make_dag_run()) == ("own-session", "example")
    assert scopes == [False]


def test_terminal_event_for_untracked_dag_costs_no_http(monkeypatch):
    hook_class = Mock()
    monkeypatch.setattr(listener, "TelomereHook", hook_class)

    listener.on_dag_run_success(make_dag_run(make_dag(tracked=False)), "success")

    hook_class.assert_not_called()


def test_airflow_listener_manager_dispatches_running_event(hook):
    get_listener_manager().hook.on_dag_run_running(dag_run=make_dag_run(make_dag()), msg="started")

    hook.start_run.assert_called_once()


def test_provider_registers_listener_plugin():
    assert "plugins" not in get_provider_info()
    assert TelomerePlugin.listeners == [listener]
    plugin_entrypoints = {
        entry.name: entry.value for entry in entry_points(group="airflow.plugins")
    }
    assert plugin_entrypoints["telomere"] == "telomere_provider.plugins.plugin:TelomerePlugin"
    assert listener in get_listener_manager().pm.get_plugins()


def test_telomere_tag_survives_dag_serialization():
    dag = DAG("serialized", schedule=None, tags=["telomere"])
    serializer = getattr(serialized_objects, "DagSerialization", serialized_objects.SerializedDAG)

    assert "telomere" in serializer.serialize_dag(dag)["tags"]
