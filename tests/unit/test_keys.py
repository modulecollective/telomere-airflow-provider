"""Tier 1: run keys and lifecycle names meet Telomere's rules."""

import hashlib
import re
from datetime import datetime, timedelta, timezone

import pytest

from telomere_provider.utils.keys import dag_lifecycle_name, run_key, safe_lifecycle_name

# Telomere's key rule, as its API documents it.
TELOMERE_KEY_RULE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+~=,-]{0,199}$")


UTC = timezone.utc
START = datetime(2026, 12, 16, 3, 1, 30, 123456, tzinfo=UTC)
STAMP = "2026-12-16T03:01:30.123456+00:00"


def _digest(candidate):
    return "sha256-" + hashlib.sha256(candidate.encode()).hexdigest()


# Keys are addresses shared by the scheduler and the API server, so the
# examples are pinned literally; the digests were computed with sha256sum.
PINNED_KEYS = [
    (
        "scheduled__2026-12-15T00:00:00+00:00",
        START,
        "scheduled__2026-12-15T00:00:00+00:00@2026-12-16T03:01:30.123456+00:00",
    ),
    (
        "manual__2026-12-16T03:01:29.174739+00:00",
        datetime(2026, 12, 16, 3, 1, 30, tzinfo=UTC),
        # Six fractional digits even on a whole second.
        "manual__2026-12-16T03:01:29.174739+00:00@2026-12-16T03:01:30.000000+00:00",
    ),
    (
        "_custom run",
        START,
        "sha256-578e90f7f1d4e1f0406bc506884d1436b9e41de9588f12cc92233a2e57fd4ac9",
    ),
    (
        # 167 + "@" + 32 = 200 characters: the candidate is the key.
        "r" * 167,
        datetime(2026, 12, 16, 3, 1, 30, tzinfo=UTC),
        "r" * 167 + "@2026-12-16T03:01:30.000000+00:00",
    ),
    (
        # 201 characters: the whole candidate is hashed.
        "r" * 168,
        datetime(2026, 12, 16, 3, 1, 30, tzinfo=UTC),
        "sha256-f91567863156e96a812e74798e54ff67ac65b1a2382bec0a14a67545cce9f810",
    ),
]


@pytest.mark.parametrize(("run_id", "start_date", "expected"), PINNED_KEYS)
def test_run_key_pins(run_id, start_date, expected):
    key = run_key(run_id, start_date)
    assert key == expected
    assert TELOMERE_KEY_RULE.match(key)


@pytest.mark.parametrize(
    "run_id",
    [
        "scheduled__2026-12-15T00:00:00+00:00",
        "manual__2026-12-16T03:01:29.174739+00:00",
        "asset_triggered__2026-12-15T00:00:00+00:00",
        "a" * 167,
    ],
)
def test_conforming_candidate_is_its_own_key(run_id):
    assert run_key(run_id, START) == f"{run_id}@{STAMP}"


@pytest.mark.parametrize(
    "run_id",
    [
        "_leading_underscore",  # allowed by Airflow's default pattern
        "-leading-dash",
        "a" * 168,  # a 201-character candidate; Airflow's run id column holds 250
        "a" * 250,
        "has space",
        "slash/inside",
        "trailing-newline\n",
    ],
)
def test_nonconforming_candidate_hashes_whole(run_id):
    key = run_key(run_id, START)
    assert key == _digest(f"{run_id}@{STAMP}")
    assert TELOMERE_KEY_RULE.match(key)


@pytest.mark.parametrize(
    "offset", [timedelta(0), timedelta(hours=5, minutes=30), timedelta(hours=-8)]
)
def test_same_instant_in_any_offset_gives_one_key(offset):
    local = START.astimezone(timezone(offset))
    assert run_key("manual__1", local) == f"manual__1@{STAMP}"


def test_one_microsecond_apart_is_another_attempt():
    later = START + timedelta(microseconds=1)
    assert run_key("manual__1", START) != run_key("manual__1", later)
    assert run_key("manual__1", later).endswith("@2026-12-16T03:01:30.123457+00:00")
    assert run_key("_x", START) != run_key("_x", later)


def test_equal_start_on_different_run_ids_differ():
    assert run_key("manual__1", START) != run_key("manual__2", START)
    assert run_key("_x", START) != run_key("_y", START)


def test_same_input_same_key():
    assert run_key("_x", START) == run_key("_x", START)


@pytest.mark.parametrize("start_date", [None, datetime(2026, 12, 16, 3, 1, 30)])
def test_missing_or_naive_start_date_has_no_key(start_date):
    with pytest.raises(ValueError, match="no timezone-aware start date"):
        run_key("manual__1", start_date)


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
