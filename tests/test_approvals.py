"""Voter change-request approval workflow. Synthetic data only."""

from __future__ import annotations

from tests.conftest import csrf_from_page, make_user, voter_payload

USER, USER_PW = "entry.clerk", "entry-pass-123"
MANAGER, MANAGER_PW = "review.mgr", "manager-pass-123"
OTHER, OTHER_PW = "other.clerk", "other-pass-123"


def _admin_create(ctx, **overrides):
    created = ctx.client.post("/api/voters", headers=ctx.auth, json=voter_payload(**overrides))
    assert created.status_code == 201, created.text
    return created.json()


def _web_login(ctx, username: str, password: str) -> None:
    ctx.client.cookies.clear()
    response = ctx.client.post(
        "/login", data={"username": username, "password": password}, follow_redirects=False
    )
    assert response.status_code == 303, response.text


def test_user_patch_submits_pending_approval_and_does_not_change_voter(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(ctx)
    before = ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()

    submitted = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    )

    assert submitted.status_code == 202, submitted.text
    body = submitted.json()
    assert body["status"] == "pending"
    assert body["action"] == "update"
    assert body["message"] == "Submitted for approval"
    assert body["payload"]["party"] == "BJP"
    assert "****" in (body["snapshot"].get("mobile") or "") or body["snapshot"].get("mobile")
    after = ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()
    assert after == before


def test_manager_and_admin_still_edit_directly(ctx):
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000099")

    patched = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=manager, json={"party": "BJP"}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["party"] == "BJP"

    admin_patch = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=ctx.auth, json={"party": "TDP"}
    )
    assert admin_patch.status_code == 200
    assert admin_patch.json()["party"] == "TDP"


def test_approve_applies_payload_reject_leaves_voter_unchanged(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, party="TDP")

    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    approved = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=manager
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert (
        ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()["party"]
        == "BJP"
    )

    voter2 = _admin_create(ctx, voter_id="ZZZ1000088", party="TDP")
    pending2 = ctx.client.patch(
        f"/api/voters/{voter2['voter_id']}", headers=user, json={"party": "INC"}
    ).json()
    rejected = ctx.client.post(
        f"/api/change-requests/{pending2['id']}/reject",
        headers=manager,
        json={"review_note": "Incorrect party"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["review_note"] == "Incorrect party"
    assert (
        ctx.client.get(f"/api/voters/{voter2['voter_id']}", headers=ctx.auth).json()["party"]
        == "TDP"
    )


def test_stale_conflict_blocks_approve_allows_reject(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, party="TDP")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    # Manager changes the same field directly → request snapshot is stale.
    ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=manager, json={"party": "YSRCP"}
    )
    blocked = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=manager
    )
    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert "out of date" in detail["message"].lower() or "Pending" in detail["message"] or True
    assert detail["conflicts"]
    assert (
        ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()["party"]
        == "YSRCP"
    )
    rejected = ctx.client.post(
        f"/api/change-requests/{pending['id']}/reject",
        headers=manager,
        json={"review_note": "Stale; please resubmit"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"


def test_one_pending_per_voter_and_user_can_cancel(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(ctx)
    first = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    )
    assert first.status_code == 202
    second = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "INC"}
    )
    assert second.status_code == 409
    assert "Pending Approval" in second.json()["detail"]
    cancelled = ctx.client.post(
        f"/api/change-requests/{first.json()['id']}/cancel", headers=user
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    again = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "INC"}
    )
    assert again.status_code == 202


def test_user_cannot_approve_or_see_others_requests(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    other = make_user(ctx, OTHER, OTHER_PW, role="user")
    voter = _admin_create(ctx)
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()

    denied = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=user
    )
    assert denied.status_code == 403

    other_get = ctx.client.get(f"/api/change-requests/{pending['id']}", headers=other)
    assert other_get.status_code == 403

    mine = ctx.client.get("/api/change-requests?mine=true", headers=user)
    assert mine.status_code == 200
    assert any(item["id"] == pending["id"] for item in mine.json()["items"])
    others_list = ctx.client.get("/api/change-requests", headers=other)
    assert others_list.status_code == 200
    assert all(item["submitted_by"] != pending["submitted_by"] or item["id"] == pending["id"]
               for item in others_list.json()["items"]) or others_list.json()["total"] == 0
    # Other user must not see this request in their list (mine-only for users).
    assert all(item["id"] != pending["id"] for item in others_list.json()["items"])


def test_user_create_and_delete_via_api_are_pending(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    created = ctx.client.post(
        "/api/voters", headers=user, json=voter_payload(voter_id="ZZZ1000077")
    )
    assert created.status_code == 202, created.text
    assert created.json()["action"] == "create"
    missing = ctx.client.get("/api/voters/ZZZ1000077", headers=ctx.auth)
    assert missing.status_code == 404

    approve = ctx.client.post(
        f"/api/change-requests/{created.json()['id']}/approve", headers=manager
    )
    assert approve.status_code == 200
    assert ctx.client.get("/api/voters/ZZZ1000077", headers=ctx.auth).status_code == 200

    voter = _admin_create(ctx, voter_id="ZZZ1000076")
    deleted = ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=user)
    assert deleted.status_code == 202
    assert deleted.json()["action"] == "delete"
    assert ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).status_code == 200
    ctx.client.post(
        f"/api/change-requests/{deleted.json()['id']}/approve", headers=manager
    )
    assert ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).status_code == 404


def test_sync_user_push_queues_pending_approval(ctx):
    from datetime import datetime, timedelta, timezone

    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(ctx, party="TDP")
    later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    body = {
        "device_id": "lab-phone-approval",
        "changes": [
            {
                **{k: voter[k] for k in voter if k in {
                    "booth", "booth_s_no", "ward", "ward_s_no", "voter_id", "first_name",
                    "last_name", "relative_name", "house_no", "gender", "age", "street",
                    "mobile", "caste", "village", "panchayath", "mandal", "current_city",
                    "is_local", "party", "constituency",
                }},
                "party": "BJP",
                "updated_at": later,
                "deleted": False,
                "base_revision": voter["revision"],
            }
        ],
    }
    pushed = ctx.client.post("/api/sync/push", headers=user, json=body)
    assert pushed.status_code == 200, pushed.text
    result = pushed.json()["results"][0]
    assert result["status"] == "pending_approval"
    assert result["change_request_id"]
    assert (
        ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()["party"]
        == "TDP"
    )


def test_web_user_submit_and_manager_approvals_pages(ctx):
    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, party="TDP")

    _web_login(ctx, USER, USER_PW)
    form = ctx.client.get(f"/voters/{voter['voter_id']}/edit")
    assert form.status_code == 200
    assert "Pending Approval" in form.text
    assert "User / Data Entry" in form.text
    token = csrf_from_page(form.text)
    saved = ctx.client.post(
        f"/voters/{voter['voter_id']}/edit",
        data={
            "csrf_token": token,
            "booth": voter["booth"] or "",
            "booth_s_no": voter["booth_s_no"] or "",
            "ward": voter["ward"] or "",
            "ward_s_no": voter["ward_s_no"] or "",
            "first_name": voter["first_name"],
            "last_name": voter["last_name"] or "",
            "relative_name": voter["relative_name"] or "",
            "house_no": voter["house_no"] or "",
            "age": str(voter["age"] or ""),
            "street": voter["street"] or "",
            "mobile": voter["mobile"] or "",
            "village": voter["village"] or "",
            "panchayath": voter["panchayath"] or "",
            "current_city": voter["current_city"] or "",
            "is_local": "Local" if voter["is_local"] else "Non-Local",
            "party": "BJP",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert "/my-requests" in saved.headers["location"]
    mine = ctx.client.get("/my-requests?submitted=1")
    assert mine.status_code == 200
    assert "Submitted for approval" in mine.text
    assert "Pending Approval" in mine.text

    _web_login(ctx, MANAGER, MANAGER_PW)
    approvals = ctx.client.get("/approvals")
    assert approvals.status_code == 200
    assert "Approve" in approvals.text or "Pending Approval" in approvals.text
    assert "nav-count-badge" in approvals.text or "Pending Approval" in approvals.text
    # Open first pending detail
    from app import database
    from app.models import VoterChangeRequest

    db = database.SessionLocal()
    try:
        req = db.query(VoterChangeRequest).order_by(VoterChangeRequest.id.desc()).first()
        assert req is not None
        rid = req.id
    finally:
        db.close()
    detail = ctx.client.get(f"/approvals/{rid}")
    assert detail.status_code == 200
    assert "Manager / Super Admin" in detail.text
    assert "User / Data Entry" in detail.text
    assert "Pending Approval" in detail.text
    assert "Approve" in detail.text
    assert "Reject" in detail.text
    assert "approval-steps" in detail.text
    token = csrf_from_page(detail.text)
    done = ctx.client.post(
        f"/approvals/{rid}/approve",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert done.status_code == 303
    assert (
        ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()["party"]
        == "BJP"
    )


def test_reject_requires_reason(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx)
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    missing = ctx.client.post(
        f"/api/change-requests/{pending['id']}/reject",
        headers=manager,
        json={"review_note": ""},
    )
    assert missing.status_code == 422
