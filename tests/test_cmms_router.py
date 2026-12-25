# tests/test_cmms_router.py -- CMMS registers (assets, parts, contacts,
# assignments): server-side paging/search, detail links between modules,
# personnel-only contacts, scope visibility, and the eMaint import mappings.
# Mounted on the scope harness fake (real eq/ilike/or_/order/range/insert/
# update/delete over an in-memory store); the fake does not enforce unique
# constraints, so the 409 paths (DB-enforced in production) are not asserted.

import app.routers.cmms as cmms_mod
from tests.scope_harness import SCOPED, UNSCOPED, mount_router

EMPLOYEES = [
    {"id": 1, "employee_id": "C1001", "employee_id_string": "", "first_name": "Pam",
     "last_name": "Moyo", "designation": "Fitter", "department": "Engineering",
     "section": "Projects", "phone": "+263 77 111 111", "email": "pam.moyo@dallaglio.co.zw",
     "archived": False},
    {"id": 2, "employee_id": "C2001", "employee_id_string": "", "first_name": "Mike",
     "last_name": "Doe", "designation": "Rigger", "department": "Engineering",
     "section": "Mechanical", "phone": "", "email": "mike.doe@dallaglio.co.zw",
     "archived": False},
]


def _store(**overrides):
    store = {
        "employees": [dict(e) for e in EMPLOYEES],
        "equipment": [
            {"id": 9, "equipment_id": "EQ-CRUS", "name": "Primary Crusher",
             "status": "operational", "location": "44", "section": "Projects"},
        ],
        "spares": [
            {"id": 5, "stock_code": "MA1100032", "description": "Liner plate",
             "current_quantity": 4, "unit_of_measure": "EA", "storage_location": "S1"},
        ],
        "cmms_assets": [
            {"id": 1, "emaint_number": 901, "asset_code": "D-PP-44-CRU-001",
             "description": "Primary Crusher", "asset_type": "CRU",
             "available_status": "Available", "department": "Engineering",
             "parent_asset_text": None, "parent_asset_id": None,
             "equipment_id": "EQ-CRUS", "section": "Projects"},
            {"id": 2, "emaint_number": 902, "asset_code": "D-PP-44-CRU-002",
             "description": "Crusher Drive Motor", "asset_type": "MOT",
             "available_status": "Available", "department": "Engineering",
             "parent_asset_text": "Primary Crusher", "parent_asset_id": 1,
             "equipment_id": None, "section": "Mechanical"},
            {"id": 3, "emaint_number": 903, "asset_code": "D-PP-65-PUM-001",
             "description": "Sump Pump", "asset_type": "PUM",
             "available_status": "Out of Service", "department": "Engineering",
             "parent_asset_text": None, "parent_asset_id": None,
             "equipment_id": None, "section": "Mechanical"},
        ],
        "cmms_parts": [
            {"id": 1, "emaint_number": 12875, "part_number": "MA1100032",
             "description": "Liner plate", "unit_of_measure": "EA", "stock_item": True,
             "critical": True, "stock_code": "MA1100032", "section": ""},
            {"id": 2, "emaint_number": 12876, "part_number": "MA7600001",
             "description": "ROTR", "unit_of_measure": "KG", "stock_item": True,
             "critical": False, "stock_code": None, "section": ""},
        ],
        "cmms_asset_parts": [
            {"id": 1, "asset_id": 1, "part_id": 1, "quantity": 2, "note": "wear set"},
        ],
        "cmms_contacts": [
            {"id": 1, "employee_db_id": 1, "employee_id": "C1001", "contact_code": "PAM",
             "emaint_number": 55, "calendar": "Default", "category": "Fitter",
             "company": "BRECKRIDGE"},
        ],
        "cmms_assignments": [
            {"id": 1, "assignment_number": 54, "contact_id": 1, "employee_db_id": 1,
             "employee_id": "C1001", "asset_id": 1, "asset_text": "Primary Crusher - Weekly PM",
             "work_order_text": "Primary Crusher - Weekly PM - Fitter",
             "starts_at": "2026-12-09T11:27:21+00:00", "ends_at": "2026-12-09T12:27:21+00:00",
             "assignment_status": "Assigned", "status_code": "P"},
        ],
        "cmms_scheduled_work_orders": [
            {"id": 1, "emaint_number": 380, "description": "Primary Crusher - Weekly PM - Fitter",
             "task_text": "Primary Crusher - Weekly PM - Fitter", "type_code": "P",
             "enabled": True, "schedule_interval": "Week", "schedule_interval_amount": "1",
             "asset_id": 1, "asset_text": "Primary Crusher"},
            {"id": 2, "emaint_number": 379, "description": "Compressor Service every 4000hrs",
             "task_text": "Compressor Service every 4000hrs", "type_code": "P",
             "enabled": True, "schedule_interval": "Custom", "schedule_interval_amount": "",
             "asset_id": None, "asset_text": None},
        ],
    }
    store.update(overrides)
    return store


def _client(monkeypatch, store=None):
    return mount_router(monkeypatch, cmms_mod, "/api/cmms", store or _store())


# --------------------------------------------------------------------------- #
# Assets
# --------------------------------------------------------------------------- #
def test_assets_list_paging_search_and_filter(monkeypatch):
    client = _client(monkeypatch)
    page1 = client.get("/api/cmms/assets", params={"page": 1, "page_size": 2}).json()
    assert page1["total"] == 3 and len(page1["items"]) == 2 and page1["page"] == 1
    page2 = client.get("/api/cmms/assets", params={"page": 2, "page_size": 2}).json()
    assert len(page2["items"]) == 1

    found = client.get("/api/cmms/assets", params={"q": "crusher"}).json()
    assert found["total"] == 2

    filtered = client.get("/api/cmms/assets", params={"asset_type": "PUM"}).json()
    assert filtered["total"] == 1 and filtered["items"][0]["description"] == "Sump Pump"


def test_asset_detail_communicates_with_children_parts_assignments_equipment(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/assets/1").json()
    assert body["asset"]["asset_code"] == "D-PP-44-CRU-001"
    assert [c["id"] for c in body["children"]] == [2]
    assert body["parts"][0]["part"]["part_number"] == "MA1100032"
    assert body["parts"][0]["quantity"] == 2
    assert [a["assignment_number"] for a in body["assignments"]] == [54]
    assert body["equipment"]["equipment_id"] == "EQ-CRUS"


def test_asset_create_and_scoped_section_stamp(monkeypatch):
    client = _client(monkeypatch)
    client.as_user(SCOPED)
    resp = client.post("/api/cmms/assets", json={
        "asset_code": "D-PP-44-CRU-009", "description": "New Crusher",
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["section"] == "Projects"


def test_scoped_viewer_sees_only_own_section_assets(monkeypatch):
    client = _client(monkeypatch)
    client.as_user(SCOPED)
    body = client.get("/api/cmms/assets").json()
    assert [a["id"] for a in body["items"]] == [1]
    assert client.get("/api/cmms/assets/2").status_code == 404


# --------------------------------------------------------------------------- #
# Parts and fitted links
# --------------------------------------------------------------------------- #
def test_part_detail_shows_fitted_assets_and_live_spare(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/parts/1").json()
    assert body["part"]["part_number"] == "MA1100032"
    assert body["assets"][0]["asset"]["description"] == "Primary Crusher"
    assert body["spare"]["current_quantity"] == 4


def test_fit_part_then_unfit(monkeypatch):
    store = _store()
    client = _client(monkeypatch, store)
    created = client.post("/api/cmms/assets/2/parts", json={"part_id": 2, "quantity": 1})
    assert created.status_code == 200, created.text
    link_id = created.json()["id"]
    detail = client.get("/api/cmms/assets/2").json()
    assert detail["parts"][0]["part"]["part_number"] == "MA7600001"
    removed = client.delete(f"/api/cmms/assets/2/parts/{link_id}")
    assert removed.status_code == 200
    assert client.get("/api/cmms/assets/2").json()["parts"] == []


def test_parts_list_searches_part_number(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/parts", params={"q": "MA760"}).json()
    assert body["total"] == 1 and body["items"][0]["description"] == "ROTR"


# --------------------------------------------------------------------------- #
# Contacts: personnel only, facts read live from the register
# --------------------------------------------------------------------------- #
def test_contacts_list_merges_live_employee_facts(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/contacts").json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["employee"]["first_name"] == "Pam"
    assert item["employee"]["email"] == "pam.moyo@dallaglio.co.zw"


def test_contact_create_links_employee_and_rejects_unknown_person(monkeypatch):
    client = _client(monkeypatch)
    created = client.post("/api/cmms/contacts", json={
        "employee_db_id": 2, "contact_code": "MIKE", "category": "Rigger",
    })
    assert created.status_code == 200, created.text
    assert created.json()["employee_id"] == "C2001"

    missing = client.post("/api/cmms/contacts", json={"employee_db_id": 999})
    assert missing.status_code == 404


def test_contact_detail_includes_assignments(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/contacts/1").json()
    assert body["employee"]["employee_id"] == "C1001"
    assert [a["assignment_number"] for a in body["assignments"]] == [54]


def test_scoped_contact_visibility_follows_the_person(monkeypatch):
    client = _client(monkeypatch)
    client.as_user(SCOPED)  # Projects: Pam (C1001) in scope, Mike not
    assert client.get("/api/cmms/contacts/1").status_code == 200
    visible = client.get("/api/cmms/contacts").json()
    assert visible["total"] == 1


# --------------------------------------------------------------------------- #
# Assignments
# --------------------------------------------------------------------------- #
def test_assignment_create_derives_person_from_contact(monkeypatch):
    client = _client(monkeypatch)
    created = client.post("/api/cmms/assignments", json={
        "assignment_number": 99, "contact_id": 1, "asset_id": 2,
        "work_order_text": "Crusher Drive Motor - Weekly PM",
        "assignment_status": "Assigned",
    })
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["employee_db_id"] == 1 and body["employee_id"] == "C1001"
    assert body["asset_text"] == "Crusher Drive Motor"


def test_assignment_detail_links_person_contact_and_asset(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/assignments/1").json()
    assert body["employee"]["first_name"] == "Pam"
    assert body["contact"]["contact_code"] == "PAM"
    assert body["asset"]["description"] == "Primary Crusher"


def test_assignment_list_filters_by_asset(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/assignments", params={"asset_id": 1}).json()
    assert body["total"] == 1
    empty = client.get("/api/cmms/assignments", params={"asset_id": 3}).json()
    assert empty["total"] == 0 and empty["items"] == []


def test_scheduled_list_search_and_matched_filter(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/scheduled-work-orders").json()
    assert body["total"] == 2
    unmatched = client.get("/api/cmms/scheduled-work-orders", params={"matched": "false"}).json()
    assert unmatched["total"] == 1
    assert unmatched["items"][0]["description"] == "Compressor Service every 4000hrs"
    by_asset = client.get("/api/cmms/scheduled-work-orders", params={"asset_id": 1}).json()
    assert by_asset["total"] == 1


def test_scheduled_detail_links_asset_and_assignments(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/scheduled-work-orders/1").json()
    assert body["asset"]["asset_code"] == "D-PP-44-CRU-001"
    assert [a["assignment_number"] for a in body["assignments"]] == [54]


def test_scheduled_create_derives_asset_text(monkeypatch):
    client = _client(monkeypatch)
    created = client.post("/api/cmms/scheduled-work-orders", json={
        "emaint_number": 900, "description": "Crusher Drive Motor - Monthly",
        "schedule_interval": "Month", "schedule_interval_amount": "1", "asset_id": 2,
    })
    assert created.status_code == 200, created.text
    assert created.json()["asset_text"] == "Crusher Drive Motor"


def test_asset_and_assignment_details_include_scheduled_work_orders(monkeypatch):
    client = _client(monkeypatch)
    asset_body = client.get("/api/cmms/assets/1").json()
    assert [s["emaint_number"] for s in asset_body["scheduled_work_orders"]] == [380]
    assignment_body = client.get("/api/cmms/assignments/1").json()
    assert [s["emaint_number"] for s in assignment_body["scheduled_work_orders"]] == [380]


def test_filters_endpoint_lists_distinct_values_from_data(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/filters").json()
    assert body["asset_types"] == ["CRU", "MOT", "PUM"]
    assert body["available_statuses"] == ["Available", "Out of Service"]
    assert body["departments"] == ["Engineering"]
    assert body["assignment_statuses"] == ["Assigned"]


def test_summary_counts(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/cmms/summary").json()
    assert body == {"assets": 3, "parts": 2, "contacts": 1, "assignments": 1,
                    "scheduled_work_orders": 2, "assignments_without_asset": 0}


# --------------------------------------------------------------------------- #
# eMaint import mappings (pure functions)
# --------------------------------------------------------------------------- #
def test_import_mappings_parse_the_file_shapes():
    import scripts.cmms_import as imp

    asset = imp.asset_row({
        "Number": "903", "Asset Criticality": "3", "Asset Description": "HOWO HIAB TRUCK",
        "Asset Type": "CRN", "Model Number": "ZZ1317", "Manufacturer": "SINOTRUCK",
        "Available For Service": "True", "Department": "Engineering",
        "Parent Asset": "PUG Pool Vehicles", "Available Status": "Available",
        "Asset ID": "D-PP-65-CRN-001", "Process Area": "65",
        "Planned Production Time": "24", "Drive Size": "TB",
    })
    assert asset["asset_code"] == "D-PP-65-CRN-001"
    assert asset["available_for_service"] is True
    assert asset["emaint_number"] == 903

    part = imp.part_row({
        "Number": "12875", "Description": "LNR", "Part Number": "MA1100032",
        "Include in Reorder List?": "False", "Disable Part Adjustments?": "False",
        "Mark As Critical": "False", "Stock Item?": "Yes", "Unit of Measure": "EA",
        "stocksite": "",
    })
    assert part["part_number"] == "MA1100032" and part["stock_item"] is True
    assert part["critical"] is False and part["stocksite"] is None


def test_import_matching_by_email_name_and_work_order_text():
    import scripts.cmms_import as imp

    by_email = {"pam.moyo@dallaglio.co.zw": EMPLOYEES[0]}
    by_name = {"pam moyo": EMPLOYEES[0], "mike doe": EMPLOYEES[1]}
    by_email_row = imp.contact_row({"E-mail": "PAM.MOYO@dallaglio.co.zw",
                                    "Full Name / Display Name": "PAM MOYO"})
    assert imp.match_employee(by_email_row, by_email, by_name)["id"] == 1
    by_name_row = imp.contact_row({"E-mail": "", "Full Name / Display Name": "Mike Doe"})
    assert imp.match_employee(by_name_row, by_email, by_name)["id"] == 2
    unmatched = imp.contact_row({"E-mail": "x@y.z", "Full Name / Display Name": "Out Sider"})
    assert imp.match_employee(unmatched, by_email, by_name) is None

    swo = imp.scheduled_wo_row({
        "Number": "380", "Created On": "07-28-2026 18:05:13",
        "Created By": "Dedicated Integration User", "Updated On": "08-18-2026 09:41:04",
        "Updated By": "Dedicated Integration User", "Type": "P",
        "Description": "Compressor Service every 22000hrs", "Has Projections": "True",
        "Projection Length": "30", "Projection Interval": "d", "Suppression Days": "1",
        "Task": "Compressor Service every 22000hrs", "Enabled": "True",
        "Populate children Assets": "False", "Copy Custom Fields To Work Order": "True",
        "Schedule Interval": "Custom", "Schedule Interval Amount": "",
        "Is Shadow": "False", "Lead Time": "", "Align next Work Order based on": "",
        "Start Time": "",
    })
    assert swo["emaint_number"] == 380 and swo["enabled"] is True
    assert swo["source_created_at"] == "2026-07-28T18:05:13"
    assert swo["schedule_interval"] == "Custom"

    assets = [(1, "Primary Crusher", None), (2, "Lobe Shaft Winder", "Southwell Winder")]
    picked = imp.match_asset("Southwell Winder - Weekly PM - Fitter", assets)
    assert picked == 2  # longest named asset wins over shorter fragments
    assert imp.match_asset("No machinery named here", assets) is None


# --------------------------------------------------------------------------- #
# XLSX exports
# --------------------------------------------------------------------------- #
def _xlsx_rows(resp):
    import io

    import openpyxl

    assert resp.status_code == 200, resp.text[:300]
    assert "spreadsheetml" in resp.headers["content-type"]
    wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)
    ws = wb.active
    return ws.title, [[c for c in row] for row in ws.iter_rows(values_only=True)]


def test_export_assets_xlsx(monkeypatch):
    client = _client(monkeypatch)
    title, rows = _xlsx_rows(client.get("/api/cmms/export/assets.xlsx"))
    assert title == "Assets"
    assert rows[0][0] == "Asset ID"
    assert len(rows) == 4  # header + 3 seeded assets
    descriptions = {r[1] for r in rows[1:]}
    assert descriptions == {"Primary Crusher", "Crusher Drive Motor", "Sump Pump"}


def test_export_parts_xlsx_respects_search(monkeypatch):
    client = _client(monkeypatch)
    title, rows = _xlsx_rows(client.get("/api/cmms/export/parts.xlsx", params={"q": "MA760"}))
    assert title == "Parts"
    assert len(rows) == 2
    assert rows[1][0] == "MA7600001"
    assert rows[1][3] == "Yes"  # stock item


def test_export_contacts_xlsx_merges_personnel_facts(monkeypatch):
    client = _client(monkeypatch)
    _title, rows = _xlsx_rows(client.get("/api/cmms/export/contacts.xlsx"))
    assert len(rows) == 2
    assert rows[0][6] == "Email"
    assert rows[1][1] == "Pam Moyo"
    assert rows[1][6] == "pam.moyo@dallaglio.co.zw"


def test_export_assignments_xlsx_shows_asset_description(monkeypatch):
    client = _client(monkeypatch)
    _title, rows = _xlsx_rows(client.get("/api/cmms/export/assignments.xlsx"))
    assert len(rows) == 2
    assert rows[1][0] == 54
    assert rows[1][2] == "Primary Crusher"


def test_export_scheduled_xlsx_respects_matched_filter(monkeypatch):
    client = _client(monkeypatch)
    _title, rows = _xlsx_rows(client.get(
        "/api/cmms/export/scheduled-work-orders.xlsx", params={"matched": "false"}
    ))
    assert len(rows) == 2
    assert rows[1][1] == "Compressor Service every 4000hrs"


def test_export_row_cap_refuses_oversized_download(monkeypatch):
    monkeypatch.setattr(cmms_mod, "MAX_EXPORT_ROWS", 1)
    client = _client(monkeypatch)
    resp = client.get("/api/cmms/export/parts.xlsx")
    assert resp.status_code == 413
