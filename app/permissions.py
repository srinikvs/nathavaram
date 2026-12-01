"""Role rules in one place. Routes, services, sync and templates all ask these helpers.

Roles (users.role): admin, manager, user. The owner is an admin with is_owner set.
Hiding a button or link is never the access control: every API and web route calls one of
these helpers on the server.

| Capability                              | user | manager | admin |
|-----------------------------------------|------|---------|-------|
| Create / edit / soft-delete voters      |  yes*|   yes   |  yes  |
| Edit USER_EDITABLE_FIELDS (direct)      |  no* |   yes   |  yes  |
| Edit every other field (not VoterId)    |  no  |   no    |  yes  |
| Soft delete applies immediately         |  no* |   yes   |  yes  |
| See Deleted voters, restore             |  no  |   yes   |  yes  |
| Hard delete (permanent, PII removed)    |  no  |   yes   |  yes  |
| Approve / reject change requests        |  no  |   yes   |  yes  |
| Staged import upload + own history      |  yes  |   yes   |  yes  |
| Approve / reject / commit imports       |  no   |   yes*  |  yes  |
| Rollback committed import               |  no   |   no    |  yes  |
| Legacy direct import, export, Master    |  no   |   no    |  yes  |
| Manage user accounts                    |  no   |   no    |  yes  |

*A regular `user` may submit create / edit / soft-delete as a pending change request; the
voters table is updated only when a manager or admin approves it. Staged import submitters
cannot approve or commit their own batch when approval is required. When a per-type gate is
off there is no approval step, so Manager/Admin auto-commit (including self-upload) is
intentional. API import endpoints stay Manager/Admin-only. Rollback remains admin-only.
"""

from __future__ import annotations

from app.constants import ROLE_ADMIN, ROLE_MANAGER, ROLE_USER

SOFT_DELETE_ROLES: frozenset[str] = frozenset({ROLE_USER, ROLE_MANAGER, ROLE_ADMIN})
REVIEW_ROLES: frozenset[str] = frozenset({ROLE_MANAGER, ROLE_ADMIN})


def _role(user) -> str:
    return getattr(user, "role", "")


def is_admin(user) -> bool:
    return _role(user) == ROLE_ADMIN


def is_owner(user) -> bool:
    return is_admin(user) and bool(getattr(user, "is_owner", False))


def can_edit_all_fields(user) -> bool:
    """Admin (and so the owner) may edit every voter field except VoterId."""
    return is_admin(user)


def needs_voter_approval(user) -> bool:
    """True when create/edit/soft-delete must be queued instead of writing voters."""
    return _role(user) == ROLE_USER


def can_approve_voter_changes(user) -> bool:
    """Manager or admin may approve or reject pending voter change requests."""
    return _role(user) in REVIEW_ROLES


def can_soft_delete(user) -> bool:
    return _role(user) in SOFT_DELETE_ROLES


def can_review_deleted(user) -> bool:
    return _role(user) in REVIEW_ROLES


def can_restore(user) -> bool:
    return _role(user) in REVIEW_ROLES


def can_hard_delete(user) -> bool:
    return _role(user) in REVIEW_ROLES


def can_import(user) -> bool:
    """Legacy direct (non-staged) import remains admin-only."""
    return is_admin(user)


def can_upload_staged_import(user) -> bool:
    """Any signed-in role may upload a staged Full/Partial import for approval."""
    return _role(user) in {ROLE_USER, ROLE_MANAGER, ROLE_ADMIN}


def can_review_imports(user) -> bool:
    """Manager or admin may approve, reject, and commit staged imports."""
    return _role(user) in REVIEW_ROLES


def can_rollback_import(user) -> bool:
    """Super Admin (admin role) may roll back a committed import."""
    return is_admin(user)


def can_view_all_import_history(user) -> bool:
    return can_review_imports(user)


def can_use_master_data(user) -> bool:
    return is_admin(user)


def can_manage_accounts(user) -> bool:
    return is_admin(user)


def can_manage_issues(user) -> bool:
    """Manager or admin: any Public Issue status, delete an issue, remove a photo."""
    return can_review_deleted(user)


def can_manage_campaigns(user) -> bool:
    """Manager or admin: create, schedule, pause/resume, cancel and delete campaigns."""
    return can_review_deleted(user)


def can_delete_issue_note(user) -> bool:
    """Only an admin may delete a note on a Public Issue."""
    return is_admin(user)


def permission_flags(user) -> dict[str, bool]:
    """Booleans for templates. Each one is a convenience; the routes enforce the same rule."""
    if user is None:
        return {}
    return {
        "admin": is_admin(user),
        "owner": is_owner(user),
        "edit_all": can_edit_all_fields(user),
        "needs_approval": needs_voter_approval(user),
        "approve_changes": can_approve_voter_changes(user),
        "soft_delete": can_soft_delete(user),
        "review_deleted": can_review_deleted(user),
        "restore": can_restore(user),
        "hard_delete": can_hard_delete(user),
        "import": can_import(user),
        "staged_import": can_upload_staged_import(user),
        "review_imports": can_review_imports(user),
        "rollback_import": can_rollback_import(user),
        "master_data": can_use_master_data(user),
        "accounts": can_manage_accounts(user),
        "campaigns_manage": can_manage_campaigns(user),
    }
