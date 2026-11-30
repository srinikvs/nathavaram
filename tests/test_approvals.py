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

    assert submitted.status_code == 200, submitted.text
    body = submitted.json()
    assert body["status"] == "pending_approval"
    assert body["action"] == "update"
    assert body["message"] == "Submitted for approval"
    assert body["payload"]["party"] == "BJP"
    # Exact last-4 mask of the fixture mobile 9000000021.
    assert body["snapshot"]["mobile"] == "******0021"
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
    assert "out of date" in detail["message"].lower()
    assert detail["conflicts"]
    assert any(c["field"] == "party" for c in detail["conflicts"])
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
    assert first.status_code == 200
    assert first.json()["status"] == "pending_approval"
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
    assert again.status_code == 200
    assert again.json()["status"] == "pending_approval"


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
    assert others_list.json()["total"] == 0
    assert others_list.json()["items"] == []


def test_user_create_and_delete_via_api_are_pending(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    created = ctx.client.post(
        "/api/voters", headers=user, json=voter_payload(voter_id="ZZZ1000077")
    )
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "pending_approval"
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
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "pending_approval"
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
    assert "Pending Approval" in approvals.text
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
    assert f'href="/approvals/{rid}"' in approvals.text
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


def test_stale_conflict_masks_mobile_in_409(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    full_mobile = "9000000099"
    voter = _admin_create(ctx, mobile=full_mobile, party="TDP")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}",
        headers=user,
        json={"mobile": "9000000088", "party": "BJP"},
    ).json()
    ctx.client.patch(
        f"/api/voters/{voter['voter_id']}",
        headers=manager,
        json={"mobile": "9000000077", "party": "YSRCP"},
    )
    blocked = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=manager
    )
    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    blob = str(detail)
    assert full_mobile not in blob
    assert "9000000088" not in blob
    assert "9000000077" not in blob
    assert any("****" in str(c.get("current", "")) or "****" in str(c.get("snapshot", ""))
               for c in detail["conflicts"])


def test_approve_create_blocked_when_voter_id_already_exists(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    created = ctx.client.post(
        "/api/voters", headers=user, json=voter_payload(voter_id="ZZZ1000055")
    )
    assert created.status_code == 200
    request_id = created.json()["id"]
    # Manager creates the same id before the pending create is approved.
    assert (
        ctx.client.post(
            "/api/voters", headers=manager, json=voter_payload(voter_id="ZZZ1000055")
        ).status_code
        == 201
    )
    blocked = ctx.client.post(f"/api/change-requests/{request_id}/approve", headers=manager)
    assert blocked.status_code == 409, blocked.text
    assert "out of date" in blocked.json()["detail"]["message"].lower()
    # Soft-delete does not make create-approve safe either (would resurrect/overwrite).
    soft = ctx.client.delete("/api/voters/ZZZ1000055", headers=manager)
    assert soft.status_code == 200
    still_blocked = ctx.client.post(
        f"/api/change-requests/{request_id}/approve", headers=manager
    )
    assert still_blocked.status_code == 409
    rejected = ctx.client.post(
        f"/api/change-requests/{request_id}/reject",
        headers=manager,
        json={"review_note": "VoterId already taken"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"

    # Hard-deleted id: a new User create may still be approved as a brand-new record.
    ctx.client.post("/api/voters/ZZZ1000055/hard-delete", headers=manager)
    recreating = ctx.client.post(
        "/api/voters", headers=user, json=voter_payload(voter_id="ZZZ1000055", first_name="Fresh")
    )
    assert recreating.status_code == 200, recreating.text
    approved = ctx.client.post(
        f"/api/change-requests/{recreating.json()['id']}/approve", headers=manager
    )
    assert approved.status_code == 200, approved.text
    body = ctx.client.get("/api/voters/ZZZ1000055", headers=ctx.auth).json()
    assert body["first_name"] == "Fresh"
    assert body["hard_deleted_at"] is None and body["deleted_at"] is None


def test_hard_delete_scrubs_change_request_pii(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000066", mobile="9000000066", first_name="Scrubme")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}",
        headers=user,
        json={"party": "BJP", "mobile": "9000000067"},
    ).json()
    request_id = pending["id"]
    # Soft-delete then hard-delete as manager.
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200
    hard = ctx.client.post(
        f"/api/voters/{voter['voter_id']}/hard-delete", headers=manager
    )
    assert hard.status_code == 200, hard.text
    # Submitter can still see the audit row; hard-delete scrubs PII and cancels pending.
    viewed = ctx.client.get(f"/api/change-requests/{request_id}", headers=user)
    assert viewed.status_code == 200, viewed.text
    body = viewed.json()
    assert body["id"] == request_id
    assert body["status"] == "cancelled"
    assert body["payload"].get("_scrubbed") is True or body["payload"].get("note") == "voter hard-deleted"
    assert "Scrubme" not in str(body["payload"]) and "Scrubme" not in str(body["snapshot"])
    assert "9000000066" not in str(body) and "9000000067" not in str(body)


def test_hard_delete_cancelled_request_shows_system_reviewer(ctx):
    """Hard-delete cancel records System as reviewer — never the acting user's raw id in the UI."""
    from app.services.approvals import SYSTEM_REVIEWER_ID

    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000166", mobile="9000000166", first_name="SysRev")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}",
        headers=user,
        json={"party": "BJP"},
    ).json()
    request_id = pending["id"]
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200
    assert (
        ctx.client.post(f"/api/voters/{voter['voter_id']}/hard-delete", headers=manager).status_code
        == 200
    )
    viewed = ctx.client.get(f"/api/change-requests/{request_id}", headers=user)
    assert viewed.status_code == 200, viewed.text
    body = viewed.json()
    assert body["status"] == "cancelled"
    assert body["reviewed_by"] == SYSTEM_REVIEWER_ID
    assert body["reviewed_by_username"] == "System"
    _web_login(ctx, USER, USER_PW)
    page = ctx.client.get(f"/my-requests/{request_id}")
    assert page.status_code == 200, page.text
    assert 'Reviewed by <span translate="no">System</span>' in page.text
    assert MANAGER not in page.text


def test_concurrent_review_second_decision_gets_409(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    other_mgr = make_user(ctx, "review.mgr2", "manager-pass-456", role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000065")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    first = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=manager
    )
    assert first.status_code == 200
    second = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=other_mgr
    )
    assert second.status_code == 409
    reject_after = ctx.client.post(
        f"/api/change-requests/{pending['id']}/reject",
        headers=other_mgr,
        json={"review_note": "Too late"},
    )
    assert reject_after.status_code == 409


def test_sync_batch_isolates_one_bad_change(ctx):
    from datetime import datetime, timedelta, timezone

    user = make_user(ctx, USER, USER_PW, role="user")
    good = _admin_create(ctx, voter_id="ZZZ1000061", party="TDP")
    later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    body = {
        "device_id": "lab-phone-batch",
        "changes": [
            {
                "voter_id": "!!",
                "first_name": "Bad",
                "updated_at": later,
                "created_at": later,
                "deleted": False,
            },
            {
                **{
                    k: good[k]
                    for k in good
                    if k
                    in {
                        "booth",
                        "booth_s_no",
                        "ward",
                        "ward_s_no",
                        "voter_id",
                        "first_name",
                        "last_name",
                        "relative_name",
                        "house_no",
                        "age",
                        "street",
                        "mobile",
                        "caste",
                        "village",
                        "panchayath",
                        "mandal",
                        "current_city",
                        "is_local",
                        "party",
                        "constituency",
                    }
                },
                "party": "BJP",
                "updated_at": later,
                "deleted": False,
                "base_revision": good["revision"],
            },
        ],
    }
    pushed = ctx.client.post("/api/sync/push", headers=user, json=body)
    assert pushed.status_code == 200, pushed.text
    results = pushed.json()["results"]
    assert len(results) == 2
    assert results[0]["status"] == "validation_error"
    assert results[1]["status"] == "pending_approval"
    assert results[1]["change_request_id"]


def test_web_reject_enforces_reason_length(ctx):
    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000062")
    _web_login(ctx, USER, USER_PW)
    form = ctx.client.get(f"/voters/{voter['voter_id']}/edit")
    token = csrf_from_page(form.text)
    ctx.client.post(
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
    from app import database
    from app.models import VoterChangeRequest

    db = database.SessionLocal()
    try:
        req = db.query(VoterChangeRequest).order_by(VoterChangeRequest.id.desc()).first()
        rid = req.id
    finally:
        db.close()

    _web_login(ctx, MANAGER, MANAGER_PW)
    detail = ctx.client.get(f"/approvals/{rid}")
    token = csrf_from_page(detail.text)
    too_long = ctx.client.post(
        f"/approvals/{rid}/reject",
        data={"csrf_token": token, "review_note": "x" * 2001},
        follow_redirects=False,
    )
    assert too_long.status_code == 400, too_long.text
    assert "2000" in too_long.text
    # Empty reason also refused.
    detail = ctx.client.get(f"/approvals/{rid}")
    token = csrf_from_page(detail.text)
    empty = ctx.client.post(
        f"/approvals/{rid}/reject",
        data={"csrf_token": token, "review_note": "   "},
        follow_redirects=False,
    )
    assert empty.status_code == 400, empty.text
    still = ctx.client.get(f"/api/change-requests/{rid}", headers=ctx.auth).json()
    assert still["status"] == "pending"


def test_soft_deleted_voter_redacts_pii_for_submitter(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000070", first_name="HideMe", mobile="9000000070")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert (
        ctx.client.post(
            f"/api/change-requests/{pending['id']}/reject",
            headers=manager,
            json={"review_note": "Called HideMe at 9000000070"},
        ).status_code
        == 200
    )
    # Soft-delete after reject so the submitter sees a redacted decided request.
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200
    viewed = ctx.client.get(f"/api/change-requests/{pending['id']}", headers=user)
    assert viewed.status_code == 200, viewed.text
    body = viewed.json()
    assert body["redacted"] is True
    assert body["voter_id"] == "ZZZ1000070"
    assert body["status"] == "rejected"
    assert body["payload"] == {}
    assert body["snapshot"] == {}
    assert body["diffs"] == []
    assert body["review_note"] is None
    assert "HideMe" not in viewed.text
    assert "9000000070" not in viewed.text
    assert "Called" not in viewed.text
    _web_login(ctx, USER, USER_PW)
    page = ctx.client.get(f"/my-requests/{pending['id']}")
    assert page.status_code == 200
    assert "deleted" in page.text.lower()
    assert "HideMe" not in page.text
    assert "Called" not in page.text


def test_approve_scrubbed_request_returns_410(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000071")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200
    hard = ctx.client.post(f"/api/voters/{voter['voter_id']}/hard-delete", headers=manager)
    assert hard.status_code == 200, hard.text
    blocked = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=manager
    )
    assert blocked.status_code == 410, blocked.text
    assert "scrubbed" in blocked.json()["detail"].lower()
    # Pending was cancelled by scrub.
    got = ctx.client.get(f"/api/change-requests/{pending['id']}", headers=manager).json()
    assert got["status"] == "cancelled"
    assert got["payload"].get("_scrubbed") is True


def test_sync_pending_exists_keeps_batch_going(ctx):
    from datetime import datetime, timedelta, timezone

    from app.constants import DATA_FIELDS

    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(ctx, voter_id="ZZZ1000072", party="TDP")
    other = _admin_create(ctx, voter_id="ZZZ1000075", party="TDP", first_name="Other")
    first = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    )
    assert first.status_code == 200
    later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()

    def _change(row, **overrides):
        payload = {k: row[k] for k in DATA_FIELDS}
        payload.update(overrides)
        payload["updated_at"] = later
        payload["deleted"] = False
        payload["base_revision"] = row["revision"]
        return payload

    body = {
        "device_id": "lab-phone-pending-exists",
        "changes": [
            _change(voter, party="INC"),
            _change(other, party="BJP"),
        ],
    }
    pushed = ctx.client.post("/api/sync/push", headers=user, json=body)
    assert pushed.status_code == 200, pushed.text
    results = {r["voter_id"]: r for r in pushed.json()["results"]}
    assert results["ZZZ1000072"]["status"] == "pending_exists"
    assert results["ZZZ1000075"]["status"] == "pending_approval"
    # Pending voter unchanged; second voter's request queued without applying.
    assert ctx.client.get(f"/api/voters/ZZZ1000072", headers=ctx.auth).json()["party"] == "TDP"
    assert ctx.client.get(f"/api/voters/ZZZ1000075", headers=ctx.auth).json()["party"] == "TDP"


def test_web_unknown_status_filter_is_400_not_500(ctx):
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    _web_login(ctx, MANAGER, MANAGER_PW)
    bad = ctx.client.get("/approvals?status=bogus")
    assert bad.status_code == 400
    assert "Unknown status" in bad.text


def test_web_approvals_pagination_links(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    # Create more than one page of pending requests (page_size=50).
    for i in range(51):
        vid = f"ZZZ1001{i:03d}"
        _admin_create(ctx, voter_id=vid)
        assert (
            ctx.client.patch(
                f"/api/voters/{vid}", headers=user, json={"party": "BJP"}
            ).status_code
            == 200
        )
    _web_login(ctx, MANAGER, MANAGER_PW)
    page1 = ctx.client.get("/approvals?status=pending")
    assert page1.status_code == 200
    assert "Next" in page1.text
    page2 = ctx.client.get("/approvals?status=pending&page=2")
    assert page2.status_code == 200
    assert "Previous" in page2.text


def test_retention_scrubs_old_decided_payloads(ctx):
    from datetime import datetime, timedelta, timezone

    from app import database
    from app.models import VoterChangeRequest
    from app.services.approvals import scrub_expired_decided_requests
    from app.validation import dump_dt

    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000073", mobile="9000000073")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert (
        ctx.client.post(
            f"/api/change-requests/{pending['id']}/reject",
            headers=manager,
            json={"review_note": "No"},
        ).status_code
        == 200
    )
    db = database.SessionLocal()
    try:
        row = db.get(VoterChangeRequest, pending["id"])
        old = dump_dt(datetime.now(timezone.utc) - timedelta(days=200))
        row.reviewed_at = old
        row.submitted_at = old
        db.commit()
        count = scrub_expired_decided_requests(db, retention_days=180)
        assert count >= 1
        db.refresh(row)
        assert '"_scrubbed"' in row.payload_json
        assert "9000000073" not in row.payload_json
        assert "BJP" not in row.payload_json
        assert row.review_note is None
        # Active voter — voter_id stays readable (#74 M3).
        assert row.voter_id == "ZZZ1000073"
    finally:
        db.close()


def test_update_onto_soft_deleted_is_stale_409(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000074")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200
    blocked = ctx.client.post(
        f"/api/change-requests/{pending['id']}/approve", headers=manager
    )
    assert blocked.status_code == 409
    assert "conflicts" in blocked.json()["detail"]
    rejected = ctx.client.post(
        f"/api/change-requests/{pending['id']}/reject",
        headers=manager,
        json={"review_note": "Voter was deleted"},
    )
    assert rejected.status_code == 200


def test_sync_server_error_logs_have_no_pii(ctx):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    from sqlalchemy.exc import OperationalError

    from app.constants import DATA_FIELDS
    from app.services import sync as sync_svc

    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(
        ctx, voter_id="ZZZ1000080", first_name="SecretName", mobile="9000000080", caste="SecretCaste", party="TDP"
    )
    later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    change = {k: voter[k] for k in DATA_FIELDS}
    change.update({"party": "BJP", "updated_at": later, "deleted": False, "base_revision": voter["revision"]})

    def boom(db, ch, device_id, u):
        raise OperationalError(
            "SELECT … [parameters: ('SecretName', '9000000080', 'SecretCaste')]",
            {"mobile": "9000000080", "first_name": "SecretName", "voter_id": "ZZZ1000080"},
            Exception("db"),
        )

    captured: list[tuple[str, tuple]] = []

    def capture_error(msg, *args, **kwargs):
        captured.append((msg, args))

    with patch.object(sync_svc, "_apply_one", side_effect=boom):
        with patch.object(sync_svc.logger, "error", side_effect=capture_error):
            body = {"device_id": "lab-phone-server-error", "changes": [change]}
            pushed = ctx.client.post("/api/sync/push", headers=user, json=body)
    assert pushed.status_code == 200, pushed.text
    assert pushed.json()["results"][0]["status"] == "server_error"
    assert captured, "expected a sync server_error log entry"
    msg, args = captured[0]
    rendered = msg % args if args else msg
    assert "exc_type=%s" in msg and "correlation_id=%s" in msg and "operation=push_change" in msg
    assert args[0] == "OperationalError"
    assert isinstance(args[1], str) and len(args[1]) >= 16
    for needle in ("SecretName", "9000000080", "SecretCaste", "ZZZ1000080", "voter_key", "Traceback", "parameters"):
        assert needle not in rendered, needle
        assert all(needle not in str(a) for a in args), needle


def test_sync_race_integrity_error_returns_pending_exists(ctx):
    """Simulate the one-pending-per-voter race: ensure_no_pending is a no-op, unique index fires."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    from app.constants import DATA_FIELDS
    from app.services import approvals as approval_svc

    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(ctx, voter_id="ZZZ1000081", party="TDP")
    assert (
        ctx.client.patch(
            f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
        ).status_code
        == 200
    )
    later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    change = {k: voter[k] for k in DATA_FIELDS}
    change.update({"party": "INC", "updated_at": later, "deleted": False, "base_revision": voter["revision"]})
    with patch.object(approval_svc, "ensure_no_pending", return_value=None):
        pushed = ctx.client.post(
            "/api/sync/push",
            headers=user,
            json={"device_id": "lab-phone-race", "changes": [change]},
        )
    assert pushed.status_code == 200, pushed.text
    assert pushed.json()["results"][0]["status"] == "pending_exists"
    assert ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()["party"] == "TDP"


def test_change_requests_ids_filter(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    a = _admin_create(ctx, voter_id="ZZZ1000082")
    b = _admin_create(ctx, voter_id="ZZZ1000083")
    ra = ctx.client.patch(f"/api/voters/{a['voter_id']}", headers=user, json={"party": "BJP"}).json()
    rb = ctx.client.patch(f"/api/voters/{b['voter_id']}", headers=user, json={"party": "INC"}).json()
    filtered = ctx.client.get(
        f"/api/change-requests?mine=true&ids={ra['id']}&ids={rb['id']}",
        headers=user,
    )
    assert filtered.status_code == 200, filtered.text
    ids = {item["id"] for item in filtered.json()["items"]}
    assert ids == {ra["id"], rb["id"]}
    one = ctx.client.get(f"/api/change-requests?mine=true&ids={ra['id']}", headers=user)
    assert {item["id"] for item in one.json()["items"]} == {ra["id"]}


def test_sync_pending_create_collision_returns_pending_exists(ctx):
    """Second user create for a voter_id that only has a pending create → pending_exists.

    The blocking request id is omitted for the second user (not theirs).
    """
    from datetime import datetime, timezone

    from app.constants import DATA_FIELDS

    first = make_user(ctx, USER, USER_PW, role="user")
    second = make_user(ctx, OTHER, OTHER_PW, role="user")
    vid = "ZZZ1000091"
    payload = voter_payload(voter_id=vid, first_name="PendingCreate")
    created = ctx.client.post("/api/voters", headers=first, json=payload)
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "pending_approval"
    assert ctx.client.get(f"/api/voters/{vid}", headers=ctx.auth).status_code == 404

    later = datetime.now(timezone.utc).isoformat()
    change = {k: payload[k] for k in DATA_FIELDS if k in payload}
    change.update(
        {
            "voter_id": vid,
            "first_name": "SecondPhone",
            "updated_at": later,
            "created_at": later,
            "deleted": False,
            "base_revision": None,
        }
    )
    pushed = ctx.client.post(
        "/api/sync/push",
        headers=second,
        json={"device_id": "lab-phone-create-collision", "changes": [change]},
    )
    assert pushed.status_code == 200, pushed.text
    result = pushed.json()["results"][0]
    assert result["status"] == "pending_exists", result
    assert result["server_record"] is None
    assert result["change_request_id"] is None

    # Owner's own lost-ack style retry still gets their request id.
    owner_push = ctx.client.post(
        "/api/sync/push",
        headers=first,
        json={"device_id": "lab-phone-owner-retry", "changes": [change]},
    )
    assert owner_push.status_code == 200, owner_push.text
    owner_result = owner_push.json()["results"][0]
    assert owner_result["status"] == "pending_exists"
    assert owner_result["change_request_id"] == created.json()["id"]


def test_pending_exists_includes_blocking_request_id(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(ctx, voter_id="ZZZ1000092", party="TDP")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    from datetime import datetime, timedelta, timezone

    from app.constants import DATA_FIELDS

    later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    change = {k: voter[k] for k in DATA_FIELDS}
    change.update(
        {"party": "INC", "updated_at": later, "deleted": False, "base_revision": voter["revision"]}
    )
    pushed = ctx.client.post(
        "/api/sync/push",
        headers=user,
        json={"device_id": "lab-phone-lost-ack", "changes": [change]},
    )
    assert pushed.status_code == 200, pushed.text
    result = pushed.json()["results"][0]
    assert result["status"] == "pending_exists"
    assert result["change_request_id"] == pending["id"]


def test_change_requests_ids_over_100_is_422(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    ids = "&".join(f"ids={i}" for i in range(1, 102))
    response = ctx.client.get(f"/api/change-requests?mine=true&{ids}", headers=user)
    assert response.status_code == 422, response.text


def test_change_requests_huge_page_is_capped_not_500(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    # Above MAX_LIST_PAGE → FastAPI 422; web parser clamps so the page still renders.
    huge = ctx.client.get("/api/change-requests?mine=true&page=10001", headers=user)
    assert huge.status_code == 422
    _web_login(ctx, USER, USER_PW)
    web = ctx.client.get("/my-requests?page=10001")
    assert web.status_code == 200


def test_retention_scrubs_review_note(ctx):
    from datetime import datetime, timedelta, timezone

    from app import database
    from app.models import VoterChangeRequest
    from app.services.approvals import scrub_expired_decided_requests
    from app.validation import dump_dt

    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000084", mobile="9000000084")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert (
        ctx.client.post(
            f"/api/change-requests/{pending['id']}/reject",
            headers=manager,
            json={"review_note": "Called 9000000084 about SecretName"},
        ).status_code
        == 200
    )
    db = database.SessionLocal()
    try:
        row = db.get(VoterChangeRequest, pending["id"])
        old = dump_dt(datetime.now(timezone.utc) - timedelta(days=200))
        row.reviewed_at = old
        row.submitted_at = old
        db.commit()
        scrub_expired_decided_requests(db, retention_days=180)
        db.refresh(row)
        assert row.review_note is None
        assert '"_scrubbed"' in row.payload_json
    finally:
        db.close()


def test_cancel_by_other_user_never_exposes_payload(ctx):
    owner = make_user(ctx, USER, USER_PW, role="user")
    other = make_user(ctx, OTHER, OTHER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000090", first_name="SecretOwner", mobile="9000000090", party="TDP")
    submitted = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=owner, json={"party": "BJP"}
    )
    assert submitted.status_code == 200, submitted.text
    pending = submitted.json()
    rid = pending["id"]
    assert (
        ctx.client.post(
            f"/api/change-requests/{rid}/approve", headers=manager
        ).status_code
        == 200
    )
    # API: ownership checked before decided status.
    api = ctx.client.post(f"/api/change-requests/{rid}/cancel", headers=other)
    assert api.status_code == 403, api.text
    assert "SecretOwner" not in api.text and "BJP" not in api.text
    # Web: forbidden — never a detail page with diffs.
    _web_login(ctx, OTHER, OTHER_PW)
    token = csrf_from_page(ctx.client.get("/my-requests").text)
    web = ctx.client.post(
        f"/my-requests/{rid}/cancel",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert web.status_code == 403, web.text
    assert "SecretOwner" not in web.text and "diff-table" not in web.text


def test_cancel_decided_own_request_has_no_payload_body(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000091", first_name="KeepPrivate", party="TDP")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    rid = pending["id"]
    assert (
        ctx.client.post(
            f"/api/change-requests/{rid}/reject",
            headers=manager,
            json={"review_note": "Nope"},
        ).status_code
        == 200
    )
    api = ctx.client.post(f"/api/change-requests/{rid}/cancel", headers=user)
    assert api.status_code == 409, api.text
    assert "KeepPrivate" not in api.text and "payload" not in api.text.lower()
    _web_login(ctx, USER, USER_PW)
    token = csrf_from_page(ctx.client.get("/my-requests").text)
    web = ctx.client.post(
        f"/my-requests/{rid}/cancel",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert web.status_code == 303
    assert web.headers["location"].startswith("/my-requests")
    assert "KeepPrivate" not in web.text and "diff-table" not in web.text


def test_cancel_nonexistent_request_is_404(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    api = ctx.client.post("/api/change-requests/999999/cancel", headers=user)
    assert api.status_code == 404
    _web_login(ctx, USER, USER_PW)
    token = csrf_from_page(ctx.client.get("/my-requests").text)
    web = ctx.client.post(
        "/my-requests/999999/cancel",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert web.status_code == 404
    assert "diff-table" not in web.text


def test_web_approve_and_reject_unknown_id_are_404(ctx):
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    _web_login(ctx, MANAGER, MANAGER_PW)
    token = csrf_from_page(ctx.client.get("/approvals").text)
    approve = ctx.client.post(
        "/approvals/999999/approve",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert approve.status_code == 404
    assert "diff-table" not in approve.text
    token = csrf_from_page(ctx.client.get("/approvals").text)
    reject = ctx.client.post(
        "/approvals/999999/reject",
        data={"csrf_token": token, "review_note": "No such request"},
        follow_redirects=False,
    )
    assert reject.status_code == 404
    assert "diff-table" not in reject.text


def test_ids_filter_hides_other_users_requests_from_regular_user(ctx):
    user_a = make_user(ctx, USER, USER_PW, role="user")
    user_b = make_user(ctx, OTHER, OTHER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000171")
    pending_b = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user_b, json={"party": "BJP"}
    ).json()
    rid = pending_b["id"]
    # User A must not see user B's request by id.
    as_a = ctx.client.get(f"/api/change-requests?mine=true&ids={rid}", headers=user_a)
    assert as_a.status_code == 200, as_a.text
    assert as_a.json()["items"] == []
    assert as_a.json()["total"] == 0
    # Manager can fetch it.
    as_mgr = ctx.client.get(f"/api/change-requests?ids={rid}", headers=manager)
    assert as_mgr.status_code == 200, as_mgr.text
    assert len(as_mgr.json()["items"]) == 1
    assert as_mgr.json()["items"][0]["id"] == rid


def test_sync_unexpected_exception_isolates_one_item(ctx):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    from app.constants import DATA_FIELDS
    from app.services import sync as sync_svc

    # Manager path so successful items apply immediately.
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    a = _admin_create(ctx, voter_id="ZZZ1000092", party="TDP")
    b = _admin_create(ctx, voter_id="ZZZ1000093", party="TDP")
    later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()

    def _change(row, party):
        payload = {k: row[k] for k in DATA_FIELDS}
        payload.update(
            {
                "party": party,
                "updated_at": later,
                "deleted": False,
                "base_revision": row["revision"],
            }
        )
        return payload

    real = sync_svc._apply_one

    def sometimes_boom(db, change, device_id, u):
        if change.voter_id.upper() == "ZZZ1000092":
            raise ValueError("boom without db")
        return real(db, change, device_id, u)

    captured: list[tuple[str, tuple]] = []

    def capture_error(msg, *args, **kwargs):
        captured.append((msg, args))

    with patch.object(sync_svc, "_apply_one", side_effect=sometimes_boom):
        with patch.object(sync_svc.logger, "error", side_effect=capture_error):
            pushed = ctx.client.post(
                "/api/sync/push",
                headers=manager,
                json={
                    "device_id": "lab-phone-item-error",
                    "changes": [_change(a, "BJP"), _change(b, "INC")],
                },
            )
    assert pushed.status_code == 200, pushed.text
    results = {r["voter_id"]: r for r in pushed.json()["results"]}
    assert results["ZZZ1000092"]["status"] == "server_error"
    assert results["ZZZ1000093"]["status"] == "applied"
    assert ctx.client.get("/api/voters/ZZZ1000092", headers=ctx.auth).json()["party"] == "TDP"
    assert ctx.client.get("/api/voters/ZZZ1000093", headers=ctx.auth).json()["party"] == "INC"
    assert captured, "expected unexpected server_error log"
    msg, args = captured[0]
    rendered = msg % args if args else msg
    assert "operation=push_change_unexpected" in msg
    assert args[0] == "ValueError"
    for needle in ("ZZZ1000092", "boom without db", "Traceback"):
        assert needle not in rendered


def test_create_then_approve_then_soft_delete_redacts_for_submitter(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    created = ctx.client.post(
        "/api/voters",
        headers=user,
        json=voter_payload(voter_id="ZZZ1000094", first_name="CreatePii", mobile="9000000094"),
    )
    assert created.status_code == 200, created.text
    rid = created.json()["id"]
    assert (
        ctx.client.post(f"/api/change-requests/{rid}/approve", headers=manager).status_code == 200
    )
    assert ctx.client.delete("/api/voters/ZZZ1000094", headers=manager).status_code == 200
    viewed = ctx.client.get(f"/api/change-requests/{rid}", headers=user)
    assert viewed.status_code == 200, viewed.text
    body = viewed.json()
    assert body["redacted"] is True
    assert body["payload"] == {}
    assert body["snapshot"] == {}
    assert body["diffs"] == []
    assert "CreatePii" not in viewed.text
    assert "9000000094" not in viewed.text
    _web_login(ctx, USER, USER_PW)
    page = ctx.client.get(f"/my-requests/{rid}")
    assert page.status_code == 200
    assert "CreatePii" not in page.text


def test_partial_unique_index_matches_migration_0014():
    """Model index name, columns, uniqueness, and WHERE must match alembic 0014."""
    from pathlib import Path

    from sqlalchemy import Index

    from app.models import VoterChangeRequest

    model_idx = next(
        a
        for a in VoterChangeRequest.__table_args__
        if isinstance(a, Index) and a.name == "uq_voter_change_requests_pending_voter"
    )
    assert model_idx.unique is True
    assert [c.name for c in model_idx.columns] == ["voter_id"]
    sqlite_where = str(model_idx.dialect_options["sqlite"]["where"])
    pg_where = str(model_idx.dialect_options["postgresql"]["where"])
    predicate = "status = 'pending' AND voter_id IS NOT NULL"
    assert predicate in sqlite_where
    assert predicate in pg_where

    migration = Path("alembic/versions/0014_voter_change_requests.py").read_text()
    assert '"uq_voter_change_requests_pending_voter"' in migration
    assert '["voter_id"]' in migration
    assert predicate in migration
    assert "unique=True" in migration


def test_list_requests_clamps_out_of_range_page(ctx):
    """One query returns the last page when page is past the end (no empty clamp round-trip)."""
    from app import database
    from app.models import User
    from app.services import approvals as approval_svc

    user = make_user(ctx, USER, USER_PW, role="user")
    for i in range(3):
        vid = f"ZZZ1002{i:03d}"
        _admin_create(ctx, voter_id=vid)
        assert (
            ctx.client.patch(
                f"/api/voters/{vid}", headers=user, json={"party": "BJP"}
            ).status_code
            == 200
        )
    db = database.SessionLocal()
    try:
        submitter = db.query(User).filter(User.username == USER).one()
        rows, total, page = approval_svc.list_requests(
            db, submitter, mine_only=True, page=999, page_size=2
        )
        assert total == 3
        assert page == 2  # clamped
        assert len(rows) == 1  # last page
    finally:
        db.close()


def test_status_label_sanitizes_unknown_statuses():
    from app.services import approvals as approval_svc
    from app.web.approval_routes import _status_label

    assert _status_label(approval_svc.STATUS_PENDING) == approval_svc.PENDING_STATUS_LABEL
    assert _status_label(approval_svc.STATUS_APPROVED) == "Approved"
    assert _status_label("totally-weird") == "Unknown"


def test_run_retention_loop_calls_scrub_and_stops_on_cancel():
    """Drive the real ``run_retention_loop`` (startup + interval + stop) without fixed sleeps."""
    import asyncio

    from app.main import run_retention_loop

    calls: list[str] = []

    def scrub() -> None:
        calls.append("scrub")

    async def _poll_until(predicate, *, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not met before timeout")

    async def exercise():
        stop = asyncio.Event()
        task = asyncio.create_task(run_retention_loop(stop, scrub, interval=0.05))
        await _poll_until(lambda: len(calls) >= 2)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        n = len(calls)
        # Same event loop — after stop the task is done; no further scrubs.
        await asyncio.sleep(0.05)
        assert len(calls) == n

    asyncio.run(exercise())
    assert len(calls) >= 2


def test_lifespan_retention_startup_repeat_and_shutdown(monkeypatch, tmp_path):
    """TestClient lifespan uses real ``run_retention_loop``; poll until startup+interval."""
    import time
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    import app.main as main_mod
    from app.main import create_app

    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + (tmp_path / "retention.db").as_posix())
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-0123456789")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-pass-123")
    monkeypatch.setenv("BCRYPT_ROUNDS", "4")
    monkeypatch.setenv("APP_ENV", "test")

    calls: list[str] = []

    def counting_scrub(*_args, **_kwargs):
        calls.append("scrub")
        return 0

    def _poll_until(predicate, *, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError("condition not met before timeout")

    app = create_app()
    with patch.object(main_mod, "RETENTION_INTERVAL_SECONDS", 0.05):
        with patch(
            "app.services.approvals.scrub_expired_decided_requests",
            side_effect=counting_scrub,
        ):
            with TestClient(app):
                _poll_until(lambda: len(calls) >= 2)
            # Shutdown set retention_stop; further waiting must not scrub again.
            n = len(calls)
            time.sleep(0.12)
            assert len(calls) == n
    assert len(calls) >= 2, f"expected startup + interval scrub, got {len(calls)}"


def test_retention_hashes_voter_id_only_when_deleted(ctx):
    from datetime import datetime, timedelta, timezone

    from app import database
    from app.models import VoterChangeRequest
    from app.services.approvals import (
        HASHED_VOTER_ID_PREFIX,
        retention_hash_salt,
        scrub_expired_decided_requests,
    )
    from app.validation import dump_dt

    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000173", mobile="9000000173")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert (
        ctx.client.post(
            f"/api/change-requests/{pending['id']}/reject",
            headers=manager,
            json={"review_note": "No"},
        ).status_code
        == 200
    )
    # Soft-delete so retention may hash the EPIC (#74 M3).
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200
    db = database.SessionLocal()
    try:
        row = db.get(VoterChangeRequest, pending["id"])
        old = dump_dt(datetime.now(timezone.utc) - timedelta(days=200))
        row.reviewed_at = old
        row.submitted_at = old
        db.commit()
        scrub_expired_decided_requests(
            db, retention_days=180, hash_salt=retention_hash_salt("test-secret")
        )
        db.refresh(row)
        assert row.voter_id.startswith(HASHED_VOTER_ID_PREFIX)
        assert "ZZZ1000173" not in row.voter_id
        assert '"_scrubbed"' in row.payload_json
    finally:
        db.close()


def test_retention_keeps_readable_voter_id_for_active_voter(ctx):
    """Approved update on a still-active voter keeps a readable voter_id after scrub (#74 M3)."""
    from datetime import datetime, timedelta, timezone

    from app import database
    from app.models import VoterChangeRequest
    from app.services.approvals import (
        HASHED_VOTER_ID_PREFIX,
        retention_hash_salt,
        scrub_expired_decided_requests,
    )
    from app.validation import dump_dt

    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000182", party="TDP")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert (
        ctx.client.post(
            f"/api/change-requests/{pending['id']}/approve", headers=manager
        ).status_code
        == 200
    )
    db = database.SessionLocal()
    try:
        row = db.get(VoterChangeRequest, pending["id"])
        old = dump_dt(datetime.now(timezone.utc) - timedelta(days=200))
        row.reviewed_at = old
        row.submitted_at = old
        db.commit()
        scrub_expired_decided_requests(
            db, retention_days=180, hash_salt=retention_hash_salt("test-secret")
        )
        db.refresh(row)
        assert row.voter_id == "ZZZ1000182"
        assert not row.voter_id.startswith(HASHED_VOTER_ID_PREFIX)
        assert '"_scrubbed"' in row.payload_json
    finally:
        db.close()


def test_reject_bumps_voter_revision_for_sync_pull(ctx):
    """Reject must bump revision (no field change) so phones pull the unchanged row (#73 H1)."""
    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000176", party="TDP", first_name="KeepMe")
    before = ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert (
        ctx.client.post(
            f"/api/change-requests/{pending['id']}/reject",
            headers=manager,
            json={"review_note": "Keep TDP"},
        ).status_code
        == 200
    )
    after = ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()
    assert after["party"] == "TDP"
    assert after["first_name"] == "KeepMe"
    assert after["revision"] > before["revision"]
    assert after["updated_at"] == before["updated_at"]
    pull = ctx.client.get(
        "/api/sync/pull",
        headers=user,
        params={"since": before["revision"], "limit": 50},
    )
    assert pull.status_code == 200, pull.text
    ids = {c["voter_id"] for c in pull.json()["changes"]}
    assert voter["voter_id"] in ids
    pulled = next(c for c in pull.json()["changes"] if c["voter_id"] == voter["voter_id"])
    assert pulled["party"] == "TDP"
    assert pulled["revision"] == after["revision"]


def test_cancel_bumps_voter_revision_for_sync_pull(ctx):
    user = make_user(ctx, USER, USER_PW, role="user")
    voter = _admin_create(ctx, voter_id="ZZZ1000177", party="TDP")
    before = ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "INC"}
    ).json()
    cancelled = ctx.client.post(
        f"/api/change-requests/{pending['id']}/cancel", headers=user
    )
    assert cancelled.status_code == 200, cancelled.text
    after = ctx.client.get(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).json()
    assert after["party"] == "TDP"
    assert after["revision"] > before["revision"]
    # Cancel bumps revision only — updated_at must stay put (#74 M2).
    assert after["updated_at"] == before["updated_at"]


def test_request_to_public_redacts_by_default_for_non_managers(ctx):
    """Redaction is the default unless viewer is explicitly Manager/Admin (#72)."""
    from app import database
    from app.models import User, VoterChangeRequest
    from app.services import approvals as approval_svc

    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000174", first_name="HideDefault", mobile="9000000174")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "BJP"}
    ).json()
    assert (
        ctx.client.post(
            f"/api/change-requests/{pending['id']}/reject",
            headers=manager,
            json={"review_note": "Called HideDefault"},
        ).status_code
        == 200
    )
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200

    db = database.SessionLocal()
    try:
        row = db.get(VoterChangeRequest, pending["id"])
        submitter = db.get(User, pending["submitted_by"])
        mgr = db.query(User).filter(User.username == MANAGER).one()
        # viewer=None (missing) must redact.
        none_view = approval_svc.request_to_public(db, row, viewer=None)
        assert none_view["redacted"] is True
        assert none_view["payload"] == {}
        assert none_view["review_note"] is None
        # Redacted responses still expose voter_id + usernames for navigation (#75 LOW).
        assert none_view["voter_id"] == voter["voter_id"]
        assert none_view["submitted_by_username"]
        # Regular user redacts.
        user_view = approval_svc.request_to_public(db, row, viewer=submitter)
        assert user_view["redacted"] is True
        assert user_view["payload"] == {}
        assert user_view["voter_id"] == voter["voter_id"]
        # Manager still sees payload (not redacted).
        mgr_view = approval_svc.request_to_public(db, row, viewer=mgr)
        assert mgr_view.get("redacted") is not True
        assert mgr_view["payload"].get("party") == "BJP"
    finally:
        db.close()


def test_hard_delete_scrubs_and_hashes_voter_id(ctx):
    from app import database
    from app.models import VoterChangeRequest
    from app.services.approvals import HASHED_VOTER_ID_PREFIX

    user = make_user(ctx, USER, USER_PW, role="user")
    manager = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    voter = _admin_create(ctx, voter_id="ZZZ1000175", mobile="9000000175", first_name="HashMe")
    pending = ctx.client.patch(
        f"/api/voters/{voter['voter_id']}", headers=user, json={"party": "INC"}
    ).json()
    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=manager).status_code == 200
    hard = ctx.client.post(f"/api/voters/{voter['voter_id']}/hard-delete", headers=manager)
    assert hard.status_code == 200, hard.text
    db = database.SessionLocal()
    try:
        row = db.get(VoterChangeRequest, pending["id"])
        assert '"_scrubbed"' in row.payload_json
        assert row.voter_id.startswith(HASHED_VOTER_ID_PREFIX)
        assert "ZZZ1000175" not in row.voter_id
    finally:
        db.close()
