# Telomere Airflow Provider

Apache Airflow provider for [Telomere](https://telomere.modulecollective.com/)
lifecycle tracking. It monitors whole DAG runs and individual critical tasks,
with server-side timeouts as a fallback when Airflow cannot report.

Requires Apache Airflow >= 3.0, < 4 and Python >= 3.11. Airflow 2 users should
pin `telomere-airflow-provider==0.0.1`.

## Installation

```bash
pip install telomere-airflow-provider
```

Add a connection named `telomere_default` with connection type `Telomere` and
your API key in the password field:

```bash
airflow connections add telomere_default \
  --conn-type telomere \
  --conn-password YOUR_API_KEY
```

Or configure it through the environment:

```bash
export AIRFLOW_CONN_TELOMERE_DEFAULT='telomere://:YOUR_API_KEY@'
```

## DAG-run tracking

Opt a DAG in with the `telomere` tag:

```python
from airflow.sdk import DAG

dag = DAG(
    "daily_report",
    schedule="0 2 * * *",
    tags=["telomere"],
)
```

Existing callers can keep the one-line helper. In 2.0 it only adds the tag and
does not modify the task graph:

```python
from telomere_provider.utils import enable_telomere_tracking

enable_telomere_tracking(dag)
```

The provider's Airflow plugin listens for scheduler-computed DAG-run state
changes:

- `on_dag_run_running` starts a Telomere run on `<dag_id>.dag`, creating the
  lifecycle on first use. A DAG ID that makes that name invalid in Telomere
  gets a fallback name (see [Lifecycle names](#lifecycle-names)).
- `on_dag_run_success` resolves that run as completed.
- `on_dag_run_failed` resolves it as failed, including scheduler timeouts and
  all-tasks-deadlocked outcomes. If Telomere has no run for this attempt
  because its start was lost, the listener starts one and fails it at once
  (see [the gap](#tracking-guarantee)).

Every event addresses the Telomere run by a key computed from the Airflow
`run_id` and the attempt's `start_date`, so nothing is looked up and nothing
is remembered between events. Tracking stays correct when the terminal event
fires in another process (after a scheduler restart, or when a run is marked
through the API server), when several runs of one DAG are in flight, and
when a finished DAG run is cleared and runs again: Airflow keeps the `run_id`
but gives the re-run a new start date, so the re-run has its own key and
never touches the earlier attempt's record (see
[cleared runs](#tracking-guarantee)).

The key is `<run_id>@<start>`, with the start date in UTC, six fractional
digits and `+00:00`:
`scheduled__2026-12-15T00:00:00+00:00@2026-12-15T00:00:03.120456+00:00`. Every
id Airflow generates (`scheduled__…`, `manual__…`) gives a key Telomere
accepts. For any other id (one starting with `_`, or a key over 200
characters) the whole string is sent as `sha256-` plus its hex digest. A DAG
run event without a timezone-aware start date (for example a run marked
failed before it ever ran) cannot be tied to an attempt, so it is logged as a
warning and not sent. The run is named after the `run_id`, so alerts read
`my_dag.dag / scheduled__2026-12-15T00:00:00+00:00`, and it carries `dag_id`,
`run_id`, `run_type`, and (when present) `logical_date` tags, plus a link to
the Airflow run.

The listener reads Airflow's metadata database only through the DAG run's
own session and never commits it: the scheduler calls listeners inside its
own transaction.

### Tracking guarantee

For DAGs tagged `telomere`, two layers deliver the guarantee. Both rest on
**whether Telomere recorded the run's start**; the gap after them says what
happens when it did not.

**Explicit reports.** Telomere never reports a failed Airflow DAG run as
completed. The listener relays Airflow's final DAG-run state: only success
sends `end`, and failure, including scheduler timeouts and
all-tasks-deadlocked outcomes, sends `fail`. A failed task can still be part
of a successful DAG run (a retry that succeeded, or a recovery task with an
`all_done` trigger rule), and Telomere then records completed, as Airflow
does. Listener errors are isolated by Airflow and cannot change a DAG run's
state, so a Telomere outage never fails your workflow.

**Timeout alerts.** Every start carries a server-side timeout. Once Telomere
has recorded the start on `<dag_id>.dag` (or its fallback), a run still open
at its deadline times out and alerts, even if Airflow crashes or the final
report never arrives. The run timeout is selected in this order:

1. the DAG's `dagrun_timeout`;
2. the data-interval length;
3. one hour.

A DAG run that outlives its Telomere timeout and then succeeds is recorded as
completed, and Telomere sends its "finished after all" notice. A failure
after the timeout leaves the run timed out.

Every schedulable DAG also maintains `<dag_id>.schedule` (or its fallback,
see [Lifecycle names](#lifecycle-names)), a single run on the key `schedule`,
as a separate timer that watches for the next start. Each
recorded DAG-run start, manual runs included, completes the previous monitor
run and starts a new one whose deadline is Airflow's
`next_dagrun_create_after` plus five minutes of grace, falling back to the
current data-interval end. Once armed, the monitor alerts if its deadline
passes without renewal. This is the deadman switch for a scheduler or DAG
that stops creating runs entirely.

**The gap: a start Telomere never recorded.** If the start never reaches
Telomere, there is no run and no per-run timer while the DAG run is in
flight. The provider does not retry writes (see
[Connection options](#connection-options)). A lost reply alone does not prove
the start was lost: the server may have recorded it, and then the run is
tracked and timed as usual. Either way, when the DAG start call raises, the
listener skips the schedule update, and any pending monitor keeps its
previous deadline. What happens next depends on how the DAG run ends:

- **It fails.** The `fail` finds no run on the attempt's key and gets a 404.
  The listener logs a warning
  (`No Telomere run found for failed DAG run <dag_id>/<run_id>; starting one
  to record the failure`), starts the attempt's run with its usual name,
  tags, link and timeout, and fails it with Airflow's message. The failure
  is recorded and alerts as usual, but the run begins when the failure is
  reported, so its duration in Telomere says nothing about how long the DAG
  run took. This is one attempt with no retry. If Telomere is still
  unreachable at that moment, nothing is recorded; if the late start lands
  but the `fail` does not, that run times out and alerts.
- **It succeeds.** The `end` gets a 404 and the listener logs a warning
  (`No running Telomere run found for <dag_id>/<run_id>`). Nothing is
  recorded, which is not a false report.
- **It never ends, or Airflow never reports the end** (for example, the
  scheduler is lost). Nothing alerts for that attempt, except a schedule
  monitor whose deadline expires before the next start renews it.

Two examples:

- A manual run of an unscheduled DAG (`schedule=None`) whose start is lost
  and that then succeeds goes unrecorded. If it fails, the failure is
  recorded when Airflow reports it, provided Telomere is reachable then.
- On a daily DAG, a manual run during a brief outage keeps the monitor on the
  deadline the previous run set. If the outage is over when that manual run
  fails, the failure is recorded late. If the outage still lasts, the run can
  fail unnoticed. The next scheduled start renews the monitor before the old
  deadline, so the old monitor completes without alerting.

Two concurrent failure reports for one attempt, or an original start still
in flight when the failure is reported, can leave an extra Telomere run for
that same attempt. Exactly-once recording would need coordination on the
Telomere side.

**Cleared runs.** Each execution attempt of a DAG run has its own key, so
clearing a finished DAG run leaves the earlier attempt's record as it was.
If that attempt's verdict never reached Telomere, its run times out at its
own deadline and alerts; the re-run never closes it, and a lost report never
turns into a success. A re-run whose start is lost is handled like any other
lost start (above): its failure is recorded on its own key, and a success
cannot complete an earlier, timed-out record. A start sent twice for the very
same attempt replaces the first run as timed out.

### Lifecycle names

Telomere accepts lifecycle names of 1–100 ASCII characters: letters, digits,
`.`, `_` and `-`, starting with a letter or digit. Airflow allows DAG and task
IDs of up to 250 characters, Unicode word characters and a leading `_`, `-`
or `.`. The provider checks each complete name it would send on its own:

- the DAG run's execution lifecycle, `<dag_id>.dag`;
- the schedule monitor, `<dag_id>.schedule`;
- a `TelomereLifecycleOperator` task's lifecycle, `<dag_id>.<task_id>` or its
  prefixed custom name (see [Task-level tracking](#task-level-tracking)).

A name Telomere accepts is used exactly as before. Any other name is replaced
by `<kind>-<readable part>-<digest>`, where the kind is `dag`, `schedule` or
`task`. The readable part is the DAG ID (for `task`, the whole qualified name)
with each run of characters other than ASCII letters and digits turned into
one `-`, cut to 58 characters, trimmed of outer hyphens, or `airflow` if
nothing is left. The digest is the first 32 hex digits of the SHA-256 of the
complete original name. For DAG `_daily`:

| Lifecycle | Name sent to Telomere |
| --- | --- |
| execution | `dag-daily-9bfc96791cd47c34de4714e6816968f4` |
| schedule monitor | `schedule-daily-362b32faccbc725709f9774a54821924` |
| task `pay` | `task-daily-pay-68aaed7f3aa0288d437d87060af56c8d` |

Because `.schedule` is longer than `.dag`, a DAG ID of 92 to 96 ASCII
characters keeps its literal execution lifecycle while its schedule monitor
moves to a fallback. From 97 characters both use fallbacks.

A fallback name never contains a dot and every literal name does, so a DAG
cannot take over another DAG's fallback lifecycle. The name is an address
only: every run still carries the original `dag_id`, `run_id` (and, for a
task, `task_id`) tags and a link to Airflow, which is where to find the
Airflow objects behind a fallback lifecycle. Fallback names are stable across
restarts and provider upgrades.

Before 4.0.0, such a DAG's schedule monitor, execution tracking or task
tracking silently failed to start, because Telomere refused to create the
lifecycle. Existing valid names need no migration. Upgrade the scheduler and
the API server together, since an older API server cannot address a fallback
execution lifecycle when a run is marked there; workers need the upgrade for
task-level tracking.

### Upgrading to 4.0

4.0 changes every DAG run's Telomere key from `<run_id>` to
`<run_id>@<start>` (see [DAG-run tracking](#dag-run-tracking)), so that a
cleared re-run has its own record.

- Let tracked DAG runs finish first (or pause tracked DAGs until they have),
  then upgrade the scheduler and the API server together. A run that 3.x
  started cannot be resolved with a 4.0 key: it times out at its deadline,
  even if 4.0 records the failure as a separate run. An older API server
  would also address runs marked there with the old key.
- `telomere_provider.utils.keys.run_key` takes `(run_id, start_date)`.
- `TelomereHook` is unchanged.
- The lifecycle-name fix (see [Lifecycle names](#lifecycle-names)) first
  ships in 4.0.0, so workers need the upgrade for task-level tracking of
  names Telomere refuses.

### Upgrading to 3.0

3.0 moves to Telomere's keyed runs. Telomere removed the routes 2.x used to
end, fail and respawn runs, so 2.x no longer resolves DAG runs or starts the
schedule monitor: upgrade to keep tracking working.

- Python 3.11 or later is required.
- `TelomereHook.end_run` and `fail_run` take the lifecycle name and run key:
  `end_run(lifecycle_name, key, message=None)`. They used to take a run id.
  A 409 (already resolved) is still treated as success; a 404 (no run on the
  key) raises `TelomereApiError` with `status_code` 404.
- `TelomereHook.start_run` accepts keyword-only `key`, `name` and
  `on_replace`.
- `TelomereHook.respawn`, `unspawn` and `ensure_lifecycle` are removed. A start
  that carries a timeout creates its lifecycle, and every start the provider
  makes carries one.
- Lifecycles the provider creates no longer get a description.
- Telomere runs started by 2.x and still open at the upgrade cannot be
  reached by 3.0; each times out once.

### Upgrading to 2.0

`enable_telomere_tracking` no longer accepts `lifecycle_name`,
`timeout_seconds`, `tags`, `telomere_conn_id`, `fail_on_telomere_error`,
`track_schedule`, or other options. Stale calls raise `TypeError` during DAG
parsing instead of silently changing behavior.

Use `dagrun_timeout` for a per-DAG execution timeout. DAG lifecycle names are
now `<dag_id>.dag` (or, since the lifecycle-name fix, a fallback when Telomere
refuses that name; see [Lifecycle names](#lifecycle-names)), schedule monitoring is automatic for schedulable
DAGs, and the listener always uses `telomere_default`. The removed
`TelomereDAGStartOperator`, `TelomereCanaryOperator`, and
`TelomereFinalizeOperator` are no longer needed because no tasks are injected.

## Task-level tracking

`TelomereLifecycleOperator` remains available for critical operations that
need their own lifecycle, custom timeout, tags, or connection. Each task try
starts its own Telomere run, named after the Airflow `run_id` (with the map
index for a mapped task), and ends or fails it when the task finishes:

```python
from telomere_provider.operators.telomere import TelomereLifecycleOperator

critical_task = TelomereLifecycleOperator(
    task_id="process_payment",
    python_callable=process_payment_batch,
    lifecycle_name="payment_processing",
    timeout_seconds=300,
    tags={"priority": "high"},
    dag=dag,
)
```

Relative lifecycle names are namespaced by the DAG ID. For example,
`lifecycle_name="validate"` becomes `<dag_id>.validate`. The value may also be
a callable that receives the Airflow task context, or a Jinja template.

The prefix is added before the name is checked against Telomere's rule, so
`"US report"` and `"sales.US report"` on DAG `sales` address the same
lifecycle. A default or custom name that Telomere would refuse (over 100
characters once prefixed, or containing spaces, `/` or non-ASCII characters)
is sent as a `task-…` fallback; see [Lifecycle names](#lifecycle-names). The
operator's `lifecycle_name` field and its rendered value are left as written.
Tasks that use the same custom name still share one lifecycle.

By default, Telomere errors do not fail the task. Set
`fail_on_telomere_error=True` when inability to record the task should fail
the Airflow task itself.

## Connection options

The connection extra JSON supports read retry and timeout settings:

```json
{
  "timeout": 30,
  "max_retries": 3,
  "backoff_factor": 0.3
}
```

Retries apply to reads only. Writes are not replayed because retrying a run
start after an ambiguous response could create a duplicate.

## Development

```bash
uv sync
uv run ruff check .
uv run pytest
```

The test suite has three tiers:

- unit tests for the hook, listener, tag shim, and task operator;
- an Airflow-version matrix that drives terminal DAG shapes through
  `dag.test()` and the real listener plugin;
- end-to-end tests using a real scheduler and Telomere API.

Run the end-to-end tier with:

```bash
TELOMERE_API_KEY=... tests/e2e/run.sh
```

The Docker Compose stack exposes Airflow at `http://localhost:8080` with
username and password `airflow`. See [docker/README.md](docker/README.md).
