# app/routers/search.py — the shell search's entity groups: people, equipment
# and documents matching one term, bounded per group. Read-only; every group
# honours the viewer's scope exactly as its own register does, so the shell
# search can never leak a row the register itself would hide.
from typing import cast
from fastapi import APIRouter, Depends, Query
from starlette.concurrency import run_in_threadpool

from app.auth import get_current_user
from app.document_rules import ilike_value, search_terms
from app.errors import server_error
from app.scope import apply_list_scope, exclude_separate_departments, load_scope_subtree_ids, viewer_scope
from app.supabase_client import supabase

router = APIRouter()

GROUP_LIMIT = 6
# People are fetched as a bounded candidate pool and ranked in Python
# (exact code > name prefix > name contains > designation/department/section),
# so the right person surfaces inside GROUP_LIMIT instead of whoever sorts first.
PEOPLE_POOL = 40


def _term(q: str) -> str:
    """The search term, stripped of PostgREST filter syntax.

    Args:
        q: Raw query text from the shell search box.

    Returns:
        The term safe to embed in ilike/or_ filters (alphanumerics, spaces
        and hyphens only), or "" when nothing usable remains.
    """
    cleaned = "".join(c for c in q if c.isalnum() or c in " -")
    return " ".join(cleaned.split()).strip()


def _tokens(term: str) -> list[str]:
    """The term as match tokens: every token must match somewhere (AND
    across tokens), so a full name in either order — "Josphat Dandira" or
    "Dandira Josphat" — finds the person. Reuses the documents search's
    tokenizer (quoted phrases stay together, capped)."""
    return search_terms(term) or [term]


def _people_score(row: dict, term: str, tokens: list[str]) -> int:
    """Relevance of one candidate row for the term (higher is better): an exact
    employee-number match beats a code prefix, which beats a full-name match,
    a name-part prefix, a name substring, then designation/department/section."""
    t = term.strip().lower()
    code = str(row.get("employee_id") or "").strip().lower()
    name = " ".join(p for p in [row.get("first_name"), row.get("last_name")] if p).strip().lower()
    parts = name.split()
    if code and t and code == t:
        return 100
    if code and t and code.startswith(t):
        return 80
    if name and (name == t or name == " ".join(reversed(t.split()))):
        return 70
    if any(part == tok for part in parts for tok in tokens):
        return 60
    if any(part.startswith(tok) for part in parts for tok in tokens):
        return 50
    if name and all(tok in name for tok in tokens):
        return 40
    haystack = " ".join(str(row.get(k) or "") for k in ("designation", "department", "section")).lower()
    if any(tok in haystack for tok in tokens):
        return 20
    return 10


def _people(term: str, user: dict) -> list[dict]:
    """Active people matching the term, scoped as the personnel register is.

    Args:
        term: Cleaned search term (see _term).
        user: The signed-in viewer (scope source).

    Returns:
        Up to GROUP_LIMIT hits ranked by relevance (see _people_score), then
        by surname, with label/sublabel for the shell search.
    """
    tokens = _tokens(term)
    query = supabase.table("employees").select(
        "id,employee_id,first_name,last_name,designation,department,section,phone,email,archived"
    )
    # Every token must match somewhere (name, code, designation, department or
    # section), so a full name in either order — or a section name — finds people.
    for tok in tokens:
        pattern = ilike_value(tok)
        query = query.or_(
            f"first_name.ilike.{pattern},last_name.ilike.{pattern},"
            f"employee_id.ilike.{pattern},designation.ilike.{pattern},"
            f"department.ilike.{pattern},section.ilike.{pattern}"
        )
    # Archived rows never crowd out live ones: filtered in SQL, before LIMIT.
    query = query.or_("archived.is.null,archived.eq.false")
    query = apply_list_scope(query, user, "employees")
    if viewer_scope(user) is None:
        # Parity with the register list: separate-department rows stay out
        # of an unscoped viewer's results (they were leaking into shell
        # search while the register itself hid them).
        query = exclude_separate_departments(query)
    query = query.order("last_name", desc=False).order("first_name", desc=False).limit(PEOPLE_POOL)
    rows = cast(list[dict], query.execute().data or [])
    live = [row for row in rows if row.get("archived") is not True]
    live.sort(key=lambda row: (
        -_people_score(row, term, tokens),
        str(row.get("last_name") or "").lower(),
        str(row.get("first_name") or "").lower(),
    ))
    out: list[dict] = []
    for row in live[:GROUP_LIMIT]:
        label = " ".join(p for p in [row.get("first_name"), row.get("last_name")] if p).strip()
        bits = [b for b in [row.get("employee_id"), row.get("designation")] if b]
        out.append({
            "id": row.get("id"), "label": label, "sublabel": " · ".join(bits),
            "employee_id": row.get("employee_id"), "designation": row.get("designation"),
            "department": row.get("department"), "section": row.get("section"),
            "phone": row.get("phone"), "email": row.get("email"),
        })
    return out


def _equipment(term: str, user: dict) -> list[dict]:
    """Equipment matching the term, scoped as the equipment register is.

    Args:
        term: Cleaned search term (see _term).
        user: The signed-in viewer (scope source).

    Returns:
        Up to GROUP_LIMIT hits with label/sublabel for the shell search.
    """
    query = supabase.table("equipment").select("id,equipment_id,name,location,status")
    for tok in _tokens(term):
        pattern = ilike_value(tok)
        query = query.or_(f"name.ilike.{pattern},equipment_id.ilike.{pattern}")
    query = query.order("name", desc=False).limit(GROUP_LIMIT)
    query = apply_list_scope(query, user, "equipment")
    rows = cast(list[dict], query.execute().data or [])
    out: list[dict] = []
    for row in rows:
        bits = [b for b in [row.get("equipment_id"), row.get("status")] if b]
        out.append({"id": row.get("id"), "label": row.get("name") or "", "sublabel": " · ".join(bits)})
    return out


def _documents(term: str, user: dict) -> list[dict]:
    """Live documents matching the term, scoped to the viewer's folder subtree.

    Args:
        term: Cleaned search term (see _term).
        user: The signed-in viewer (scope source).

    Returns:
        Up to GROUP_LIMIT hits with label/sublabel for the shell search.
    """
    query = (
        supabase.table("documents")
        .select("id,name,ext,file_type,folder_ref")
        .is_("deleted_at", "null")
    )
    for tok in _tokens(term):
        query = query.ilike("name", f"%{tok}%")
    query = query.order("name", desc=False).limit(GROUP_LIMIT)
    scope = viewer_scope(user)
    if scope is not None:
        folder_ids = load_scope_subtree_ids(supabase, scope)
        if not folder_ids:
            return []
        query = query.in_("folder_ref", folder_ids)
    rows = cast(list[dict], query.execute().data or [])
    out: list[dict] = []
    for row in rows:
        kind = (row.get("ext") or row.get("file_type") or "Document").upper()
        out.append({"id": row.get("id"), "label": row.get("name") or "", "sublabel": kind})
    return out


def _run(term: str, user: dict) -> dict:
    """All three groups for one term (runs in the threadpool)."""
    return {
        "people": _people(term, user),
        "equipment": _equipment(term, user),
        "documents": _documents(term, user),
    }


@router.get("")
async def entity_search(q: str = Query(""), current_user: dict = Depends(get_current_user)):
    """Bounded entity search for the shell search box.

    Returns up to GROUP_LIMIT people, equipment items and documents matching
    `q`, each scoped as its own register scopes them. Terms under two usable
    characters return empty groups (the client does not call with less).
    """
    try:
        term = _term(q)
        if len(term) < 2:
            return {"people": [], "equipment": [], "documents": []}
        return await run_in_threadpool(_run, term, current_user)
    except Exception as e:
        raise server_error(e, "Searching")
