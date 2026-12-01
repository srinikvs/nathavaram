"""Approve, reject, commit, rollback for staged imports.

Split across ``decisions``, ``apply``, ``rollback``, and ``writes``. This module
re-exports the public surface so existing imports and test patches keep working.

Revision allocation vs apply
----------------------------
Revisions are reserved with ``allocate_revisions_for_apply`` in the **same transaction**
as the voter writes (never a mid-flow commit). ``pull_changes`` also caps
``server_revision`` at ``max(Voter.revision)`` so a client cursor cannot skip updates.

Recovery when apply fails
-------------------------
* ``commit_batch``: APPROVED→COMMITTED and apply share one transaction. On failure the
  session rolls back, so the batch stays ``approved`` and a later retry is safe.
* Auto-commit in ``stage_import``: on apply failure the batch returns to ``pending`` and
  row decisions are cleared (see stage.py).

Mark-missing daily ledger
-------------------------
Charged to the approver who enabled mark-missing (``reviewed_by``), falling back to the
committer on auto-commit. Unique on ``batch_id`` — retries do not double-charge.
Rollback does **not** refund the ledger (safety limit, not a balance).
"""

from __future__ import annotations

from app.config import load_settings
from app.services.voter_imports.apply import (
    apply_commit_rows,
    commit_batch,
    count_commit_revisions,
    reserve_missing_daily_cap,
)
from app.services.voter_imports.decisions import (
    approve_batch,
    auto_approve_rows,
    reject_batch,
    set_row_decision,
    transition_batch,
)
from app.services.voter_imports.rollback import rollback_batch, skip_entry
from app.services.voter_imports.writes import cas_update_voter, create_voter_from_payload

# Private aliases used by stage_import / monkeypatches.
_auto_approve_rows = auto_approve_rows
_count_commit_revisions = count_commit_revisions
_reserve_missing_daily_cap = reserve_missing_daily_cap
_cas_update_voter = cas_update_voter
_create_voter_from_payload = create_voter_from_payload
_skip_entry = skip_entry

__all__ = [
    "approve_batch",
    "apply_commit_rows",
    "commit_batch",
    "load_settings",
    "reject_batch",
    "rollback_batch",
    "set_row_decision",
    "transition_batch",
    "_auto_approve_rows",
    "_cas_update_voter",
    "_count_commit_revisions",
    "_create_voter_from_payload",
    "_reserve_missing_daily_cap",
    "_skip_entry",
]
