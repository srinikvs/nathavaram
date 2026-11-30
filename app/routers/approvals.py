"""JSON API for voter change requests (user submit list/cancel; manager/admin review)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import require_manager, require_user, source_for
from app.errors import ServiceError
from app.models import User
from app.permissions import can_approve_voter_changes
from app.schemas import ChangeRequestPage, ChangeRequestPublic, ChangeRequestReject
from app.services import approvals as approval_svc

router = APIRouter(prefix="/api/change-requests", tags=["change-requests"])


def _public(
    db: Session, row, user: User, *, message: str | None = None
) -> ChangeRequestPublic:
    data = approval_svc.request_to_public(db, row, viewer=user)
    if message:
        data["message"] = message
    return ChangeRequestPublic.model_validate(data)


@router.get("", response_model=ChangeRequestPage)
def list_change_requests(
    status: str | None = Query(default=None),
    mine: bool = Query(default=False),
    page: int = Query(default=1, ge=1, le=approval_svc.MAX_LIST_PAGE),
    page_size: int = Query(default=50, ge=1, le=100),
    ids: list[int] | None = Query(
        default=None,
        max_length=100,
        description="Optional change-request ids to fetch (Android pending refresh). Max 100.",
    ),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
) -> ChangeRequestPage:
    """Managers/admins see all (filterable). Users always see only their own.

    Pass ``ids`` to fetch status for specific request ids the client already holds
    (avoids paging past the newest 100).
    """
    mine_only = mine or not can_approve_voter_changes(user)
    try:
        rows, total, page = approval_svc.list_requests(
            db,
            user,
            status=status,
            mine_only=mine_only,
            page=page,
            page_size=page_size,
            ids=ids,
        )
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    items = [
        ChangeRequestPublic.model_validate(item)
        for item in approval_svc.requests_to_public(db, rows, viewer=user)
    ]
    return ChangeRequestPage(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/pending-count")
def pending_change_count(
    db: Session = Depends(get_db),
    _: User = Depends(require_manager),
) -> dict:
    return {"count": approval_svc.pending_count(db)}


@router.get("/{request_id}", response_model=ChangeRequestPublic)
def get_change_request(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
) -> ChangeRequestPublic:
    try:
        row = approval_svc.get_request(db, request_id)
        approval_svc.ensure_can_view(row, user)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return _public(db, row, user)


@router.post("/{request_id}/cancel", response_model=ChangeRequestPublic)
def cancel_change_request(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
) -> ChangeRequestPublic:
    try:
        row = approval_svc.cancel_request(db, request_id, user)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return _public(db, row, user, message="Request cancelled")


@router.post("/{request_id}/approve", response_model=ChangeRequestPublic)
def approve_change_request(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_manager),
) -> ChangeRequestPublic:
    try:
        row = approval_svc.approve_request(db, request_id, user, source_for(user))
    except ServiceError as exc:
        detail: object = exc.message
        if exc.field == "stale":
            from app.models import Voter
            from app.services.voters import normalize_voter_id

            pending = approval_svc.get_request(db, request_id)
            voter = (
                db.get(Voter, normalize_voter_id(pending.voter_id))
                if pending.voter_id
                else None
            )
            detail = approval_svc.conflict_payload(pending, voter)
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc
    return _public(db, row, user, message="Approved")


@router.post("/{request_id}/reject", response_model=ChangeRequestPublic)
def reject_change_request(
    request_id: int,
    body: ChangeRequestReject,
    db: Session = Depends(get_db),
    user: User = Depends(require_manager),
) -> ChangeRequestPublic:
    try:
        row = approval_svc.reject_request(db, request_id, user, body.review_note)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return _public(db, row, user, message="Rejected")
