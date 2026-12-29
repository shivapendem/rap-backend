from __future__ import annotations

import json
import logging
import math
import asyncio
from datetime import datetime, timezone
from typing import List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel
from sqlalchemy import func, select, cast, Text, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import (
    User,
    Consultant,
    RecruiterConsultant,
    Requirement,
    RequirementConsultantMatch,
    GeneratedResume,
    Application,
)
from auth import get_current_user
from permission_service import RECRUITER_CAN_TARGET_ANY_CONSULTANT

logger = logging.getLogger("phase5")

_VALID_WORK_MODES = {"REMOTE", "HYBRID", "ONSITE", "TRAVEL_REQUIRED"}
_VALID_EMPLOYMENT_TYPES = {"C2C", "W2", "FULLTIME", "FULL_TIME"}
_VALID_REQUIREMENT_STATUSES = getattr(
    Requirement, "VALID_STATUSES",
    {"NEW", "REVIEWING", "SUBMITTED", "INTERVIEWING", "CLOSED", "REJECTED"},
)
_MAX_SEARCH_LENGTH = 200
_MAX_FILTER_LENGTH = 100


_WORK_MODE_TITLE_CASE = {"REMOTE": "Remote", "HYBRID": "Hybrid", "ONSITE": "Onsite", "TRAVEL_REQUIRED": "Hybrid"}


def _status_in(column, status: str):
    """
    Tracker status filter. Accepts one status or several, comma-separated
    ("FAILED,PENDING") for the multi-select Status dropdown. FAILED also
    matches QUEUED (a failed application being replayed), so a replayed row
    stays in the Failed view until the worker sends it.
    """
    vals = {v.strip().upper() for v in (status or "").split(",") if v.strip()}
    if "FAILED" in vals:
        vals.add("QUEUED")
    return column.in_(sorted(vals))


def _require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires role: {list(roles)}",
        )


def _validate_work_mode(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    upper = value.upper()
    if upper not in _VALID_WORK_MODES:
        raise HTTPException(
            status_code=422,
            detail=f"work_mode must be one of {sorted(_VALID_WORK_MODES)}, got '{value}'",
        )
    return upper


def _validate_employment_type(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    upper = value.upper()
    if upper not in _VALID_EMPLOYMENT_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"employment_type must be one of {sorted(_VALID_EMPLOYMENT_TYPES)}, got '{value}'",
        )
    return upper


def _validate_status(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    upper = value.upper()
    if upper not in _VALID_REQUIREMENT_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of {sorted(_VALID_REQUIREMENT_STATUSES)}, got '{value}'",
        )
    return upper


def _validate_search_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > _MAX_SEARCH_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"search must be at most {_MAX_SEARCH_LENGTH} characters",
        )
    return stripped


def _validate_filter_text(value: Optional[str], field_name: str) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > _MAX_FILTER_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be at most {_MAX_FILTER_LENGTH} characters",
        )
    return stripped


async def _validate_consultant_id_exists(db: AsyncSession, consultant_id: int) -> Consultant:
    if consultant_id <= 0:
        raise HTTPException(status_code=422, detail="consultant_id must be a positive integer")
    result = await db.execute(select(Consultant).where(Consultant.id == consultant_id))
    consultant = result.scalars().first()
    if not consultant:
        raise HTTPException(status_code=404, detail=f"Consultant {consultant_id} not found")
    return consultant


async def _validate_requirement_id_exists(db: AsyncSession, requirement_id: int) -> Requirement:
    if requirement_id <= 0:
        raise HTTPException(status_code=422, detail="requirement_id must be a positive integer")
    result = await db.execute(select(Requirement).where(Requirement.id == requirement_id))
    requirement = result.scalars().first()
    if not requirement:
        raise HTTPException(status_code=404, detail=f"Requirement {requirement_id} not found")
    return requirement


def _validate_vendor_email(value: Optional[str]) -> bool:
    """Returns True if vendor_email looks like a usable email address."""
    if not value or "@" not in value or len(value) > 320:
        return False
    local, _, domain = value.rpartition("@")
    return bool(local) and bool(domain) and "." in domain


def _work_mode_for_consultant(value: Optional[str]) -> str:
    """consultant.ts expects upper-case REMOTE|HYBRID|ONSITE."""
    if not value:
        return "REMOTE"
    upper = value.upper()
    return upper if upper in ("REMOTE", "HYBRID", "ONSITE") else "REMOTE"


def _work_mode_for_recruiter(value: Optional[str]) -> str:
    """recruiter.types.ts expects title-case Remote|Hybrid|Onsite."""
    if not value:
        return "Remote"
    return _WORK_MODE_TITLE_CASE.get(value.upper(), "Remote")


def _employment_types_for_consultant(values: Optional[List[str]]) -> List[str]:
    """consultant.ts EmploymentType: FULL_TIME | PART_TIME | CONTRACT | C2C | W2."""
    if not values:
        return []
    mapping = {"FULLTIME": "FULL_TIME", "FULL_TIME": "FULL_TIME", "C2C": "C2C", "W2": "W2"}
    return [mapping.get(v.upper(), v.upper()) for v in values]


def _employment_types_for_recruiter(values: Optional[List[str]]) -> List[str]:
    """recruiter.types.ts EmploymentType: C2C | W2 | CONTRACT | FULL TIME | PART TIME."""
    if not values:
        return []
    mapping = {"FULLTIME": "FULL TIME", "FULL_TIME": "FULL TIME", "C2C": "C2C", "W2": "W2"}
    return [mapping.get(v.upper(), v.upper()) for v in values]


def _match_status_to_consultant_requirement_status(match_status: Optional[str], resume_status: Optional[str] = None) -> str:
    """
    consultant.ts RequirementStatus: MATCHED | RESUME_READY | APPLIED | NEEDS_REVIEW.
    (Near Miss removed entirely — a soft/borderline role match is now
    rejected at validate_match()'s gate itself, so it never becomes a
    MATCHING row at all.)

    `status` (MATCHING/APPLIED/REJECTED/NOT_ELIGIBLE) and `resume_status`
    (None/RESUME_GENERATED/READY_TO_APPLY) are independent columns now —
    resume_status only matters while status is still MATCHING; once
    APPLIED, `status` alone decides the badge.
    """
    if match_status == "APPLIED":
        return "APPLIED"
    if match_status == "REJECTED":
        return "NEEDS_REVIEW"
    if match_status == "MATCHING" and resume_status in ("RESUME_GENERATED", "READY_TO_APPLY"):
        return "RESUME_READY"
    return "MATCHED"


def _match_status_to_recruiter_requirement_status(
    match_status: Optional[str], requirement_status: str, resume_status: Optional[str] = None
) -> str:
    """recruiter.types.ts RequirementStatus: New | Matched | Resume Ready | Applied | Rejected."""
    if match_status is None:
        return "New" if requirement_status == "NEW" else "Matched"
    if match_status == "APPLIED":
        return "Applied"
    if match_status == "REJECTED":
        return "Rejected"
    if match_status == "MATCHING" and resume_status in ("RESUME_GENERATED", "READY_TO_APPLY"):
        return "Resume Ready"
    return "Matched"


def _parse_vendor_contact(raw: Optional[str]) -> dict:
    """
    requirements.vendor_contact is stored as free text (e.g. a name, or
    'Jane Doe <jane@vendor.com> 555-1234'). recruiter.types.ts expects a
    structured {name, email, phone} object. Best-effort parse; unknown
    parts default to empty string rather than inventing data.
    """
    if not raw:
        return {"name": "", "email": "", "phone": ""}
    email = ""
    if "<" in raw and ">" in raw:
        email = raw.split("<", 1)[1].split(">", 1)[0].strip()
        name = raw.split("<", 1)[0].strip()
    elif "@" in raw:
        # raw might just be an email, or "email phone"
        parts = raw.split()
        email = next((p for p in parts if "@" in p), "")
        name = ""
    else:
        name = raw.strip()
    phone = ""
    for token in raw.replace(",", " ").split():
        digits = "".join(c for c in token if c.isdigit())
        if len(digits) >= 7:
            phone = token
            break
    return {"name": name, "email": email, "phone": phone}


async def _get_consultant_for_user(db: AsyncSession, user: User) -> Consultant:
    result = await db.execute(select(Consultant).where(Consultant.user_id == user.id))
    consultant = result.scalars().first()
    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant profile not found for this user")
    return consultant


async def _check_apply_eligibility(
    db: AsyncSession,
    user: User,
    requirement: Requirement,
    selected_consultant_id: Optional[int] = None,
    *,
    preloaded_consultant: Optional[Consultant] = None,
    preloaded_match: Optional[RequirementConsultantMatch] = "_unset",
    preloaded_has_sent_application: Optional[bool] = None,
    preloaded_profile: Optional[tuple] = None,
) -> tuple[bool, str]:
    """
    Phase 5 spec — 6 eligibility checks for Apply button visibility.
    Returns (can_apply: bool, reason: str)

    PERFORMANCE: callers iterating many rows (dashboards) should pass
    preloaded_consultant / preloaded_match / preloaded_has_sent_application
    so this function does zero additional queries per row. Single-row callers
    (the apply endpoint itself) can omit them and it falls back to querying,
    matching the original per-call behaviour for that single check.
    """
    if preloaded_consultant is not None:
        consultant = preloaded_consultant
    elif user.role == "CONSULTANT":
        consultant = await _get_consultant_for_user(db, user)
    elif user.role in ("RECRUITER", "ADMIN"):
        if selected_consultant_id is None:
            return False, "Select a consultant first"
        if user.role == "RECRUITER":
            rc = (await db.execute(
                select(RecruiterConsultant).where(
                    RecruiterConsultant.recruiter_id == user.id,
                    RecruiterConsultant.consultant_id == selected_consultant_id,
                    RecruiterConsultant.is_active == True,
                )
            )).scalars().first()
            if not rc:
                return False, "Consultant is not assigned to this recruiter"
        result = await db.execute(select(Consultant).where(Consultant.id == selected_consultant_id))
        consultant = result.scalars().first()
        if not consultant:
            return False, "Consultant not found"
    else:
        return False, "Invalid role"

    # Check 1: Requirement assigned to consultant
    if preloaded_match != "_unset":
        match = preloaded_match
    else:
        match = (await db.execute(
            select(RequirementConsultantMatch).where(
                RequirementConsultantMatch.requirement_id == requirement.id,
                RequirementConsultantMatch.consultant_id == consultant.id,
            )
        )).scalars().first()
    if not match:
        return False, "Requirement is not assigned to this consultant"

    from permission_service import application_closed_message, is_open_for_application
    if not is_open_for_application(match.created_at):
        return False, application_closed_message(match.created_at)

    # Check 2: Not already applied
    if preloaded_has_sent_application is not None:
        already_applied = preloaded_has_sent_application
    else:
        existing_app = (await db.execute(
            select(Application).where(
                Application.requirement_id == requirement.id,
                Application.consultant_id == consultant.id,
                Application.status == "SENT",
            )
        )).scalars().first()
        already_applied = existing_app is not None
    if already_applied:
        return False, "Already applied"

    # Check 3: Vendor email exists and is well-formed
    if not _validate_vendor_email(requirement.vendor_email):
        return False, "Vendor email is missing or invalid"

    # Check 4: Gmail connected
    if not consultant.gmail_connected:
        return False, "Consultant Gmail is not connected"

    # Check 5: Base resume uploaded
    if not consultant.base_resume_file_path:
        return False, "Base resume is missing"

    # Check 6: Profile 100% complete (applications are blocked below that)
    try:
        from phase3 import consultant_profile_completeness, PROFILE_COMPLETE_MIN_PCT
        _pct, _missing = preloaded_profile if preloaded_profile is not None else await consultant_profile_completeness(db, consultant)
        if _pct < PROFILE_COMPLETE_MIN_PCT:
            return False, f"Profile is {_pct}% complete (missing: {', '.join(_missing)})"
    except Exception:
        pass  # never block on a failed check; the send endpoints enforce it too

    return True, "Allowed"


def _coerce_skills_list(value) -> list:
    """
    parsed_fields['skills'] should be a List[str] (see parser.py's
    extract_skills), but requirements parsed before that fix — or any
    future bad data — may still have it stored as a raw comma-separated
    string. RecruiterParsedFieldsDTO.skills is strictly List[str], and a
    single bad row fails Pydantic response validation for the ENTIRE
    /api/recruiter/requirements list (not just that row), so this
    normalizes defensively rather than trusting what's in the DB.
    """
    if isinstance(value, list):
        return [str(v) for v in value if v]
    if isinstance(value, str) and value.strip():
        return [s.strip() for s in value.split(",") if s.strip()]
    return []


_ws_connections: dict[WebSocket, dict] = {}


def _ws_can_receive(meta: dict, event_type: str, payload: dict) -> bool:
    role = meta.get("role")
    if role == "ADMIN":
        return True
    target_cid = payload.get("consultant_id") if isinstance(payload, dict) else None
    # BE-10: events carry the id as text, connections hold numbers.
    if target_cid is not None:
        try:
            target_cid = int(target_cid)
        except (TypeError, ValueError):
            return False
    if role == "RECRUITER":
        if target_cid is not None:
            return target_cid in meta.get("assigned_consultant_ids", set())
        return event_type in ("new_requirement", "requirement_assigned")
    if role == "CONSULTANT":
        own_cid = meta.get("consultant_id")
        return own_cid is not None and target_cid == own_cid
    return False


async def _broadcast_event(event_type: str, payload: dict):
    """
    Broadcast event to authorized connected WebSocket clients scoped by role/ownership.
    """
    message = json.dumps({
        "event": event_type,
        "payload": payload,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    dead = []
    for ws, meta in list(_ws_connections.items()):
        if not _ws_can_receive(meta, event_type, payload):
            continue
        try:
            await ws.send_text(message)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _ws_connections.pop(ws, None)


__all__ = ['_VALID_WORK_MODES', '_VALID_EMPLOYMENT_TYPES', '_VALID_REQUIREMENT_STATUSES', '_MAX_SEARCH_LENGTH', '_MAX_FILTER_LENGTH', '_WORK_MODE_TITLE_CASE', '_status_in', '_require_role', '_validate_work_mode', '_validate_employment_type', '_validate_status', '_validate_search_text', '_validate_filter_text', '_validate_consultant_id_exists', '_validate_requirement_id_exists', '_validate_vendor_email', '_work_mode_for_consultant', '_work_mode_for_recruiter', '_employment_types_for_consultant', '_employment_types_for_recruiter', '_match_status_to_consultant_requirement_status', '_match_status_to_recruiter_requirement_status', '_parse_vendor_contact', '_get_consultant_for_user', '_check_apply_eligibility', '_coerce_skills_list', '_ws_connections', '_ws_can_receive', '_broadcast_event']