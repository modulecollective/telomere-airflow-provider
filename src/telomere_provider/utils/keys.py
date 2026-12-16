"""Map an Airflow run id onto a Telomere run key."""

from __future__ import annotations

import hashlib
import re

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
