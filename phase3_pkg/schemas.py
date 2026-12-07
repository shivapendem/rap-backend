from __future__ import annotations

import asyncio
import io
import logging
import math
import re
import secrets
import string
import uuid
from collections import OrderedDict as _OrderedDict
from datetime import datetime, date
from pathlib import Path
from typing import List, Optional, Dict, Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status, BackgroundTasks
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from database import get_db, DATABASE_URL
from experience_order import (
    renumber_experiences_chronologically,
    sort_experiences_chronologically,
)
from models import (
    User,
    Consultant,
    RecruiterConsultant,
    ConsultantExperience,
    Application,
    Resume,
)
from auth import get_current_user
from s3_service import upload_file_to_s3
from contact_format import phone_for_storage, linkedin_for_storage
from list_normalize import dedupe_csv, dedupe_list

logger = logging.getLogger("phase3")

PREFERRED_LOCATION_OPTIONS = ("Onsite", "Hybrid", "Remote")

_LOCATION_ALIASES = {
    "onsite": "Onsite", "on-site": "Onsite", "on site": "Onsite",
    "office": "Onsite", "in office": "Onsite", "in-office": "Onsite",
    "hybrid": "Hybrid",
    "remote": "Remote", "wfh": "Remote", "work from home": "Remote",
}
_LOCATION_ALL = {"all", "any", "both", "flexible", "open", "anywhere"}


# FIX: real production data (see the one-time cleanup output) included
# full sentences like "Willing to go Onsite at Houston, TX, USA" and
# "Atlanta, GA ( Remote )" — the exact-token match above (requiring the
# WHOLE token to equal "onsite"/"remote"/etc.) missed these entirely and
# silently cleared them. Search each token for the KEYWORD anywhere in it
# (word-boundary, so "onsite" inside "consite" wouldn't false-match) as a
# second pass.
# CHANGE (typed places): a token with NO work-mode word at all ("Dallas TX",
# "Austin", "New Jersey") is now KEPT as a preferred place instead of being
# cleared — that's what the new type-and-Enter box saves. score_location()
# in phase4.py / rap_python_cron matching_engine.py matches those places
# against requirement.location.
_RE_HYBRID = re.compile(r"\bhybrid\b")
_RE_ONSITE = re.compile(r"\bon[\s-]?site\b|\bin[\s-]?office\b")
_RE_REMOTE = re.compile(r"\bremote\b|\bwfh\b|\bwork\s*from\s*home\b")
_RE_ANYWHERE = re.compile(r"\bany\s*-?\s*(?:wher?e|ware)\b")  # "any where"/"anywhere"/"any ware" typos


PREFERRED_PLACE_MAX_COUNT = 20
PREFERRED_PLACE_MAX_LENGTH = 60


def _is_mode_word(key: str) -> bool:
    return key in _LOCATION_ALL or key in _LOCATION_ALIASES


def parse_preferred_locations(value) -> tuple[list, list]:
    """Split a stored/submitted value into (work_modes, places).

    work_modes: subset of PREFERRED_LOCATION_OPTIONS, canonical order.
    places:     free-text places in the order given, de-duplicated
                case-insensitively, max PREFERRED_PLACE_MAX_COUNT.
    """
    if value is None:
        return [], []
    if isinstance(value, (list, tuple, set)):
        tokens = [str(v) for v in value]
    else:
        # "/" is NOT a top-level separator any more — "Dallas/Fort Worth"
        # is one place. Legacy "Remote/Hybrid" is handled per token below.
        tokens = re.split(r"[,;|]+", str(value))
    picked = set()
    places = []
    seen_places = set()
    for t in tokens:
        key = " ".join(t.strip().lower().split())
        if not key:
            continue
        if key in _LOCATION_ALL:
            picked.update(PREFERRED_LOCATION_OPTIONS)
            continue
        canon = _LOCATION_ALIASES.get(key)
        if canon:
            picked.add(canon)
            continue
        # Legacy "Remote/Hybrid", "onsite / remote": only when EVERY slash
        # part is a work-mode word.
        parts = [p.strip() for p in key.split("/") if p.strip()]
        if len(parts) > 1 and all(_is_mode_word(p) for p in parts):
            for p in parts:
                if p in _LOCATION_ALL:
                    picked.update(PREFERRED_LOCATION_OPTIONS)
                else:
                    picked.add(_LOCATION_ALIASES[p])
            continue
        # Second pass: the token wasn't an exact match (e.g. it's a full
        # legacy sentence) — look for a recognizable keyword inside it.
        found_mode = False
        if _RE_ANYWHERE.search(key):
            picked.update(PREFERRED_LOCATION_OPTIONS)
            found_mode = True
        else:
            if _RE_HYBRID.search(key):
                picked.add("Hybrid")
                found_mode = True
            if _RE_ONSITE.search(key):
                picked.add("Onsite")
                found_mode = True
            if _RE_REMOTE.search(key):
                picked.add("Remote")
                found_mode = True
        if found_mode:
            continue
        # No work-mode word at all -> a typed place ("Dallas TX").
        place = " ".join(t.split())[:PREFERRED_PLACE_MAX_LENGTH].strip()
        if place and place.lower() not in seen_places and len(places) < PREFERRED_PLACE_MAX_COUNT:
            seen_places.add(place.lower())
            places.append(place)
    modes = [o for o in PREFERRED_LOCATION_OPTIONS if o in picked]
    return modes, places


def normalize_preferred_locations(value) -> str:
    """Return canonical "Onsite,Remote,Dallas TX"-style string, or "" if nothing valid."""
    modes, places = parse_preferred_locations(value)
    return ",".join(modes + places)


PREFERRED_LOCATION_REQUIRED_MSG = "Select a work mode (Onsite, Hybrid, Remote) or add at least one preferred location"


def normalize_preferred_locations_or_none(value):
    """Read-side helper: canonical string, or None when nothing valid is stored."""
    return normalize_preferred_locations(value) or None


_PROFILE_REQUIRED_FIELDS = (
    "fullName", "location", "phone", "linkedInUrl", "primarySkills", "workAuth",
    "employmentTypes", "preferredRoles", "preferredLocations",
    "totalExperienceYears", "title", "education",
)
_VALID_WORK_AUTHS = {"F1", "STEM OPT", "H1B", "H4 EAD", "USC", "GC", "GC EAD", "L1", "TN", "U Visa"}



_ADMIN_WORK_AUTHS = {"F1", "STEM OPT", "H1B", "H4 EAD", "USC", "GC", "GC EAD", "L1", "TN", "U Visa"}
_ADMIN_EMPLOYMENT_PREFS = {"C2C", "W2", "1099", "FULL_TIME", "CONTRACT"}



class EducationEntryRequest(BaseModel):
    # BUG FIX: every field here was Optional with no validation, and
    # ProfileUpdateRequest.education defaulted to [] with no min_length —
    # matching the frontend's schema gap (see ProfileFormSchema.education
    # in schemas/index.ts), so an empty education list, or an entry with
    # blank degree/institution/year, always saved successfully with no
    # server-side check at all, independent of whatever the UI did or
    # didn't enforce.
    degree: str = Field(..., min_length=1)
    institution: str = Field(..., min_length=1)
    year: str = Field(..., min_length=1)
    details: Optional[str] = None


class EducationEntryResponse(BaseModel):
    """BUG FIX (GET /api/consultants 500 — 'education.1.institution:
    String should have at least 1 character'): ProfileResponse.education
    used to be typed List[EducationEntryRequest] — reusing the STRICT
    request-validation class (min_length=1 on every field, meant to
    reject an incomplete save from the consultant's own profile form) as
    the response schema too. Real stored data doesn't carry that
    guarantee — e.g. an education row added through the admin editor
    with institution left blank — so building the response for any
    consultant with one such row threw a validation error and 500'd the
    ENTIRE list endpoint, not just that consultant. Response serialization
    should describe what the data actually is, not what a future write
    must satisfy; those are different concerns even though the shape
    looks identical. Every field optional here, matching
    phase_users_schema.py's EducationEntryDTO (the admin-side equivalent
    response schema, which never had this problem for the same reason).
    """
    degree: Optional[str] = None
    institution: Optional[str] = None
    year: Optional[str] = None
    details: Optional[str] = None


class ProfileUpdateRequest(BaseModel):
    fullName: str = Field(..., min_length=1, max_length=200)
    # BUG FIX ("saving profile with empty Location/Phone/LinkedIn URL/
    # Preferred Roles/Preferred Locations/Total Experience"): every one of
    # these fields shows the required red asterisk in ProfileForm.tsx and
    # already renders its own errors.<field> message correctly, but each
    # was Optional here with no server-side validation at all — matching
    # the same schema gap fixed on the frontend side (see
    # ProfileFormSchema in schemas/index.ts) for phone, linkedInUrl,
    # preferredRoles, preferredLocations, and totalExperienceYears, all of
    # which had a `.or(z.literal(""))` (or equivalent) escape hatch there.
    location: str = Field(..., min_length=2, max_length=100)
    phone: str = Field(..., pattern=r"^\+?[\d\s\-().]{7,20}$")
    # (education itself is declared further down in this class — see
    # the min_length=1 added there, paired with EducationEntryRequest's
    # own per-field requirements above.)
    linkedInUrl: str = Field(..., min_length=1)
    # BUG FIX ("saving profile with zero Primary/Secondary Skills, or with
    # no Work Authorisation selected"): both skill sections show a
    # required asterisk in SkillTagInput.tsx ("Primary Skills *" /
    # "Secondary Skills *"), and Work Authorisation shows one in
    # WorkAuthSelect.tsx — but neither component uses react-hook-form or
    # any Zod schema at all (they call updateMutation.mutate(...) with a
    # raw object directly), so the SkillsSchema/WorkAuthFormSchema exports
    # in schemas/index.ts were never actually wired to either of them —
    # dead code, not real enforcement. Unlike
    # EmploymentTypeCheckboxGroup.tsx (which already self-guards with
    # `if (updated.length === 0) return;` before ever calling mutate),
    # SkillTagInput.tsx's removeSkill had no equivalent guard, and every
    # OTHER component's auto-save (ProfileForm, WorkAuthSelect,
    # EmploymentTypeCheckboxGroup) passes primarySkills/
    # workAuth straight through from the current profile prop unchanged
    # — so a brand-new consultant who never touches Skills or Work
    # Authorisation at all could still "successfully" save every other
    # section indefinitely while silently carrying forward empty
    # skills / a null work auth, with the UI's required asterisks never
    # actually being enforced by anything.
    primarySkills: List[str] = Field(..., min_length=1)
    workAuth: str = Field(...)
    # BUG FIX: default=["C2C"] was itself an now-invalid legacy value once
    # the allowed set below was narrowed to FULL_TIME/CONTRACT — required
    # here with no default, matching the pattern used for the other
    # fields that were made required earlier (title, education, etc.).
    employmentTypes: List[str] = Field(..., min_length=1)
    preferredRoles: str = Field(..., min_length=1, max_length=200)
    # max_length raised from 40: the value now also holds typed places
    # ("Remote,Dallas TX,Austin", up to 20 places x 60 chars).
    preferredLocations: str = Field(..., min_length=1, max_length=1500)
    totalExperienceYears: float = Field(..., ge=0, le=60)
    # BUG FIX: these three were never collectable anywhere — the
    # "Profile incomplete" check (resume_validation.py) has always
    # required them, but there was no form field, no request field, and
    # (for title/summary/education) no storage column at all. Stored in
    # User.resume_info (see update_own_profile below) rather than new
    # Consultant columns, to avoid a migration.
    # BUG FIX ("saving profile with empty Target Title/Role"): title was
    # Optional with no validation, matching the frontend's schema gap
    # (see ProfileFormSchema.title in schemas/index.ts) — an empty string
    # always saved successfully with no server-side check, independent of
    # the UI's required asterisk.
    title: str = Field(..., min_length=2, max_length=150)
    summary: Optional[str] = None
    education: List[EducationEntryRequest] = Field(..., min_length=1)
    resumeRichText: Optional[str] = None
    # BUG FIX ("switching quickly between Work Auth options sometimes
    # ends up on the wrong one"): client-generated, strictly increasing
    # write sequence (Date.now() at click time) — see
    # Consultant.last_profile_write_seq in models.py for why this exists.
    # Optional so any caller that doesn't send it just skips the
    # staleness check (old behavior).
    clientWriteSeq: Optional[int] = None

    # BUG FIX: workAuth is now required (str, not Optional[str], above) —
    # this validator's `v is not None` branch is unreachable now, since
    # Pydantic rejects a missing/None value before this ever runs, but the
    # membership check itself still matters (a required field isn't
    # automatically a valid enum member).
    @field_validator("workAuth")
    @classmethod
    def validate_work_auth(cls, v):
        # BUG FIX: these exact strings (once normalized) must line up with
        # phase4.py's WORK_AUTH_BATCH_1/2/3 sets — get_batch() only strips
        # spaces and hyphens before comparing, so an underscore-separated
        # value here would silently fail to match any batch and get every
        # consultant wrongly rejected at Stage 2 of validate_match().
        valid = {"F1", "STEM OPT", "H1B", "H4 EAD", "USC", "GC", "GC EAD", "L1", "TN", "U Visa"}
        if v not in valid:
            raise ValueError(f"workAuth must be one of {', '.join(sorted(valid))}")
        return v

    # BUG FIX: linkedInUrl is now required (min_length=1 above), but the
    # frontend's additional check that it's actually a LinkedIn link
    # (ProfileFormSchema's .refine(val.includes("linkedin.com"))) had no
    # backend equivalent — any non-empty string, LinkedIn or not, saved
    # successfully via a direct API call.
    @field_validator("linkedInUrl")
    @classmethod
    def validate_linkedin_url(cls, v):
        # CHANGE: accept "www.linkedin.com/in/x" / "linkedin.com/in/x"
        # (no http(s)://) and store every valid LinkedIn URL as
        # "https://...". Anything else falls through to the existing
        # checks below, unchanged.
        normalized = linkedin_for_storage(v)
        if normalized != v:
            return normalized
        if not re.match(r"^https?://", v):
            raise ValueError("linkedInUrl must be a valid URL")
        if "linkedin.com" not in v:
            raise ValueError("linkedInUrl must be a LinkedIn URL")
        return normalized

    # CHANGE: store a valid US number as "+1 (469) 392-4030". The Field
    # pattern above still decides what is accepted (runs first, unchanged).
    @field_validator("phone")
    @classmethod
    def format_phone(cls, v):
        return phone_for_storage(v)

    # BUG FIX ("selecting Contract and hard-refreshing unselects it", then
    # "every save fails with Invalid employmentTypes: ['C2C']"): narrowing
    # the allowed set to just FULL_TIME/CONTRACT fixed Contract itself,
    # but exposed a second bug — any consultant created via
    # admin_create_consultant (whose own AdminConsultantCreateRequest
    # still allows C2C/W2/1099/FULL_TIME/CONTRACT) already has one of
    # those legacy values stored. Every other component on this page
    # (ProfileForm, SkillTagInput, WorkAuthSelect,
    # EmploymentTypeCheckboxGroup) re-sends the CURRENT employmentTypes
    # array untouched alongside whatever field it's actually changing —
    # so a hard reject here blocked every save on the entire page for
    # that consultant, not just the Employment Type toggle. Filtering out
    # unrecognized legacy values instead lets those other saves succeed
    # normally and self-heals the stale data the next time employmentTypes
    # itself is genuinely touched; only raise if nothing valid survives
    # the filter, since it's still a required field.
    #
    # BUG FIX ("Failed to save — changes rolled back" on ANY profile edit
    # for consultants with only legacy employmentTypes): rejecting here
    # whenever nothing survives the filter looked right in isolation, but
    # this validator has no DB access — it can't tell "the person just
    # cleared Employment Type" from "ProfileForm/WorkAuthSelect/
    # SkillTagInput re-sent the CURRENT value unchanged, and that value
    # happens to be legacy-only (C2C/W2/1099 — still allowed by
    # AdminConsultantCreateRequest, so plenty of existing consultants have
    # exactly this)." The latter is the common case, and raising blocked
    # every save on the page for those consultants, not just Employment
    # Type. Just filter here; whether an empty result should overwrite
    # the stored value is decided in the endpoint, which has the existing
    # row and CAN tell the difference (see _resolve_employment_types).
    @field_validator("employmentTypes")
    @classmethod
    def validate_employment_types(cls, v):
        # W2 and 1099 added alongside FULL_TIME/CONTRACT (CONTRACT is shown
        # as "Contract" in the UI) -- see CONSULTANT_EMPLOYMENT_PREF_GROUPS in
        # phase4.py for how each value is matched against requirements.
        allowed = {"FULL_TIME", "CONTRACT", "W2", "1099"}
        return list(dict.fromkeys(t for t in v if t in allowed))

    # Collapse case-insensitive duplicate skills / roles (quietly).
    @field_validator("primarySkills")
    @classmethod
    def _dedupe_primary_skills(cls, v):
        return dedupe_list(v)

    @field_validator("preferredRoles")
    @classmethod
    def _dedupe_preferred_roles(cls, v):
        return dedupe_csv(v)

    @field_validator("preferredLocations")
    @classmethod
    def validate_preferred_locations(cls, v):
        # Comma-separated: work modes (Onsite/Hybrid/Remote) + typed places
        # (e.g. "Remote,Dallas TX") — at least one mode OR place required.
        # "All" is no longer offered: pick the ones actually wanted.
        # FIX: normalize legacy/variant spellings ("All", "on-site",
        # "Remote/Hybrid") instead of rejecting them — see normalize_preferred_locations.
        normalized = normalize_preferred_locations(v)
        if not normalized:
            raise ValueError(PREFERRED_LOCATION_REQUIRED_MSG)
        return normalized


class _ProfilePartialBase(BaseModel):
    fullName: Optional[str] = Field(None, min_length=1, max_length=200)
    location: Optional[str] = Field(None, min_length=2, max_length=100)
    phone: Optional[str] = Field(None, pattern=r"^\+?[\d\s\-().]{7,20}$")
    linkedInUrl: Optional[str] = None
    primarySkills: Optional[List[str]] = None
    workAuth: Optional[str] = None
    employmentTypes: Optional[List[str]] = None
    preferredRoles: Optional[str] = Field(None, min_length=1, max_length=200)
    preferredLocations: Optional[str] = None
    totalExperienceYears: Optional[float] = Field(None, ge=0, le=60)
    education: Optional[List[EducationEntryRequest]] = None
    resumeRichText: Optional[str] = None

    @field_validator(*[f for f in _PROFILE_REQUIRED_FIELDS if f != "title"])
    @classmethod
    def _required_not_null(cls, v, info):
        if v is None:
            raise ValueError(f"{info.field_name} is required and cannot be cleared")
        return v

    @field_validator("workAuth")
    @classmethod
    def validate_work_auth(cls, v):
        if v is not None and v not in _VALID_WORK_AUTHS:
            raise ValueError(f"workAuth must be one of {', '.join(sorted(_VALID_WORK_AUTHS))}")
        return v

    @field_validator("linkedInUrl")
    @classmethod
    def validate_linkedin_url(cls, v):
        if v is None:
            return v
        # CHANGE: same as ProfileUpdateRequest -- accept www./no-scheme
        # LinkedIn URLs and store them as "https://..."; anything else
        # goes through the existing checks, unchanged.
        normalized = linkedin_for_storage(v)
        if normalized != v:
            return normalized
        if not re.match(r"^https?://", v):
            raise ValueError("linkedInUrl must be a valid URL")
        if "linkedin.com" not in v:
            raise ValueError("linkedInUrl must be a LinkedIn URL")
        return normalized

    # CHANGE: store a valid US number as "+1 (469) 392-4030" (the Field
    # pattern above still decides what is accepted).
    @field_validator("phone")
    @classmethod
    def format_phone(cls, v):
        return phone_for_storage(v)

    @field_validator("primarySkills")
    @classmethod
    def validate_primary_skills(cls, v):
        if v is None:
            return v
        cleaned = [s.strip() for s in v if s and s.strip()]
        if not cleaned:
            raise ValueError("Add at least one skill")
        return dedupe_list(cleaned)

    @field_validator("preferredRoles")
    @classmethod
    def _dedupe_preferred_roles(cls, v):
        return dedupe_csv(v)

    @field_validator("employmentTypes")
    @classmethod
    def validate_employment_types(cls, v):
        if v is None:
            return v
        allowed = {"FULL_TIME", "CONTRACT", "W2", "1099"}
        return list(dict.fromkeys(t for t in v if t in allowed))

    @field_validator("preferredLocations")
    @classmethod
    def validate_preferred_locations(cls, v):
        if v is None:
            return v
        normalized = normalize_preferred_locations(v)
        if not normalized:
            raise ValueError(PREFERRED_LOCATION_REQUIRED_MSG)
        return normalized

    @field_validator("education")
    @classmethod
    def validate_education(cls, v):
        if v is not None and len(v) == 0:
            raise ValueError("Add at least one education entry")
        return v


class AdminConsultantUpdateRequest(_ProfilePartialBase):
    pass


class ProfilePatchRequest(_ProfilePartialBase):
    title: Optional[str] = Field(None, min_length=2, max_length=150)
    summary: Optional[str] = None
    clientWriteSeq: Optional[int] = None

    @field_validator("title")
    @classmethod
    def _title_not_null(cls, v):
        if v is None:
            raise ValueError("title is required and cannot be cleared")
        return v


class ProfileResponse(BaseModel):
    model_config = {"from_attributes": True}
    id: str
    fullName: Optional[str] = None
    email: Optional[str] = None
    location: Optional[str] = None
    phone: Optional[str] = None
    linkedInUrl: Optional[str] = None
    primarySkills: List[str] = []
    workAuth: Optional[str] = None
    employmentTypes: List[str] = []
    resume: Optional[dict] = None
    experienceCount: int = 0
    gmailConnected: bool = False
    baseResumeUploaded: bool = False
    atsScore: float = 0.0
    status: str = "ACTIVE"
    preferredRoles: Optional[str] = None
    preferredLocations: Optional[str] = None
    totalExperienceYears: Optional[float] = None
    resume_info: Optional[dict] = None
    availabilityStatus: Optional[str] = None
    createdAt: Optional[str] = None
    # BUG FIX: previously missing — recruiter roster grid (ConsultantCard)
    # and the recruiter/admin detail views hardcoded these to 0 on the
    # frontend because this endpoint never returned them. Now computed for
    # real in _consultant_to_profile_response below.
    profileCompleteness: int = 0
    activeApplicationsCount: int = 0
    # BUG FIX: read back from User.resume_info — see ProfileUpdateRequest.
    title: Optional[str] = None
    summary: Optional[str] = None
    education: List[EducationEntryResponse] = []
    resumeRichText: Optional[str] = None
    # Linked login (User) id — lets the recruiter detail page load this
    # consultant's Work experience via GET /api/consultant/experience?user_id=.
    userId: Optional[int] = None


class AdminConsultantCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    work_auth: str
    employment_prefs: List[str] = Field(..., min_length=1)
    primary_skills: str = ""
    recruiter_id: Optional[str] = None
    phone: Optional[str] = Field(None, max_length=30)
    current_location: Optional[str] = None
    preferred_locations: Optional[str] = None
    availability_status: Optional[str] = None
    total_experience_years: Optional[float] = Field(None, ge=0, le=60)
    preferred_roles: Optional[str] = None
    resume_info: Optional[dict] = None
    resume_rich_text: Optional[str] = None
    linkedin_url: Optional[str] = None
    education: List[EducationEntryRequest] = []

    # Collapse case-insensitive duplicate skills / roles (quietly).
    @field_validator("primary_skills", "preferred_roles")
    @classmethod
    def _dedupe_csv_fields(cls, v):
        return dedupe_csv(v)

    # FIX (missed in the first pass): this create-path validator had no
    # normalization at all, unlike every other place preferred_locations is
    # saved (ProfileUpdateRequest, AdminConsultantUpdateRequest,
    # UpdateConsultantRequestDTO) -- a consultant created here with a legacy
    # value ("All", "on-site", "Remote/Hybrid") would disagree with their own
    # profile screen the moment they first logged in and saved anything.
    @field_validator("preferred_locations")
    @classmethod
    def validate_preferred_locations(cls, v):
        if v is None or not v.strip():
            return v
        normalized = normalize_preferred_locations(v)
        if not normalized:
            raise ValueError(PREFERRED_LOCATION_REQUIRED_MSG)
        return normalized

    @field_validator("email")
    @classmethod
    def normalise_email(cls, v):
        return v.lower().strip()

    # CHANGE: store a valid US number as "+1 (469) 392-4030" and a valid
    # LinkedIn URL (www./no-scheme accepted) as "https://...". Any other
    # value is saved exactly as before -- no new rejections on this path.
    @field_validator("phone")
    @classmethod
    def format_phone(cls, v):
        return phone_for_storage(v)

    @field_validator("linkedin_url")
    @classmethod
    def format_linkedin_url(cls, v):
        return linkedin_for_storage(v)

    @field_validator("work_auth")
    @classmethod
    def validate_work_auth(cls, v):
        if v not in _ADMIN_WORK_AUTHS:
            raise ValueError(f"work_auth must be one of {sorted(_ADMIN_WORK_AUTHS)}")
        return v

    @field_validator("employment_prefs")
    @classmethod
    def validate_employment_prefs(cls, v):
        invalid = [t for t in v if t not in _ADMIN_EMPLOYMENT_PREFS]
        if invalid:
            raise ValueError(f"Invalid employment_prefs: {invalid}")
        return list(dict.fromkeys(v))


class CreateConsultantResponse(BaseModel):
    """Matches frontend CreateConsultantResponseDTO — the drawer reads
    result.message and result.temp_password directly."""
    message: str
    temp_password: str
    consultant_id: str
    name: str
    email: str


class ConsultantListResponse(BaseModel):
    data: List[ProfileResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class ResumeUploadResponse(BaseModel):
    resume: dict   # matches ResumeInfoDTO: { filename, uploadedAt, sizeBytes }


class ExperienceMonthYear(BaseModel):
    month: int = Field(..., ge=1, le=12)
    year: int = Field(..., ge=1970, le=2100)


class ExperienceRequest(BaseModel):
    clientName: str = Field(..., min_length=1, max_length=200)
    implementationPartner: Optional[str] = Field(None, max_length=200)
    # Resume "Project: ..." line. Optional; omitted by older clients.
    projectTitle: Optional[str] = Field(None, max_length=300)
    roleTitle: str = Field(..., min_length=1, max_length=200)
    startDate: ExperienceMonthYear
    endDate: Optional[ExperienceMonthYear] = None
    isPresent: bool = False
    location: Optional[str] = None
    workMode: Optional[str] = Field(None, pattern="^(REMOTE|ONSITE|HYBRID|TRAVEL_REQUIRED)$")
    workModeDetail: Optional[str] = None
    technologies: List[str] = []
    responsibilities: Optional[str] = None
    achievements: Optional[str] = None
    sortOrder: int = 0

    @model_validator(mode="after")
    def validate_dates(self):
        if self.isPresent:
            self.endDate = None
        return self


class ExperienceResponse(BaseModel):
    model_config = {"from_attributes": True}
    id: str
    clientName: str
    implementationPartner: Optional[str] = None
    projectTitle: Optional[str] = None
    roleTitle: str
    startDate: Optional[ExperienceMonthYear] = None
    endDate: Optional[ExperienceMonthYear] = None
    isPresent: bool = False
    location: Optional[str] = None
    workMode: Optional[str] = None
    workModeDetail: Optional[str] = None
    technologies: List[str] = []
    responsibilities: Optional[str] = None
    achievements: Optional[str] = None
    sortOrder: int = 0


class ReorderRequest(BaseModel):
    orderedIds: List[str] = Field(..., min_length=1)


class AssignConsultantRequest(BaseModel):
    consultantId: int = Field(..., gt=0)


class UpdateResumeRichTextPayload(BaseModel):
    resumeRichText: Optional[str] = None

