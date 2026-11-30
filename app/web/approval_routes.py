"""HTML pages for My requests (users) and Approvals (Manager / Super Admin)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import source_for
from app.errors import ServiceError
from app.models import Voter
from app.permissions import can_approve_voter_changes, needs_voter_approval
from app.services import approvals as approval_svc
from app.services.voters import normalize_voter_id
from app.web.routes import web_user
from app.web.templates import render

router = APIRouter()

STATUS_FILTERS = (
    ("pending", approval_svc.PENDING_STATUS_LABEL),
    ("approved", "Approved"),
    ("rejected", "Rejected"),
    ("cancelled", "Cancelled"),
    ("", "All"),
)

PAGE_SIZE = 50


def _forbidden(request: Request, user, message: str):
    return render(request, "403.html", {"user": user, "message": message}, status_code=403)


def _status_label(status: str) -> str:
    return {
        approval_svc.STATUS_PENDING: approval_svc.PENDING_STATUS_LABEL,
        approval_svc.STATUS_APPROVED: "Approved",
        approval_svc.STATUS_REJECTED: "Rejected",
        approval_svc.STATUS_CANCELLED: "Cancelled",
    }.get(status, status)


def _action_label(action: str) -> str:
    return {
        approval_svc.ACTION_CREATE: "Create",
        approval_svc.ACTION_UPDATE: "Update",
        approval_svc.ACTION_DELETE: "Delete",
    }.get(action, action)


def _steps(status: str) -> list[dict]:
    """Read-only workflow steps: Submitted -> Pending Approval -> Approved/Rejected."""
    pending_done = status in {
        approval_svc.STATUS_PENDING,
        approval_svc.STATUS_APPROVED,
        approval_svc.STATUS_REJECTED,
        approval_svc.STATUS_CANCELLED,
    }
    final_done = status in {
        approval_svc.STATUS_APPROVED,
        approval_svc.STATUS_REJECTED,
        approval_svc.STATUS_CANCELLED,
    }
    if status == approval_svc.STATUS_APPROVED:
        final_label = "Approved"
        final_kind = "ok"
    elif status == approval_svc.STATUS_REJECTED:
        final_label = "Rejected"
        final_kind = "bad"
    elif status == approval_svc.STATUS_CANCELLED:
        final_label = "Cancelled"
        final_kind = "muted"
    else:
        final_label = "Approved / Rejected"
        final_kind = "todo"
    return [
        {
            "label": "Submitted",
            "hint": f"{approval_svc.ROLE_SUBMITTER_LABEL} Role",
            "done": True,
            "current": False,
            "kind": "ok",
        },
        {
            "label": approval_svc.PENDING_STATUS_LABEL,
            "hint": approval_svc.APPROVAL_REQUEST_CREATED,
            "done": pending_done,
            "current": status == approval_svc.STATUS_PENDING,
            "kind": "pending" if status == approval_svc.STATUS_PENDING else "ok",
        },
        {
            "label": final_label,
            "hint": f"{approval_svc.ROLE_REVIEWER_LABEL} review",
            "done": final_done,
            "current": final_done,
            "kind": final_kind,
        },
    ]


def _parse_page(request: Request) -> int:
    raw = request.query_params.get("page") or "1"
    try:
        return min(max(1, int(raw)), approval_svc.MAX_LIST_PAGE)
    except ValueError:
        return 1


def _list_page(
    request: Request,
    db: Session,
    user,
    *,
    title: str,
    mine_only: bool,
    status: str | None,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
):
    page = _parse_page(request)
    # Unknown status must not 500 the page (validate like the JSON API).
    if status and status not in approval_svc.STATUSES:
        return render(
            request,
            "approvals/list.html",
            {
                "user": user,
                "title": title,
                "items": [],
                "total": 0,
                "page": 1,
                "page_size": PAGE_SIZE,
                "has_prev": False,
                "has_next": False,
                "status": status,
                "status_filters": STATUS_FILTERS,
                "mine_only": mine_only,
                "notice": notice,
                "error": "Unknown status filter",
                "pending_label": approval_svc.PENDING_STATUS_LABEL,
                "approve_label": approval_svc.APPROVE_LABEL,
                "reject_label": approval_svc.REJECT_LABEL,
                "submitter_role": approval_svc.ROLE_SUBMITTER_LABEL,
                "reviewer_role": approval_svc.ROLE_REVIEWER_LABEL,
                "list_base": "/my-requests" if mine_only else "/approvals",
            },
            status_code=400,
        )
    try:
        # Count first so an out-of-range page is clamped before the data query.
        _, total = approval_svc.list_requests(
            db, user, status=status or None, mine_only=mine_only, page=1, page_size=PAGE_SIZE
        )
        page_count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE) if total else 1
        page = min(page, page_count)
        rows, total = approval_svc.list_requests(
            db, user, status=status or None, mine_only=mine_only, page=page, page_size=PAGE_SIZE
        )
    except ServiceError as exc:
        return render(
            request,
            "approvals/list.html",
            {
                "user": user,
                "title": title,
                "items": [],
                "total": 0,
                "page": page,
                "page_size": PAGE_SIZE,
                "has_prev": False,
                "has_next": False,
                "status": status or "",
                "status_filters": STATUS_FILTERS,
                "mine_only": mine_only,
                "notice": notice,
                "error": exc.message,
                "pending_label": approval_svc.PENDING_STATUS_LABEL,
                "approve_label": approval_svc.APPROVE_LABEL,
                "reject_label": approval_svc.REJECT_LABEL,
                "submitter_role": approval_svc.ROLE_SUBMITTER_LABEL,
                "reviewer_role": approval_svc.ROLE_REVIEWER_LABEL,
                "list_base": "/my-requests" if mine_only else "/approvals",
            },
            status_code=exc.status_code,
        )
    publics = approval_svc.requests_to_public(db, rows, viewer=user)
    items = []
    for public in publics:
        public["status_label"] = _status_label(str(public["status"]))
        public["action_label"] = _action_label(str(public["action"]))
        items.append(public)
    page_count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE) if total else 1
    return render(
        request,
        "approvals/list.html",
        {
            "user": user,
            "title": title,
            "items": items,
            "total": total,
            "page": page,
            "page_size": PAGE_SIZE,
            "has_prev": page > 1,
            "has_next": page * PAGE_SIZE < total,
            "status": status or "",
            "status_filters": STATUS_FILTERS,
            "mine_only": mine_only,
            "notice": notice,
            "error": error,
            "pending_label": approval_svc.PENDING_STATUS_LABEL,
            "approve_label": approval_svc.APPROVE_LABEL,
            "reject_label": approval_svc.REJECT_LABEL,
            "submitter_role": approval_svc.ROLE_SUBMITTER_LABEL,
            "reviewer_role": approval_svc.ROLE_REVIEWER_LABEL,
            "list_base": "/my-requests" if mine_only else "/approvals",
        },
        status_code=status_code,
    )


@router.get("/my-requests")
def my_requests(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    status = request.query_params.get("status") or ""
    notice = None
    error = None
    if request.query_params.get("submitted") == "1":
        notice = approval_svc.SUBMITTED_MESSAGE
    elif request.query_params.get("cancelled") == "1":
        notice = "Request cancelled."
    elif request.query_params.get("error") == "cancel":
        error = "That request could not be cancelled."
    return _list_page(
        request,
        db,
        user,
        title="My requests",
        mine_only=True,
        status=status,
        notice=notice,
        error=error,
    )


@router.get("/approvals")
def approvals_list(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_approve_voter_changes(user):
        return _forbidden(
            request,
            user,
            f"Only a {approval_svc.ROLE_REVIEWER_LABEL} can open Approvals.",
        )
    status = request.query_params.get("status")
    if status is None:
        status = approval_svc.STATUS_PENDING
    notice = None
    error = None
    done = request.query_params.get("done")
    if done == "approved":
        notice = "Approved. Changes were committed to the main voter database."
    elif done == "rejected":
        notice = "Rejected. Proposed changes were discarded."
    elif request.query_params.get("error") == "cancel":
        error = "That request could not be cancelled."
    return _list_page(
        request,
        db,
        user,
        title="Approvals",
        mine_only=False,
        status=status,
        notice=notice,
        error=error,
    )


def _detail_context(db: Session, row, user, *, error: str | None = None, conflicts=None):
    public = approval_svc.request_to_public(db, row, viewer=user)
    public["status_label"] = _status_label(row.status)
    public["action_label"] = _action_label(row.action)
    diffs = []
    for item in public.get("diffs") or []:
        diffs.append(
            {
                **item,
                "old_display": approval_svc.display_value(item["field"], item.get("old")),
                "new_display": approval_svc.display_value(item["field"], item.get("new")),
            }
        )
    return {
        "row": public,
        "diffs": diffs,
        "steps": _steps(row.status),
        "error": error,
        "conflicts": conflicts or [],
        "pending_label": approval_svc.PENDING_STATUS_LABEL,
        "approve_label": approval_svc.APPROVE_LABEL,
        "reject_label": approval_svc.REJECT_LABEL,
        "submitter_role": approval_svc.ROLE_SUBMITTER_LABEL,
        "reviewer_role": approval_svc.ROLE_REVIEWER_LABEL,
        "approval_created": approval_svc.APPROVAL_REQUEST_CREATED,
    }


@router.get("/approvals/{request_id}")
def approval_detail(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    try:
        row = approval_svc.get_request(db, request_id)
        approval_svc.ensure_can_view(row, user)
    except ServiceError as exc:
        if exc.status_code == 404:
            return render(request, "404.html", {"user": user}, status_code=404)
        return _forbidden(request, user, exc.message)
    # Users land on my-requests URLs; reviewers on /approvals.
    if needs_voter_approval(user) and not can_approve_voter_changes(user):
        return RedirectResponse(f"/my-requests/{request_id}", status_code=303)
    ctx = _detail_context(db, row, user)
    ctx["user"] = user
    ctx["can_review"] = can_approve_voter_changes(user) and row.status == approval_svc.STATUS_PENDING
    ctx["can_cancel"] = (
        row.status == approval_svc.STATUS_PENDING
        and (row.submitted_by == user.id or can_approve_voter_changes(user))
    )
    ctx["list_href"] = "/approvals"
    ctx.setdefault("reject_note", "")
    return render(request, "approvals/detail.html", ctx)


@router.get("/my-requests/{request_id}")
def my_request_detail(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    try:
        row = approval_svc.get_request(db, request_id)
        approval_svc.ensure_can_view(row, user)
    except ServiceError as exc:
        if exc.status_code == 404:
            return render(request, "404.html", {"user": user}, status_code=404)
        return _forbidden(request, user, exc.message)
    if can_approve_voter_changes(user) and row.submitted_by != user.id:
        return RedirectResponse(f"/approvals/{request_id}", status_code=303)
    ctx = _detail_context(db, row, user)
    ctx["user"] = user
    ctx["can_review"] = False
    ctx["can_cancel"] = row.status == approval_svc.STATUS_PENDING and row.submitted_by == user.id
    ctx["list_href"] = "/my-requests"
    ctx.setdefault("reject_note", "")
    return render(request, "approvals/detail.html", ctx)


@router.post("/approvals/{request_id}/approve")
async def approve_submit(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_approve_voter_changes(user):
        return _forbidden(
            request,
            user,
            f"Only a {approval_svc.ROLE_REVIEWER_LABEL} can Approve.",
        )
    try:
        approval_svc.approve_request(db, request_id, user, source_for(user))
    except ServiceError as exc:
        row = approval_svc.get_request(db, request_id)
        conflicts = []
        if exc.field == "stale":
            voter = (
                db.get(Voter, normalize_voter_id(row.voter_id)) if row.voter_id else None
            )
            conflicts = approval_svc.conflict_payload(row, voter)["conflicts"]
        ctx = _detail_context(db, row, user, error=exc.message, conflicts=conflicts)
        ctx["user"] = user
        ctx["can_review"] = row.status == approval_svc.STATUS_PENDING
        ctx["can_cancel"] = row.status == approval_svc.STATUS_PENDING
        ctx["list_href"] = "/approvals"
        return render(request, "approvals/detail.html", ctx, status_code=exc.status_code)
    return RedirectResponse("/approvals?done=approved", status_code=303)


@router.post("/approvals/{request_id}/reject")
async def reject_submit(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_approve_voter_changes(user):
        return _forbidden(
            request,
            user,
            f"Only a {approval_svc.ROLE_REVIEWER_LABEL} can Reject.",
        )
    form = await request.form()
    reason = str(form.get("review_note") or "")
    try:
        # Same length/required rules as the JSON API (normalize_review_note).
        approval_svc.reject_request(db, request_id, user, reason)
    except ServiceError as exc:
        row = approval_svc.get_request(db, request_id)
        ctx = _detail_context(db, row, user, error=exc.message)
        ctx["user"] = user
        ctx["can_review"] = row.status == approval_svc.STATUS_PENDING
        ctx["can_cancel"] = row.status == approval_svc.STATUS_PENDING
        ctx["list_href"] = "/approvals"
        ctx["reject_note"] = reason
        return render(request, "approvals/detail.html", ctx, status_code=exc.status_code)
    return RedirectResponse("/approvals?done=rejected", status_code=303)


@router.post("/my-requests/{request_id}/cancel")
@router.post("/approvals/{request_id}/cancel")
async def cancel_submit(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    try:
        approval_svc.cancel_request(db, request_id, user)
    except ServiceError as exc:
        # Never render payload/diff on cancel errors (authz leak + decided-request PII).
        if exc.status_code == 404:
            return render(request, "404.html", {"user": user}, status_code=404)
        if exc.status_code == 403:
            return _forbidden(request, user, exc.message)
        # Owner of a decided request (or race): flash a generic message, no detail body.
        list_href = "/approvals" if "/approvals" in request.url.path else "/my-requests"
        return RedirectResponse(f"{list_href}?error=cancel", status_code=303)
    if can_approve_voter_changes(user) and "/approvals" in request.url.path:
        return RedirectResponse("/approvals?status=cancelled", status_code=303)
    return RedirectResponse("/my-requests?cancelled=1", status_code=303)
