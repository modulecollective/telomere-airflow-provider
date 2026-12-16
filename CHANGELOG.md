# Changelog

All notable changes to telomere-airflow-provider will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [4.0.0] - 2026-12-16

Airflow keeps a DAG run's `run_id` when the run is cleared, so 3.0 sent every
attempt of a cleared run to one Telomere key. When a re-run's start was lost
and the re-run then failed, its `fail` reached the earlier attempt's
completed record, Telomere refused it with 409, and the failure was recorded
nowhere: no failed run, no timeout, only an INFO log line. 4.0 gives each
execution attempt its own key and records such a failure late.

### Changed

- **Breaking: one Telomere key per execution attempt.** The listener keys a
  DAG run's Telomere run as `<run_id>@<start>`, where `<start>` is the
  attempt's Airflow `start_date` in UTC with six fractional digits and
  `+00:00`, for example
  `scheduled__2026-12-15T00:00:00+00:00@2026-12-15T00:00:03.120456+00:00`.
  A key Telomere would refuse (a run id starting with `_`, or a key over 200
  characters) is sent as `sha256-` plus the hex digest of that whole string.
  The scheduler gives every attempt a new start date and keeps it until the
  attempt ends, so the running and terminal events of one attempt agree in
  any process, and a re-run never touches an earlier attempt's record.
  `run_key(run_id, start_date)` in `telomere_provider.utils.keys` takes both
  arguments.
- A DAG-run event whose `start_date` is missing or has no timezone (for
  example a run marked failed before it ever ran) is logged as a warning and
  not sent to Telomere; nothing is guessed from the clock or the logical date.
- Clearing a finished DAG run no longer replaces anything: the earlier
  attempt's record stays as it was, and if its verdict never arrived it times
  out at its own deadline. `onReplace: "timeout"` still applies to a repeated
  start of the very same attempt.

### Fixed

- A failed DAG run whose start never reached Telomere is now recorded. When
  `fail` finds no run on the attempt's key (404), the listener logs a
  warning, starts the attempt's run with the usual name, tags, link and
  timeout, and fails it with Airflow's message. This happens once, with no
  retry and without touching the schedule monitor. The late run begins at
  reporting time, so its duration does not reflect the DAG run's. A
  success whose start was lost is still only logged. If Telomere is still
  unreachable when the failure is reported, or Airflow never reports it,
  the attempt can still go unalerted.
- A cleared re-run whose start was lost and that then succeeded could
  complete the earlier attempt's timed-out record ("finished after all") for
  an attempt that had failed. The re-run now has its own key and gets the
  usual "No running Telomere run found" warning.
- A lifecycle name that Telomere refuses no longer turns tracking off
  silently. Telomere names allow 1–100 ASCII letters, digits, `.`, `_` and
  `-`, starting with a letter or digit; Airflow IDs allow 250 characters,
  Unicode and leading punctuation. 3.0.0 sent `<dag_id>.dag`,
  `<dag_id>.schedule` and `<dag_id>.<task_id>` regardless, so a DAG ID of 92
  letters lost its schedule monitor, one of 97 its execution tracking, and a
  long or punctuated task name its task run (or, with
  `fail_on_telomere_error=True`, failed the task). Each complete name is now
  checked on its own; a valid name is unchanged, any other becomes
  `<kind>-<readable part>-<digest>` (kind `dag`, `schedule` or `task`; digest
  the first 32 hex digits of SHA-256 over the original name). For DAG
  `_daily` the execution lifecycle is
  `dag-daily-9bfc96791cd47c34de4714e6816968f4`. A DAG ID of 92–96 characters
  keeps its literal execution lifecycle and only its schedule monitor moves.
  The task operator adds the `<dag_id>.` prefix before the check, so a
  relative custom name and its prefixed spelling share one lifecycle. Runs
  keep the original `dag_id`, `run_id` and `task_id` tags, which is how to
  find the Airflow objects behind a fallback name.
  Existing valid names need no migration. Upgrade the scheduler and API
  server together (an older API server cannot address a fallback execution
  lifecycle); workers need the upgrade for task-level tracking.

### Upgrade note

Let tracked DAG runs finish (or pause tracked DAGs until they have), then
upgrade the scheduler and the API server together. A run that 3.x started
is keyed by its `run_id` alone, so 4.0 cannot resolve it: it times out at its
deadline even if 4.0 records the failure as a separate run. An older API
server marking a run would use the old key, too.

## [3.0.0] - 2026-12-15

Telomere replaced its by-id end and fail routes and its respawn and unspawn
routes with keyed runs: a run is addressed by its lifecycle and a
caller-chosen key. 2.x calls the removed routes, so on current Telomere every
tracked DAG run stays open until it times out and the schedule monitor never
starts. Airflow isolates listener errors, so none of this shows in Airflow.
3.0 uses the keyed routes.

### Changed

- **Requires Python >= 3.11** (3.10 reached end of life in October 2026) and
  `requests>=2.32`. Airflow stays at `>=3.0,<4`.
- The listener addresses each DAG run's Telomere run as lifecycle
  `<dag_id>.dag`, key derived from the Airflow `run_id` (the `run_id` itself
  when Telomere accepts it as a key, otherwise `sha256-<hex digest>`). A start
  and an end are one POST each; the list-and-match lookup is gone.
- A cleared DAG run that runs again starts a new Telomere run on the same
  key. If the earlier attempt's verdict never reached Telomere, that earlier
  run is closed as timed out (`onReplace: "timeout"`).
- The schedule monitor is one run on `<dag_id>.schedule`, key `schedule`;
  each DAG run's start completes it and starts the next.
- Telomere runs are named after the Airflow `run_id`, so alerts read
  `my_dag.dag / scheduled__2026-12-15T00:00:00+00:00`.
  `TelomereLifecycleOperator` runs are named the same way, with the map index
  for a mapped task.
- A DAG run that outlives its Telomere timeout and then succeeds is now
  recorded as completed, and Telomere sends "finished after all". On 2.x that
  end was refused and the run stayed timed out. A failure after a timeout is
  still refused.
- `TelomereHook.end_run(lifecycle_name, key, message=None)` and
  `fail_run(lifecycle_name, key, message=None)` replace the run-id forms. A
  409 is still treated as success; a 404 (no run on the key) raises
  `TelomereApiError` with `status_code` 404, which the listener logs as "No
  running Telomere run found".
- `TelomereHook.start_run` takes keyword-only `key`, `name` and `on_replace`.
- Lifecycles the provider creates no longer get a description: the start call
  that creates them has no field for one.
- Development: Airflow 3.4.1 in the lock and the compose image, PostgreSQL 18,
  CI legs Python 3.11 / Airflow 3.0.6 and Python 3.14 / Airflow 3.4,
  current majors of the GitHub Actions, and SPDX licence metadata.

### Fixed

- The scheduler no longer crashes on a tracked DAG that has a schedule. In 2.x
  the listener's running event read the DAG's next run time through Airflow's
  scoped session and committed it, inside the scheduler loop's commit guard.
  The scheduler logged `UNEXPECTED COMMIT - THIS WILL BREAK HA LOCKS!`, died
  with `DetachedInstanceError`, restarted, and fired the same event again.
  The listener now reads through the DAG run's own session without committing.

### Removed

- `TelomereHook.respawn`, `unspawn` and `ensure_lifecycle`. The routes behind
  the first two no longer exist; a start that carries a timeout creates its
  lifecycle.

### Upgrade note

Telomere runs that 2.x started and that are still open at the upgrade cannot
be addressed by 3.0, and each times out once.

## [2.0.1] - 2026-07-17

Telomere now enforces the documented running-only contract: `end`/`fail` on a
non-running run returns 409 instead of overwriting the prior resolution. The
provider already treated that 409 as success, so there is no runtime behavior
change — this release updates docs and test mocks to describe the enforced
contract as current fact.

### Changed

- Hook docstrings, the session-retry comment, and the tolerated-409 log line
  now state the enforced running-only contract instead of the old
  200-overwrite behavior.
- The matrix test fake (`FakeTelomere`) returns 409 on `end`/`fail` for
  non-running runs, matching prod; no DAG-flow test depended on overwrite
  semantics.

## [2.0.0] - 2026-07-16

DAG-level tracking now uses Airflow's listener API. The scheduler reports its
own terminal DAG-run verdict, including `dagrun_timeout` and deadlocked runs,
without adding tasks to the DAG or consuming worker slots.

### Changed

- `enable_telomere_tracking(dag)` is now an opt-in shim that adds the
  `telomere` DAG tag. DAGs may add that tag directly instead.
- Execution lifecycle names are fixed at `<dag_id>.dag`; schedule lifecycles
  are fixed at `<dag_id>.schedule`; the listener uses `telomere_default`.
- Run timeouts use `dagrun_timeout`, then the data-interval length, then one
  hour. Schedule deadlines prefer Airflow's `next_dagrun_create_after`.
- Terminal events correlate to running Telomere runs by the Airflow `run_id`
  tag, so scheduler and API-server events survive process restarts.

### Removed

- `enable_telomere_tracking` options `lifecycle_name`, `track_schedule`,
  `timeout_seconds`, `tags`, `telomere_conn_id`, and
  `fail_on_telomere_error`. Passing them now raises `TypeError`.
- `TelomereDAGStartOperator`, `TelomereCanaryOperator`, and
  `TelomereFinalizeOperator`. The task-level `TelomereLifecycleOperator` is
  unchanged.

## [1.0.0] - 2026-07-16

Airflow 3 rewrite, built around a tracking guarantee: Telomere never reports
"completed" for a DAG run whose Airflow final state is failed; anything that
prevents explicit reporting degrades to a Telomere timeout alert, never to a
false success or silence.

### Changed

- **Requires Apache Airflow >= 3.0, < 4 and Python >= 3.10.** Airflow 2 (EOL
  2026-04-22) users should stay on 0.0.1.
- `enable_telomere_tracking` now injects a canary + finalize pair instead of
  the end/fail operator pair. The new shape reports **mid-graph failures**,
  which 0.0.1 silently missed (its `one_failed` rule on leaf tasks never fired
  when leaves ended `upstream_failed`), and mirrors Airflow's dag-run verdict
  in every terminal shape: branch skips, all-skipped runs, `all_done` recovery
  leaves, retried tasks, dynamic-mapped tasks, force-skipping operators.
- The injected tasks are Airflow teardowns: your own leaves keep deciding the
  dag-run state, and force-skips (e.g. default `ShortCircuitOperator`) can't
  skip the reporting tasks.
- Run-ID handoff between the injected tasks uses XCom instead of Airflow
  Variables (which leaked on unfinished runs and need metadata-DB access that
  Airflow 3 workers don't have).
- The dag-run failure message no longer lists failed task IDs (workers cannot
  read other task states in Airflow 3); it carries the run URL instead.
- Write requests (starting/ending runs) are no longer retried at the HTTP
  layer — a replayed `start_run` could double-start runs. Reads still retry;
  end/fail treat 409 ("already ended") as success so task retries stay
  idempotent.
- Schedule-deadline math is timezone-aware (0.0.1 compared naive/aware
  datetimes, so the precise deadline path never ran).

### Added

- `TelomereLifecycleOperator.on_kill`: externally stopped tasks (SIGTERM, UI
  mark-failed) report failure immediately instead of dangling to the timeout.
- Three-tier test suite: unit, a failure-mode matrix driving every terminal
  DAG shape through `dag.test()`, and an e2e tier against a real scheduler
  and the real Telomere API. CI runs all tiers on every push.
- Docker compose stack on Airflow 3.3 (api-server, scheduler, dag-processor,
  SimpleAuthManager with fixed dev credentials).

### Removed

- `TelomereDAGEndOperator` and `TelomereDAGFailOperator` (replaced by the
  injected canary/finalize pair).
- `get_connection_form_widgets` (depended on flask-appbuilder, which left
  Airflow core in 3.0). Connection extras are still honored.
- `setup.py` (pyproject-only builds).

## [0.0.1] - 2024-01-30

### Added
- Initial release of telomere-airflow-provider
