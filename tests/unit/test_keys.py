"""Tier 1: run keys and lifecycle names meet Telomere's rules."""

import hashlib
import re

import pytest

from telomere_provider.utils.keys import dag_lifecycle_name, run_key, safe_lifecycle_name

# Telomere's key rule, as its API documents it.
TELOMERE_KEY_RULE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+~=,-]{0,199}$")


def _digest(run_id):
    return "sha256-" + hashlib.sha256(run_id.encode()).hexdigest()


@pytest.mark.parametrize(
    "run_id",
    [
        "scheduled__2026-12-15T00:00:00+00:00",
        "manual__2026-12-16T03:01:29.174739+00:00",
        "asset_triggered__2026-12-15T00:00:00+00:00",
        "a" * 200,
    ],
)
def test_conforming_run_id_is_its_own_key(run_id):
    assert run_key(run_id) == run_id


@pytest.mark.parametrize(
    "run_id",
    [
        "_leading_underscore",  # allowed by Airflow's default pattern
        "-leading-dash",
        "a" * 201,  # Telomere allows 200, Airflow's column 250
        "has space",
        "slash/inside",
        "trailing-newline\n",
    ],
)
def test_nonconforming_run_id_hashes(run_id):
    key = run_key(run_id)
    assert key == _digest(run_id)
    assert TELOMERE_KEY_RULE.match(key)


def test_same_input_same_key():
    assert run_key("_x") == run_key("_x")
    assert run_key("_x") != run_key("_y")


# Telomere's lifecycle name rule (shared/src/validation/lifecycle.ts).
TELOMERE_NAME_RULE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
D58 = "d" * 58
X58 = "x" * 58

# Fallback addresses are stable across provider versions, so they are pinned
# literally, computed by a separate reference implementation of the rule.
PINNED_FALLBACKS = [
    ("d" * 97, "dag", f"dag-{D58}-3a1f0a989e47f39b5203763e9785ab19"),
    ("d" * 97, "schedule", f"schedule-{D58}-90f9c05a99074c619aa8e09af8242efd"),
    ("d" * 250, "dag", f"dag-{D58}-7395c45c0c5a711802d72e6b66ab5dc4"),
    ("d" * 250, "schedule", f"schedule-{D58}-a96a95e868dadeb9b9c3627b647b5007"),
    ("_daily", "dag", "dag-daily-9bfc96791cd47c34de4714e6816968f4"),
    ("_daily", "schedule", "schedule-daily-362b32faccbc725709f9774a54821924"),
    ("-daily", "dag", "dag-daily-be195135a39c3d2796fb06bf2d8a625a"),
    ("-daily", "schedule", "schedule-daily-bb75bd89db38463ad8bcfae0c9986e9b"),
    (".daily", "dag", "dag-daily-5575d887e0e5ad96c76d4165e4f2c4af"),
    (".daily", "schedule", "schedule-daily-b536f0cab21c8008033115de24508438"),
    ("café", "dag", "dag-caf-5d0d19b40bc92bc9b94c8f6ff4932e0f"),
    ("café", "schedule", "schedule-caf-8f03fc39549fa2006725cfd2ba67f443"),
    # Nothing readable survives: the hint falls back to "airflow".
    ("東京", "dag", "dag-airflow-cf2d2a06f324bed871a4a76aed52f09d"),
    ("東京", "schedule", "schedule-airflow-0d7fc48a8727b6673860087e631b656f"),
]


@pytest.mark.parametrize(("dag_id", "kind", "expected"), PINNED_FALLBACKS)
def test_invalid_dag_candidate_maps_to_pinned_fallback(dag_id, kind, expected):
    name = dag_lifecycle_name(dag_id, kind)
    assert name == expected
    assert TELOMERE_NAME_RULE.match(name)
    assert "." not in name
    assert len(name) <= 100


def test_task_fallback_pins_the_design_example():
    assert safe_lifecycle_name("_daily.pay", "task") == (
        "task-daily-pay-68aaed7f3aa0288d437d87060af56c8d"
    )


@pytest.mark.parametrize(
    ("length", "execution_literal", "schedule_literal"),
    [(91, True, True), (92, True, False), (96, True, False), (97, False, False)],
)
def test_each_listener_name_is_checked_on_its_own(length, execution_literal, schedule_literal):
    # ".dag" leaves room for 96 characters, ".schedule" for 91.
    dag_id = "d" * length
    execution = dag_lifecycle_name(dag_id, "dag")
    schedule = dag_lifecycle_name(dag_id, "schedule")
    assert (execution == f"{dag_id}.dag") is execution_literal
    assert (schedule == f"{dag_id}.schedule") is schedule_literal
    assert TELOMERE_NAME_RULE.match(execution)
    assert TELOMERE_NAME_RULE.match(schedule)
    if not schedule_literal:
        assert schedule.startswith(f"schedule-{dag_id[:58]}-")


@pytest.mark.parametrize("dag_id", ["9Day.a-B_C", "example", "d" * 91])
def test_valid_dag_candidates_pass_through(dag_id):
    assert dag_lifecycle_name(dag_id, "dag") == f"{dag_id}.dag"
    assert dag_lifecycle_name(dag_id, "schedule") == f"{dag_id}.schedule"


def test_longest_fallback_is_exactly_100_characters():
    name = safe_lifecycle_name("t" * 250, "schedule")
    assert len(name) == 100
    assert TELOMERE_NAME_RULE.match(name)


def test_shared_hint_still_gives_distinct_names():
    # Both IDs hint "x" * 58; only the digest of the full candidate differs.
    names = {
        dag_lifecycle_name("x" * 249 + suffix, kind)
        for suffix in ("1", "2")
        for kind in ("dag", "schedule")
    }
    assert len(names) == 4
    assert all(name.split("-")[1] == X58 for name in names)


def test_punctuation_that_reads_the_same_stays_distinct():
    assert dag_lifecycle_name("_daily", "dag") != dag_lifecycle_name("-daily", "dag")
    assert dag_lifecycle_name("_daily", "dag").split("-")[1] == "daily"
    assert dag_lifecycle_name("-daily", "dag").split("-")[1] == "daily"


def test_kind_separates_fallbacks_of_one_candidate():
    candidate = "_daily.dag"
    names = {safe_lifecycle_name(candidate, kind) for kind in ("dag", "schedule", "task")}
    assert len(names) == 3


def test_a_dag_named_after_a_fallback_keeps_a_dotted_literal():
    # A literal listener name always carries a dot; a fallback never does.
    fallback = dag_lifecycle_name("_daily", "dag")
    assert dag_lifecycle_name(fallback, "dag") == f"{fallback}.dag"
    assert dag_lifecycle_name(fallback, "dag") != fallback
