"""CSV import, CSV/Excel export, and report counts."""

from __future__ import annotations

import csv
import io
from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import func, select

from app.constants import CSV_HEADERS
from tests.conftest import csrf_from_page as csrf_value
from tests.conftest import make_user, search, voter_payload

SAMPLE = Path("sample/voters_sample.csv")


def test_import_csv_compat_seeds_empty_database(ctx):
    """Deploy/seed compatibility: ``import_csv(db, payload, source_id)`` writes via stage."""
    from app import database
    from app.models import Voter
    from app.services.impex import import_csv

    db = database.SessionLocal()
    try:
        assert db.scalar(select(func.count()).select_from(Voter)) == 0
        report = import_csv(db, SAMPLE.read_bytes(), "seed")
        assert report.rows_read == 9
        assert report.imported == 9
        assert report.skipped == 0
        assert report.errors == []
        assert (
            db.scalar(
                select(func.count()).select_from(Voter).where(Voter.deleted_at.is_(None))
            )
            == 9
        )
        assert db.get(Voter, "ZZZ0000001") is not None
        assert db.get(Voter, "ZZZ0000001").source_id == "seed"
    finally:
        db.close()


def test_sample_header_and_import(ctx):
    header = SAMPLE.read_text(encoding="utf-8").splitlines()[0].lstrip("\ufeff")
    assert header.split(",") == list(CSV_HEADERS)
    rows = SAMPLE.read_text(encoding="utf-8").strip().splitlines()
    assert len(rows) == 10
    assert rows[1].endswith(",Sampleconstituency")

    imported = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("voters_sample.csv", SAMPLE.read_bytes(), "text/csv")},
    )
    assert imported.status_code == 200, imported.text
    report = imported.json()
    assert report["imported"] == 9
    assert report["skipped"] == 0
    telugu = search(ctx, q="నమూనా")
    assert telugu.json()["total"] == 1
    assert telugu.json()["items"][0]["party"] is None
    assert telugu.json()["items"][0]["current_city"] == "నాతవరం"

    again = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("voters_sample.csv", SAMPLE.read_bytes(), "text/csv")},
    )
    assert again.json()["imported"] == 0
    assert again.json()["skipped"] == 9


def test_import_reports_row_errors_and_keeps_valid_rows(ctx):
    header = ",".join(CSV_HEADERS)
    body = "\n".join(
        [
            header,
            "1,10,1,1,ZZZ0000100,Good,Row,Rel,H-1,,40,Main St,9000000099,SampleGroupA,Samplevillage,Pan,Man,Nathavaram,Local,",
            "1,10,1,1,BAD ID,Nope,Row,Rel,H-1,,40,Main St,9000000098,SampleGroupA,Samplevillage,Pan,Man,Nathavaram,Non-Local,",
            "1,10,1,1,ZZZ0000101,Also,Bad,Rel,H-1,,nope,Main St,123,SampleGroupA,Samplevillage,Pan,Man,Nathavaram,Non-Local,NotAParty",
        ]
    )
    imported = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("mixed.csv", body.encode("utf-8"), "text/csv")},
    )
    assert imported.status_code == 200, imported.text
    report = imported.json()
    assert report["imported"] == 1
    assert report["skipped"] == 2
    assert {item["row"] for item in report["errors"]} == {3, 4}

    no_key = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("bad.csv", b"FirstName\nOnly\n", "text/csv")},
    )
    assert no_key.status_code == 400
    assert "VoterId" in no_key.json()["detail"]


def test_import_accepts_only_voter_id_and_first_name_columns(ctx):
    imported = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("min.csv", b"VoterId,FirstName\nZZZ1000,Only\n", "text/csv")},
    )

    assert imported.status_code == 200, imported.text
    assert imported.json()["imported"] == 1
    assert search(ctx, voter_id="ZZZ1000").json()["items"][0]["is_local"] is True


def test_import_accepts_old_headers_and_ignores_dropped_columns(ctx):
    header = "Booth,2024 B.S.No,Ward,Ward S No,VoterId,FirstName,SurName,RelativeName,Address,Village,Permanent address,Local,Gender,Age,Caste,Mobile,C_City,Profession,Party"
    row = "1,10,1,1,ZZZ0000500,Old,Header,Rel,H.No 9,Villa,Perm lane,Yes,Male,40,SampleGroupA,9000000091,Hyd,Farmer,TDP"

    imported = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("old.csv", f"{header}\n{row}\n".encode("utf-8"), "text/csv")},
    )

    assert imported.status_code == 200, imported.text
    assert imported.json()["imported"] == 1
    voter = search(ctx, voter_id="ZZZ0000500").json()["items"][0]
    assert voter["booth_s_no"] == "10"
    assert voter["last_name"] == "Header"
    assert voter["street"] == "H.No 9"
    assert voter["current_city"] == "Hyd"
    assert voter["is_local"] is True
    # Gender is a real column again; Permanent address and Profession are still dropped.
    assert voter["gender"] == "Male"
    assert not {"profession", "permanent_address"} & set(voter)


def test_import_revives_a_soft_deleted_voter_id_in_place(ctx):
    """Gate-off auto-commit uses stage rules: soft-deleted rows need restore_deleted opt-in."""
    from app import database
    from app.models import User
    from app.services import voter_imports as import_svc
    from tests.conftest import make_user

    created = ctx.client.post("/api/voters", headers=ctx.auth, json=voter_payload(voter_id="ZZZ1000700")).json()
    assert ctx.client.delete("/api/voters/ZZZ1000700", headers=ctx.auth).status_code == 200

    imported = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("again.csv", b"VoterId,FirstName\nZZZ1000700,Back\n", "text/csv")},
    )
    # Without restore_deleted, deleted_existing is not applied / not counted as imported.
    assert imported.status_code == 200
    assert imported.json()["imported"] == 0

    make_user(ctx, "imp.reviver", "imp-reviver-pass-123", role="user")
    db = database.SessionLocal()
    try:
        user = db.query(User).filter(User.username == "imp.reviver").one()
        admin = db.query(User).filter(User.username == "admin").one()
        batch = import_svc.stage_import(
            db,
            user,
            import_type="full",
            filename="restore.csv",
            payload=b"VoterId,FirstName\nZZZ1000700,Back\n",
            source_id="test",
            settings=__import__("types").SimpleNamespace(
                import_approval_full=True,
                import_approval_partial=True,
                import_missing_inactive_cap=500,
                import_missing_inactive_daily_cap=1000,
                import_scope_max_voters=20_000,
            ),
        )
        import_svc.approve_batch(db, batch.id, admin, restore_deleted=True)
        import_svc.commit_batch(db, batch.id, admin)
    finally:
        db.close()
    voter = search(ctx, voter_id="ZZZ1000700").json()["items"][0]
    assert voter["first_name"] == "Back"
    assert voter["deleted_at"] is None
    assert voter["revision"] > created["revision"]


def test_csv_and_excel_round_trip_telugu(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(first_name="=నమూనా", voter_id="ZZZ1000088"),
    )
    csv_response = ctx.client.post("/api/voters/export.csv", headers=ctx.auth, json={"booth": "12A"})
    assert csv_response.status_code == 200
    assert csv_response.content.startswith(b"\xef\xbb\xbf")
    text = csv_response.content.decode("utf-8-sig")
    assert text.splitlines()[0] == ",".join(CSV_HEADERS)
    assert "'=నమూనా" in text

    workbook = load_workbook(io.BytesIO(ctx.client.post("/api/voters/export.xlsx", headers=ctx.auth).content))
    sheet = workbook["Voters"]
    assert sheet["A1"].value == "Booth"
    assert sheet["B1"].value == "Booth S.No"
    assert sheet["E1"].value == "VoterId"
    assert sheet["I1"].value == "HouseNo"
    assert sheet["J1"].value == "Gender"
    assert sheet["K1"].value == "Age"
    assert sheet["T1"].value == "Party"
    assert sheet["U1"].value == "Constituency"
    assert sheet["S1"].value == "Local/Non-Local"
    assert [cell.value for cell in sheet[1]] == list(CSV_HEADERS)


def test_export_neutralises_formulas_and_keeps_plus91_mobile_round_trip(ctx):
    created = ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(
            voter_id="ZZZ1000201",
            first_name="=SUM(1+1)",
            relative_name="@Relative",
            house_no="-12",
            mobile="+91 90000 00022",
        ),
    )
    assert created.status_code == 201, created.text
    voter = created.json()

    exported = ctx.client.post("/api/voters/export.csv", headers=ctx.auth)
    assert exported.status_code == 200
    text = exported.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    cells = dict(zip(rows[0], rows[1]))
    assert cells["FirstName"] == "'=SUM(1+1)"
    assert cells["RelativeName"] == "'@Relative"
    assert cells["HouseNo"] == "'-12"
    assert cells["Local/Non-Local"] == "Local"
    assert cells["Mobile"] == "'+91 90000 00022"
    assert not any(cell.startswith(("=", "+", "-", "@", "\t", "\r")) for cell in rows[1] if cell)

    assert ctx.client.delete(f"/api/voters/{voter['voter_id']}", headers=ctx.auth).status_code == 200
    # Soft-deleted revive requires restore_deleted; import the row as a new ID instead.
    text = exported.content.decode("utf-8-sig").replace("ZZZ1000201", "ZZZ1000299")
    again = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("round-trip.csv", text.encode("utf-8"), "text/csv")},
    )
    assert again.status_code == 200, again.text
    assert again.json()["imported"] == 1
    assert again.json()["errors"] == []
    restored = search(ctx, voter_id="ZZZ1000299").json()["items"][0]
    assert restored["mobile"] == "+91 90000 00022"
    assert restored["first_name"] == "=SUM(1+1)"


def test_xlsx_export_does_not_store_formula_cells(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ1000202", first_name="=1+1"),
    )
    book = load_workbook(io.BytesIO(ctx.client.post("/api/voters/export.xlsx", headers=ctx.auth).content))
    cell = book["Voters"]["F2"]
    assert cell.data_type != "f"
    assert cell.value == "'=1+1"


def test_report_csv_labels_are_formula_safe(ctx):
    ctx.client.post(
        "/api/voters",
        headers=ctx.auth,
        json=voter_payload(voter_id="ZZZ1000203", caste="=HYPERLINK(1)", village="+cmd"),
    )
    exported = ctx.client.get("/api/reports/export.csv", headers=ctx.auth)
    rows = list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
    labels = {row[1] for row in rows}
    assert "'=HYPERLINK(1)" in labels
    assert "'+cmd" in labels
    assert not any(row[1].startswith(("=", "+", "-", "@")) for row in rows)


def test_plain_leading_quote_text_is_not_altered_on_import(ctx):
    header = ",".join(CSV_HEADERS)
    body = "\n".join(
        [header, "1,10,1,1,ZZZ0000300,'Quoted,Row,Rel,H-1,,40,Main St,9000000091,SampleGroupA,Samplevillage,Pan,Man,Nathavaram,Non-Local,"]
    )
    ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("q.csv", body.encode("utf-8"), "text/csv")},
    )
    assert search(ctx, voter_id="ZZZ0000300").json()["items"][0]["first_name"] == "'Quoted"


def test_regular_user_cannot_export_import_or_delete_but_can_search_and_edit(ctx):
    created = ctx.client.post("/api/voters", headers=ctx.auth, json=voter_payload()).json()
    user = make_user(ctx)

    assert ctx.client.post("/api/voters/export.csv", headers=user).status_code == 403
    assert ctx.client.post("/api/voters/export.xlsx", headers=user).status_code == 403
    assert ctx.client.post("/api/voters/export.csv", headers=user, json={"q": "test"}).status_code == 403
    denied_import = ctx.client.post(
        "/api/voters/import.csv",
        headers=user,
        files={"file": ("voters_sample.csv", SAMPLE.read_bytes(), "text/csv")},
    )
    assert denied_import.status_code == 403
    assert ctx.client.get("/api/users", headers=user).status_code == 403
    assert (
        ctx.client.post(
            "/api/users",
            headers=user,
            json={"username": "other.user", "password": "other-pass-123", "role": "user"},
        ).status_code
        == 403
    )

    found = ctx.client.post("/api/voters/search", headers=user, json={"q": "testperson"})
    assert found.status_code == 200
    assert found.json()["total"] == 1
    assert ctx.client.get(f"/api/voters/{created['voter_id']}", headers=user).status_code == 200
    edited = ctx.client.patch(f"/api/voters/{created['voter_id']}", headers=user, json={"party": "BJP"})
    assert edited.status_code == 200
    assert edited.json()["status"] == "pending_approval"
    # Pending Approval does not change the active voter.
    assert search(ctx).json()["total"] == 1

    deleted = ctx.client.delete(f"/api/voters/{created['voter_id']}", headers=user)
    assert deleted.status_code == 409  # one pending already
    # Cancel update, then soft-delete request, then admin approves delete via manager path:
    # use admin soft delete to clear the list for this smoke test.
    assert ctx.client.delete(f"/api/voters/{created['voter_id']}", headers=ctx.auth).status_code == 200
    assert search(ctx).json()["total"] == 0


def test_admin_can_export_import_delete_and_manage_users(ctx):
    imported = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("voters_sample.csv", SAMPLE.read_bytes(), "text/csv")},
    )
    assert imported.status_code == 200
    assert ctx.client.post("/api/voters/export.csv", headers=ctx.auth).status_code == 200
    assert ctx.client.post("/api/voters/export.xlsx", headers=ctx.auth).status_code == 200
    first = search(ctx).json()["items"][0]
    assert ctx.client.delete(f"/api/voters/{first['voter_id']}", headers=ctx.auth).status_code == 200
    assert ctx.client.get("/api/users", headers=ctx.auth).status_code == 200


def test_web_bulk_pages_are_admin_only(ctx):
    make_user(ctx)
    ctx.client.cookies.clear()
    signed = ctx.client.post(
        "/login",
        data={"username": "field.user", "password": "field-pass-123"},
        follow_redirects=False,
    )
    assert signed.status_code == 303
    page = ctx.client.get("/voters")
    assert page.status_code == 200
    assert "Export CSV" not in page.text
    assert 'href="/import/legacy"' not in page.text
    token = csrf_value(page.text)
    # Field users may open staged import; legacy direct import stays admin-only.
    assert ctx.client.get("/import/legacy").status_code == 403
    assert ctx.client.get("/sample.csv").status_code == 200
    assert ctx.client.post("/import/legacy", data={"csrf_token": token}).status_code == 403
    assert ctx.client.post("/voters/export.csv", data={"csrf_token": token}).status_code == 403
    assert ctx.client.post("/voters/export.xlsx", data={"csrf_token": token}).status_code == 403
    assert ctx.client.get("/users").status_code == 403


def test_web_admin_can_export_and_import(ctx):
    ctx.client.post("/api/voters", headers=ctx.auth, json=voter_payload())
    page = ctx.client.get("/voters")
    assert page.status_code == 200
    assert "Export CSV" in page.text
    token = csrf_value(page.text)
    exported = ctx.client.post("/voters/export.csv", data={"csrf_token": token, "q": "testperson"})
    assert exported.status_code == 200
    assert "ZZZ1000001" in exported.content.decode("utf-8-sig")
    sheet = ctx.client.post("/voters/export.xlsx", data={"csrf_token": token})
    assert sheet.status_code == 200
    imported = ctx.client.post(
        "/import/legacy",
        data={"csrf_token": token},
        files={"file": ("voters_sample.csv", SAMPLE.read_bytes(), "text/csv")},
        follow_redirects=False,
    )
    assert imported.status_code == 303
    assert imported.headers["location"].startswith("/imports/")
    sample_ids = [
        line.split(",")[4]
        for line in SAMPLE.read_text(encoding="utf-8-sig").splitlines()[1:]
        if line.strip()
    ]
    assert len(sample_ids) == 9
    assert ctx.client.get(f"/api/voters/{sample_ids[0]}", headers=ctx.auth).status_code == 200


def test_reports_cover_the_required_breakdowns(ctx):
    sample = SAMPLE.read_bytes()
    imported = ctx.client.post(
        "/api/voters/import.csv",
        headers=ctx.auth,
        files={"file": ("voters_sample.csv", sample, "text/csv")},
    )
    assert imported.status_code == 200
    summary = ctx.client.get("/api/reports/summary", headers=ctx.auth)
    assert summary.status_code == 200
    body = summary.json()
    assert body["total"] == 9
    assert sum(row["count"] for row in body["by_booth"]) == 9
    assert sum(row["count"] for row in body["by_panchayath"]) == 9
    assert sum(row["count"] for row in body["by_mandal"]) == 9
    assert {row["label"] for row in body["by_local"]} == {"Local", "Non-Local"}
    assert "by_gender" not in body and "by_profession" not in body
    assert sum(row["count"] for row in body["by_age_band"]) == 9
    booths = {row["label"]: row["count"] for row in body["by_booth"]}
    assert booths["1"] == 2
    parties = {row["label"]: row["count"] for row in body["by_party"]}
    assert parties["(blank)"] == 2
    assert parties["TDP"] == 2
    assert parties["YSRCP"] == 1
    assert parties["Jana Sena"] == 1
    assert parties["BJP"] == 1
    assert parties["INC"] == 1
    assert parties["Independent"] == 1
    bands = {row["label"]: row["count"] for row in body["by_age_band"]}
    assert bands["Unknown"] == 1
    assert bands["66+"] == 2
    exported = ctx.client.get("/api/reports/export.csv", headers=ctx.auth)
    assert exported.status_code == 200
    exported_text = exported.content.decode("utf-8-sig")
    lines = exported_text.splitlines()
    assert lines[0] == "Section,Label,Count"
    assert "Total,(all),9" in lines
    assert "Booth,1,2" in lines
    assert "2024 Booth" not in exported_text
    assert "Age band" in exported_text
