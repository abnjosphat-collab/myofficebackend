# tests/test_search_router.py — the shell search entity groups: bounded,
# scoped, and honest about short or dirty terms. Mounts the REAL router on
# the shared harness fake (see tests/scope_harness.py).
from app.routers import search as search_module
from tests.scope_harness import SCOPED, UNSCOPED, mount_router


def _employee(i, first, last, code, section="Projects", archived=False):
    return {
        "id": i, "employee_id": code, "first_name": first, "last_name": last,
        "designation": "Fitter", "section": section,
        "department": "Engineering", "archived": archived,
    }


def _store():
    return {
        "employees": [
            _employee(1, "Pam", "Moyo", "C1001"),
            _employee(2, "Mike", "Doe", "C2001", section="Mechanical"),
            _employee(3, "Pamela", "Old", "C3001", archived=True),
        ],
        "equipment": [
            {"id": 11, "equipment_id": "EQ-01", "name": "Crusher One", "location": "Bay 2", "status": "operational"},
            {"id": 12, "equipment_id": "EQ-02", "name": "Pump Two", "location": "Bay 1", "status": "operational"},
        ],
        "documents": [
            {"id": "d1", "name": "Crusher manual.pdf", "ext": "pdf", "file_type": "pdf",
             "folder_ref": "f1", "deleted_at": None},
            {"id": "d2", "name": "Crusher sketch.pdf", "ext": "pdf", "file_type": "pdf",
             "folder_ref": "f1", "deleted_at": "2026-01-01"},
        ],
        "document_folders": [
            {"id": "f1", "parent_id": None, "name": "Projects"},
        ],
    }


def _client(monkeypatch, store=None):
    return mount_router(monkeypatch, search_module, "/api/search", store or _store())


def test_search_returns_scoped_groups(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/search", params={"q": "pam"}).json()
    assert [p["label"] for p in body["people"]] == ["Pam Moyo"]
    assert body["people"][0]["sublabel"] == "C1001 · Fitter"
    assert body["equipment"] == []
    assert body["documents"] == []


def test_search_matches_equipment_and_live_documents(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/search", params={"q": "crusher"}).json()
    assert [e["label"] for e in body["equipment"]] == ["Crusher One"]
    assert body["equipment"][0]["sublabel"] == "EQ-01 · operational"
    assert [d["label"] for d in body["documents"]] == ["Crusher manual.pdf"]
    assert body["documents"][0]["sublabel"] == "PDF"


def test_short_and_dirty_terms_return_empty_groups(monkeypatch):
    client = _client(monkeypatch)
    for q in ("", "a", "%_,()", "  "):
        body = client.get("/api/search", params={"q": q}).json()
        assert body == {"people": [], "equipment": [], "documents": []}, q


def test_scoped_viewer_only_sees_their_section(monkeypatch):
    client = _client(monkeypatch)
    client.as_user(SCOPED)
    body = client.get("/api/search", params={"q": "mike"}).json()
    assert body["people"] == []
    body = client.get("/api/search", params={"q": "pam"}).json()
    assert [p["label"] for p in body["people"]] == ["Pam Moyo"]


def test_scoped_viewer_documents_follow_folder_subtree(monkeypatch):
    client = _client(monkeypatch)
    client.as_user(SCOPED)
    body = client.get("/api/search", params={"q": "crusher"}).json()
    assert [d["label"] for d in body["documents"]] == ["Crusher manual.pdf"]


def test_group_limit_bounds_people(monkeypatch):
    store = _store()
    store["employees"] = [_employee(10 + i, "Sam", f"Person{i:02d}", f"C{i:04d}") for i in range(9)]
    client = _client(monkeypatch, store)
    body = client.get("/api/search", params={"q": "sam"}).json()
    assert len(body["people"]) == 6


def test_unscoped_by_default(monkeypatch):
    client = _client(monkeypatch)
    client.as_user(UNSCOPED)
    body = client.get("/api/search", params={"q": "mike"}).json()
    assert [p["label"] for p in body["people"]] == ["Mike Doe"]
