# tests/test_documents_rendition.py — the rendition lane: a print-ready PDF rendered
# from the stored office file with honest states, never a fake conversion.
# States: ready | unsupported | password_required | failed. No versions table
# exists, so version pinning stays omit-or-doc-id like the content endpoint.
import hashlib
import os

import pytest
from fastapi import HTTPException

import app.office_convert as office_convert
import app.routers.documents as documents_mod
from tests._documents_client import ORIGINAL_GET_CURRENT_USER, U, make_client
from tests._documents_fake import FakeDb, doc, folder

PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
DOCX_BYTES = b"PK\x03\x04fake-docx-content"

FOLDERS = [
    folder(U(1), "Projects", None),
    folder(U(2), "Sub", U(1)),
    folder(U(3), "Other", None),
]


def db_with_docx():
    db = FakeDb({
        "documents": [
            doc(U(11), "Report.docx", ext="docx", file_type="document",
                folder_ref=U(2), storage_path=f"x/{U(11)}.docx", content_hash="stale-hash"),
            doc(U(12), "Permit.pdf", folder_ref=U(2)),
            doc(U(13), "Photo.png", ext="png", file_type="image", folder_ref=U(2),
                storage_path=f"x/{U(13)}.png", content_hash="h-png"),
            doc(U(14), "Huge.xlsx", ext="xlsx", file_type="spreadsheet", folder_ref=U(2),
                storage_path=f"x/{U(14)}.xlsx", content_hash="h-huge",
                file_size=101 * 1024 * 1024),
        ],
        "document_folders": FOLDERS,
        "document_activities": [],
    })
    db.files[f"x/{U(11)}.docx"] = {"content": DOCX_BYTES, "options": {}}
    return db


@pytest.fixture
def db():
    return db_with_docx()


@pytest.fixture
def client(monkeypatch, db):
    return make_client(monkeypatch, db)


def rendition(client, doc_id, **params):
    return client.post(f"/api/documents/{doc_id}/rendition", params=params)


def scoped(client, scope):
    async def who(authorization=None):
        return {"user_id": "u-9", "email": "scoped@example.com", "role": "user",
                "name": "Scoped", "scope": scope}

    client.app.dependency_overrides[ORIGINAL_GET_CURRENT_USER] = who
    return client


def denied(client):
    async def who(authorization=None):
        raise HTTPException(status_code=401, detail="Not authenticated")

    client.app.dependency_overrides[ORIGINAL_GET_CURRENT_USER] = who
    return client


def fake_convert(monkeypatch, result=(True, PDF, "ready")):
    """Stand in for the converter (soffice is not guaranteed on this host);
    returns the calls list so tests can prove (non-)invocation."""
    calls = []

    def convert(content, ext):
        calls.append((bytes(content), ext))
        return result

    monkeypatch.setattr(documents_mod, "convert_office_to_pdf", convert)
    monkeypatch.setattr(documents_mod, "renderer_fingerprint", lambda: "soffice-test")
    return calls


def digest_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ─── converter unit: honest states, no fake conversion ──────────────────────

def test_no_soffice_is_unsupported_not_an_error(monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", None)
    assert office_convert.convert_office_to_pdf(DOCX_BYTES, "docx") == (False, None, "unsupported")
    assert office_convert.renderer_fingerprint() == "soffice-absent"


def test_an_ext_the_converter_does_not_know_is_unsupported(monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", "/fake/soffice")
    assert office_convert.convert_office_to_pdf(b"\x89PNG\r\n", "png") == (False, None, "unsupported")


def test_an_encrypted_office_file_is_password_required_without_invoking_soffice(monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", "/fake/soffice")

    def fail_run(*args, **kwargs):
        raise AssertionError("must not invoke the converter for an encrypted file")

    monkeypatch.setattr(office_convert.subprocess, "run", fail_run)
    ole = b"\xD0\xCF\x11\xE0" + b"\x00" * 100  # encrypted OOXML is OLE, not a ZIP
    assert office_convert.convert_office_to_pdf(ole, "docx") == (False, None, "password_required")


def test_a_converter_password_refusal_maps_to_password_required(monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", "/fake/soffice")

    class Done:
        returncode, stdout, stderr = 1, "", "Error: Document is encrypted, needs a password."

    monkeypatch.setattr(office_convert.subprocess, "run", lambda *a, **k: Done())
    assert office_convert.convert_office_to_pdf(DOCX_BYTES, "docx") == (False, None, "password_required")


def test_a_converter_failure_maps_to_failed(monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", "/fake/soffice")

    class Done:
        returncode, stdout, stderr = 1, "", "Error: general conversion failure."

    monkeypatch.setattr(office_convert.subprocess, "run", lambda *a, **k: Done())
    assert office_convert.convert_office_to_pdf(DOCX_BYTES, "docx") == (False, None, "failed")


def test_a_converter_timeout_maps_to_failed(monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", "/fake/soffice")

    def slow(*args, **kwargs):
        raise office_convert.subprocess.TimeoutExpired(cmd="soffice", timeout=120)

    monkeypatch.setattr(office_convert.subprocess, "run", slow)
    assert office_convert.convert_office_to_pdf(DOCX_BYTES, "docx") == (False, None, "failed")


def test_a_successful_conversion_returns_real_pdf_bytes(monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", "/fake/soffice")

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def run(cmd, **kwargs):
        outdir = cmd[cmd.index("--outdir") + 1]
        with open(os.path.join(outdir, "source.pdf"), "wb") as handle:
            handle.write(PDF)
        return Done()

    monkeypatch.setattr(office_convert.subprocess, "run", run)
    ok, pdf, state = office_convert.convert_office_to_pdf(DOCX_BYTES, "docx")
    assert (ok, state) == (True, "ready") and pdf == PDF


# ─── endpoint: happy path and idempotency ────────────────────────────────────

def test_a_ready_rendition_is_stored_at_the_deterministic_path(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    r = rendition(client, U(11))
    assert r.status_code == 200, r.text
    body = r.json()
    want_digest = digest_of(DOCX_BYTES)
    want_path = f"print-copies/renditions/{U(11)}/{want_digest}.pdf"
    assert body["state"] == "ready" and body["source_checksum"] == want_digest
    assert body["renderer"] == "soffice-test" and body["rendition_size"] == len(PDF)
    assert body["rendition_url"] == f"https://files.test/{want_path}"
    assert "rendition_path" not in body  # the storage path stays on the server
    assert db.files[want_path]["content"] == PDF
    assert db.files[want_path]["options"]["content-type"] == "application/pdf"
    assert calls == [(DOCX_BYTES, "docx")]  # converted from the stored bytes
    row = next(d for d in db.tables["documents"] if d["id"] == U(11))
    assert row["rendition_state"] == "ready" and row["rendition_path"] == want_path
    assert row["rendition_checksum"] == want_digest and body["persisted"] is True


def test_a_repeat_request_for_the_same_checksum_converts_once(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    first = rendition(client, U(11)).json()
    second = rendition(client, U(11)).json()
    assert second["rendition_url"] == first["rendition_url"] and second.get("cached") is True
    assert len(calls) == 1  # the second request answered from the stored bytes
    rendition_paths = [p for p in db.files if p.startswith("print-copies/renditions/")]
    assert len(rendition_paths) == 1  # no duplicate bytes


def test_without_the_rendition_columns_the_record_travels_in_the_response(client, db, monkeypatch):
    db.missing["documents"] = {"rendition_state"}
    fake_convert(monkeypatch)
    body = rendition(client, U(11)).json()
    assert body["state"] == "ready" and body["persisted"] is False
    assert "supabase_migration_document_renditions_2026-11-24.sql" in body["migration_note"]
    row = next(d for d in db.tables["documents"] if d["id"] == U(11))
    assert "rendition_state" not in row


# ─── endpoint: honest non-ready states ───────────────────────────────────────

def test_unsupported_when_no_soffice_stores_nothing(client, db, monkeypatch):
    monkeypatch.setattr(office_convert, "_SOFFICE", None)
    body = rendition(client, U(11)).json()
    assert body["state"] == "unsupported" and body["renderer"] == "soffice-absent"
    assert body["source_checksum"] == digest_of(DOCX_BYTES)
    assert "rendition_url" not in body
    assert not [p for p in db.files if p.startswith("print-copies/renditions/")]


def test_an_ext_the_converter_does_not_know_is_unsupported_without_reading_the_file(
        client, db, monkeypatch):
    calls = fake_convert(monkeypatch, result=(True, PDF, "ready"))

    def no_storage(bucket):
        raise AssertionError("an unsupported ext must not touch storage")

    monkeypatch.setattr(documents_mod.supabase.storage, "from_", no_storage)
    body = rendition(client, U(13)).json()
    assert body["state"] == "unsupported" and calls == []


def test_password_required_and_failed_map_to_their_states(client, db, monkeypatch):
    fake_convert(monkeypatch, result=(False, None, "password_required"))
    body = rendition(client, U(11)).json()
    assert body["state"] == "password_required" and "detail" in body
    assert "rendition_url" not in body
    assert not [p for p in db.files if p.startswith("print-copies/renditions/")]

    fake_convert(monkeypatch, result=(False, None, "failed"))
    assert rendition(client, U(11)).json()["state"] == "failed"


def test_a_pdf_needs_no_rendition(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    r = rendition(client, U(12))
    assert r.status_code == 422 and "already a PDF" in r.json()["detail"]
    assert calls == []


# ─── endpoint: gates (same as the content endpoint) ──────────────────────────

def test_rendition_needs_a_sign_in(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    assert rendition(denied(client), U(11)).status_code == 401
    assert calls == []


def test_rendition_outside_the_viewers_folders_is_refused(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    scoped_client = scoped(client, "Other")
    assert rendition(scoped_client, U(11)).status_code == 403
    assert calls == []  # refused means nothing was read or converted
    assert rendition(scoped(client, "Projects"), U(11)).status_code == 200


def test_rendition_with_an_unknown_version_is_a_404(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    r = rendition(client, U(11), version=U(99))
    assert r.status_code == 404 and "version" in r.json()["detail"].lower()
    assert calls == []
    assert rendition(client, U(11), version=U(11)).status_code == 200


def test_rendition_for_a_missing_or_malformed_file_is_a_404(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    assert rendition(client, U(99)).status_code == 404
    assert rendition(client, "nope").status_code == 404
    assert calls == []


def test_rendition_caps_are_enforced(client, db, monkeypatch):
    calls = fake_convert(monkeypatch)
    r = rendition(client, U(14))
    assert r.status_code == 400 and "100 MB" in r.json()["detail"]
    assert calls == []
