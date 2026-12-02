# app/office_convert.py — honest Office → PDF rendition for printing.
#
# DOCX/XLSX/PPTX print from validated renditions: the browser's table/SheetJS
# drawing is preview-only and NEVER the print source. This module converts the
# stored bytes to PDF with a bounded private LibreOffice worker job (isolated
# profile, no macros, no external fetches). Anything the converter cannot
# faithfully render gets an honest state — never a silent crop or a fake PDF:
#   ready            — converted; the bytes are a real PDF of the source.
#   unsupported      — no converter here (soffice absent) or ext not convertible.
#   password_required — the source is encrypted; nobody's password is asked for.
#   failed           — conversion was attempted and did not produce a PDF.
import logging
import os
import re
import shutil
import subprocess
import tempfile
from typing import Optional, Tuple

from app.document_rules import EXT_GROUPS

logger = logging.getLogger(__name__)

# LibreOffice has no page-limit flag, so this is a documented ceiling, not an
# enforced one: the converter always renders the whole file rather than
# silently cropping it, and the caller reports the real page count.
RENDITION_TIMEOUT_SECONDS = 120
RENDITION_MAX_PAGES = 300

# What LibreOffice can faithfully render (Word/Excel/PowerPoint families,
# including the OpenDocument and legacy binaries). PDF needs no rendition;
# images/text/archives are preview-only and honestly unsupported here.
RENDITIONABLE_EXTS = set().union(
    EXT_GROUPS["document"], EXT_GROUPS["spreadsheet"], EXT_GROUPS["presentation"])

# OOXML and OpenDocument files are ZIPs: they start with PK. An encrypted
# OOXML file is an OLE compound document instead (D0 CF 11 E0), so a zip-based
# ext arriving without the PK signature is asking for a password.
_ZIP_BASED = {"docx", "xlsx", "xlsm", "pptx", "pps", "ppsx", "odt", "ods", "odp"}
_ZIP_MAGIC = b"PK"
_OLE_MAGIC = b"\xD0\xCF\x11\xE0"
_PDF_MAGIC = b"%PDF"

# Detected once at import: whether this host can convert at all.
_SOFFICE = shutil.which("soffice")

_PASSWORD_HINTS = ("password", "encrypted", "decrypt", "wrong password")


def renderer_fingerprint() -> str:
    """Which converter this host is (or that there is none): stored with each
    rendition so a stale-environment PDF is never mistaken for a fresh one."""
    if _SOFFICE is None:
        return "soffice-absent"
    try:
        proc = subprocess.run([_SOFFICE, "--version"], capture_output=True,
                              text=True, timeout=10)
        out = (proc.stdout or "") + (proc.stderr or "")
        found = re.search(r"LibreOffice\s+([\d.]+)", out)
        return f"soffice-{found.group(1)}" if found else "soffice-present"
    except Exception:
        return "soffice-present"


def _looks_encrypted(content: bytes, ext: str) -> bool:
    if ext in _ZIP_BASED and content[:2] != _ZIP_MAGIC:
        return True
    if ext == "pdf" and b"/Encrypt" in content[:4096]:
        return True
    return False


def _password_failure(output: str) -> bool:
    lowered = output.lower()
    return any(hint in lowered for hint in _PASSWORD_HINTS)


def convert_office_to_pdf(content: bytes, ext: str) -> Tuple[bool, Optional[bytes], str]:
    """Convert stored office bytes to PDF. Returns (ok, pdf_bytes|None, state).

    Never executes macros and never fetches external content: LibreOffice runs
    headless under a throwaway profile (a fresh UserInstallation under HOME in
    a temp dir, so no stored macros, templates or remote links apply), with no
    macro or update flags passed. A missing binary or a non-convertible ext is
    `unsupported`, not an error: the caller falls back to the supplied-PDF
    print copy.
    """
    ext = (ext or "").lower().lstrip(".")
    if _SOFFICE is None or ext not in RENDITIONABLE_EXTS:
        return False, None, "unsupported"
    if not content:
        return False, None, "failed"
    if _looks_encrypted(content, ext):
        return False, None, "password_required"
    try:
        with tempfile.TemporaryDirectory(prefix="rendition-") as home:
            profile = os.path.join(home, "profile")
            os.makedirs(profile, exist_ok=True)
            src = os.path.join(home, f"source.{ext}")
            with open(src, "wb") as handle:
                handle.write(content)
            env = dict(os.environ, HOME=home)
            cmd = [_SOFFICE, "--headless", "--nolockcheck", "--norestore",
                   f"-env:UserInstallation=file://{profile}",
                   "--convert-to", "pdf", "--outdir", home, src]
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=RENDITION_TIMEOUT_SECONDS, env=env)
            out_path = os.path.join(home, "source.pdf")
            if proc.returncode != 0 or not os.path.exists(out_path):
                output = (proc.stdout or "") + (proc.stderr or "")
                if _password_failure(output):
                    return False, None, "password_required"
                logger.warning("Office conversion failed (rc=%s): %s",
                               proc.returncode, output[-500:])
                return False, None, "failed"
            with open(out_path, "rb") as handle:
                pdf = handle.read()
            if not pdf.startswith(_PDF_MAGIC):
                return False, None, "failed"
            return True, pdf, "ready"
    except subprocess.TimeoutExpired:
        logger.warning("Office conversion timed out after %ss", RENDITION_TIMEOUT_SECONDS)
        return False, None, "failed"
    except Exception as exc:
        logger.warning("Office conversion failed: %s", exc)
        return False, None, "failed"

