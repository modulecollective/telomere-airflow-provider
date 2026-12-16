"""Tier 1: listener event handling without an Airflow scheduler."""

import hashlib
import json
import os
import subprocess
import sys
import textwrap
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from importlib.metadata import entry_points
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call

import pytest
from airflow.exceptions import AirflowException
from airflow.listeners.listener import get_listener_manager
from airflow.sdk import DAG
from airflow.serialization import serialized_objects

from telomere_provider import get_provider_info
from telomere_provider.hooks.telomere import (
    TelomereApiError,
    TelomereConnectionError,
    TelomereHook,
)
from telomere_provider.plugins import listener
from telomere_provider.plugins.plugin import TelomerePlugin
from telomere_provider.utils.keys import run_key

START = datetime(2026, 1, 2, 0, 0, 5, 250000, tzinfo=timezone.utc)
# The attempt key for run id "manual__1" started at START, written out.
KEY = "manual__1@2026-01-02T00:00:05.250000+00:00"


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
        "start_date": START,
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
    hook.start_run.return_value = {"id": "run-1", "key": KEY}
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
        key=KEY,
        name="manual__1",
        on_replace="timeout",
    )


def test_running_event_keys_a_nonconforming_run_id_by_digest(hook):
    dag_run = make_dag_run(make_dag(), run_id="_custom run")

    listener.on_dag_run_running(dag_run, "started")

    start = hook.start_run.call_args.kwargs
    assert start["key"] == run_key("_custom run", START)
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
        "scheduled__2026-12-15T00:00:00+00:00@2026-01-02T00:00:05.250000+00:00",
        message=f"Airflow DAG run {verdict}: reason",
    )
    hook.list_runs.assert_not_called()


def test_success_with_no_run_on_key_warns_and_starts_nothing(hook, monkeypatch, caplog):
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.end_run.side_effect = TelomereApiError("No run", status_code=404)

    listener.on_dag_run_success(make_dag_run(make_dag()), "success")

    assert [c[0] for c in hook.method_calls] == ["end_run"]
    assert "No running Telomere run found for example/manual__1" in caplog.text


@pytest.mark.parametrize(
    ("dag", "overrides", "timeout"),
    [
        # The scheduler attaches the DAG: its dagrun_timeout, as at the start.
        (make_dag(timeout=timedelta(seconds=90)), {}, 90),
        # The API server fires a manual mark without a DAG: the interval...
        (None, {}, 86400),
        # ...then the one-hour fallback.
        (None, {"data_interval_start": None, "data_interval_end": None}, 3600),
    ],
)
def test_failure_with_no_run_on_key_records_it_late(
    hook, monkeypatch, caplog, dag, overrides, timeout
):
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.fail_run.side_effect = [TelomereApiError("No run", status_code=404), {"status": "failed"}]

    listener.on_dag_run_failed(make_dag_run(dag, **overrides), "task_failure")

    # One fail, one start on the same attempt key, one fail: nothing on the
    # schedule monitor, no lookup.
    assert [c[0] for c in hook.method_calls] == ["fail_run", "start_run", "fail_run"]
    message = "Airflow DAG run failed: task_failure"
    assert hook.fail_run.call_args_list[0] == call("example.dag", KEY, message=message)
    assert hook.fail_run.call_args_list[1] == call("example.dag", KEY, message=message)
    hook.start_run.assert_called_once_with(
        lifecycle_name="example.dag",
        timeout_seconds=timeout,
        tags={
            "dag_id": "example",
            "run_id": "manual__1",
            "run_type": "manual",
            "logical_date": "2026-01-02T00:00:00+00:00",
        },
        url="http://airflow/run",
        key=KEY,
        name="manual__1",
        on_replace="timeout",
    )
    assert (
        "No Telomere run found for failed DAG run example/manual__1; "
        "starting one to record the failure"
    ) in caplog.text


def test_late_start_matches_the_running_event_start(hook, monkeypatch):
    # Both paths send the same metadata and timeout for one attempt.
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    dag_run = make_dag_run(make_dag(scheduled=True, timeout=timedelta(seconds=90)))
    monkeypatch.setattr(listener, "_dag_model_metadata", Mock(return_value=({"telomere"}, None)))
    listener.on_dag_run_running(dag_run, "started")
    running_start = hook.start_run.call_args_list[0]
    hook.reset_mock()
    hook.fail_run.side_effect = [TelomereApiError("No run", status_code=404), {}]

    listener.on_dag_run_failed(dag_run, "task_failure")

    assert hook.start_run.call_args_list == [running_start]


def test_late_start_error_propagates_and_sends_no_fail(hook, monkeypatch):
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.fail_run.side_effect = TelomereApiError("No run", status_code=404)
    hook.start_run.side_effect = TelomereConnectionError("down")

    with pytest.raises(TelomereConnectionError):
        listener.on_dag_run_failed(make_dag_run(make_dag()), "task_failure")

    assert [c[0] for c in hook.method_calls] == ["fail_run", "start_run"]


def test_late_fail_error_propagates_once(hook, monkeypatch):
    # The late start landed and keeps its timeout; the fail is not retried.
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.fail_run.side_effect = [
        TelomereApiError("No run", status_code=404),
        TelomereConnectionError("down"),
    ]

    with pytest.raises(TelomereConnectionError):
        listener.on_dag_run_failed(make_dag_run(make_dag()), "task_failure")

    assert [c[0] for c in hook.method_calls] == ["fail_run", "start_run", "fail_run"]


@pytest.mark.parametrize(
    "error",
    [
        TelomereApiError("Run is completed", status_code=409),
        TelomereApiError("boom", status_code=500),
        TelomereApiError("bad request", status_code=400),
        TelomereConnectionError("down"),
    ],
)
def test_failure_with_any_other_error_starts_nothing(hook, monkeypatch, error):
    # Only a 404 shows the key was empty. (The real hook turns 409 into {}.)
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.fail_run.side_effect = error

    with pytest.raises(type(error)):
        listener.on_dag_run_failed(make_dag_run(make_dag()), "task_failure")

    assert [c[0] for c in hook.method_calls] == ["fail_run"]


def test_failure_on_a_resolved_key_starts_nothing(hook, monkeypatch):
    # A duplicate failure, or one after the timeout: the hook tolerates 409.
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    hook.fail_run.return_value = {}

    listener.on_dag_run_failed(make_dag_run(make_dag()), "task_failure")

    assert [c[0] for c in hook.method_calls] == ["fail_run"]


@pytest.mark.parametrize("start_date", [None, datetime(2026, 1, 2, 0, 0, 5)])
@pytest.mark.parametrize("event", ["on_dag_run_running", "on_dag_run_success", "on_dag_run_failed"])
def test_event_without_aware_start_date_warns_and_costs_no_http(
    monkeypatch, caplog, start_date, event
):
    # A terminal mark before the run ever ran can have no start date; a
    # naive one cannot be placed in time. Neither identifies an attempt.
    hook_class = Mock()
    monkeypatch.setattr(listener, "TelomereHook", hook_class)
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))

    getattr(listener, event)(make_dag_run(make_dag(scheduled=True), start_date=start_date), "x")

    hook_class.assert_not_called()
    assert "Not tracking example/manual__1 in Telomere: no timezone-aware start date" in (
        caplog.text
    )


def test_clear_number_change_keeps_the_attempt_key(hook, monkeypatch):
    # Clearing tasks of a running DAG run bumps clear_number in Airflow 3.4
    # but keeps start_date: the terminal event resolves the same attempt.
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    dag_run = make_dag_run(make_dag(), clear_number=0)
    listener.on_dag_run_running(dag_run, "started")
    dag_run.clear_number = 1

    listener.on_dag_run_success(dag_run, "success")

    assert hook.start_run.call_args.kwargs["key"] == KEY
    hook.end_run.assert_called_once_with("example.dag", KEY, message=ANY)


def test_rerun_of_a_cleared_dag_run_gets_its_own_key(hook, monkeypatch):
    monkeypatch.setattr(listener, "_is_tracked", Mock(return_value=True))
    first = make_dag_run(make_dag())
    rerun = make_dag_run(make_dag(), start_date=START + timedelta(microseconds=1))

    for dag_run in (first, rerun):
        listener.on_dag_run_running(dag_run, "started")
        listener.on_dag_run_failed(dag_run, "task_failure")

    first_key, rerun_key = (c.kwargs["key"] for c in hook.start_run.call_args_list)
    assert first_key == KEY
    assert rerun_key == "manual__1@2026-01-02T00:00:05.250001+00:00"
    assert [c.args[1] for c in hook.fail_run.call_args_list] == [first_key, rerun_key]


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


def _fallback(kind, hint, candidate):
    return f"{kind}-{hint}-{hashlib.sha256(candidate.encode()).hexdigest()[:32]}"


# (dag_id, execution lifecycle, schedule lifecycle), derived by hand.
LONG_DAG_ID = "d" * 92
NAMED_DAGS = [
    (
        "_daily",
        "dag-daily-9bfc96791cd47c34de4714e6816968f4",
        "schedule-daily-362b32faccbc725709f9774a54821924",
    ),
    (
        LONG_DAG_ID,
        f"{LONG_DAG_ID}.dag",
        _fallback("schedule", "d" * 58, f"{LONG_DAG_ID}.schedule"),
    ),
    (
        "d" * 97,
        _fallback("dag", "d" * 58, f"{'d' * 97}.dag"),
        _fallback("schedule", "d" * 58, f"{'d' * 97}.schedule"),
    ),
]


@pytest.mark.parametrize(("dag_id", "execution", "monitor"), NAMED_DAGS)
@pytest.mark.parametrize(
    ("event", "action", "verdict"),
    [("on_dag_run_success", "end_run", "succeeded"), ("on_dag_run_failed", "fail_run", "failed")],
)
@pytest.mark.parametrize("run_id", ["scheduled__2026-12-15T00:00:00+00:00", "_custom run"])
def test_start_and_detached_terminal_event_share_one_address(
    hook, monkeypatch, dag_id, execution, monitor, event, action, verdict, run_id
):
    url = listener.build_airflow_url
    monkeypatch.setattr(listener, "_dag_model_metadata", Mock(return_value=({"telomere"}, None)))
    attached = make_dag_run(make_dag(scheduled=True), dag_id=dag_id, run_id=run_id)

    listener.on_dag_run_running(attached, "started")

    start, schedule = (c.kwargs for c in hook.start_run.call_args_list)
    assert start["lifecycle_name"] == execution
    assert start["key"] == run_key(run_id, START)
    assert schedule["lifecycle_name"] == monitor
    assert schedule["lifecycle_name"] != start["lifecycle_name"]
    assert schedule["key"] == "schedule"
    for sent in (start, schedule):
        # Tags and the Airflow link keep the original IDs.
        assert sent["tags"]["dag_id"] == dag_id
        assert sent["tags"]["run_id"] == run_id
        assert sent["url"] == "http://airflow/run"
    url.assert_called_with(dag_id, run_id)

    # A fresh event with no DAG attached, as the API server fires it after a
    # manual mark: tracking comes from the model tags, the address from the
    # DAG ID alone.
    detached = make_dag_run(dag_id=dag_id, run_id=run_id)
    getattr(listener, event)(detached, "reason")

    getattr(hook, action).assert_called_once_with(
        execution, run_key(run_id, START), message=f"Airflow DAG run {verdict}: reason"
    )


@pytest.mark.parametrize("dag_id", ["_daily", "d" * 97])
def test_unscheduled_dag_with_fallback_name_starts_no_monitor(hook, dag_id):
    listener.on_dag_run_running(make_dag_run(make_dag(), dag_id=dag_id), "started")

    (start,) = (c.kwargs for c in hook.start_run.call_args_list)
    assert start["lifecycle_name"] == dict((d, e) for d, e, _ in NAMED_DAGS)[dag_id]


_EVENT_SCRIPT = textwrap.dedent(
    """
    import json, sys
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import Mock

    from airflow.exceptions import AirflowException
    from telomere_provider.plugins import listener

    phase, dag_id, run_id, start_date = sys.argv[1:]
    hook = Mock()
    hook.start_run.return_value = {"id": "r", "key": "k"}
    listener.TelomereHook = Mock(return_value=hook)
    listener.build_airflow_url = Mock(return_value="http://airflow/run")
    listener._dag_model_metadata = Mock(return_value=({"telomere"}, None))
    dag = SimpleNamespace(
        tags=["telomere"], dagrun_timeout=None,
        timetable=SimpleNamespace(can_be_scheduled=True),
    )
    dag_run = SimpleNamespace(
        dag_id=dag_id, run_id=run_id, run_type="scheduled", logical_date=None,
        start_date=datetime.fromisoformat(start_date),
        data_interval_start=None, data_interval_end=None,
        dag=dag if phase == "start" else None,
        get_dag=Mock(side_effect=AirflowException),
    )
    if phase == "start":
        dag_run.get_dag = Mock(return_value=dag)
        listener.on_dag_run_running(dag_run, "started")
        sent = [[c.kwargs["lifecycle_name"], c.kwargs["key"]] for c in hook.start_run.call_args_list]
    else:
        listener.on_dag_run_success(dag_run, "done")
        sent = [list(c.args) for c in hook.end_run.call_args_list]
    print(json.dumps(sent))
    """
)


def _event_in_new_interpreter(phase, dag_id, run_id, start_date, hash_seed):
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    out = subprocess.run(
        [sys.executable, "-c", _EVENT_SCRIPT, phase, dag_id, run_id, start_date],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out.strip().splitlines()[-1])


def test_start_and_terminal_in_separate_interpreters_agree_on_the_address():
    # The scheduler starts the run; the API server may end it. Each computes
    # the address on its own, with its own hash seed.
    run_id = "_custom run"
    # The same instant, as each process might hold it: UTC and +05:30.
    started = _event_in_new_interpreter(
        "start", "_daily", run_id, "2026-12-16T03:01:30.123456+00:00", "1"
    )
    ended = _event_in_new_interpreter(
        "end", "_daily", run_id, "2026-12-16T08:31:30.123456+05:30", "2"
    )

    # The whole "<run_id>@<UTC start>" candidate, hashed with sha256sum.
    key = "sha256-578e90f7f1d4e1f0406bc506884d1436b9e41de9588f12cc92233a2e57fd4ac9"
    assert started == [
        ["dag-daily-9bfc96791cd47c34de4714e6816968f4", key],
        ["schedule-daily-362b32faccbc725709f9774a54821924", "schedule"],
    ]
    assert ended == [["dag-daily-9bfc96791cd47c34de4714e6816968f4", key]]
