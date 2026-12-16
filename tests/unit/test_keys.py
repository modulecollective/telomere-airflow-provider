"""Tier 1: run_key maps Airflow run ids onto Telomere's key rule."""

import hashlib
import re

import pytest

from telomere_provider.utils.keys import run_key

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
