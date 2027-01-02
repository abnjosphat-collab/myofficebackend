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
            _employee(4, "Josphat", "Dandira", "C1165", section="Planning"),
        ],
        "equipment": [
            {"id": 11, "equipment_id": "EQ-01", "name": "Crusher One", "location": "Bay 2", "status": "operational", "section": "Projects"},
            {"id": 12, "equipment_id": "EQ-02", "name": "Pump Two", "location": "Bay 1", "status": "operational", "section": "Mechanical"},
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


# ─── Tokenized matching (full names in either order) ─────────────────────────

def test_full_name_matches_in_either_order(monkeypatch):
    client = _client(monkeypatch)
    for q in ("Josphat Dandira", "Dandira Josphat", "josphat dandira"):
        body = client.get("/api/search", params={"q": q}).json()
        assert [p["label"] for p in body["people"]] == ["Josphat Dandira"], q
        assert body["people"][0]["department"] == "Engineering"


def test_single_token_and_designation_and_code_match(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/search", params={"q": "Josphat"}).json()
    assert [p["label"] for p in body["people"]] == ["Josphat Dandira"]
    body = client.get("/api/search", params={"q": "C1001"}).json()
    assert [p["label"] for p in body["people"]] == ["Pam Moyo"]
    body = client.get("/api/search", params={"q": "fitter"}).json()
    assert "Pam Moyo" in [p["label"] for p in body["people"]]
    body = client.get("/api/search", params={"q": "EQ-01"}).json()
    assert [e["label"] for e in body["equipment"]] == ["Crusher One"]


def test_archived_people_never_crowd_out_live_hits(monkeypatch):
    store = _store()
    store["employees"] = (
        [_employee(20 + i, "Sam", f"Aaa{i:02d}", f"C9{i:03d}", archived=True) for i in range(12)]
        + [_employee(40, "Sam", "Zulu", "C9040")]
    )
    client = _client(monkeypatch, store)
    body = client.get("/api/search", params={"q": "sam"}).json()
    assert [p["label"] for p in body["people"]] == ["Sam Zulu"]


def test_unscoped_search_hides_separate_department_people(monkeypatch):
    store = _store()
    mining = _employee(5, "Pam", "Miner", "C5001")
    mining["department"] = "Mining"
    store["employees"].append(mining)
    client = _client(monkeypatch, store)
    client.as_user(UNSCOPED)
    body = client.get("/api/search", params={"q": "pam"}).json()
    assert [p["label"] for p in body["people"]] == ["Pam Moyo"]


def test_scoped_equipment_follows_section(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/search", params={"q": "pump"}).json()
    assert [e["label"] for e in body["equipment"]] == ["Pump Two"]
    client.as_user(SCOPED)
    body = client.get("/api/search", params={"q": "crusher"}).json()
    assert [e["label"] for e in body["equipment"]] == ["Crusher One"]
    body = client.get("/api/search", params={"q": "pump"}).json()
    assert body["equipment"] == []


def test_people_ranked_exact_beats_prefix_beats_substring(monkeypatch):
    store = _store()
    store["employees"] = [
        _employee(21, "Usama", "Khan", "C2101"),
        _employee(22, "Samantha", "Reed", "C2102"),
        _employee(23, "Sam", "Zulu", "C2103"),
    ]
    client = _client(monkeypatch, store)
    body = client.get("/api/search", params={"q": "sam"}).json()
    assert [p["label"] for p in body["people"]] == ["Sam Zulu", "Samantha Reed", "Usama Khan"]


def test_people_hit_carries_quick_view_details(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/search", params={"q": "c1165"}).json()
    hit = body["people"][0]
    assert hit["label"] == "Josphat Dandira"
    assert hit["employee_id"] == "C1165"
    assert hit["designation"] == "Fitter"
    assert hit["department"] == "Engineering"
    assert hit["section"] == "Planning"
    assert "phone" in hit and "email" in hit


def test_people_match_section_and_department(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/api/search", params={"q": "planning"}).json()
    assert [p["label"] for p in body["people"]] == ["Josphat Dandira"]
    body = client.get("/api/search", params={"q": "engineering"}).json()
    assert "Josphat Dandira" in [p["label"] for p in body["people"]]


def test_equipment_group_limit(monkeypatch):
    store = _store()
    store["equipment"] = [
        {"id": 30 + i, "equipment_id": f"EQ-3{i:02d}", "name": f"Crusher {i:02d}",
         "location": "Bay", "status": "operational", "section": "Projects"}
        for i in range(9)
    ]
    client = _client(monkeypatch, store)
    body = client.get("/api/search", params={"q": "crusher"}).json()
    assert len(body["equipment"]) == 6
