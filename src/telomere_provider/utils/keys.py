"""Map Airflow identifiers onto Telomere lifecycle names and run keys."""

from __future__ import annotations

import hashlib
import re
from typing import Literal

# Telomere's lifecycle name rule: 1-100 ASCII characters, a letter or digit
# first. Airflow's DAG and task ids are a wider set: 250 characters, Unicode
# word characters, and a leading "_", "-" or ".".
_TELOMERE_LIFECYCLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# kind (up to 8) + "-" + hint + "-" + 32 hex digits stays within 100.
_HINT_LENGTH = 58
_DIGEST_LENGTH = 32

# Telomere's key rule. Airflow's run ids are a wider set: the default
# allowed_run_id_pattern lets an id start with "_" or "-", the column holds
# 250 characters against Telomere's 200, and an operator can loosen the
# pattern further.
_TELOMERE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+~=,-]{0,199}")


def run_key(run_id: str) -> str:
    """
    Return the Telomere key for an Airflow run id.

    A run id that already satisfies Telomere's key rule is its own key, so
    generated ids such as ``scheduled__2026-12-15T00:00:00+00:00`` pass
    unchanged. Any other id maps to ``sha256-`` plus its hex digest: stable,
    so a terminal event in another process computes the same key.
    """
    if _TELOMERE_KEY.fullmatch(run_id):
        return run_id
    return "sha256-" + hashlib.sha256(run_id.encode("utf-8")).hexdigest()


def safe_lifecycle_name(candidate: str, kind: Literal["dag", "schedule", "task"]) -> str:
    """
    Return a Telomere lifecycle name for a complete lifecycle candidate.

    A candidate that satisfies Telomere's name rule is used verbatim, so every
    name an earlier release could create keeps its lifecycle. Any other
    candidate maps to ``<kind>-<hint>-<digest>``: the hint is a readable
    ASCII rendering of the DAG ID (listener kinds) or the full qualified name
    (``task``), the digest the first 32 hex digits of SHA-256 over the
    complete original candidate. The result is a stable address: a terminal
    event in another process, or a later provider version, computes the same
    name. A fallback never contains a dot and every literal candidate does,
    so the two cannot meet; the kind keeps the three fallbacks apart.

    The original IDs belong in run tags; this name is only an address.
    """
    if _TELOMERE_LIFECYCLE_NAME.fullmatch(candidate):
        return candidate
    label = candidate if kind == "task" else candidate.removesuffix(f".{kind}")
    hint = re.sub(r"[^A-Za-z0-9]+", "-", label)[:_HINT_LENGTH].strip("-") or "airflow"
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]
    return f"{kind}-{hint}-{digest}"


def dag_lifecycle_name(dag_id: str, kind: Literal["dag", "schedule"]) -> str:
    """
    Return the listener's lifecycle name for a DAG: execution or schedule monitor.

    The candidate is ``<dag_id>.dag`` or ``<dag_id>.schedule``; each is checked
    on its own, so a DAG ID of 92-96 characters keeps its literal execution
    lifecycle while its schedule monitor falls back.
    """
    return safe_lifecycle_name(f"{dag_id}.{kind}", kind)
