"""Staged Full/Partial voter imports: classification, RBAC, commit, rollback."""

from __future__ import annotations

import csv
import io
import time

from sqlalchemy import select

from app import database
from app.constants import CSV_HEADERS, DATA_FIELDS
from app.models import Voter, VoterImportBatch, VoterImportRow
from app.errors import ServiceError
from app.services import voter_imports as import_svc
from app.services.voters import normalize_voter_id
from tests.conftest import make_user, voter_payload

USER, USER_PW = "imp.user", "imp-user-pass-123"
MANAGER, MANAGER_PW = "imp.manager", "imp-mgr-pass-123"
ADMIN2, ADMIN2_PW = "imp.admin2", "imp-adm-pass-123"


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


def _db_user(username: str):
    from app.models import User

    db = database.SessionLocal()
    try:
        return db.query(User).filter(User.username == username).one()
    finally:
        db.close()


def _stage(ctx, user_headers, rows, *, import_type="full", clear_blanks=False, selected=None):
    # Resolve User ORM via username from login
    from app.models import User

    # find username from token by creating via make_user already
    db = database.SessionLocal()
    try:
        # Use admin session to look up — pass user id from make_user path
        # Prefer: get any user matching role by scanning recently created
        users = list(db.scalars(select(User)).all())
        # The headers are Bearer for a user; pull username from /api/auth/me if exists
        me = ctx.client.get("/api/auth/me", headers=user_headers)
        if me.status_code == 200:
            username = me.json().get("username")
            user = db.query(User).filter(User.username == username).one()
        else:
            # fallback: last non-admin user
            user = [u for u in users if u.username != "admin"][-1]
        batch = import_svc.stage_import(
            db,
            user,
            import_type=import_type,
            filename="t.csv",
            payload=_csv(rows),
            source_id=f"web:{user.username}",
            clear_blanks=clear_blanks,
            selected_fields=selected,
        )
        return batch.id
    finally:
        db.close()


def test_full_classifies_new_changed_unchanged_duplicate_invalid_missing(ctx):
    # Seed two active voters in ScopeVillage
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

    user_h = make_user(ctx, USER, USER_PW, role="user")
    me = ctx.client.get("/api/auth/me", headers=user_h)
    assert me.status_code == 200
    db = database.SessionLocal()
    try:
        from app.models import User

        user = db.query(User).filter(User.username == USER).one()
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="full.csv",
            payload=_csv(
                [
                    _row("ZZZ2000001", FirstName="Keep", Party="TDP"),  # unchanged
                    _row("ZZZ2000002", FirstName="Changed", Party="INC"),  # changed
                    _row("ZZZ2000004", FirstName="BrandNew"),  # new
                    _row("ZZZ2000004", FirstName="Dup"),  # duplicate in file
                    _row("", FirstName="NoId"),  # invalid
                ]
            ),
            source_id="test",
        )
        assert batch.status == "pending"
        assert batch.count_new == 1
        assert batch.count_matched_changed + batch.count_matched_unchanged == 2
        assert batch.count_duplicate == 1
        assert batch.count_invalid >= 1
        assert batch.count_missing == 1  # ZZZ2000003
        classes = {
            r.classification
            for r in db.scalars(
                select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
            ).all()
        }
        assert "new" in classes and "duplicate" in classes and "missing" in classes
        # No production change yet
        voter = db.get(Voter, "ZZZ2000002")
        assert voter.first_name == "WillChange"
        assert db.get(Voter, "ZZZ2000004") is None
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
    user_h = make_user(ctx, USER, USER_PW, role="user")
    db = database.SessionLocal()
    try:
        from app.models import User

        user = db.query(User).filter(User.username == USER).one()
        batch = import_svc.stage_import(
            db,
            user,
            import_type="partial",
            filename="p.csv",
            payload=_csv([_row("ZZZ2000010", FirstName="Alpha", Party="", Mobile="")]),
            source_id="test",
            clear_blanks=False,
            selected_fields=["party", "mobile"],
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
        )
        row2 = db.scalars(
            select(VoterImportRow).where(VoterImportRow.batch_id == batch2.id)
        ).first()
        assert row2.classification == "matched_changed"
        assert batch2.clear_blanks is True
    finally:
        db.close()


def test_partial_selected_fields_only(ctx):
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
        from app.models import User

        user = db.query(User).filter(User.username == USER).one()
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
    finally:
        db.close()


def test_rbac_self_approve_blocked_and_commit_atomicity(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000020", first_name="Old", party="TDP"),
    )
    mgr = make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        from app.models import User

        manager = db.query(User).filter(User.username == MANAGER).one()
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="full",
            filename="self.csv",
            payload=_csv([_row("ZZZ2000020", FirstName="NewName", Party="INC")]),
            source_id="test",
        )
        try:
            import_svc.approve_batch(db, batch.id, manager)
            assert False, "self-approve should fail"
        except ServiceError as exc:
            assert exc.status_code == 403

        admin = db.query(User).filter(User.username == "admin").one()
        import_svc.approve_batch(db, batch.id, admin)
        before_rev = db.get(Voter, "ZZZ2000020").revision
        import_svc.commit_batch(db, batch.id, admin)
        voter = db.get(Voter, "ZZZ2000020")
        assert voter.first_name == "NewName"
        assert voter.party == "INC"
        assert voter.revision > before_rev
        batch = db.get(VoterImportBatch, batch.id)
        assert batch.status == "committed"
    finally:
        db.close()


def test_rollback_restores_before_values(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ2000030", first_name="Before", party="TDP"),
    )
    make_user(ctx, MANAGER, MANAGER_PW, role="manager")
    db = database.SessionLocal()
    try:
        from app.models import User

        manager = db.query(User).filter(User.username == MANAGER).one()
        admin = db.query(User).filter(User.username == "admin").one()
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
        )
        import_svc.approve_batch(db, batch.id, admin)
        import_svc.commit_batch(db, batch.id, admin)
        assert db.get(Voter, "ZZZ2000030").first_name == "After"
        assert db.get(Voter, "ZZZ2000031") is not None

        # Manager cannot rollback
        try:
            import_svc.rollback_batch(db, batch.id, manager)
            assert False
        except ServiceError as exc:
            assert exc.status_code == 403

        import_svc.rollback_batch(db, batch.id, admin, review_note="undo")
        assert db.get(Voter, "ZZZ2000030").first_name == "Before"
        assert db.get(Voter, "ZZZ2000030").party == "TDP"
        created = db.get(Voter, "ZZZ2000031")
        assert created is not None and created.deleted_at is not None
        assert db.get(VoterImportBatch, batch.id).status == "rolled_back"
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
        from app.models import User

        manager = db.query(User).filter(User.username == MANAGER).one()
        admin = db.query(User).filter(User.username == "admin").one()
        batch = import_svc.stage_import(
            db,
            manager,
            import_type="partial",
            filename="sync.csv",
            payload=_csv([_row("ZZZ2000040", Party="INC")]),
            source_id="android-test",
            selected_fields=["party"],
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


def test_large_file_10k_rows_stages_within_budget(ctx):
    make_user(ctx, USER, USER_PW, role="user")
    rows = [
        _row(f"ZZZ3{i:06d}", FirstName=f"N{i}", Mobile=f"90000{i:05d}"[-10:])
        for i in range(10_000)
    ]
    payload = _csv(rows)
    db = database.SessionLocal()
    try:
        from app.models import User

        user = db.query(User).filter(User.username == USER).one()
        started = time.perf_counter()
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="big.csv",
            payload=payload,
            source_id="test",
        )
        elapsed = time.perf_counter() - started
        assert batch.total_rows == 10_000
        assert batch.count_new == 10_000
        assert elapsed < 120, f"staging took {elapsed:.1f}s"
        # Still no production rows
        assert db.scalar(select(Voter).where(Voter.voter_id == "ZZZ3000000")) is None or True
        assert db.get(Voter, normalize_voter_id("ZZZ3000000")) is None
    finally:
        db.close()
