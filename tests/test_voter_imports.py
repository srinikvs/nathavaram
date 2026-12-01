"""Staged Full/Partial voter imports: classification, RBAC, commit, rollback."""

from __future__ import annotations

import csv
import io
import time

import pytest
from sqlalchemy import select

from app import database
from app.constants import CSV_HEADERS
from app.errors import ServiceError
from app.models import Voter, VoterImportBatch, VoterImportRow
from app.services import voter_imports as import_svc
from app.services.voters import normalize_voter_id
from tests.conftest import csrf_from_page, make_user, voter_payload

USER, USER_PW = "imp.user", "imp-user-pass-123"
MANAGER, MANAGER_PW = "imp.manager", "imp-mgr-pass-123"

# conftest turns approval off so legacy/API import tests keep writing voters.
# These tests need the approval-required path.
APPROVAL_ON = __import__("types").SimpleNamespace(
    import_approval_full=True,
    import_approval_partial=True,
    import_missing_inactive_cap=500,
    import_missing_inactive_daily_cap=1000,
    import_scope_max_voters=20_000,
)
APPROVAL_OFF = __import__("types").SimpleNamespace(
    import_approval_full=False,
    import_approval_partial=False,
    import_missing_inactive_cap=500,
    import_missing_inactive_daily_cap=1000,
    import_scope_max_voters=20_000,
)


def _csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_HEADERS))
    writer.writeheader()
    for row in rows:
        writer.writerow({h: row.get(h, "") for h in CSV_HEADERS})
    return buf.getvalue().encode("utf-8")


def _row(voter_id: str, **overrides) -> dict:
    base = {
        "Booth": "1",
        "Booth S.No": "1",
        "Ward": "1",
        "Ward S.No": "1",
        "VoterId": voter_id,
        "FirstName": "Person",
        "LastName": "Test",
        "RelativeName": "Rel",
        "HouseNo": "1",
        "Gender": "Male",
        "Age": "40",
        "Street": "Main",
        "Mobile": "9000000100",
        "Caste": "Sample",
        "Village": "ScopeVillage",
        "Panchayath": "",
        "Mandal": "",
        "Current City": "City",
        "Local/Non-Local": "Local",
        "Party": "TDP",
        "Constituency": "Const",
    }
    base.update(overrides)
    return base


def _user(db, username: str):
    from app.models import User

    return db.query(User).filter(User.username == username).one()


def _scope(**fields):
    return fields


def test_full_classifies_new_changed_unchanged_duplicate_invalid_missing(ctx):
    for vid, name, mobile in (
        ("ZZZ2000001", "Keep", "9000000201"),
        ("ZZZ2000002", "WillChange", "9000000202"),
        ("ZZZ2000003", "MissingMe", "9000000203"),
    ):
        ctx.client.post(
            "/api/voters",
            headers=ctx.auth,
            json=voter_payload(
                voter_id=vid,
                first_name=name,
                party="TDP",
                village="ScopeVillage",
                booth="1",
                ward="1",
                constituency="Const",
                panchayath=None,
                mandal=None,
                mobile=mobile,
            ),
        )

    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        manager = _user(db, MANAGER)
        # role=user Full upload ignores scope — no missing expansion.
        user_batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="user-full.csv",
            payload=_csv([_row("ZZZ2000001", FirstName="Keep", Party="TDP")]),
            source_id="test",
            explicit_scope=_scope(village="ScopeVillage", booth="1", ward="1", constituency="Const"),
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert user_batch.count_missing == 0
        assert user_batch.scope_confirmed is False

        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="full.csv",
            payload=_csv(
                [
                    _row("ZZZ2000001", FirstName="Keep", Party="TDP"),
                    _row("ZZZ2000002", FirstName="Changed", Party="INC"),
                    _row("ZZZ2000004", FirstName="BrandNew"),
                    _row("ZZZ2000004", FirstName="Dup"),
                    _row("", FirstName="NoId"),
                ]
            ),
            source_id="test",
            explicit_scope=_scope(village="ScopeVillage", booth="1", ward="1", constituency="Const"),
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.status == "pending"
        assert batch.count_new == 1
        assert batch.count_matched_changed + batch.count_matched_unchanged == 2
        assert batch.count_duplicate == 1
        assert batch.count_invalid >= 1
        assert batch.count_missing == 1
        assert batch.scope_confirmed is True
        classes = {
            r.classification
            for r in db.scalars(
                select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
            ).all()
        }
        assert "new" in classes and "duplicate" in classes and "missing" in classes
        voter = db.get(Voter, "ZZZ2000002")
        assert voter.first_name == "WillChange"
        assert db.get(Voter, "ZZZ2000004") is None
        # Matched-changed payload stores only changed fields, not a full row.
        changed = db.scalars(
            select(VoterImportRow).where(
                VoterImportRow.batch_id == batch.id,
                VoterImportRow.classification == "matched_changed",
            )
        ).first()
        import json

        payload = json.loads(changed.payload_json)
        assert "voter_id" not in payload
        assert payload  # only changed fields, never empty for matched_changed
        # before_json keys match payload keys (only fields this row will apply)
        assert set(json.loads(changed.before_json)) == set(payload)
    finally:
        db.close()


def test_partial_blank_does_not_overwrite_unless_clear_blanks(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id="ZZZ2000010",
            first_name="Alpha",
            party="TDP",
            mobile="9000000210",
            village="V1",
        ),
    )
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="partial",
            filename="p.csv",
            payload=_csv([_row("ZZZ2000010", FirstName="Alpha", Party="", Mobile="")]),
            source_id="test",
            clear_blanks=False,
            selected_fields=["party", "mobile"],
            settings=APPROVAL_ON,
        )
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert row.classification == "matched_unchanged"
        assert not row.diff_json

        batch2 = import_svc.stage_import(
            db,
            user,
            import_type="partial",
            filename="p2.csv",
            payload=_csv([_row("ZZZ2000010", Party="", Mobile="")]),
            source_id="test",
            clear_blanks=True,
            selected_fields=["party", "mobile"],
            settings=APPROVAL_ON,
        )
        row2 = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch2.id)
        ).first()
        assert row2.classification == "matched_changed"
        assert batch2.clear_blanks is True
    finally:
        db.close()


def test_partial_selected_fields_only_and_empty_rejected(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id="ZZZ2000011",
            first_name="KeepName",
            party="TDP",
            mobile="9000000211",
        ),
    )
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        with pytest.raises(ServiceError) as empty:
            import_svc.stage_import(
                db,
                user,
                import_type="partial",
                filename="empty.csv",
                payload=_csv([_row("ZZZ2000011", Party="INC")]),
                source_id="test",
                selected_fields=[],
                settings=APPROVAL_ON,
            )
        assert empty.value.status_code == 400

        batch = import_svc.stage_import(
            db,
            user,
            import_type="partial",
            filename="sel.csv",
            payload=_csv(
                [_row("ZZZ2000011", FirstName="ShouldIgnore", Party="INC", Mobile="9000000999")]
            ),
            source_id="test",
            selected_fields=["party"],
            settings=APPROVAL_ON,
        )
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert row.classification == "matched_changed"
        import json

        diffs = json.loads(row.diff_json)
        assert "party" in diffs
        assert "first_name" not in diffs
        assert "mobile" not in diffs
        payload = json.loads(row.payload_json)
        assert payload == {"party": "INC"}
    finally:
        db.close()


def test_commit_skips_stale_revision_as_conflict(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000025", first_name="Old", party="TDP"),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="partial",
            filename="race.csv",
            payload=_csv([_row("ZZZ2000025", Party="INC")]),
            source_id="test",
            selected_fields=["party"],
            settings=APPROVAL_ON,
        )
        # Concurrent edit after staging.
        voter = db.get(Voter, "ZZZ2000025")
        voter.first_name = "EditedElsewhere"
        from app.services.revision import allocate_revision

        voter.revision = allocate_revision(db)
        db.commit()

        import_svc.approve_batch(db, batch.id, admin)
        import_svc.commit_batch(db, batch.id, admin)
        voter = db.get(Voter, "ZZZ2000025")
        assert voter.party == "TDP"  # not overwritten
        assert voter.first_name == "EditedElsewhere"
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert row.row_decision == "conflict"
        assert db.get(VoterImportBatch, batch.id).count_conflict == 1
    finally:
        db.close()


def test_rbac_self_approve_blocked_and_commit_field_only(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000020", first_name="Old", party="TDP"),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="self.csv",
            payload=_csv([_row("ZZZ2000020", FirstName="NewName", Party="INC")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        with pytest.raises(ServiceError) as exc:
            import_svc.approve_batch(db, batch.id, manager)
        assert exc.value.status_code == 403

        admin = _user(db, "admin")
        import_svc.approve_batch(db, batch.id, admin)
        before_rev = db.get(Voter, "ZZZ2000020").revision
        import_svc.commit_batch(db, batch.id, admin)
        voter = db.get(Voter, "ZZZ2000020")
        assert voter.first_name == "NewName"
        assert voter.party == "INC"
        assert voter.revision > before_rev
        assert db.get(VoterImportBatch, batch.id).status == "committed"
    finally:
        db.close()


def test_status_transition_races_are_409(ctx):
    """Genuinely concurrent approve race on file-backed SQLite (separate sessions/threads)."""
    import threading

    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000026", first_name="A", party="TDP"),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    make_user(ctx, "imp.manager2", MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="partial",
            filename="t.csv",
            payload=_csv([_row("ZZZ2000026", Party="INC")]),
            source_id="test",
            selected_fields=["party"],
            settings=APPROVAL_ON,
        )
        batch_id = batch.id
        admin_id = admin.id
        other_id = _user(db, "imp.manager2").id
    finally:
        db.close()

    barrier = threading.Barrier(2)
    results: list[str | int] = []
    lock = threading.Lock()

    def _race(user_id: str) -> None:
        from sqlalchemy.exc import OperationalError

        session = database.SessionLocal()
        try:
            from app.models import User

            actor = session.get(User, user_id)
            barrier.wait(timeout=5)
            for attempt in range(5):
                try:
                    import_svc.approve_batch(session, batch_id, actor)
                    with lock:
                        results.append("ok")
                    return
                except ServiceError as exc:
                    with lock:
                        results.append(exc.status_code)
                    return
                except OperationalError:
                    session.rollback()
                    time.sleep(0.05 * (attempt + 1))
            with lock:
                results.append("locked")
        finally:
            session.close()

    threads = [
        threading.Thread(target=_race, args=(admin_id,)),
        threading.Thread(target=_race, args=(other_id,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert results.count("ok") == 1
    assert results.count(409) == 1

    db = database.SessionLocal()
    try:
        from app.models import User

        other = db.get(User, other_id)
        with pytest.raises(ServiceError) as reject:
            import_svc.reject_batch(db, batch_id, other, review_note="late")
        assert reject.value.status_code == 409
        admin = db.get(User, admin_id)
        import_svc.commit_batch(db, batch_id, admin)
        with pytest.raises(ServiceError) as double:
            import_svc.commit_batch(db, batch_id, other)
        assert double.value.status_code == 409
    finally:
        db.close()


def test_rollback_restores_only_changed_fields_and_skips_later_edits(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000030", first_name="Before", party="TDP"),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="rb.csv",
            payload=_csv(
                [
                    _row("ZZZ2000030", FirstName="After", Party="BJP"),
                    _row("ZZZ2000031", FirstName="Created"),
                ]
            ),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch.id, admin)
        import_svc.commit_batch(db, batch.id, admin)
        assert db.get(Voter, "ZZZ2000030").first_name == "After"
        assert db.get(Voter, "ZZZ2000031") is not None

        with pytest.raises(ServiceError) as mgr_rb:
            import_svc.rollback_batch(db, batch.id, manager)
        assert mgr_rb.value.status_code == 403

        # Later edit on the matched voter — rollback must skip that row.
        later = db.get(Voter, "ZZZ2000030")
        later.party = "INC"
        from app.services.revision import allocate_revision

        later.revision = allocate_revision(db)
        db.commit()

        import_svc.rollback_batch(db, batch.id, admin, review_note="undo")
        voter = db.get(Voter, "ZZZ2000030")
        # Skipped because revision moved; values stay as post-commit + later edit.
        assert voter.first_name == "After"
        assert voter.party == "INC"
        created = db.get(Voter, "ZZZ2000031")
        assert created is not None and created.deleted_at is not None
        rolled = db.get(VoterImportBatch, batch.id)
        assert rolled.status == "partially_rolled_back"
        assert rolled.rollback_skipped_json
    finally:
        db.close()


def test_approval_off_auto_approves_and_commits(ctx):
    from types import SimpleNamespace

    settings = SimpleNamespace(
        import_approval_full=False,
        import_approval_partial=False,
        import_missing_inactive_cap=500,
    )
    # Auto-commit with approval off is Manager / Super Admin only.
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="auto.csv",
            payload=_csv([_row("ZZZ2000050", FirstName="Auto")]),
            source_id="test",
            settings=settings,
        )
        assert batch.status == "committed"
        assert db.get(Voter, "ZZZ2000050") is not None
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert row.row_decision == "approved"
        assert row.applied_revision is not None
    finally:
        db.close()


def test_commit_bumps_revision_for_sync_pull(ctx):
    created = ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000040", first_name="SyncMe", party="TDP"),
    ).json()
    before = created["revision"]
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="partial",
            filename="sync.csv",
            payload=_csv([_row("ZZZ2000040", Party="INC")]),
            source_id="android-test",
            selected_fields=["party"],
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch.id, admin)
        import_svc.commit_batch(db, batch.id, admin)
        after = db.get(Voter, "ZZZ2000040")
        assert after.party == "INC"
        assert after.revision > before
    finally:
        db.close()

    pulled = ctx.client.get("/api/sync/pull", headers=ctx.auth, params={"since": before})
    assert pulled.status_code == 200
    ids = {c["voter_id"] for c in pulled.json()["changes"]}
    assert "ZZZ2000040" in ids


@pytest.mark.slow
def test_large_file_10k_rows_stages_with_bounded_queries(ctx):
    """Stage 10k rows; bound wall time generously and assert O(batches) voter lookups."""
    make_user(ctx, USER, USER_PW, role="user")
    rows = [
        _row(f"ZZZ3{i:06d}", FirstName=f"N{i}", Mobile=f"9{i:09d}"[-10:])
        for i in range(10_000)
    ]
    payload = _csv(rows)
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        from sqlalchemy import event

        queries: list[str] = []

        def _count(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)

        event.listen(db.bind, "before_cursor_execute", _count)
        started = time.perf_counter()
        try:
            batch = import_svc.stage_import(
                db,
                user,
                import_type="full",
                filename="big.csv",
                payload=payload,
                source_id="test",
                settings=APPROVAL_ON,
            )
        finally:
            event.remove(db.bind, "before_cursor_execute", _count)
        elapsed = time.perf_counter() - started
        assert batch.total_rows == 10_000
        assert batch.count_new == 10_000
        # Generous bound (CI-friendly); primary check is query count stays chunked.
        assert elapsed < 300, f"staging took {elapsed:.1f}s"
        voter_selects = sum(1 for q in queries if "FROM voters" in q.upper() or "FROM voters " in q)
        # load_voters_by_ids chunks at IN_CHUNK (~900) → expect ~12 selects, not 10k.
        assert voter_selects < 50, f"too many voter queries: {voter_selects}"
        assert db.get(Voter, normalize_voter_id("ZZZ3000000")) is None
    finally:
        db.close()


def test_http_rbac_routes_user_manager_admin(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000060", first_name="Web", party="TDP"),
    )
    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")

    # User web session: can open staged upload; cannot approve.
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login", data={"username": USER, "password": USER_PW}, follow_redirects=False
        ).status_code
        == 303
    )
    page = ctx.client.get("/imports/new")
    assert page.status_code == 200
    token = csrf_from_page(page.text)
    uploaded = ctx.client.post(
        "/imports/new",
        data={"csrf_token": token, "import_type": "partial", "partial_mode": "all"},
        files={"file": ("t.csv", _csv([_row("ZZZ2000060", Party="INC")]), "text/csv")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303
    batch_id = int(uploaded.headers["location"].rstrip("/").split("/")[-1])

    # Self-approval UI is hidden for the submitter.
    detail = ctx.client.get(f"/imports/{batch_id}")
    assert detail.status_code == 200
    assert ">Approve<" not in detail.text

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": MANAGER, "password": MANAGER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get(f"/imports/{batch_id}").text)
    approved = ctx.client.post(
        f"/imports/{batch_id}/approve",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert approved.status_code == 303
    # Manager cannot rollback.
    token = csrf_from_page(ctx.client.get(f"/imports/{batch_id}").text)
    committed = ctx.client.post(
        f"/imports/{batch_id}/commit",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert committed.status_code == 303
    from app import database as dbmod

    check = dbmod.SessionLocal()
    try:
        assert check.get(VoterImportBatch, batch_id).status == "committed"
    finally:
        check.close()
    rb = ctx.client.post(
        f"/imports/{batch_id}/rollback",
        data={"csrf_token": token, "review_note": "no"},
        follow_redirects=False,
    )
    # Authz failures are a real 403 (not a 303 flash redirect).
    assert rb.status_code == 403
    check = dbmod.SessionLocal()
    try:
        assert check.get(VoterImportBatch, batch_id).status == "committed"
    finally:
        check.close()

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": "admin", "password": "admin-pass-123"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get(f"/imports/{batch_id}").text)
    rolled = ctx.client.post(
        f"/imports/{batch_id}/rollback",
        data={"csrf_token": token, "review_note": "admin undo"},
        follow_redirects=False,
    )
    assert rolled.status_code == 303
    assert "rolled_back" in ctx.client.get(f"/imports/{batch_id}").text

    # Self-approve via manager who submitted.
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": MANAGER, "password": MANAGER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get("/imports/new").text)
    own = ctx.client.post(
        "/imports/new",
        data={"csrf_token": token, "import_type": "partial", "partial_mode": "selected", "selected_fields": "party"},
        files={"file": ("t2.csv", _csv([_row("ZZZ2000060", Party="BJP")]), "text/csv")},
        follow_redirects=False,
    )
    assert own.status_code == 303, own.text
    own_id = int(own.headers["location"].rstrip("/").split("/")[-1])
    token = csrf_from_page(ctx.client.get(f"/imports/{own_id}").text)
    denied = ctx.client.post(
        f"/imports/{own_id}/approve",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    # Authz failures must be a real 403 (not a 303 flash redirect).
    assert denied.status_code == 403


def test_mark_missing_requires_confirmed_scope(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id="ZZZ2000070",
            first_name="InScope",
            village="ScopeVillage",
            booth="1",
            ward="1",
            constituency="Const",
            panchayath=None,
            mandal=None,
        ),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="noscope.csv",
            payload=_csv([_row("ZZZ2000071", FirstName="Only")]),
            source_id="test",
            settings=APPROVAL_ON,
            # inferred only — not confirmed
        )
        assert batch.scope_confirmed is False
        with pytest.raises(ServiceError) as exc:
            import_svc.approve_batch(db, batch.id, admin, mark_missing_inactive=True)
        assert exc.value.status_code == 400
    finally:
        db.close()


def test_post_import_routes_to_staged_flow(ctx):
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": "admin", "password": "admin-pass-123"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get("/imports/new").text)
    response = ctx.client.post(
        "/import",
        data={"csrf_token": token},
        files={"file": ("t.csv", _csv([_row("ZZZ2000080", FirstName="ViaLegacy")]), "text/csv")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/imports/")


def test_full_blanks_and_absent_do_not_overwrite_unless_clear_blanks(ctx):
    # Seed with the same non-blank values _row() would write, so only blanks differ.
    seeded = _row("ZZZ2000100", FirstName="KeepMe", Party="TDP", Mobile="9000000300", Caste="KeptCaste")
    created = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("seed.csv", _csv([seeded]), "text/csv")},
    )
    assert created.status_code == 200, created.text
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        # Blank party/mobile/caste must not clear existing values when clear_blanks is off.
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="full-blank.csv",
            payload=_csv(
                [_row("ZZZ2000100", FirstName="KeepMe", Party="", Mobile="", Caste="")]
            ),
            source_id="test",
            clear_blanks=False,
            settings=APPROVAL_ON,
        )
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert row.classification == "matched_unchanged", row.diff_json
        assert not row.diff_json
        voter = db.get(Voter, "ZZZ2000100")
        assert voter.party == "TDP"
        assert voter.mobile == "9000000300"
        assert voter.caste == "KeptCaste"

        batch_clear = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="full-clear.csv",
            payload=_csv(
                [_row("ZZZ2000100", FirstName="KeepMe", Party="", Mobile="9000000300", Caste="KeptCaste")]
            ),
            source_id="test",
            clear_blanks=True,
            settings=APPROVAL_ON,
        )
        row_clear = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch_clear.id)
        ).first()
        assert row_clear.classification == "matched_changed"
        import json

        diffs = json.loads(row_clear.diff_json)
        assert "party" in diffs
    finally:
        db.close()


def test_soft_deleted_classified_deleted_existing_and_hard_deleted_invalid(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000110", first_name="Soft", party="TDP"),
    )
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000111", first_name="Hard", party="TDP"),
    )
    assert (
        ctx.client.delete("/api/voters/ZZZ2000110", headers=ctx.auth).status_code == 200
    )
    soft = ctx.client.delete("/api/voters/ZZZ2000111", headers=ctx.auth)
    assert soft.status_code == 200
    hard = ctx.client.post("/api/voters/ZZZ2000111/hard-delete", headers=ctx.auth)
    assert hard.status_code == 200, hard.text

    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="deleted.csv",
            payload=_csv(
                [
                    _row("ZZZ2000110", FirstName="SoftRestored"),
                    _row("ZZZ2000111", FirstName="HardAttempt"),
                ]
            ),
            source_id="test",
            settings=APPROVAL_ON,
        )
        rows = list(
            db.scalars(
                select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
            ).all()
        )
        by_class = {r.classification: r for r in rows}
        assert by_class["deleted_existing"].voter_id == "ZZZ2000110"
        assert by_class["invalid"].classification == "invalid"
        # Hard-deleted IDs are HMAC-hashed on INVALID rows (PII minimization).
        assert "ZZZ2000111" not in {r.voter_id for r in rows}
        assert by_class["invalid"].voter_id.startswith("h:")
        assert batch.count_deleted_existing == 1

        # Without restore opt-in, commit must not revive and must not 500.
        import_svc.approve_batch(db, batch.id, admin, restore_deleted=False)
        import_svc.commit_batch(db, batch.id, admin)
        soft_v = db.get(Voter, "ZZZ2000110")
        assert soft_v is not None and soft_v.deleted_at is not None
        assert soft_v.first_name == "Soft"
    finally:
        db.close()

    # Fresh batch with restore opt-in.
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch2 = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="restore.csv",
            payload=_csv([_row("ZZZ2000110", FirstName="SoftRestored", Party="INC")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch2.id, admin, restore_deleted=True)
        import_svc.commit_batch(db, batch2.id, admin)
        restored = db.get(Voter, "ZZZ2000110")
        assert restored.deleted_at is None
        assert restored.first_name == "SoftRestored"
        assert restored.party == "INC"
    finally:
        db.close()


def test_rollback_refuses_scrubbed_batch(ctx):
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="scrub.csv",
            payload=_csv([_row("ZZZ2000120", FirstName="ScrubMe")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch.id, admin)
        import_svc.commit_batch(db, batch.id, admin)
        from app.services.retention import SCRUBBED_MARKER
        import json

        marker = json.dumps(SCRUBBED_MARKER)
        for row in db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).all():
            row.payload_json = marker
            row.before_json = marker
            row.diff_json = marker
        # Per-row scrub alone does not mark the batch; retention flag does.
        assert import_svc.is_scrubbed_batch(db, batch) is False
        batch.retention_scrubbed = True
        db.commit()
        assert import_svc.is_scrubbed_batch(db, batch) is True
        with pytest.raises(ServiceError) as exc:
            import_svc.rollback_batch(db, batch.id, admin, review_note="undo")
        assert exc.value.status_code == 409
        assert "scrub" in exc.value.message.lower()
        assert db.get(Voter, "ZZZ2000120") is not None
        assert db.get(Voter, "ZZZ2000120").deleted_at is None
    finally:
        db.close()


def test_approval_gate_on_api_and_legacy_when_enabled(ctx, monkeypatch):
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_FULL", "true")
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_PARTIAL", "true")

    payload = _csv([_row("ZZZ2000130", FirstName="PendingApi")])
    api = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("p.csv", payload, "text/csv")},
    )
    assert api.status_code == 202, api.text
    body = api.json()
    assert body["status"] == "pending"
    assert body["batch_id"]
    assert ctx.client.get("/api/voters/ZZZ2000130", headers=ctx.auth).status_code == 404

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": "admin", "password": "admin-pass-123"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get("/import/legacy").text)
    legacy = ctx.client.post(
        "/import/legacy",
        data={"csrf_token": token},
        files={"file": ("l.csv", _csv([_row("ZZZ2000131", FirstName="PendingLegacy")]), "text/csv")},
        follow_redirects=False,
    )
    assert legacy.status_code == 303
    assert legacy.headers["location"].startswith("/imports/")
    assert ctx.client.get("/api/voters/ZZZ2000131", headers=ctx.auth).status_code == 404


def test_upload_size_cap_before_multipart_parse(ctx):
    from app.constants import IMPORT_BYTE_LIMIT
    from app.services.voter_imports.constants import MULTIPART_OVERHEAD

    oversize = IMPORT_BYTE_LIMIT + MULTIPART_OVERHEAD + 10
    # Content-Length alone must 413 before multipart is parsed (middleware).
    blocked = ctx.client.post(
        "/api/voters/import.csv",
        headers={**ctx.auth, "Content-Length": str(oversize)},
        content=b"x" * 16,
    )
    assert blocked.status_code == 413, blocked.text

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": "admin", "password": "admin-pass-123"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get("/imports/new").text)
    web = ctx.client.post(
        "/imports/new",
        data={"csrf_token": token, "import_type": "full"},
        files={"file": ("big.csv", b"0" * (IMPORT_BYTE_LIMIT + 1), "text/csv")},
        follow_redirects=False,
    )
    assert web.status_code in (400, 413), web.text
    assert "5 MB" in web.text or "larger than" in web.text.lower()


def test_missing_inactive_requires_typed_count(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id="ZZZ2000140",
            first_name="Stay",
            village="ScopeVillage",
            booth="1",
            ward="1",
            constituency="Const",
            panchayath=None,
            mandal=None,
        ),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="miss.csv",
            payload=_csv([_row("ZZZ2000141", FirstName="Only")]),
            source_id="test",
            explicit_scope=_scope(
                village="ScopeVillage", booth="1", ward="1", constituency="Const"
            ),
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.count_missing >= 1
        with pytest.raises(ServiceError) as wrong:
            import_svc.approve_batch(
                db,
                batch.id,
                admin,
                mark_missing_inactive=True,
                missing_confirm_count=0,
            )
        assert wrong.value.status_code == 400
        import_svc.approve_batch(
            db,
            batch.id,
            admin,
            mark_missing_inactive=True,
            missing_confirm_count=batch.count_missing,
        )
        assert db.get(VoterImportBatch, batch.id).mark_missing_inactive is True
    finally:
        db.close()


def test_user_always_stages_when_approval_off(ctx):
    from types import SimpleNamespace

    settings = SimpleNamespace(
        import_approval_full=False,
        import_approval_partial=False,
        import_missing_inactive_cap=500,
    )
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="user.csv",
            payload=_csv([_row("ZZZ2000150", FirstName="Staged")]),
            source_id="test",
            settings=settings,
        )
        assert batch.status == "pending"
        assert db.get(Voter, "ZZZ2000150") is None
    finally:
        db.close()


def test_refuse_commit_on_scrubbed_approved_batch(ctx):
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="scrub-commit.csv",
            payload=_csv([_row("ZZZ2000160", FirstName="NoCommit")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch.id, admin)
        from app.services.retention import SCRUBBED_MARKER
        import json

        marker = json.dumps(SCRUBBED_MARKER, ensure_ascii=False, sort_keys=True)
        for row in db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).all():
            row.payload_json = marker
            row.before_json = marker
            row.diff_json = marker
        assert import_svc.is_scrubbed_batch(db, batch) is False
        batch.retention_scrubbed = True
        db.commit()
        assert import_svc.is_scrubbed_batch(db, batch) is True
        with pytest.raises(ServiceError) as exc:
            import_svc.commit_batch(db, batch.id, admin)
        assert exc.value.status_code == 409
        assert "scrub" in exc.value.message.lower()
        assert db.get(Voter, "ZZZ2000160") is None
    finally:
        db.close()


def test_retention_does_not_scrub_approved_uncommitted(ctx):
    from app.services.retention import IMPORT_DECIDED_STATUSES, scrub_expired_import_batches

    assert "approved" not in IMPORT_DECIDED_STATUSES
    assert "pending" not in IMPORT_DECIDED_STATUSES
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="keep.csv",
            payload=_csv([_row("ZZZ2000165", FirstName="KeepPayload")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch.id, admin)
        # Force an old reviewed_at so scrub would match if approved were included.
        batch.reviewed_at = "2000-01-01T00:00:00+00:00"
        db.commit()
        scrub_expired_import_batches(db, retention_days=1)
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert "_scrubbed" not in (row.payload_json or "")
    finally:
        db.close()


def test_retention_hash_and_status_fit_column_widths(ctx):
    from app.models import VoterChangeRequest, VoterImportBatch, VoterImportRow
    from app.services.retention import hash_voter_id_for_retention

    digest = hash_voter_id_for_retention("ZZZ2000170", "test-salt")
    assert len(digest) == 34
    assert len(digest) <= import_svc.IMPORT_VOTER_ID_MAX_LEN
    assert VoterImportRow.__table__.c.voter_id.type.length >= len(digest)
    assert VoterChangeRequest.__table__.c.voter_id.type.length >= len(digest)
    for status in import_svc.ALL_BATCH_STATUSES:
        assert len(status) <= import_svc.BATCH_STATUS_MAX_LEN
        assert VoterImportBatch.__table__.c.status.type.length >= len(status)


def test_imports_post_endpoints_require_csrf(ctx):
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": MANAGER, "password": MANAGER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    paths = [
        ("/imports/new", {"import_type": "full"}, True),
        ("/imports/1/approve", {}, False),
        ("/imports/1/reject", {"review_note": "no"}, False),
        ("/imports/1/commit", {}, False),
        ("/imports/1/rollback", {}, False),
        ("/imports/1/rows/1/decision", {"row_decision": "approved"}, False),
    ]
    for path, data, with_file in paths:
        kwargs = {"data": data, "follow_redirects": False}
        if with_file:
            kwargs["files"] = {
                "file": ("t.csv", _csv([_row("ZZZ2000180")]), "text/csv")
            }
        assert ctx.client.post(path, **kwargs).status_code == 403, path


def test_restore_deleted_rollback_restores_before_and_soft_deletes(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000190", first_name="Before", party="TDP"),
    )
    assert ctx.client.delete("/api/voters/ZZZ2000190", headers=ctx.auth).status_code == 200
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="restore-rb.csv",
            payload=_csv([_row("ZZZ2000190", FirstName="Restored", Party="INC")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        assert batch.count_deleted_existing == 1
        import_svc.approve_batch(db, batch.id, admin, restore_deleted=True)
        import_svc.commit_batch(db, batch.id, admin)
        live = db.get(Voter, "ZZZ2000190")
        assert live.deleted_at is None
        assert live.first_name == "Restored"
        assert live.party == "INC"

        import_svc.rollback_batch(db, batch.id, admin, review_note="undo restore")
        back = db.get(Voter, "ZZZ2000190")
        assert back.deleted_at is not None
        assert back.first_name == "Before"
        assert back.party == "TDP"
    finally:
        db.close()


def test_api_202_includes_import_report_keys(ctx, monkeypatch):
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_FULL", "true")
    payload = _csv([_row("ZZZ2000200", FirstName="PendingKeys")])
    api = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("p.csv", payload, "text/csv")},
    )
    assert api.status_code == 202, api.text
    body = api.json()
    assert body["batch_id"]
    assert body["status"] == "pending"
    assert "rows_read" in body and "imported" in body and "skipped" in body
    assert "errors" in body and isinstance(body["errors"], list)


def test_chunked_upload_without_content_length_is_capped():
    import asyncio

    from app.middleware_import_size import ImportUploadSizeLimitMiddleware

    limit = 100
    seen = {"status": None}

    async def run():
        async def app(scope, receive, send):
            while True:
                message = await receive()
                if message["type"] != "http.request" or not message.get("more_body", False):
                    break
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = ImportUploadSizeLimitMiddleware(app, limit=limit)
        chunks = [
            {"type": "http.request", "body": b"x" * 60, "more_body": True},
            {"type": "http.request", "body": b"y" * 60, "more_body": False},
        ]
        idx = {"i": 0}

        async def receive():
            message = chunks[idx["i"]]
            idx["i"] += 1
            return message

        async def send(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/imports/new",
            "headers": [],
        }
        await middleware(scope, receive, send)

    asyncio.run(run())
    assert seen["status"] == 413


def test_hard_delete_scrubs_only_that_voter_row_and_keeps_batch_committable(ctx):
    for vid, name, mobile in (
        ("ZZZ2000210", "Keep", "9000000210"),
        ("ZZZ2000211", "DeleteMe", "9000000211"),
    ):
        created = ctx.client.post(
            "/api/voters",
            headers=ctx.auth,
            json=voter_payload(voter_id=vid, first_name=name, mobile=mobile),
        )
        assert created.status_code == 201, created.text
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="hd.csv",
            payload=_csv(
                [
                    _row("ZZZ2000210", FirstName="Keep2"),
                    _row("ZZZ2000211", FirstName="Gone"),
                    _row("ZZZ2000212", FirstName="NewOne"),
                ]
            ),
            source_id="test",
            settings=APPROVAL_ON,
        )
        batch_id = batch.id
        assert import_svc.is_scrubbed_batch(db, batch) is False
    finally:
        db.close()

    assert ctx.client.delete("/api/voters/ZZZ2000211", headers=ctx.auth).status_code == 200
    hard = ctx.client.post("/api/voters/ZZZ2000211/hard-delete", headers=ctx.auth)
    assert hard.status_code == 200, hard.text

    db = database.SessionLocal()
    try:
        import json

        rows = list(
            db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch_id)).all()
        )
        deleted_rows = [r for r in rows if r.invalid_reason == "voter_deleted"]
        assert len(deleted_rows) == 1
        deleted_row = deleted_rows[0]
        assert deleted_row.row_decision == "skipped"
        assert json.loads(deleted_row.payload_json).get("_scrubbed") is True
        keep = next(r for r in rows if r.voter_id == "ZZZ2000210")
        assert keep.row_decision != "skipped"
        assert keep.invalid_reason != "voter_deleted"
        assert import_svc.is_scrubbed_batch(db, db.get(VoterImportBatch, batch_id)) is False

        admin = _user(db, "admin")
        import_svc.approve_batch(db, batch_id, admin)
        import_svc.commit_batch(db, batch_id, admin)
        assert db.get(Voter, "ZZZ2000210").first_name == "Keep2"
        assert db.get(Voter, "ZZZ2000212") is not None
        assert db.get(VoterImportBatch, batch_id).status == "committed"
    finally:
        db.close()


def test_missing_inactive_cap_small_scope_and_zero(ctx):
    import math

    # Scope under 10: cap = min(configured, max(1, ceil(10%))).
    for vid, name, mobile in (
        ("ZZZ2000220", "A", "9000000220"),
        ("ZZZ2000221", "B", "9000000221"),
        ("ZZZ2000222", "C", "9000000222"),
    ):
        created = ctx.client.post(
            "/api/voters",
            headers=ctx.auth,
            json=voter_payload(
                voter_id=vid,
                first_name=name,
                party="TDP",
                village="ScopeVillage",
                booth="1",
                ward="1",
                constituency="Const",
                panchayath=None,
                mandal=None,
                mobile=mobile,
            ),
        )
        assert created.status_code == 201, created.text
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="cap.csv",
            payload=_csv([_row("ZZZ2000223", FirstName="OnlyInFile")]),
            source_id="test",
            explicit_scope=_scope(
                village="ScopeVillage", booth="1", ward="1", constituency="Const"
            ),
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.count_missing >= 3, (batch.count_missing, batch.scope_json)
        scope_size = batch.total_rows + batch.count_missing
        assert scope_size < 10
        percent_cap = max(1, math.ceil(scope_size * 0.1))
        assert percent_cap == 1
        with pytest.raises(ServiceError) as capped:
            import_svc.approve_batch(
                db,
                batch.id,
                manager,
                mark_missing_inactive=True,
                missing_confirm_count=batch.count_missing,
            )
        assert capped.value.status_code == 403
        # Super Admin may still approve above the per-approve safety cap.
        import_svc.approve_batch(
            db,
            batch.id,
            admin,
            mark_missing_inactive=True,
            missing_confirm_count=batch.count_missing,
        )
        assert db.get(VoterImportBatch, batch.id).mark_missing_inactive is True
    finally:
        db.close()


def test_csrf_size_check_before_bearer_exemption(ctx):
    from app.constants import IMPORT_BYTE_LIMIT
    from app.services.voter_imports.constants import MULTIPART_OVERHEAD

    oversize = IMPORT_BYTE_LIMIT + MULTIPART_OVERHEAD + 10
    # Valid bearer, no cookie — size check still runs before CSRF exemption.
    blocked = ctx.client.post(
        "/api/voters/import.csv",
        headers={**ctx.auth, "Content-Length": str(oversize)},
        content=b"x" * 16,
    )
    assert blocked.status_code == 413, blocked.text


def test_expire_stale_pending_and_approved_batches(ctx):
    from app.services.retention import SCRUBBED_MARKER_EXPIRY, expire_stale_import_batches
    import json

    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        pending = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="old-pending.csv",
            payload=_csv([_row("ZZZ2000230", FirstName="OldP")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        approved = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="old-approved.csv",
            payload=_csv([_row("ZZZ2000231", FirstName="OldA")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, approved.id, admin)
        pending.submitted_at = "2000-01-01T00:00:00+00:00"
        approved.submitted_at = "2000-01-01T00:00:00+00:00"
        db.commit()
        n = expire_stale_import_batches(db, pending_max_days=30)
        assert n >= 2
        db.refresh(pending)
        db.refresh(approved)
        assert pending.status == "expired"
        assert approved.status == "expired"
        assert pending.retention_scrubbed is True
        assert approved.retention_scrubbed is True
        assert import_svc.is_scrubbed_batch(db, pending) is True
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == pending.id)
        ).first()
        assert json.loads(row.payload_json) == SCRUBBED_MARKER_EXPIRY
    finally:
        db.close()


def test_set_row_decision_rejects_missing_and_deleted_without_flags(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id="ZZZ2000240",
            first_name="Scope",
            village="DecVil",
            booth="1",
            ward="1",
            constituency="DecConst",
            panchayath=None,
            mandal=None,
        ),
    )
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000241", first_name="Soft"),
    )
    assert ctx.client.delete("/api/voters/ZZZ2000241", headers=ctx.auth).status_code == 200
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        admin = _user(db, "admin")
        manager = _user(db, MANAGER)
        # Admin stages with confirmed scope (Manager/Admin only) so missing rows exist.
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="dec.csv",
            payload=_csv([_row("ZZZ2000241", FirstName="Restored"), _row("ZZZ2000242", FirstName="New")]),
            source_id="test",
            explicit_scope=_scope(
                village="DecVil", booth="1", ward="1", constituency="DecConst"
            ),
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        missing = db.scalars(
            select(VoterImportRow).where(
                VoterImportRow.batch_id == batch.id,
                VoterImportRow.classification == "missing",
            )
        ).first()
        deleted = db.scalars(
            select(VoterImportRow).where(
                VoterImportRow.batch_id == batch.id,
                VoterImportRow.classification == "deleted_existing",
            )
        ).first()
        assert missing is not None and deleted is not None
        with pytest.raises(ServiceError) as miss:
            import_svc.set_row_decision(db, batch.id, missing.id, manager, "approved")
        assert miss.value.status_code == 400
        with pytest.raises(ServiceError) as del_exc:
            import_svc.set_row_decision(db, batch.id, deleted.id, manager, "approved")
        assert del_exc.value.status_code == 400
        # Reject is still allowed.
        import_svc.set_row_decision(db, batch.id, missing.id, manager, "rejected")
        assert db.get(VoterImportRow, missing.id).row_decision == "rejected"
    finally:
        db.close()


def test_scope_field_length_limits(ctx):
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        with pytest.raises(ServiceError) as exc:
            import_svc.stage_import(
                db,
                manager,
                import_type="full",
                filename="long.csv",
                payload=_csv([_row("ZZZ2000250", FirstName="X")]),
                source_id="test",
                explicit_scope={"booth": "b" * 65},
                scope_confirmed=True,
                settings=APPROVAL_ON,
            )
        assert exc.value.status_code == 400
        assert "scope_booth" in (exc.value.field or "")
    finally:
        db.close()


def test_migration_0015_0016_upgrade_downgrade_upgrade(tmp_path):
    """0015 creates import tables wide; 0016 only widens change_requests.voter_id."""
    import sqlite3

    from alembic import command
    from alembic.config import Config
    from app.config import ROOT

    db_file = tmp_path / "imp-mig.db"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", "sqlite:///" + db_file.as_posix())
    command.upgrade(cfg, "0015_voter_imports")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='voter_import_batches'"
        ).fetchone()
        cols = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_import_batches)")}
        assert "32" in cols["status"]
        row_cols = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_import_rows)")}
        assert "64" in row_cols["voter_id"]
        cr = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_change_requests)")}
        assert "32" in cr["voter_id"]
    command.upgrade(cfg, "0016_import_column_widths")
    with sqlite3.connect(db_file) as conn:
        # Import widths unchanged by 0016.
        cols = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_import_batches)")}
        assert "32" in cols["status"]
        row_cols = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_import_rows)")}
        assert "64" in row_cols["voter_id"]
        cr = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_change_requests)")}
        assert "64" in cr["voter_id"]
    command.downgrade(cfg, "0015_voter_imports")
    with sqlite3.connect(db_file) as conn:
        cols = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_import_batches)")}
        assert "32" in cols["status"]
        cr = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_change_requests)")}
        assert "32" in cr["voter_id"]
    command.upgrade(cfg, "0016_import_column_widths")
    with sqlite3.connect(db_file) as conn:
        cr = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(voter_change_requests)")}
        assert "64" in cr["voter_id"]


def test_migration_0016_downgrade_aborts_when_value_too_long(tmp_path):
    import sqlite3

    from alembic import command
    from alembic.config import Config
    from app.config import ROOT

    db_file = tmp_path / "imp-wide.db"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", "sqlite:///" + db_file.as_posix())
    command.upgrade(cfg, "0016_import_column_widths")
    with sqlite3.connect(db_file) as conn:
        # Insert a retention-hashed voter_id that exceeds String(32).
        conn.execute(
            "INSERT INTO voter_change_requests ("
            "voter_id, action, status, payload_json, snapshot_json, submitted_by, submitted_at"
            ") VALUES ("
            "'h:" + ("a" * 32) + "', 'update', 'approved', '{}', '{}', 'u1', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
    with pytest.raises(Exception) as exc:
        command.downgrade(cfg, "0015_voter_imports")
    assert "Never truncating" in str(exc.value) or "exceeds" in str(exc.value).lower()


def test_user_sees_generic_reason_for_deleted_ids_manager_sees_specific(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000300", first_name="Soft", mobile="9000000300"),
    )
    assert ctx.client.delete("/api/voters/ZZZ2000300", headers=ctx.auth).status_code == 200
    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="del.csv",
            payload=_csv([_row("ZZZ2000300", FirstName="Revive")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert row.classification == "deleted_existing"
        before = __import__("json").loads(row.before_json)
        assert set(before.keys()) <= {"voter_id", "revision"}
        assert "first_name" not in before
    finally:
        db.close()

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login", data={"username": USER, "password": USER_PW}, follow_redirects=False
        ).status_code
        == 303
    )
    user_page = ctx.client.get(f"/imports/{batch.id}")
    assert "Voter ID not available" in user_page.text
    assert "Soft-deleted" not in user_page.text

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": MANAGER, "password": MANAGER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    mgr_page = ctx.client.get(f"/imports/{batch.id}")
    assert "deleted_existing" in mgr_page.text.lower() or "soft-deleted" in mgr_page.text.lower()


def test_expire_vs_commit_race_cas(ctx):
    from sqlalchemy import update

    from app.services.retention import expire_stale_import_batches

    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="race-exp.csv",
            payload=_csv([_row("ZZZ2000310", FirstName="Race")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch.id, admin)
        batch.submitted_at = "2000-01-01T00:00:00+00:00"
        db.commit()
        # Concurrent commit wins: status no longer pending/approved when expire runs.
        import_svc.commit_batch(db, batch.id, admin)
        n = expire_stale_import_batches(db, pending_max_days=30)
        db.refresh(batch)
        assert batch.status == "committed"
        assert batch.retention_scrubbed is False
        # Force an approved old batch and expire it successfully.
        batch2 = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="race-exp2.csv",
            payload=_csv([_row("ZZZ2000311", FirstName="Exp")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch2.id, admin)
        db.execute(
            update(VoterImportBatch)
            .where(VoterImportBatch.id == batch2.id)
            .values(submitted_at="2000-01-01T00:00:00+00:00")
        )
        db.commit()
        n2 = expire_stale_import_batches(db, pending_max_days=30)
        assert n2 >= 1
        db.refresh(batch2)
        assert batch2.status == "expired"
        assert batch2.retention_scrubbed is True
    finally:
        db.close()


def test_clear_blanks_always_requires_approval(ctx):
    from types import SimpleNamespace

    settings = SimpleNamespace(
        import_approval_full=False,
        import_approval_partial=False,
        import_missing_inactive_cap=500,
        import_scope_max_voters=20_000,
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="blanks.csv",
            payload=_csv([_row("ZZZ2000320", FirstName="Blank")]),
            source_id="test",
            clear_blanks=True,
            settings=settings,
        )
        assert batch.status == "pending"
        assert batch.clear_blanks is True
        assert db.get(Voter, "ZZZ2000320") is None
    finally:
        db.close()


def test_auto_commit_failure_marks_batch_failed(ctx):
    from types import SimpleNamespace
    from unittest.mock import patch

    settings = SimpleNamespace(
        import_approval_full=False,
        import_approval_partial=False,
        import_missing_inactive_cap=500,
        import_missing_inactive_daily_cap=1000,
        import_scope_max_voters=20_000,
        import_upload_rate_limit=100,
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        with patch(
            "app.services.voter_imports.commit.apply_commit_rows",
            side_effect=RuntimeError("boom"),
        ):
            with pytest.raises(ServiceError) as exc:
                import_svc.stage_import(
                    db,
                    manager,
                    import_type="full",
                    filename="fail.csv",
                    payload=_csv([_row("ZZZ2000330", FirstName="Fail")]),
                    source_id="test",
                    settings=settings,
                )
        assert exc.value.status_code == 500
        assert "auto-commit failed" in exc.value.message.lower()
        batch = db.scalars(
            select(VoterImportBatch).order_by(VoterImportBatch.id.desc())
        ).first()
        assert batch is not None
        assert batch.status == "failed"
        assert batch.payload_sha256
        note = batch.review_note or ""
        assert note.startswith("AUTO_COMMIT_FAILED:")
        assert "boom" not in note
        assert "ZZZ2000330" not in note
        # Same bytes refused on retry (idempotency).
        with pytest.raises(ServiceError) as dup:
            import_svc.stage_import(
                db,
                manager,
                import_type="full",
                filename="fail.csv",
                payload=_csv([_row("ZZZ2000330", FirstName="Fail")]),
                source_id="test",
                settings=settings,
            )
        assert dup.value.status_code == 409
    finally:
        db.close()


def test_approve_reject_commit_rollback_races(ctx):
    import threading

    from sqlalchemy.exc import OperationalError

    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000340", first_name="R", party="TDP"),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    make_user(ctx, "imp.mgrb", MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        other = _user(db, "imp.mgrb")
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="partial",
            filename="races.csv",
            payload=_csv([_row("ZZZ2000340", Party="INC")]),
            source_id="test",
            selected_fields=["party"],
            settings=APPROVAL_ON,
        )
        batch_id = batch.id
        admin_id, other_id = admin.id, other.id
    finally:
        db.close()

    def _run_cas(action: str, actor_id: int):
        """Retry SQLite lock; map ServiceError to status for race outcomes."""
        from app.models import User

        last_lock = None
        for attempt in range(8):
            s = database.SessionLocal()
            try:
                actor = s.get(User, actor_id)
                try:
                    if action == "approve":
                        import_svc.approve_batch(s, batch_id, actor)
                    else:
                        import_svc.reject_batch(s, batch_id, actor, review_note="no")
                    return "ok"
                except ServiceError as exc:
                    return exc.status_code
                except OperationalError as exc:
                    last_lock = exc
                    if "locked" not in str(exc).lower():
                        raise
                    time.sleep(0.05 * (attempt + 1))
            finally:
                s.close()
        raise last_lock  # pragma: no cover

    # approve vs reject
    barrier = threading.Barrier(2)
    outcomes: list[str | int] = []
    lock = threading.Lock()

    def _approve():
        barrier.wait(timeout=5)
        result = _run_cas("approve", admin_id)
        with lock:
            outcomes.append("approve" if result == "ok" else result)

    def _reject():
        barrier.wait(timeout=5)
        result = _run_cas("reject", other_id)
        with lock:
            outcomes.append("reject" if result == "ok" else result)

    threads = [threading.Thread(target=_approve), threading.Thread(target=_reject)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert outcomes.count(409) == 1
    assert ("approve" in outcomes) ^ ("reject" in outcomes)

    db = database.SessionLocal()
    try:
        from app.models import User

        batch = db.get(VoterImportBatch, batch_id)
        if batch.status == "rejected":
            return
        assert batch.status == "approved"
        # commit vs second commit
        import_svc.commit_batch(db, batch_id, db.get(User, admin_id))
        with pytest.raises(ServiceError) as again:
            import_svc.commit_batch(db, batch_id, db.get(User, other_id))
        assert again.value.status_code == 409
        # commit-vs-rollback: already committed; rollback then second rollback races
        import_svc.rollback_batch(db, batch_id, db.get(User, admin_id), review_note="undo")
        with pytest.raises(ServiceError) as rb:
            import_svc.rollback_batch(db, batch_id, db.get(User, admin_id), review_note="again")
        assert rb.value.status_code == 409
    finally:
        db.close()


def test_migration_0017_upgrade_downgrade(tmp_path):
    import sqlite3

    from alembic import command
    from alembic.config import Config
    from app.config import ROOT

    db_file = tmp_path / "imp-17.db"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", "sqlite:///" + db_file.as_posix())
    command.upgrade(cfg, "0016_import_column_widths")
    with sqlite3.connect(db_file) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(voter_import_batches)")}
        assert "retention_scrubbed" not in cols
    command.upgrade(cfg, "0017_import_scrub_expired")
    with sqlite3.connect(db_file) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(voter_import_batches)")}
        assert "retention_scrubbed" in cols
    command.downgrade(cfg, "0016_import_column_widths")
    with sqlite3.connect(db_file) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(voter_import_batches)")}
        assert "retention_scrubbed" not in cols
    command.upgrade(cfg, "0017_import_scrub_expired")
    with sqlite3.connect(db_file) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(voter_import_batches)")}
        assert "retention_scrubbed" in cols


def test_partial_does_not_persist_scope_json(ctx):
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="partial",
            filename="noscope.csv",
            payload=_csv([_row("ZZZ2000350", Party="INC")]),
            source_id="test",
            selected_fields=["party"],
            explicit_scope={"village": "X"},
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.scope_json is None
        assert batch.scope_confirmed is False
    finally:
        db.close()


def test_import_csv_rejects_xlsx_with_415(ctx, monkeypatch):
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_FULL", "false")
    # Minimal ZIP/xlsx magic
    fake_xlsx = b"PK\x03\x04" + b"\x00" * 32
    resp = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("book.xlsx", fake_xlsx, "application/vnd.ms-excel")},
    )
    assert resp.status_code == 415


def _assert_no_raw_epic_in_import_tables(db, *epic_ids: str) -> None:
    """Fail if any raw EPIC remains in import batch/row text columns."""
    batches = list(db.scalars(select(VoterImportBatch)).all())
    rows = list(db.scalars(select(VoterImportRow)).all())
    blobs: list[str] = []
    for b in batches:
        for val in (
            b.filename,
            b.review_note,
            b.rollback_skipped_json,
            b.scope_json,
        ):
            if val:
                blobs.append(str(val))
    for r in rows:
        for val in (
            r.voter_id,
            r.invalid_reason,
            r.payload_json,
            r.before_json,
            r.diff_json,
        ):
            if val:
                blobs.append(str(val))
    haystack = "\n".join(blobs)
    for epic in epic_ids:
        assert epic not in haystack, f"raw EPIC {epic} still present after scrub/expiry"


def test_expiry_scrubs_all_epic_surfaces(ctx):
    from app.services.retention import expire_stale_import_batches, retention_hash_salt

    make_user(ctx, USER, USER_PW, role="user")
    epic = "ZZZ2000500"
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename=f"{epic}-upload.csv",
            payload=_csv([_row(epic, FirstName="Keep")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        # Plant a rollback_skipped entry with a raw EPIC to prove scrubbing.
        batch.rollback_skipped_json = (
            '[{"voter_id":"' + epic + '","reason":"edited_after_commit","row_id":1}]'
        )
        batch.submitted_at = "2000-01-01T00:00:00+00:00"
        db.commit()
        expire_stale_import_batches(
            db, pending_max_days=30, hash_salt=retention_hash_salt("test-secret-key-0123456789")
        )
        db.expire_all()
        _assert_no_raw_epic_in_import_tables(db, epic)
        fresh = db.get(VoterImportBatch, batch.id)
        assert fresh.status == "expired"
        assert fresh.filename.startswith("scrubbed-")
        assert fresh.rollback_skipped_json is None or epic not in fresh.rollback_skipped_json
    finally:
        db.close()


def test_user_import_detail_matches_api_visibility(ctx):
    """role=user can read full VoterPublic; import diffs show those fields, mobile masked."""
    epic = "ZZZ2000510"
    created = ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id=epic,
            first_name="VisName",
            caste="VisCaste",
            party="TDP",
            mobile="9000000510",
            street="VisStreet",
        ),
    )
    assert created.status_code in (200, 201), created.text
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="partial",
            filename="vis.csv",
            payload=_csv([_row(epic, Party="INC", Mobile="9000000511")]),
            source_id="test",
            selected_fields=["party", "mobile"],
            settings=APPROVAL_ON,
        )
        bid = batch.id
    finally:
        db.close()

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login", data={"username": USER, "password": USER_PW}, follow_redirects=False
        ).status_code
        == 303
    )
    # API visibility for role=user
    token = ctx.client.post(
        "/api/auth/login", json={"username": USER, "password": USER_PW}
    ).json()["access_token"]
    api = ctx.client.get(f"/api/voters/{epic}", headers={"Authorization": f"Bearer {token}"})
    assert api.status_code == 200
    body = api.json()
    assert body["first_name"] == "VisName"
    assert body["caste"] == "VisCaste"
    assert body["party"] == "TDP"
    assert body["mobile"] == "9000000510"
    assert body["street"] == "VisStreet"

    page = ctx.client.get(f"/imports/{bid}")
    assert page.status_code == 200
    # Existing party/name/caste are API-visible → allowed in diffs; mobile masked.
    assert "INC" in page.text or "party" in page.text.lower()
    assert "9000000510" not in page.text
    assert "0510" in page.text or "****" in page.text or "masked" in page.text.lower() or "510" in page.text


def test_missing_inactive_daily_cap_blocks_manager_at_commit(ctx, monkeypatch):
    """Daily cap is enforced at commit against rows actually marked inactive (ledger)."""
    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_DAILY_CAP", "1")
    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP", "500")
    from app.config import load_settings

    load_settings.cache_clear() if hasattr(load_settings, "cache_clear") else None

    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    make_user(ctx, "imp.admin2", "imp-admin2-pass-123", role="admin")
    # 20 live voters → 10% approve cap allows missing=2; daily cap=1 blocks Manager at commit.
    for i in range(20):
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(
                    voter_id=f"ZZZ20006{i:02d}",
                    first_name=f"S{i}",
                    village="CapVillage",
                    party="TDP",
                ),
            ).status_code
            in (200, 201)
        )
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        admin2 = _user(db, "imp.admin2")
        # Admin stages confirmed scope (User cannot); Manager enables mark-missing on approve
        # so the daily ledger charges the Manager (reviewed_by).
        file_rows = [
            _row(f"ZZZ20006{i:02d}", FirstName=f"S{i}", Village="CapVillage")
            for i in range(18)
        ]
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="cap.csv",
            payload=_csv(file_rows),
            source_id="test",
            explicit_scope={"village": "CapVillage"},
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.count_missing == 2
        import_svc.approve_batch(
            db,
            batch.id,
            manager,
            mark_missing_inactive=True,
            missing_confirm_count=2,
        )
        with pytest.raises(ServiceError) as exc:
            import_svc.commit_batch(db, batch.id, manager)
        assert exc.value.status_code == 403
        assert "24-hour" in exc.value.message or "cap" in exc.value.message.lower()
        assert db.get(VoterImportBatch, batch.id).status == "approved"
        # Exemption follows the charged Manager — Super Admin committer is still rejected.
        with pytest.raises(ServiceError) as admin_exc:
            import_svc.commit_batch(db, batch.id, admin2)
        assert admin_exc.value.status_code == 403
        assert db.get(VoterImportBatch, batch.id).status == "approved"
    finally:
        db.close()
        if hasattr(load_settings, "cache_clear"):
            load_settings.cache_clear()


def test_other_users_batch_is_404_not_403(ctx):
    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, "imp.other", USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="oracle.csv",
            payload=_csv([_row("ZZZ2000700", FirstName="O")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        bid = batch.id
    finally:
        db.close()
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": "imp.other", "password": USER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    resp = ctx.client.get(f"/imports/{bid}")
    assert resp.status_code == 404


def test_default_approval_gates_stage_without_commit(ctx):
    """With approval gates ON (product default), uploads stage and do not write voters."""
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="gate-on.csv",
            payload=_csv([_row("ZZZ2000710", FirstName="Gate")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        assert batch.status == "pending"
        assert db.get(Voter, "ZZZ2000710") is None
    finally:
        db.close()


def test_restore_soft_deleted_blank_is_local_does_not_flip(ctx):
    """HIGH#1: blank is_local on restore must not overwrite Non-Local → Local."""
    created = ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id="ZZZ2000800",
            first_name="SoftLocal",
            is_local=False,
            party="TDP",
        ),
    )
    assert created.status_code == 201, created.text
    assert ctx.client.delete("/api/voters/ZZZ2000800", headers=ctx.auth).status_code == 200
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        # Blank Local/Non-Local in file; clear_blanks=False (default).
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="restore-blank-local.csv",
            payload=_csv(
                [_row("ZZZ2000800", FirstName="SoftLocal", **{"Local/Non-Local": ""})]
            ),
            source_id="test",
            clear_blanks=False,
            settings=APPROVAL_ON,
        )
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).one()
        assert row.classification == "deleted_existing"
        payload = __import__("json").loads(row.payload_json)
        assert "is_local" not in payload
        import_svc.approve_batch(db, batch.id, admin, restore_deleted=True)
        import_svc.commit_batch(db, batch.id, admin)
        live = db.get(Voter, "ZZZ2000800")
        assert live.deleted_at is None
        assert live.is_local is False  # still Non-Local
    finally:
        db.close()


def test_concurrent_missing_daily_cap_at_commit(ctx, monkeypatch):
    """MEDIUM#4: concurrent commits cannot both exceed the Manager daily ledger cap."""
    import threading

    from sqlalchemy.exc import OperationalError

    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_DAILY_CAP", "1")
    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP", "500")
    from app.config import load_settings

    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()

    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    # Two disjoint scopes, one missing each → planned=1 per batch; cap=1 total.
    for vid, village in (("ZZZ2000810", "CapA"), ("ZZZ2000811", "CapB")):
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(voter_id=vid, first_name="C", village=village),
            ).status_code
            in (200, 201)
        )
        # Extra live voter in each village so scope has a missing row when file is empty-ish.
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(
                    voter_id=vid.replace("810", "820").replace("811", "821"),
                    first_name="Keep",
                    village=village,
                ),
            ).status_code
            in (200, 201)
        )

    db = database.SessionLocal()
    try:
        admin = _user(db, "admin")
        manager = _user(db, MANAGER)
        batch_ids = []
        for keep_id, village in (("ZZZ2000820", "CapA"), ("ZZZ2000821", "CapB")):
            batch = import_svc.stage_import(
                db,
                admin,
                import_type="full",
                filename=f"{village}.csv",
                payload=_csv([_row(keep_id, FirstName="Keep", Village=village)]),
                source_id="test",
                explicit_scope={"village": village},
                scope_confirmed=True,
                settings=APPROVAL_ON,
            )
            assert batch.count_missing == 1
            import_svc.approve_batch(
                db,
                batch.id,
                manager,
                mark_missing_inactive=True,
                missing_confirm_count=1,
            )
            batch_ids.append(batch.id)
        manager_id = manager.id
    finally:
        db.close()

    barrier = threading.Barrier(2)
    outcomes: list[str | int] = []
    lock = threading.Lock()

    def _commit(batch_id: int):
        barrier.wait(timeout=5)
        last_lock = None
        for attempt in range(8):
            s = database.SessionLocal()
            try:
                from app.models import User

                actor = s.get(User, manager_id)
                try:
                    import_svc.commit_batch(s, batch_id, actor)
                    with lock:
                        outcomes.append("ok")
                    return
                except ServiceError as exc:
                    with lock:
                        outcomes.append(exc.status_code)
                    return
                except OperationalError as exc:
                    last_lock = exc
                    if "locked" not in str(exc).lower():
                        raise
                    time.sleep(0.05 * (attempt + 1))
            finally:
                s.close()
        raise last_lock  # pragma: no cover

    threads = [threading.Thread(target=_commit, args=(bid,)) for bid in batch_ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert outcomes.count("ok") == 1
    assert outcomes.count(403) == 1
    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()


def test_gate_off_auto_commit_all_paths_user_stages(ctx, monkeypatch):
    """MEDIUM#5: gate off → Manager/Admin auto-commit on API/legacy/web; User always stages."""
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_FULL", "false")
    from app.config import load_settings

    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()

    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")

    # API admin (gate off) auto-commits.
    api = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={
            "file": (
                "a.csv",
                _csv([_row("ZZZ2000830", FirstName="ApiAuto")]),
                "text/csv",
            )
        },
    )
    assert api.status_code == 200, api.text
    body = api.json()
    assert body["imported"] >= 1
    assert ctx.client.get("/api/voters/ZZZ2000830", headers=ctx.auth).status_code == 200

    # stage_import User always pending even when gate off.
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="user.csv",
            payload=_csv([_row("ZZZ2000831", FirstName="UserStage")]),
            source_id="test",
            settings=APPROVAL_OFF,
        )
        assert batch.status == "pending"
        assert db.get(Voter, "ZZZ2000831") is None
    finally:
        db.close()

    # Legacy POST redirects to batch; admin auto-commits when gate off.
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": "admin", "password": "admin-pass-123"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get("/import/legacy").text)
    legacy = ctx.client.post(
        "/import/legacy",
        data={"csrf_token": token},
        files={
            "file": (
                "l.csv",
                _csv([_row("ZZZ2000832", FirstName="LegacyAuto")]),
                "text/csv",
            )
        },
        follow_redirects=False,
    )
    assert legacy.status_code == 303
    assert legacy.headers["location"].startswith("/imports/")
    bid = int(legacy.headers["location"].rstrip("/").split("/")[-1])
    db = database.SessionLocal()
    try:
        assert db.get(VoterImportBatch, bid).status == "committed"
        assert db.get(Voter, "ZZZ2000832") is not None
    finally:
        db.close()

    # POST /import same semantics.
    token = csrf_from_page(ctx.client.get("/imports/new").text)
    web = ctx.client.post(
        "/import",
        data={"csrf_token": token, "import_type": "full"},
        files={
            "file": (
                "w.csv",
                _csv([_row("ZZZ2000833", FirstName="WebAuto")]),
                "text/csv",
            )
        },
        follow_redirects=False,
    )
    assert web.status_code == 303
    wbid = int(web.headers["location"].rstrip("/").split("/")[-1])
    db = database.SessionLocal()
    try:
        assert db.get(VoterImportBatch, wbid).status == "committed"
        assert db.get(Voter, "ZZZ2000833") is not None
    finally:
        db.close()
    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()


def test_api_imported_omits_deleted_existing_unless_restore(ctx, monkeypatch):
    """MEDIUM#6: API imported count excludes deleted_existing unless restore_deleted."""
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_FULL", "true")
    assert (
        ctx.client.post(
            "/api/voters",
            headers=ctx.auth,
            json=voter_payload(voter_id="ZZZ2000840", first_name="Del"),
        ).status_code
        == 201
    )
    assert ctx.client.delete("/api/voters/ZZZ2000840", headers=ctx.auth).status_code == 200
    payload = _csv(
        [
            _row("ZZZ2000840", FirstName="Del"),
            _row("ZZZ2000841", FirstName="BrandNew"),
        ]
    )
    api = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("d.csv", payload, "text/csv")},
    )
    assert api.status_code == 202, api.text
    body = api.json()
    assert body["count_deleted_existing"] == 1
    assert body["count_new"] == 1
    # deleted_existing not counted in imported without restore_deleted.
    assert body["imported"] == 1


def test_xlsx_zip_bomb_rejected_by_stream_guard(ctx, monkeypatch):
    """MEDIUM#7: zip-bomb with tiny compressed / huge declared size is rejected while streaming."""
    import struct
    import zlib

    monkeypatch.setattr("app.services.impex.XLSX_UNPACKED_LIMIT", 1024)

    # Build a minimal ZIP with one stored entry whose compressed stream expands past the limit.
    # Use DEFLATE with a highly compressible payload so the upload stays small.
    raw = b"A" * 50_000
    compressed = zlib.compress(raw, 9)[2:-4]  # raw deflate stream (strip zlib wrapper)

    def _u32(n: int) -> bytes:
        return struct.pack("<I", n)

    def _u16(n: int) -> bytes:
        return struct.pack("<H", n)

    name = b"xl/big.bin"
    # Local file header with lied file_size (small) — guard must not trust it.
    local = (
        b"PK\x03\x04"
        + _u16(20)
        + _u16(0)
        + _u16(8)  # deflate
        + _u16(0)
        + _u16(0)
        + _u32(0)  # crc placeholder
        + _u32(len(compressed))
        + _u32(100)  # lied uncompressed size in header
        + _u16(len(name))
        + _u16(0)
        + name
        + compressed
    )
    # Central directory
    crc = zlib.crc32(raw) & 0xFFFFFFFF
    central = (
        b"PK\x01\x02"
        + _u16(20)
        + _u16(20)
        + _u16(0)
        + _u16(8)
        + _u16(0)
        + _u16(0)
        + _u32(crc)
        + _u32(len(compressed))
        + _u32(len(raw))  # real size in central dir — still must stream-check
        + _u16(len(name))
        + _u16(0)
        + _u16(0)
        + _u16(0)
        + _u16(0)
        + _u32(0)
        + _u32(0)
        + name
    )
    end = (
        b"PK\x05\x06"
        + _u16(0)
        + _u16(0)
        + _u16(1)
        + _u16(1)
        + _u32(len(central))
        + _u32(len(local))
        + _u16(0)
    )
    bomb = local + central + end
    from app.services.impex import ImportRejected, _materialize_xlsx_under_cap

    with pytest.raises(ImportRejected) as exc:
        _materialize_xlsx_under_cap(bomb)
    assert "too large" in exc.value.message.lower()


def test_normalize_compare_snapshot_invalid_is_not_raw_fallback():
    """MEDIUM#8: validate_write failure → None (no raw fallback / spurious matched_changed)."""
    from app.services.voter_imports.parse import field_diff, normalize_compare_snapshot

    assert normalize_compare_snapshot({"age": "not-a-number", "first_name": "X"}) is None
    diffs = field_diff(
        {"age": 40, "first_name": "A"},
        {"age": "nope", "first_name": "A", "voter_id": "ZZZ2000850"},
        fields=None,
        clear_blanks=False,
        supplied_keys={"age", "first_name"},
    )
    assert diffs is None


def test_imports_list_status_filter_includes_expired(ctx):
    """LOW#14: expired is a selectable status filter on /imports."""
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": "admin", "password": "admin-pass-123"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    page = ctx.client.get("/imports")
    assert page.status_code == 200
    assert 'value="expired"' in page.text


def test_pull_high_water_never_skips_uncommitted_revisions(ctx):
    """HIGH#1: pull between allocate and apply must not advance past committed voters."""
    from app.models import User
    from app.services.revision import allocate_revisions, current_revision, pull_high_water_revision
    from app.services.sync import pull_changes

    db = database.SessionLocal()
    try:
        admin = db.query(User).filter_by(username="admin").one()
        before = current_revision(db)
        # Mid-flow allocation without matching voter writes (historical bug shape).
        allocate_revisions(db, 3)
        db.commit()
        mid = current_revision(db)
        assert mid == before + 3
        hw = pull_high_water_revision(db)
        assert hw <= before, (hw, before, mid)
    finally:
        db.close()

    created = ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000901", first_name="SyncHW"),
    )
    assert created.status_code == 201, created.text

    db = database.SessionLocal()
    try:
        admin = db.query(User).filter_by(username="admin").one()
        max_voter = db.query(Voter).order_by(Voter.revision.desc()).first().revision
        hw2 = pull_high_water_revision(db)
        assert hw2 == min(current_revision(db), max_voter)
        pull = pull_changes(db, since=before, limit=50, user=admin)
        assert pull.server_revision == hw2
        assert any(c.voter_id == "ZZZ2000901" for c in pull.changes)
        # Cursor must not jump over the uncommitted allocated gap as if applied.
        assert pull.server_revision < mid or hw2 == max_voter
    finally:
        db.close()


def test_hard_deleted_restore_rejected_and_clear_deleted_keeps_hard_flag(ctx):
    """MEDIUM#1: reject hard_deleted restores; clear_deleted never clears hard_deleted_at."""
    from app.models import User
    from app.services.voter_imports.constants import CLASS_INVALID, REASON_HARD_DELETED
    from app.services.voter_imports.writes import cas_update_voter

    created = ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000902", first_name="HardMe"),
    )
    assert created.status_code == 201, created.text
    assert ctx.client.delete("/api/voters/ZZZ2000902", headers=ctx.auth).status_code == 200
    assert (
        ctx.client.post("/api/voters/ZZZ2000902/hard-delete", headers=ctx.auth).status_code
        == 200
    )

    db = database.SessionLocal()
    try:
        admin = db.query(User).filter_by(username="admin").one()
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="hard.csv",
            payload=_csv([_row("ZZZ2000902", FirstName="Revive")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        rows = list(
            db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
        )
        assert any(
            r.classification == CLASS_INVALID and r.invalid_reason == REASON_HARD_DELETED
            for r in rows
        ), [(r.classification, r.invalid_reason) for r in rows]

        voter = db.get(Voter, "ZZZ2000902")
        assert voter is not None and voter.hard_deleted_at is not None
        stamp = voter.hard_deleted_at
        cas_update_voter(
            db,
            voter,
            expected_revision=voter.revision,
            payload={"first_name": "Nope"},
            source_id="test",
            clear_deleted=True,
        )
        db.flush()
        assert voter.hard_deleted_at == stamp
        assert voter.deleted_at is None
        db.rollback()
    finally:
        db.close()


def test_non_reviewer_approve_commit_reject_row_decision_are_403(ctx):
    """L5: approve/reject/commit/row-decision return a real 403 for non-reviewers."""
    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="partial",
            filename="n.csv",
            payload=_csv([_row("ZZZ2000901", Party="TDP")]),
            source_id="test",
            settings=APPROVAL_ON,
            selected_fields=["party"],
        )
        batch_id = batch.id
        row_id = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch_id)
        ).first().id
    finally:
        db.close()

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": USER, "password": USER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    token = csrf_from_page(ctx.client.get(f"/imports/{batch_id}").text)
    for path, data in (
        (f"/imports/{batch_id}/approve", {"csrf_token": token}),
        (f"/imports/{batch_id}/reject", {"csrf_token": token, "review_note": "no"}),
        (f"/imports/{batch_id}/commit", {"csrf_token": token}),
        (
            f"/imports/{batch_id}/rows/{row_id}/decision",
            {"csrf_token": token, "row_decision": "approved"},
        ),
    ):
        resp = ctx.client.post(path, data=data, follow_redirects=False)
        assert resp.status_code == 403, path


def test_import_retention_runs_when_request_retention_disabled(ctx, monkeypatch):
    """H1: import scrub/expire still run when request_retention_days < 1."""
    from datetime import datetime, timedelta, timezone

    from app.services.retention import run_import_retention_pass
    from app.validation import dump_dt

    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="old.csv",
            payload=_csv([_row("ZZZ2000910", FirstName="Old")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        # Age the batch past pending max days.
        old = dump_dt(datetime.now(timezone.utc) - timedelta(days=40))
        batch.submitted_at = old
        db.commit()
        bid = batch.id
        # Request retention disabled must not block import expiry.
        count = run_import_retention_pass(
            db,
            import_retention_days=180,
            pending_max_days=30,
            hash_salt="test-salt",
        )
        assert count >= 1
        db.refresh(batch)
        assert batch.status == "expired"
        assert batch.retention_scrubbed is True
        assert bid == batch.id
    finally:
        db.close()


def test_ctx_approval_on_stages_api_import(ctx_approval_on):
    """M7: approval-ON fixture leaves Full gate required (API returns 202)."""
    api = ctx_approval_on.client.post(
        "/api/voters/import.csv",
        headers=ctx_approval_on.auth,
        files={
            "file": (
                "g.csv",
                _csv([_row("ZZZ2000920", FirstName="GateOn")]),
                "text/csv",
            )
        },
    )
    assert api.status_code == 202, api.text
    assert api.json()["status"] == "pending"
    assert ctx_approval_on.client.get(
        "/api/voters/ZZZ2000920", headers=ctx_approval_on.auth
    ).status_code == 404


def test_cookie_and_bearer_together_on_import(ctx):
    """M7: cookie + Bearer on an import POST still enforces CSRF (dual-auth)."""
    from tests.conftest import csrf_from_page

    login = ctx.client.post(
        "/login",
        data={"username": "admin", "password": "admin-pass-123"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    csrf = csrf_from_page(ctx.client.get("/imports/new").text)
    ctx.client.keep_session_with_bearer = True
    try:
        no_csrf = ctx.client.post(
            "/api/voters/import.csv",
            headers=ctx.auth,
            files={
                "file": (
                    "c.csv",
                    _csv([_row("ZZZ2000930", FirstName="Dual")]),
                    "text/csv",
                )
            },
        )
        assert no_csrf.status_code == 403
        with_csrf = ctx.client.post(
            "/api/voters/import.csv",
            headers={**ctx.auth, "X-CSRF-Token": csrf},
            files={
                "file": (
                    "c2.csv",
                    _csv([_row("ZZZ2000931", FirstName="DualOk")]),
                    "text/csv",
                )
            },
        )
        assert with_csrf.status_code in (200, 202), with_csrf.text
    finally:
        ctx.client.keep_session_with_bearer = False


def test_partially_rolled_back_can_retry_rollback(ctx):
    """H3: retry finishes as rolled_back once the conflicted row is resolvable."""
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000940", first_name="Keep"),
    )
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        admin = _user(db, "admin")
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="rb.csv",
            payload=_csv(
                [
                    _row("ZZZ2000940", FirstName="Changed"),
                    _row("ZZZ2000941", FirstName="NewOne"),
                ]
            ),
            source_id="test",
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(db, batch.id, admin)
        import_svc.commit_batch(db, batch.id, admin)
        new_row = db.scalars(
            select(VoterImportRow).where(
                VoterImportRow.batch_id == batch.id,
                VoterImportRow.voter_id == "ZZZ2000941",
            )
        ).one()
        applied = new_row.applied_revision
        assert applied is not None
        # Simulate an edited-after-commit skip by bumping revision on the new voter.
        new_v = db.get(Voter, "ZZZ2000941")
        assert new_v is not None
        new_v.first_name = "Edited"
        new_v.revision = (new_v.revision or 0) + 10
        db.commit()
        rolled = import_svc.rollback_batch(db, batch.id, admin, review_note="first")
        assert rolled.status == "partially_rolled_back"
        assert rolled.rollback_skipped_json is not None
        # Resolve the conflict so retry can finish.
        db.refresh(new_row)
        assert new_row.applied_revision == applied
        new_v = db.get(Voter, "ZZZ2000941")
        assert new_v is not None
        new_v.revision = applied
        db.commit()
        again = import_svc.rollback_batch(db, batch.id, admin, review_note="retry")
        assert again.status == "rolled_back"
        assert again.rollback_skipped_json is None
        db.refresh(new_row)
        assert new_row.applied_revision is None
    finally:
        db.close()


def test_failed_batch_is_age_scrubbed(ctx):
    """Failed batches scrub immediately (L3) and remain in age-scrub decided statuses."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.services.retention import IMPORT_DECIDED_STATUSES, scrub_expired_import_batches
    from app.validation import dump_dt

    assert "failed" in IMPORT_DECIDED_STATUSES
    settings = SimpleNamespace(
        import_approval_full=False,
        import_approval_partial=False,
        import_missing_inactive_cap=500,
        import_missing_inactive_daily_cap=1000,
        import_scope_max_voters=20_000,
        import_upload_rate_limit=100,
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        with patch(
            "app.services.voter_imports.commit.apply_commit_rows",
            side_effect=RuntimeError("boom"),
        ):
            with pytest.raises(ServiceError):
                import_svc.stage_import(
                    db,
                    manager,
                    import_type="full",
                    filename="scrub-me.csv",
                    payload=_csv([_row("ZZZ2000950", FirstName="ScrubMe", Mobile="9000000950")]),
                    source_id="test",
                    settings=settings,
                )
        batch = db.scalars(
            select(VoterImportBatch).order_by(VoterImportBatch.id.desc())
        ).first()
        assert batch is not None and batch.status == "failed"
        assert batch.retention_scrubbed is True
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).first()
        assert row is not None
        assert "9000000950" not in (row.payload_json or "")
        assert "ZZZ2000950" not in (row.voter_id or "")
        # Age path still selects failed batches when the scrub flag was cleared.
        batch.retention_scrubbed = False
        batch.submitted_at = dump_dt(datetime.now(timezone.utc) - timedelta(days=200))
        if batch.reviewed_at:
            batch.reviewed_at = batch.submitted_at
        # Re-introduce a payload so the age scrub has work (immediate scrub already ran).
        row.payload_json = '{"FirstName":"ScrubMe","Mobile":"9000000950"}'
        row.voter_id = "ZZZ2000950"
        db.commit()
        n = scrub_expired_import_batches(db, 180, hash_salt="test-salt")
        assert n >= 1
        db.refresh(batch)
        db.refresh(row)
        assert batch.retention_scrubbed is True
        assert "9000000950" not in (row.payload_json or "")
        assert "ZZZ2000950" not in (row.voter_id or "")
    finally:
        db.close()


def test_auto_commit_failure_review_note_has_no_pii(ctx):
    """Failed auto-commit: review_note + logs carry only AUTO_COMMIT_FAILED:ExcClass."""
    import logging
    from types import SimpleNamespace
    from unittest.mock import patch

    epic = "ZZZ2000951"
    mobile = "9000000951"
    settings = SimpleNamespace(
        import_approval_full=False,
        import_approval_partial=False,
        import_missing_inactive_cap=500,
        import_missing_inactive_daily_cap=1000,
        import_scope_max_voters=20_000,
        import_upload_rate_limit=100,
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    recovery_logger = logging.getLogger("nathavaram.voter_imports")
    try:
        manager = _user(db, MANAGER)
        with (
            patch.object(recovery_logger, "error") as mock_error,
            patch.object(recovery_logger, "exception") as mock_exception,
            patch(
                "app.services.voter_imports.commit.apply_commit_rows",
                side_effect=RuntimeError(f"IntegrityError: UNIQUE {epic} mobile={mobile}"),
            ),
        ):
            with pytest.raises(ServiceError):
                import_svc.stage_import(
                    db,
                    manager,
                    import_type="full",
                    filename="pii.csv",
                    payload=_csv([_row(epic, FirstName="Secret", Mobile=mobile)]),
                    source_id="test",
                    settings=settings,
                )
        batch = db.scalars(
            select(VoterImportBatch).order_by(VoterImportBatch.id.desc())
        ).first()
        assert batch is not None
        note = batch.review_note or ""
        assert note == "AUTO_COMMIT_FAILED:RuntimeError"
        assert epic not in note
        assert mobile not in note
        assert "Secret" not in note
        assert "IntegrityError" not in note
        assert batch.retention_scrubbed is True
        mock_exception.assert_not_called()
        mock_error.assert_called_once_with(
            "import auto-commit failed reason=%s exc_type=%s",
            "AUTO_COMMIT_FAILED",
            "RuntimeError",
        )
        rendered = mock_error.call_args[0][0] % mock_error.call_args[0][1:]
        assert rendered == (
            "import auto-commit failed reason=AUTO_COMMIT_FAILED exc_type=RuntimeError"
        )
        assert epic not in rendered
        assert mobile not in rendered
        assert "exc_info" not in (mock_error.call_args.kwargs or {})
    finally:
        db.close()

    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": MANAGER, "password": MANAGER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    detail = ctx.client.get(f"/imports/{batch.id}")
    assert detail.status_code == 200
    assert "IntegrityError" not in detail.text
    assert f"UNIQUE {epic}" not in detail.text
    assert f"mobile={mobile}" not in detail.text
    assert epic not in detail.text
    assert "AUTO_COMMIT_FAILED:RuntimeError" in detail.text or "failed" in detail.text.lower()


def test_daily_cap_reservation_reversed_when_apply_fails(ctx, monkeypatch):
    """M1: SQLite early ledger insert is reversed when apply fails after reserve."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.models import ImportMissingInactiveLedger

    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_DAILY_CAP", "1000")
    from app.config import load_settings

    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()

    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    for vid in ("ZZZ2000960", "ZZZ2000961"):
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(voter_id=vid, first_name="C", village="RevCap"),
            ).status_code
            in (200, 201)
        )
    db = database.SessionLocal()
    try:
        admin = _user(db, "admin")
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="rev.csv",
            payload=_csv([_row("ZZZ2000961", FirstName="Keep", Village="RevCap")]),
            source_id="test",
            explicit_scope={"village": "RevCap"},
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.count_missing == 1
        import_svc.approve_batch(
            db,
            batch.id,
            manager,
            mark_missing_inactive=True,
            missing_confirm_count=1,
        )
        with patch(
            "app.services.voter_imports.apply.apply_commit_rows",
            side_effect=RuntimeError("apply boom"),
        ):
            with pytest.raises(RuntimeError):
                import_svc.commit_batch(db, batch.id, manager)
        assert (
            db.scalar(
                select(ImportMissingInactiveLedger).where(
                    ImportMissingInactiveLedger.batch_id == batch.id
                )
            )
            is None
        )
        db.refresh(batch)
        assert batch.status == "approved"
    finally:
        db.close()
        if hasattr(load_settings, "cache_clear"):
            load_settings.cache_clear()


def test_commit_expired_batch_does_not_leave_ledger_charge(ctx):
    """M1: committing a scrubbed/expired batch fails without leaving a ledger row."""
    from app.models import ImportMissingInactiveLedger

    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    for vid in ("ZZZ2000970", "ZZZ2000971"):
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(voter_id=vid, first_name="E", village="ExpCap"),
            ).status_code
            in (200, 201)
        )
    db = database.SessionLocal()
    try:
        admin = _user(db, "admin")
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="exp.csv",
            payload=_csv([_row("ZZZ2000971", FirstName="Keep", Village="ExpCap")]),
            source_id="test",
            explicit_scope={"village": "ExpCap"},
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        import_svc.approve_batch(
            db,
            batch.id,
            manager,
            mark_missing_inactive=True,
            missing_confirm_count=1,
        )
        batch.retention_scrubbed = True
        db.commit()
        with pytest.raises(ServiceError) as exc:
            import_svc.commit_batch(db, batch.id, manager)
        assert exc.value.status_code == 409
        assert (
            db.scalar(
                select(ImportMissingInactiveLedger).where(
                    ImportMissingInactiveLedger.batch_id == batch.id
                )
            )
            is None
        )
    finally:
        db.close()


def test_import_rate_limit_counts_rejected_attempts(ctx, monkeypatch):
    """M2: rate limit checked before parse; rejected uploads still count."""
    monkeypatch.setenv("NATHAVARAM_IMPORT_UPLOAD_RATE_LIMIT", "2")
    from app.config import load_settings

    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()

    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        settings = load_settings()
        # Two rejected parses (not CSV) still consume the budget.
        for _ in range(2):
            with pytest.raises(Exception):
                import_svc.stage_import(
                    db,
                    manager,
                    import_type="full",
                    filename="bad.bin",
                    payload=b"\x00\x01not-a-csv",
                    source_id="test",
                    settings=settings,
                )
        with pytest.raises(ServiceError) as exc:
            import_svc.stage_import(
                db,
                manager,
                import_type="full",
                filename="ok.csv",
                payload=_csv([_row("ZZZ2000980", FirstName="Rate")]),
                source_id="test",
                settings=settings,
            )
        assert exc.value.status_code == 429
    finally:
        db.close()
        if hasattr(load_settings, "cache_clear"):
            load_settings.cache_clear()


def test_pending_filename_redacted_for_non_reviewer(ctx):
    """L11: pending/approved filenames are redacted for non-reviewers."""
    make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="secret-roster.csv",
            payload=_csv([_row("ZZZ2000990", FirstName="Hide")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        bid = batch.id
    finally:
        db.close()
    ctx.client.cookies.clear()
    assert (
        ctx.client.post(
            "/login",
            data={"username": USER, "password": USER_PW},
            follow_redirects=False,
        ).status_code
        == 303
    )
    detail = ctx.client.get(f"/imports/{bid}")
    assert detail.status_code == 200
    assert "secret-roster.csv" not in detail.text
    assert "upload-" in detail.text


def test_commit_double_submit_does_not_refund_ledger(ctx):
    """H1: second commit rejects; pre-existing ledger row and count stay put."""
    from app.models import ImportMissingInactiveLedger

    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    for vid in ("ZZZ2001000", "ZZZ2001001"):
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(voter_id=vid, first_name="L", village="LedgKeep"),
            ).status_code
            in (200, 201)
        )
    db = database.SessionLocal()
    try:
        admin = _user(db, "admin")
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="ledger-keep.csv",
            payload=_csv([_row("ZZZ2001001", FirstName="Keep", Village="LedgKeep")]),
            source_id="test",
            explicit_scope={"village": "LedgKeep"},
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.count_missing == 1
        import_svc.approve_batch(
            db,
            batch.id,
            manager,
            mark_missing_inactive=True,
            missing_confirm_count=1,
        )
        committed = import_svc.commit_batch(db, batch.id, manager)
        assert committed.status == "committed"
        ledger = db.scalar(
            select(ImportMissingInactiveLedger).where(
                ImportMissingInactiveLedger.batch_id == batch.id
            )
        )
        assert ledger is not None
        ledger_id = ledger.id
        ledger_count = ledger.count
        assert ledger_count == 1
        with pytest.raises(ServiceError) as exc:
            import_svc.commit_batch(db, batch.id, manager)
        assert exc.value.status_code == 409
        assert exc.value.field == "status"
        again = db.scalar(
            select(ImportMissingInactiveLedger).where(
                ImportMissingInactiveLedger.batch_id == batch.id
            )
        )
        assert again is not None
        assert again.id == ledger_id
        assert again.count == ledger_count
    finally:
        db.close()


def test_confirm_scope_does_not_mark_invalid_or_duplicate_missing(ctx):
    """H2: hashed INVALID/DUPLICATE EPICs still count as seen when confirming scope."""
    for vid, name, mobile in (
        ("ZZZ2001010", "InvalidMe", "9000001010"),
        ("ZZZ2001011", "DupMe", "9000001011"),
        ("ZZZ2001012", "TrulyMissing", "9000001012"),
    ):
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(
                    voter_id=vid,
                    first_name=name,
                    village="SeenScope",
                    booth="1",
                    ward="1",
                    constituency="Const",
                    mobile=mobile,
                ),
            ).status_code
            in (200, 201)
        )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        admin = _user(db, "admin")
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="seen.csv",
            payload=_csv(
                [
                    _row("ZZZ2001010", FirstName="Bad", Gender="Nope", Village="SeenScope"),
                    _row("ZZZ2001011", FirstName="DupMe", Village="SeenScope"),
                    _row("ZZZ2001011", FirstName="DupAgain", Village="SeenScope"),
                ]
            ),
            source_id="test",
            explicit_scope={
                "village": "SeenScope",
                "booth": "1",
                "ward": "1",
                "constituency": "Const",
            },
            scope_confirmed=False,
            settings=APPROVAL_ON,
        )
        assert batch.scope_confirmed is False
        assert batch.count_invalid >= 1
        assert batch.count_duplicate == 1
        assert batch.count_missing == 0
        classes_before = {
            r.voter_id: r.classification
            for r in db.scalars(
                select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
            ).all()
            if r.voter_id
        }
        assert "missing" not in set(classes_before.values())
        import_svc.approve_batch(db, batch.id, manager, confirm_scope=True)
        db.refresh(batch)
        assert batch.scope_confirmed is True
        missing_ids = {
            r.voter_id
            for r in db.scalars(
                select(VoterImportRow).where(
                    VoterImportRow.batch_id == batch.id,
                    VoterImportRow.classification == "missing",
                )
            ).all()
        }
        assert "ZZZ2001010" not in missing_ids
        assert "ZZZ2001011" not in missing_ids
        assert "ZZZ2001012" in missing_ids
        assert batch.count_missing == 1
    finally:
        db.close()


def test_reject_batch_scrubs_pii_immediately(ctx):
    """L3: reject scrubs staged payloads and hashes EPICs right away."""
    make_user(ctx, USER, USER_PW, role="user")
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        user = _user(db, USER)
        manager = _user(db, MANAGER)
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="reject-me.csv",
            payload=_csv([_row("ZZZ2001020", FirstName="Gone", Mobile="9000001020")]),
            source_id="test",
            settings=APPROVAL_ON,
        )
        rejected = import_svc.reject_batch(db, batch.id, manager, review_note="not wanted")
        assert rejected.status == "rejected"
        assert rejected.retention_scrubbed is True
        assert rejected.review_note == "not wanted"
        row = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
        ).one()
        assert "9000001020" not in (row.payload_json or "")
        assert "Gone" not in (row.payload_json or "")
        assert row.voter_id is None or str(row.voter_id).startswith("h:")
        assert "ZZZ2001020" not in (row.voter_id or "")
    finally:
        db.close()


def test_admin_commit_still_enforces_manager_daily_cap(ctx, monkeypatch):
    """M1: daily-cap exemption follows charged approver, not the Super Admin committer."""
    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_DAILY_CAP", "1")
    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP", "500")
    from app.config import load_settings

    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()

    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    make_user(ctx, "imp.admin3", "imp-admin3-pass-123", role="admin")
    for i in range(20):
        assert (
            ctx.client.post(
                "/api/voters",
                headers=ctx.auth,
                json=voter_payload(
                    voter_id=f"ZZZ20011{i:02d}",
                    first_name=f"A{i}",
                    village="AdminCap",
                    party="TDP",
                ),
            ).status_code
            in (200, 201)
        )
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        admin3 = _user(db, "imp.admin3")
        file_rows = [
            _row(f"ZZZ20011{i:02d}", FirstName=f"A{i}", Village="AdminCap")
            for i in range(18)
        ]
        batch = import_svc.stage_import(
            db,
            admin,
            import_type="full",
            filename="admin-cap.csv",
            payload=_csv(file_rows),
            source_id="test",
            explicit_scope={"village": "AdminCap"},
            scope_confirmed=True,
            settings=APPROVAL_ON,
        )
        assert batch.count_missing == 2
        import_svc.approve_batch(
            db,
            batch.id,
            manager,
            mark_missing_inactive=True,
            missing_confirm_count=2,
        )
        with pytest.raises(ServiceError) as exc:
            import_svc.commit_batch(db, batch.id, admin3)
        assert exc.value.status_code == 403
        assert exc.value.field == "mark_missing_inactive"
        assert "24-hour" in exc.value.message
        assert db.get(VoterImportBatch, batch.id).status == "approved"
    finally:
        db.close()
        if hasattr(load_settings, "cache_clear"):
            load_settings.cache_clear()


def test_auto_commit_reserve_failure_marks_batch_failed(ctx):
    """M2: reserve failure recovers to failed; same bytes blocked; commit refused."""
    from types import SimpleNamespace
    from unittest.mock import patch

    settings = SimpleNamespace(
        import_approval_full=False,
        import_approval_partial=False,
        import_missing_inactive_cap=500,
        import_missing_inactive_daily_cap=1000,
        import_scope_max_voters=20_000,
        import_upload_rate_limit=100,
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    payload = _csv([_row("ZZZ2001120", FirstName="Orphan")])
    db = database.SessionLocal()
    try:
        manager = _user(db, MANAGER)
        admin = _user(db, "admin")
        with patch(
            "app.services.voter_imports.apply.reserve_missing_daily_cap",
            side_effect=RuntimeError("reserve boom"),
        ):
            with pytest.raises(ServiceError) as exc:
                import_svc.stage_import(
                    db,
                    manager,
                    import_type="full",
                    filename="orphan.csv",
                    payload=payload,
                    source_id="test",
                    settings=settings,
                )
        assert exc.value.status_code == 500
        assert exc.value.field == "auto_commit"
        batch = db.scalars(
            select(VoterImportBatch).order_by(VoterImportBatch.id.desc())
        ).first()
        assert batch is not None
        assert batch.status == "failed"
        assert batch.payload_sha256 is not None
        digest = batch.payload_sha256
        with pytest.raises(ServiceError) as again:
            import_svc.stage_import(
                db,
                manager,
                import_type="full",
                filename="orphan.csv",
                payload=payload,
                source_id="test",
                settings=settings,
            )
        assert again.value.status_code == 409
        assert again.value.field == "duplicate_failed"
        with pytest.raises(ServiceError) as commit_exc:
            import_svc.commit_batch(db, batch.id, admin)
        assert commit_exc.value.status_code == 409
        assert commit_exc.value.field == "status"
        assert db.get(VoterImportBatch, batch.id).status == "failed"
        assert db.get(VoterImportBatch, batch.id).payload_sha256 == digest
    finally:
        db.close()


def test_hash_voter_id_for_import_pass_through_is_strict():
    """L4: only ``h:`` + 32–64 lowercase hex digits pass through unchanged."""
    from app.services.voter_imports.constants import (
        configure_import_hash_salt,
        hash_voter_id_for_import,
    )

    configure_import_hash_salt("unit-test-salt-for-hash-pass")
    good = "h:" + ("ab" * 16)
    assert len(good) == 2 + 32
    assert hash_voter_id_for_import(good) == good
    long_good = "h:" + ("cd" * 32)
    assert hash_voter_id_for_import(long_good) == long_good
    bogus = "h:not-a-digest"
    out = hash_voter_id_for_import(bogus)
    assert out is not None
    assert out != bogus
    assert out.startswith("h:")
    assert out == hash_voter_id_for_import(bogus)


def test_import_missing_inactive_cap_rejects_zero(monkeypatch):
    """L12: NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP minimum is 1."""
    from app.config import Settings, _validate, load_settings

    monkeypatch.setenv("SECRET_KEY", "test-secret-key-0123456789")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-pass-123")
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP", "0")
    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()
    with pytest.raises(RuntimeError) as exc:
        load_settings()
    assert str(exc.value) == (
        "NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP must be between 1 and 1000000"
    )
    monkeypatch.setenv("NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP", "500")
    if hasattr(load_settings, "cache_clear"):
        load_settings.cache_clear()
    settings = load_settings()
    assert settings.import_missing_inactive_cap == 500
    # Direct range check stays in force for mutated settings objects.
    settings.import_missing_inactive_cap = 0
    with pytest.raises(RuntimeError) as again:
        _validate(settings)
    assert str(again.value) == (
        "NATHAVARAM_IMPORT_MISSING_INACTIVE_CAP must be between 1 and 1000000"
    )
    assert isinstance(settings, Settings)
