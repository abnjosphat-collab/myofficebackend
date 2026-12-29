# signature_levels.py — the three-level signing chain for leave and overtime
# requests (owner-confirmed 26 Dec 2026):
#
#   Level 1 (Foreman):      winder technicians, foremen and supervisors.
#   Level 2 (Section Head): management and graduate trainees — never the
#                           Engineering Manager — and a foreman may stand in
#                           for this level.
#   Level 3 (HOD):          the Engineering Manager, or anyone in management.
#
# Levels sign strictly in order; the request becomes approved only when
# level 3 signs. Eligibility reads the signer's personnel designation,
# resolved from their account (email match first, then a unique name match
# against the register). Unresolvable or ineligible signers fail closed
# with a 403 naming the level — signing is never silently allowed.
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException

LEVEL_NAMES = {1: "Foreman", 2: "Section Head", 3: "HOD"}
SIG_COLUMNS = tuple(
    f"sig_level_{n}_{part}" for n in (1, 2, 3) for part in ("by", "at", "signature")
)


def _norm(designation: Any) -> str:
    text = str(designation or "").lower()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return " ".join(text.split())


def is_engineering_manager(designation: Any) -> bool:
    return _norm(designation) == "engineering manager"


def is_foreman(designation: Any) -> bool:
    # Chargehands carry the foreman's signing duties (owner, 29 Dec 2026).
    d = _norm(designation)
    return "foreman" in d or "supervisor" in d or "chargehand" in d or "charge hand" in d


def is_winder_technician(designation: Any) -> bool:
    d = _norm(designation)
    return "winder technician" in d or d.startswith("winder tech")


def is_management(designation: Any) -> bool:
    """The management category by designation: any manager title other than
    the Engineering Manager (who is level 3 alone), superintendents and
    section heads."""
    d = _norm(designation)
    if is_engineering_manager(d):
        return False
    return "manager" in d or "superintendent" in d or "section head" in d


def is_graduate_trainee(designation: Any) -> bool:
    return "graduate trainee" in _norm(designation)


def can_sign(level: int, designation: Any) -> bool:
    """Whether this personnel designation may sign `level` (1, 2 or 3)."""
    if is_engineering_manager(designation):
        return level == 3
    if level == 1:
        return is_winder_technician(designation) or is_foreman(designation)
    if level == 2:
        # A foreman may stand in for the section-head level (owner, 26 Dec 2026).
        return is_management(designation) or is_graduate_trainee(designation) or is_foreman(designation)
    if level == 3:
        return is_management(designation)
    return False


def next_level(row: Optional[Dict[str, Any]]) -> Optional[int]:
    """The first unsigned level on a record, or None when all three are signed."""
    if not row:
        return 1
    for n in (1, 2, 3):
        if not row.get(f"sig_level_{n}_by"):
            return n
    return None


def level_fields(level: int, user: Dict[str, Any], signature: Optional[str]) -> Dict[str, Any]:
    """The stamps for one level signing, from the verified session."""
    who = (user or {}).get("name") or (user or {}).get("email") or "system"
    return {
        f"sig_level_{level}_by": who,
        f"sig_level_{level}_at": datetime.now(timezone.utc).isoformat(),
        f"sig_level_{level}_signature": signature,
    }


def resolve_designation(db: Any, user: Dict[str, Any]) -> Optional[str]:
    """The signer's personnel designation, or None when no register row can
    be tied to their account with confidence.

    Email match first (the register carries work emails). Name match is a
    fallback and must be unique: two people with the same name on the
    register means no resolution, never a guess.
    """
    email = str((user or {}).get("email") or "").strip().lower()
    if email:
        try:
            resp = (
                db.table("employees")
                .select("email,designation")
                .ilike("email", email)
                .limit(5)
                .execute()
            )
            for row in (resp.data or []):
                if str(row.get("email") or "").strip().lower() == email and row.get("designation"):
                    return str(row["designation"])
        except Exception:
            pass
    name = " ".join(str((user or {}).get("name") or "").split()).lower()
    if not name:
        return None
    last = name.rsplit(" ", 1)[-1]
    try:
        resp = (
            db.table("employees")
            .select("first_name,last_name,designation")
            .ilike("last_name", last)
            .limit(20)
            .execute()
        )
    except Exception:
        return None
    matches = []
    for row in (resp.data or []):
        full = " ".join(f"{row.get('first_name') or ''} {row.get('last_name') or ''}".split()).lower()
        if full == name and row.get("designation"):
            matches.append(str(row["designation"]))
    return matches[0] if len(matches) == 1 else None


def check_level_eligible(designation: Optional[str], level: int) -> str:
    """The designation itself when it may sign `level`, else a 403 naming
    exactly what is needed. Routers resolve the designation in their own
    namespace (so bulk and single signing share one path), then check here."""
    if not designation:
        raise HTTPException(
            status_code=403,
            detail=(
                "Your account is not linked to a personnel record, so the system cannot confirm "
                f"who may sign the level {level} ({LEVEL_NAMES[level]}) signature. Ask an admin to "
                "link your account to your personnel record (same email or full name)."
            ),
        )
    if not can_sign(level, designation):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Level {level} ({LEVEL_NAMES[level]}) signatures are for "
                + {
                    1: "winder technicians and foremen",
                    2: "management, graduate trainees and foremen standing in (not the Engineering Manager)",
                    3: "the Engineering Manager or management",
                }[level]
                + f'. Your personnel designation is "{designation}".'
            ),
        )
    return designation


def require_level_eligible(db: Any, user: Dict[str, Any], level: int) -> str:
    """Resolve the signer's designation and check it for `level` in one call."""
    return check_level_eligible(resolve_designation(db, user), level)


def check_reject_eligible(db: Any, user: Dict[str, Any]) -> str:
    """Whether this caller may reject a leave/overtime request (owner, 29 Dec 2026):
    designated signers only — foremen and chargehands among them — and never admin or
    super-admin accounts, however senior. Rejecting is an operational decision by the
    signing chain, not an admin override. Returns the designation when eligible."""
    role = str((user or {}).get("role") or "")
    if role in ("super_admin", "admin"):
        raise HTTPException(
            status_code=403,
            detail="Rejecting leave and overtime is for designated foremen and chargehands. Admin accounts cannot reject requests.",
        )
    designation = resolve_designation(db, user)
    if not designation:
        raise HTTPException(
            status_code=403,
            detail=(
                "Your account is not linked to a personnel record, so the system cannot confirm "
                "who may reject this request. Ask an admin to link your account to your personnel "
                "record (same email or full name)."
            ),
        )
    if not any(can_sign(level, designation) for level in (1, 2, 3)):
        raise HTTPException(
            status_code=403,
            detail=(
                "Only designated signers — foremen, chargehands, section heads and management — "
                f'may reject requests. Your personnel designation is "{designation}".'
            ),
        )
    return designation
