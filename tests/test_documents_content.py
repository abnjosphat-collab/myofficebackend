# tests/test_documents_content.py — the signed content redirect: who may open a file, which version, and how.
import pytest
from fastapi import HTTPException

from tests._documents_client import ORIGINAL_GET_CURRENT_USER, U, make_client
from tests._documents_fake import FakeDb, doc, folder

FOLDERS = [
    folder(U(1), "Projects", None),
    folder(U(2), "Sub", U(1)),
    folder(U(3), "Other", None),
]


@pytest.fixture
def db():
    return FakeDb({
        "documents": [
            doc(U(11), "Report.pdf", folder_ref=U(2)),
            doc(U(12), "Other.pdf", folder_ref=U(3)),
            doc(U(13), "Loose.pdf"),
        ],
        "document_folders": FOLDERS,
        "document_activities": [],
    })


@pytest.fixture
def client(monkeypatch, db):
    return make_client(monkeypatch, db)


def content(client, doc_id, **params):
    return client.get(f"/api/documents/{doc_id}/content", params=params, follow_redirects=False)


def scoped(client, scope):
    async def who(authorization=None):
        return {"user_id": "u-9", "email": "scoped@example.com", "role": "user", "name": "Scoped", "scope": scope}

    client.app.dependency_overrides[ORIGINAL_GET_CURRENT_USER] = who
    return client


def denied(client):
    async def who(authorization=None):
        raise HTTPException(status_code=401, detail="Not authenticated")

    client.app.dependency_overrides[ORIGINAL_GET_CURRENT_USER] = who
    return client


# ─── happy path ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_content_redirects_to_a_short_lived_signed_url_for_the_stored_file(client, db):
    r = content(client, U(11))
    assert r.status_code == 302, r.text
    assert r.headers["location"] == f"https://signed.test/x/{U(11)}.pdf?token=test"
    assert db.signed == [{"path": f"x/{U(11)}.pdf", "expires_in": 3600, "options": {}}]


def test_content_resolves_the_path_server_side_not_from_a_client_path(client, db):
    # There is no path parameter to smuggle: the signed path always comes from the stored row.
    r = content(client, U(11))
    assert r.status_code == 302
    assert f"x/{U(11)}.pdf" in r.headers["location"]
    assert all(s["path"] == f"x/{U(11)}.pdf" for s in db.signed)


# ─── auth and scope ───────────────────────────────────────────────────────────────────────────────────────────────

def test_content_needs_a_sign_in(client, db):
    assert content(denied(client), U(11)).status_code == 401
    assert db.signed == []


def test_content_outside_the_viewers_folders_is_refused(client, db):
    scoped_client = scoped(client, "Projects")
    assert content(scoped_client, U(12)).status_code == 403  # another top-level folder
    assert content(scoped_client, U(13)).status_code == 403  # unfiled files sit outside every subtree
    assert db.signed == []  # refused means nothing was signed


def test_content_inside_the_viewers_folders_opens(client, db):
    assert content(scoped(client, "Projects"), U(11)).status_code == 302


# ─── version pinning ────────────────────────────────────────────────────────────────────────────────────────────

def test_content_defaults_to_the_current_file(client, db):
    assert content(client, U(11)).status_code == 302
    assert db.signed[-1]["path"] == f"x/{U(11)}.pdf"


def test_content_pinned_to_the_current_version_opens(client, db):
    assert content(client, U(11), version=U(11)).status_code == 302
    assert db.signed[-1]["path"] == f"x/{U(11)}.pdf"


def test_content_with_an_unknown_version_is_a_404(client, db):
    r = content(client, U(11), version=U(99))
    assert r.status_code == 404 and "version" in r.json()["detail"].lower()
    assert db.signed == []


def test_content_for_a_missing_or_malformed_file_is_a_404(client, db):
    assert content(client, U(99)).status_code == 404
    assert content(client, "nope").status_code == 404
    assert db.signed == []


# ─── disposition ────────────────────────────────────────────────────────────────────────────────────────────────

def test_content_defaults_to_inline(client, db):
    r = content(client, U(11))
    assert r.status_code == 302
    assert "download" not in r.headers["location"]
    assert db.signed[-1]["options"] == {}


def test_content_attachment_marks_a_download_under_the_stored_name(client, db):
    r = content(client, U(11), disposition="attachment")
    assert r.status_code == 302
    assert "download=Report.pdf" in r.headers["location"]
    assert db.signed[-1]["options"] == {"download": "Report.pdf"}


def test_content_disposition_must_be_inline_or_attachment(client, db):
    assert content(client, U(11), disposition="raw").status_code == 422
    assert db.signed == []
