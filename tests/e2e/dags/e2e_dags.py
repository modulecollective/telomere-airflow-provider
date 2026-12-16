"""
DAGs for the e2e tier (tier 3): real scheduler, real Telomere API.

Mounted into the docker compose stack at /opt/airflow/dags/e2e. The e2e tests
trigger them over the Airflow REST API and assert the resulting Telomere run
states over the Telomere API.
"""

from datetime import datetime, timedelta
from time import sleep

from airflow.providers.standard.operators.python import PythonOperator
from airflow.sdk import DAG

from telomere_provider.operators.telomere import TelomereLifecycleOperator
from telomere_provider.utils import enable_telomere_tracking


def ok():
    return "ok"


def boom():
    raise RuntimeError("induced e2e failure")


# Scenario: all tasks succeed -> Telomere run completed
with DAG(
    "e2e_success",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
) as dag_success:
    a = PythonOperator(task_id="a", python_callable=ok)
    b = PythonOperator(task_id="b", python_callable=ok)
    a >> b
enable_telomere_tracking(dag_success)


# Scenario: mid-graph failure -> Telomere run failed (the 0.0.1 miss)
with DAG(
    "e2e_midgraph_fail",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
) as dag_midgraph_fail:
    a = PythonOperator(task_id="a", python_callable=ok)
    mid = PythonOperator(task_id="mid", python_callable=boom)
    c = PythonOperator(task_id="c", python_callable=ok)
    a >> mid >> c
enable_telomere_tracking(dag_midgraph_fail)


def sleep_forever():
    sleep(300)


# Scenario: dagrun_timeout. Airflow's scheduler marks the run failed and the
# listener must report that terminal state even though no task can finalize it.
with DAG(
    "e2e_timeout_net",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
    dagrun_timeout=timedelta(seconds=30),
) as dag_timeout_net:
    PythonOperator(task_id="sleeper", python_callable=sleep_forever)
enable_telomere_tracking(dag_timeout_net)


# Scenario: schedule monitor. Each run's start moves e2e_scheduled.schedule's
# single "schedule" slot along. The test unpauses it, watches two runs, then
# pauses it again.
with DAG(
    "e2e_scheduled",
    schedule=timedelta(minutes=1),
    start_date=datetime(2026, 1, 1),
    catchup=False,
) as dag_scheduled:
    PythonOperator(task_id="a", python_callable=ok)
enable_telomere_tracking(dag_scheduled)


# Scenario: the same schedule monitor on a 97-character DAG ID. Neither
# "<dag_id>.dag" nor "<dag_id>.schedule" is a valid Telomere lifecycle name,
# so the listener uses the dag- and schedule- fallbacks, and the task
# operator's default "<dag_id>.work" goes to its task- fallback.
E2E_LONG_DAG_ID = "e2e_" + "x" * 93
with DAG(
    E2E_LONG_DAG_ID,
    schedule=timedelta(minutes=1),
    start_date=datetime(2026, 1, 1),
    catchup=False,
) as dag_long_scheduled:
    TelomereLifecycleOperator(task_id="work", python_callable=ok, fail_on_telomere_error=True)
enable_telomere_tracking(dag_long_scheduled)
