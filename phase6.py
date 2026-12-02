# phase6.py
# ---------------------------------------------------------------------------
# Phase 6 — Resume Tailoring, ATS Scoring, Resume Storage
#
# Architecture: single flat file, same pattern as phase3.py / phase4.py.
# Imports get_current_user from auth.py — no circular dependency.
#
# Endpoints:
#   POST /api/consultant/requirements/{id}/generate-resume  → GenerateResumeResultDTO
#   GET  /api/consultant/requirements/{id}/resume           → ResumeDataDTO
#   GET  /api/consultant/requirements/{id}/resume/history   → ResumeHistoryDTO
#   GET  /api/consultant/requirements/{id}/resume/download/{type}  → FileResponse (PDF/DOCX)
#   GET  /api/recruiter/consultants/{id}/requirements/{req_id}/resume → ResumeDataDTO
#
# All response shapes exactly match frontend DTO contracts in:
#   features/consultant/resume/types/index.ts
#   types/consultant.ts
# ---------------------------------------------------------------------------

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession

from auth import get_current_user
from database import get_db
from claude_service import generate_tailored_resume
from resume_validation import get_missing_resume_fields, missing_fields_message
from experience_order import sort_experiences_chronologically
from models import (
    Consultant,
    ConsultantExperience,
    GeneratedResume,
    Requirement,
    RequirementConsultantMatch,
    RecruiterConsultant,
    User,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")   # legacy - unused since Claude migration
# Kept in sync with claude_service.generate_tailored_resume()
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
ATS_PASS_THRESHOLD = 80          # per Phase 6 doc — NOT configurable
MAX_GENERATION_ATTEMPTS = 3      # per frontend RegenerateDialog MAX_ATTEMPTS = 3
RESUME_UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "uploads/resumes"))
BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")


# ---------------------------------------------------------------------------
# Helpers — reused patterns from phase3/phase4
# ---------------------------------------------------------------------------

def _require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires role: {list(roles)}",
        )


async def _get_consultant_for_user(db: AsyncSession, user: User) -> Consultant:
    result = await db.execute(select(Consultant).where(Consultant.user_id == user.id))
    consultant = result.scalars().first()
    if not consultant:
        raise HTTPException(status_code=404, detail="Consultant profile not found for this user")
    return consultant


async def _get_requirement_or_404(db: AsyncSession, requirement_id: int) -> Requirement:
    result = await db.execute(select(Requirement).where(Requirement.id == requirement_id))
    req = result.scalars().first()
    if not req:
        raise HTTPException(status_code=404, detail="Requirement not found")
    return req


async def _get_match_or_404(
    db: AsyncSession, requirement_id: int, consultant_id: int
) -> RequirementConsultantMatch:
    result = await db.execute(
        select(RequirementConsultantMatch).where(
            RequirementConsultantMatch.requirement_id == requirement_id,
            RequirementConsultantMatch.consultant_id == consultant_id,
        )
    )
    match = result.scalars().first()
    if not match:
        raise HTTPException(
            status_code=404,
            detail="No match found. Consultant must be matched to this requirement first (Phase 4).",
        )
    return match


# ---------------------------------------------------------------------------
# Task 5 — Filename convention (verbatim from Phase 6 doc code example)
# ---------------------------------------------------------------------------

def _clean_filename_part(value: Any) -> str:
    if not value:
        return "unknown"
    value = str(value).lower().strip().replace("&", "and")
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "unknown"


def _build_resume_filename(
    first_name: str,
    last_name: str,
    role: str,
    client_name: Optional[str],
    vendor_name: Optional[str],
    years_exp: Any,
) -> str:
    """Verbatim from Phase 6 doc Task 5 code example."""
    company = (
        client_name
        if client_name and client_name.upper() not in ("UNKNOWN", "N/A", "")
        else vendor_name
    )
    return (
        f"{_clean_filename_part(first_name)}_"
        f"{_clean_filename_part(last_name)}_"
        f"{_clean_filename_part(role)}_"
        f"{_clean_filename_part(company)}_"
        f"{_clean_filename_part(years_exp)}-years.pdf"
    )


# ---------------------------------------------------------------------------
# Task 3 — ATS Scoring Engine (verbatim from Phase 6 doc code example)
# ---------------------------------------------------------------------------

def _ats_score(
    jd_skills: List[str],
    resume_text: str,
    role: str,
) -> tuple[float, float, float, float, List[str], List[str]]:
    """
    Verbatim from Phase 6 doc Task 3 code example.
    Returns (total, keyword_score, role_score, format_score, matched, missing).
    """
    resume_lower = resume_text.lower()
    matched = [s for s in jd_skills if s.lower() in resume_lower]
    missing = [s for s in jd_skills if s.lower() not in resume_lower]
    keyword_score = len(matched) / max(len(jd_skills), 1) * 70
    role_score = 15.0 if role.lower() in resume_lower else 5.0
    format_score = 15.0
    total = round(min(100.0, keyword_score + role_score + format_score), 2)
    return (
        total,
        round(keyword_score, 2),
        round(role_score, 2),
        round(format_score, 2),
        matched,
        missing,
    )


# ---------------------------------------------------------------------------
# JD ↔ resume SKILL MATCH (Apply screen "JD xx%")
#   % = JD skills found in the resume ÷ JD skills — no free points.
#   Whole-word + alias matching: "Java" ≠ "JavaScript", "Go" ≠ "Good",
#   "C" ≠ "C++"/any letter c, "K8s" counts as Kubernetes.
#   Build the matchers ONCE per JD, then score every resume with them.
#   (_ats_score above is left as-is for the AI generation flow.)
# ---------------------------------------------------------------------------

# Aliases too common as plain words to count on their own ("go" → only "golang").
_SKILL_MATCH_AMBIGUOUS = {"go", "ts", "js", "ml", "es6"}


def _skill_terms(skill: str, alias_table: Dict[str, List[str]]) -> List[str]:
    s = (skill or "").strip().lower()
    if not s:
        return []
    terms = {s}
    for canon, aliases in alias_table.items():
        low = [a.lower() for a in aliases]
        if s == canon.lower() or s in low:
            terms = {canon.lower(), *low}
            break
    return [t for t in terms if t and t not in _SKILL_MATCH_AMBIGUOUS]


def skill_match_terms(jd_skills: List[str]) -> List[tuple]:
    """[(jd_skill, [terms])] — one entry per distinct skill (alias duplicates
    like "K8s" + "Kubernetes" count once). JSON-safe: the AI resume job
    stores this so the cron scores with exactly the same terms."""
    from phase3 import _SKILL_ALIASES
    out: List[tuple] = []
    seen: set = set()
    for skill in jd_skills or []:
        terms = _skill_terms(skill, _SKILL_ALIASES)
        key = frozenset(terms) or (skill or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append((skill, sorted(terms, key=len, reverse=True)))
    return out


def build_skill_matchers(jd_skills: List[str]) -> List[tuple]:
    """[(jd_skill, compiled_regex | None)] built from skill_match_terms().
    None = only an ambiguous alias (e.g. JD says just "Go") — never matches."""
    matchers: List[tuple] = []
    for skill, terms in skill_match_terms(jd_skills):
        if not terms:
            matchers.append((skill, None))
            continue
        alt = "|".join(re.escape(t) for t in terms)
        matchers.append((skill, re.compile(r"(?<![a-z0-9])(?:" + alt + r")(?![a-z0-9+#])")))
    return matchers


def skill_match_score(matchers: List[tuple], resume_text: str) -> tuple[int, List[str], List[str]]:
    """(percent, matched, missing) for one resume against prebuilt matchers."""
    low = (resume_text or "").lower()
    matched: List[str] = []
    missing: List[str] = []
    for skill, pat in matchers:
        (matched if pat is not None and pat.search(low) else missing).append(skill)
    pct = round(len(matched) * 100 / len(matchers)) if matchers else 0
    return pct, matched, missing


# ---------------------------------------------------------------------------
# Task 2 — AI Resume Tailoring System Prompt (verbatim from Phase 6 doc)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a resume tailoring assistant. Your goal is to tailor the candidate's resume to the provided job description, targeting approximately an 80% match rate by optimizing terminology, emphasizing relevant experience, and reordering skills. 
You MUST use only the consultant base resume and structured experience provided.
Do not invent clients, projects, skills, certifications, titles, dates, or years of experience.
If the job description includes a skill not present in the consultant profile, mark it as missing instead of adding it.
Rephrase and improve wording to closely mirror the JD's terminology where truthful, reorder relevant skills to the top, and add 4-6 truthful bullets based on existing experience only. Do NOT hallucinate metrics.
CRITICAL: Do NOT add false or unsupported experience simply to force a higher match percentage.
Return structured JSON.

Return exactly this JSON structure with no markdown, no code fences, no extra text:
{
  "name": "string",
  "email": "string",
  "phone": "string",
  "summary": "string",
  "skills": ["skill1", "skill2"],
  "missing_skills": ["skill_not_in_profile"],
  "experience": [
    {
      "client": "string",
      "role": "string",
      "start": "string",
      "end": "string",
      "location": "string",
      "bullets": ["bullet1", "bullet2", "bullet3", "bullet4"]
    }
  ],
  "generation_notes": "string"
}"""


def _build_profile_resume_info(
    consultant: Consultant,
    experiences: List[ConsultantExperience],
    user_resume_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Assemble the resume_info payload for a consultant from BOTH data
    sources: the structured Consultant columns/ConsultantExperience rows,
    and the consultant.resume_info JSON blob ("My Resumes" flow). Used to
    actually call the AI, and to check profile completeness before we do.

    BUG FIX: this used to be built ONLY from primary_skills/secondary_skills
    (comma-separated text columns) and ConsultantExperience table rows —
    completely separate from consultant.resume_info, the JSON blob the "My
    Resumes" flow (resume_router.py) reads from. A consultant whose real
    profile data was entered/imported into that JSON blob (e.g. via the
    resume JSON import feature) but never duplicated into these separate
    structured fields would get an almost entirely empty resume_info here —
    no skills, no experience, no education, no certifications at all
    (education/certifications weren't sourced from anywhere in this
    function, structured or JSON) — which is exactly the shape of failure
    that produces a "resume is basically empty" result. Fall back to the
    JSON blob for anything the structured fields didn't provide, so both
    data sources actually work.
    """
    # ── Structured profile ────────────────────────────────────────────────
    # Key names mirror claude_service's internal mock_fallback shape so its
    # offline fallback still yields sensible data instead of placeholders.
    experience_payload: List[Dict[str, Any]] = []
    # Chronological (current/most recent first) — see experience_order.py.
    for exp in sort_experiences_chronologically(experiences):
        raw = f"{exp.responsibilities or ''}\n{exp.achievements or ''}"
        bullets = [ln.strip(" -*\u2022\t") for ln in re.split(r"[\r\n]+", raw) if ln.strip(" -*\u2022\t")]
        experience_payload.append(
            {
                "company": exp.client_name or "",
                "role": exp.role_title or "",
                "start_date": exp.start_date.strftime("%b %Y") if exp.start_date else "",
                "end_date": "Present"
                if exp.is_present
                else (exp.end_date.strftime("%b %Y") if exp.end_date else ""),
                "location": exp.location or "",
                "project": exp.project_title or "",
                "technologies": exp.technologies or [],
                "bullets": bullets,
            }
        )

    primary = [s.strip() for s in (consultant.primary_skills or "").split(",") if s.strip()]

    profile_json = user_resume_info if user_resume_info is not None else (getattr(consultant, "resume_info", None) or {})
    tech_stack_json = profile_json.get("tech_stack") or {}

    if not primary:
        primary = (
            (tech_stack_json.get("expert") or [])
            + (tech_stack_json.get("exposure") or [])
            + (tech_stack_json.get("familiar") or [])
        ) or profile_json.get("skills") or []

    if not experience_payload:
        experience_payload = [
            {
                "company": exp.get("company", ""),
                "role": exp.get("role", ""),
                "start_date": exp.get("start_date", ""),
                "end_date": exp.get("end_date", "Present"),
                "technologies": exp.get("tech_used", []),
                "bullets": exp.get("bullets", []),
            }
            for exp in profile_json.get("experience", [])
        ]

    return {
        "full_name": consultant.full_name or profile_json.get("full_name", ""),
        "email": consultant.email or profile_json.get("email", ""),
        "phone": consultant.phone or profile_json.get("phone", ""),
        "total_experience_years": float(consultant.total_experience_years)
        if consultant.total_experience_years is not None
        else profile_json.get("years_experience"),
        "work_authorization": consultant.work_authorization or profile_json.get("visa_type", ""),
        "current_location": consultant.current_location or profile_json.get("location", ""),
        # BUG FIX: every other field on this dict correctly prefers the
        # real Consultant column over the resume_info JSON fallback (see
        # full_name/email/phone/etc. above) — this one was the sole
        # exception, reading ONLY from profile_json and never checking
        # consultant.linkedin_url at all. A consultant who filled in
        # LinkedIn through the profile screen (which writes to that real
        # column) still failed the "Add LinkedIn to the profile" check and
        # never had it included in what's sent to the AI, even though it
        # genuinely was on file — just not in this JSON blob.
        "linkedin": consultant.linkedin_url or profile_json.get("linkedin", ""),
        "github": profile_json.get("github", ""),
        "tech_stack": {"expert": primary, "familiar": []},
        "skills": primary,
        "base_resume_text": consultant.base_resume_text or "",
        "experience": experience_payload,
        "education": consultant.education or profile_json.get("education") or profile_json.get("educational_background") or [],
        "certifications": profile_json.get("certifications") or [],
    }


async def _call_ai_tailoring(
    consultant: Consultant,
    experiences: List[ConsultantExperience],
    requirement: Requirement,
    matched_skills: List[str],
    missing_skills: List[str],
    db: Optional[AsyncSession] = None,
    user_resume_info: Optional[Dict[str, Any]] = None,
) -> dict:
    """
    Generate a tailored resume via Anthropic Claude (claude_service).

    MIGRATION NOTE: this previously called OpenAI directly. The rest of
    the platform (resume_router -> claude_service) standardised on Claude and
    OPENAI_API_KEY was never provisioned in any environment, so this code path
    failed for every consultant while "My Resumes" worked. Same JSON contract,
    one provider, one key to manage.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key or api_key.startswith("your_"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ANTHROPIC_API_KEY is not configured. Set it in .env to enable resume generation.",
        )

    if user_resume_info is None and db is not None and consultant.user_id:
        info_res = await db.execute(select(User.resume_info).where(User.id == consultant.user_id))
        user_resume_info = info_res.scalar_one_or_none() or {}

    resume_info = _build_profile_resume_info(consultant, experiences, user_resume_info)

    # Professional Summary = base resume's summary as-is (same source/
    # fallback as the Base Resume pane in resume_router).
    from resume_router import _build_base_career_objective  # lazy: avoid circular import
    base_summary = (user_resume_info or {}).get("summary") or ""
    resume_info["summary"] = base_summary or _build_base_career_objective(consultant)

    # ── Requirement context (preserves everything the old prompt carried) ──
    jd_context = f"""Role: {requirement.role}
Client: {requirement.client or 'Not specified'}
Location: {requirement.location or 'Not specified'}
Work Mode: {requirement.work_mode or 'Not specified'}
Employment Types: {', '.join(requirement.employment_types or []) or 'Not specified'}

JOB DESCRIPTION:
{requirement.job_description or 'No job description available.'}

MATCHED SKILLS (already in profile): {', '.join(matched_skills) or 'None'}
MISSING SKILLS (in JD, not in profile): {', '.join(missing_skills) or 'None'}"""

    # ── Call Claude off the event loop ────────────────────────────────────
    # generate_tailored_resume() is synchronous and blocks for the duration of
    # the HTTP call. Running it inline would freeze this uvicorn worker for
    # every other request, so it goes to a thread.
    #
    # BUG FIX: generate_tailored_resume() returns a 3-tuple
    # (result_json, rate_limits, usage_info) on every code path — success,
    # no-API-key, and the exception fallback all return three values. This
    # was only unpacking two, so EVERY call raised
    # "ValueError: too many values to unpack (expected 2)", caught by the
    # except block below and surfaced as a generic "AI service error"
    # regardless of whether generation would have actually succeeded.
    try:
        from phase3 import _detect_skills as _p3_detect, _SKILL_ALIASES as _p3_aliases
        from skill_augment import verify_detected_skills
        _parsed_skills = ((requirement.parsed_fields or {}).get("skills") if isinstance(requirement.parsed_fields, dict) else None) or []
        _jd_all_skills = list(dict.fromkeys([
            *_parsed_skills,
            *verify_detected_skills(requirement.job_description or "", _p3_detect(requirement.job_description or ""), _p3_aliases),
        ]))
        resume_data, rate_limits, usage_info = await asyncio.to_thread(
            generate_tailored_resume, resume_info, jd_context, requirement.role, _jd_all_skills or None,
        )
    except Exception as exc:  # noqa: BLE001 - surface any client/transport error
        logger.error("Claude resume generation failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"AI service error: {exc}")

    if not isinstance(resume_data, dict) or not resume_data.get("experience"):
        logger.error("Claude returned unusable payload: %r", resume_data)
        raise HTTPException(status_code=502, detail="AI returned malformed response. Please retry.")

    # claude_service swallows API errors and silently returns mock data.
    # Persisting that as a real resume would be worse than failing loudly.
    # NOTE: claude_service's mock-fallback marker text has changed at least
    # once ("AI generation was unavailable" vs "Mock generated" have both
    # been seen in generation_notes across deployments). Check for either
    # so this guard keeps working regardless of which claude_service
    # revision is actually deployed, instead of silently stopping working
    # if only one marker string is checked.
    _generation_notes = resume_data.get("generation_notes") or ""
    if "AI generation was unavailable" in _generation_notes or "Mock generated" in _generation_notes:
        logger.error(
            "Claude returned mock fallback (consultant_id=%s requirement_id=%s) - check ANTHROPIC_API_KEY",
            consultant.id, requirement.id,
        )
        raise HTTPException(
            status_code=502,
            detail="AI service is unavailable right now. Please retry in a moment.",
        )

    # Best-effort telemetry — powers the admin AI Usage screen. Never fatal.
    if db is not None and rate_limits:
        try:
            from phase8_ai_usage_service import save_openai_rate_limits
            await save_openai_rate_limits(db, rate_limits)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to persist Claude rate limits: %s", exc)

    return resume_data


def _validate_resume_output(resume_data: dict, consultant: Consultant) -> tuple[dict, str]:
    """
    Task 2: Reject skills not in consultant profile.
    Returns (validated_data, generation_notes).
    """
    notes = resume_data.get("generation_notes", "")
    profile_skills_lower = set(
        s.strip().lower()
        for s in (consultant.primary_skills or "").split(",")
        if s.strip()
    )

    # Skills skill_augment.py added on purpose for this requirement (shown
    # highlighted with a ✕ in review) are kept — only stray skills that
    # are neither in the profile nor in jd_added are rejected.
    jd_added_lower = {
        str(a.get("name", "")).strip().lower()
        for a in ((resume_data.get("jd_added") or {}).get("skills") or [])
        if isinstance(a, dict)
    }

    original_skills = resume_data.get("skills", [])
    validated_skills = []
    rejected_skills = []

    for skill in original_skills:
        if skill.strip().lower() in profile_skills_lower or skill.strip().lower() in jd_added_lower:
            validated_skills.append(skill)
        else:
            rejected_skills.append(skill)

    if rejected_skills:
        note = f"Rejected unsupported skills: {', '.join(rejected_skills)}."
        notes = f"{notes} {note}".strip()
        logger.warning(
            "Rejected %d invented skills for consultant_id=%s: %s",
            len(rejected_skills), consultant.id, rejected_skills,
        )

    resume_data["skills"] = validated_skills
    resume_data["generation_notes"] = notes
    return resume_data, notes


# ---------------------------------------------------------------------------
# Task 4 — DOCX Generation (verbatim from Phase 6 doc code example)
# ---------------------------------------------------------------------------

_PROJECT_LINE_RE = re.compile(r"^\s*project(?:\s+name)?\s*[:\-–]\s*(.+)$", re.I | re.S)


def _split_project(exp: dict) -> tuple:
    """(project_name, other_description) for one experience entry.

    The project comes from an explicit "project"/"project_name" field, or
    from a description written as "Project: <name>" (what the resume
    parsers store). Any other description text is returned separately so
    it is still shown, just not as the Project line.
    """
    project = str(exp.get("project") or exp.get("project_name") or "").strip()
    desc = str(exp.get("description") or "").strip()
    if not project and desc:
        m = _PROJECT_LINE_RE.match(desc)
        if m and "\n" not in m.group(1).strip():
            return m.group(1).strip(), ""
    return project, desc


_SUMMARY_BULLET_RE = re.compile(r"^\s*[\u2022\u25aa\u25cf\u25e6\-\*\u2013]\s+(.*)$")


def _summary_blocks(text: str) -> list[tuple[str, bool]]:
    """Splits a Professional Summary into (text, is_bullet) blocks so a
    bulleted summary is written with the same Word "List Bullet" style as
    the experience bullets (it used to come out as plain "\u2022 text" lines
    with no hanging indent). A paragraph summary stays one paragraph."""
    t = str(text or "")
    if re.search(r"<li\b", t, re.I):
        blocks: list[tuple[str, bool]] = []
        pos = 0
        for m in re.finditer(r"<(ul|ol)[^>]*>(.*?)</\1>", t, re.I | re.S):
            head = t[pos:m.start()]
            if re.sub(r"<[^>]+>", "", head).strip():
                blocks.append((head, False))
            for li in re.findall(r"<li[^>]*>(.*?)</li>", m.group(2), re.I | re.S):
                if re.sub(r"<[^>]+>", "", li).strip():
                    blocks.append((li, True))
            pos = m.end()
        tail = t[pos:]
        if re.sub(r"<[^>]+>", "", tail).strip():
            blocks.append((tail, False))
        return blocks
    lines = [ln for ln in t.split("\n") if ln.strip()]
    if sum(1 for ln in lines if _SUMMARY_BULLET_RE.match(ln)) >= 2:
        out = []
        for ln in lines:
            m = _SUMMARY_BULLET_RE.match(ln)
            out.append((m.group(1), True) if m else (ln, False))
        return out
    return [(t, False)]


# SAME FONT FIX ("base resume and generated resume should use the same
# font, and the attachments too"): every resume DOCX, base and generated,
# is built by _generate_docx below, but it never named a font. It only
# inherited Word's THEME font, which different viewers (Gmail preview,
# Google Docs, LibreOffice PDF) resolve differently. And a base resume
# that was never rebuilt was still the consultant's own uploaded file, in
# whatever font they used. Now every run, style and the document
# defaults carry one explicit font, and the file is stamped with
# RESUME_STYLE_MARKER so a base file that predates this can be detected
# and rebuilt once (see resume_router._ensure_base_resume_style).
RESUME_FONT_NAME = "Calibri"
RESUME_STYLE_MARKER = "rap-resume-style:calibri-v1"


def _apply_resume_font(doc) -> None:
    """Pin RESUME_FONT_NAME on the document defaults, every style and
    every run (body, tables, headers/footers), replacing theme fonts."""
    from docx.oxml.ns import qn

    def _pin(rpr) -> None:
        rfonts = rpr.get_or_add_rFonts()
        for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
            rfonts.attrib.pop(qn(attr), None)
        for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
            rfonts.set(qn(attr), RESUME_FONT_NAME)

    defaults = doc.styles.element.find(qn("w:docDefaults"))
    if defaults is not None:
        rpr_default = defaults.find(qn("w:rPrDefault"))
        if rpr_default is not None and rpr_default.find(qn("w:rPr")) is not None:
            _pin(rpr_default.find(qn("w:rPr")))
    for style in doc.styles:
        try:
            _pin(style.element.get_or_add_rPr())
        except Exception:
            pass
    parts = [doc.element.body]
    for section in doc.sections:
        for hf in (section.header, section.footer):
            try:
                parts.append(hf._element)
            except Exception:
                pass
    for part in parts:
        for r in part.iter(qn("w:r")):
            _pin(r.get_or_add_rPr())
    doc.core_properties.comments = RESUME_STYLE_MARKER


def is_current_resume_docx(data: bytes) -> bool:
    """True when `data` is a DOCX built by _generate_docx with the
    current font (carries RESUME_STYLE_MARKER)."""
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return RESUME_STYLE_MARKER in z.read("docProps/core.xml").decode("utf-8", "ignore")
    except Exception:
        return False


def _generate_docx(resume_data: dict, output_path: Path, template: str = "classic") -> None:
    """Master Resume DOCX Builder modeled after shivashankar.docx.pdf template.

    `template` mirrors the frontend's TEMPLATE_CONFIG in
    ResumeRichPreview.tsx — same 11 ids, same per-section style choices
    (objective/skills/experience/education/certifications). Kept as a
    plain dict here (not imported from the frontend) since this is a
    different language/runtime; if a template is added/changed on the
    frontend, mirror the change here too. Defaults to "classic" so every
    existing caller that doesn't pass a template keeps producing exactly
    the same output as before this parameter existed.

    Not every frontend visual nuance has a DOCX equivalent — skill
    "bars" and "pills" don't translate meaningfully to a Word document,
    so both render as the same plain "Category: skill1, skill2" text
    line as the "inline" style; a colored/tinted background (Modern
    accent) isn't reproduced since a real ATS-safe DOCX shouldn't carry
    color-coded meaning. The goal here is matching the STRUCTURAL choice
    (table vs. list vs. plain text, bulleted vs. one-line experience,
    centered vs. left-aligned) since that's what actually differs a
    template's information layout, not decorative color.
    """
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    import re

    # BUG FIX ("view/download doesn't match the live preview, for any
    # template"): this TEMPLATE_CONFIG had drifted from the real frontend
    # (ResumeRichPreview.tsx) in several places — compact's skills style
    # was "inline" here but is "table" there, timeline's was "table" here
    # but is "zebra" there. It also carried four ids ("banner", "editorial",
    # "professional", "focused") that don't exist in the frontend's
    # RESUME_TEMPLATES at all — dead config nothing can ever select, kept
    # here only by copy-paste, now removed. Confirmed against the actual
    # current frontend source (not guessed from screenshots) — see the
    # entries in ResumeRichPreview.tsx's TEMPLATE_CONFIG.
    #
    # REMOVED: "skillbars" and "sidebar" templates dropped entirely
    # (frontend and backend) — skillbars' "bars" skills style and
    # sidebar's dark-rail page layout had no DOCX equivalent anyway (see
    # the elif branch below, which used to lump them together as a
    # plain-text fallback).
    TEMPLATE_CONFIG = {
        "classic":    {"header": "default", "objective": "plain",    "skills": "table", "experience": "standard",   "education": "list",     "certifications": "list"},
        "compact":    {"header": "default", "objective": "plain",    "skills": "table", "experience": "standard",   "education": "list",     "certifications": "list"},
        "modern":     {"header": "default", "objective": "plain",    "skills": "table", "experience": "accent-box", "education": "list",    "certifications": "pills"},
        "executive":  {"header": "default", "objective": "centered", "skills": "table", "experience": "standard",   "education": "centered", "certifications": "centered"},
        "timeline":   {"header": "default", "objective": "plain",    "skills": "zebra", "experience": "timeline",   "education": "list",     "certifications": "list"},
    }
    cfg = TEMPLATE_CONFIG.get(template, TEMPLATE_CONFIG["classic"])

    # BUG FIX ("view/download doesn't match the live preview, for any
    # template"): matched directly against ResumeRichPreview.tsx's actual
    # `accent` values and its TEMPLATE_SCOPED_CSS this time, not eyeballed
    # from a screenshot. Two templates carry an accent color: compact
    # (#334155) and modern (#4338ca) — nothing else does, so every other
    # template keeps plain black text exactly as before.
    #
    # The frontend's `.tpl-modern h2:not(.objective-heading)` rule boxes
    # EVERY section heading (Experience, Technical Proficiencies, Key
    # Projects, Education, Certifications, etc.) except Career Objective,
    # which is excluded by that :not() and instead gets the same plain
    # colored-underline treatment `.tpl-compact h2` gives ALL of compact's
    # headings (no box, just a colored border). HEADER_MODE below picks
    # between those two treatments (or "plain" black/underline for every
    # other template) once per document, and add_section_header applies
    # it per-heading via the is_objective flag.
    ACCENT_HEX = {"modern": "4338CA", "compact": "334155"}
    accent_hex = ACCENT_HEX.get(template)
    HEADER_MODE = "box" if template == "modern" else ("border" if template == "compact" else "plain")
    # Only modern tints the skills table's category column and boxes
    # headings — compact's scoped CSS removes table borders and bolds/
    # narrows the category column, but never colors or shades it.
    tint_bg_hex = "EEF2FF" if template == "modern" else None
    tint_text_hex = "3730A3" if template == "modern" else None
    # Both modern and compact drop the skills table's visible grid lines
    # (`.tpl-modern table, .tpl-modern table td { border: none }` /
    # `.tpl-compact table, .tpl-compact table td { border: none }`) —
    # classic/executive/others keep the bordered "Table Grid" look.
    skills_table_borderless = template in ("modern", "compact")

    doc = Document()

    # Set 0.75-inch page margins
    for section in doc.sections:
        section.top_margin = Inches(0.75)
        section.bottom_margin = Inches(0.75)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)

    center_headings = (template == "executive")

    def add_section_header(title: str, is_objective: bool = False):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(12)
        p.paragraph_format.space_after = Pt(4)
        if center_headings:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER

        use_box = (HEADER_MODE == "box" and not is_objective)
        # Objective under "box" mode falls back to the colored-underline
        # treatment (matches the frontend's :not(.objective-heading)
        # exclusion); "border" mode (compact) uses it for every heading,
        # objective included.
        use_colored_underline = (HEADER_MODE == "border") or (HEADER_MODE == "box" and is_objective)

        if use_box:
            p.paragraph_format.space_before = Pt(14)
            box_shd = OxmlElement('w:shd')
            box_shd.set(qn('w:val'), 'clear')
            box_shd.set(qn('w:fill'), tint_bg_hex)
            p._p.get_or_add_pPr().append(box_shd)

        run = p.add_run(title.upper())
        run.bold = True
        run.font.size = Pt(11)
        run.font.color.rgb = RGBColor.from_string(accent_hex) if accent_hex else RGBColor(0, 0, 0)
        # FORMAT FIX: match the View/Edit preview (ResumeRichPreview) —
        # headings carry a full-width rule under them (border-b), not an
        # underline on the text. Executive's objective has no rule there.
        if not use_box and not (template == "executive" and is_objective):
            _ = use_colored_underline
            pbdr = OxmlElement('w:pBdr')
            bot = OxmlElement('w:bottom')
            bot.set(qn('w:val'), 'single')
            bot.set(qn('w:sz'), '6')
            bot.set(qn('w:space'), '1')
            bot.set(qn('w:color'), accent_hex or '0F172A')
            pbdr.append(bot)
            p._p.get_or_add_pPr().append(pbdr)
        return p

    def add_formatted_paragraph(text: str, style: Optional[str] = None, space_after: int = 4, justify: bool = False):
        # BUG FIX: this only ever converted <b>/<strong> to a bold
        # marker — every OTHER tag ReactQuill's toolbar can emit (<p>,
        # </p>, <em>/<i>, <u>, <br>, <ul>/<ol>/<li>) passed straight
        # through untouched and showed up as literal, visible text in
        # the generated DOCX/PDF — e.g. "<p>Managed a team</p>" instead
        # of just "Managed a team". Now normalizes the full set of tags
        # Quill can actually produce in this app: splits multi-paragraph
        # content into separate DOCX paragraphs, converts list items to
        # bullet-prefixed lines, supports italics alongside the existing
        # bold support, and strips anything else that slips through as
        # a final safety net.
        if not text:
            p = doc.add_paragraph(style=style)
            p.paragraph_format.space_after = Pt(space_after)
            return p
        normalized = str(text)
        normalized = re.sub(r'</?(strong|b)>', '**', normalized)
        normalized = re.sub(r'</?(em|i)>', '*', normalized)
        normalized = re.sub(r'<br\s*/?>', '\n', normalized)
        normalized = re.sub(r'</p>\s*<p[^>]*>', '\n\n', normalized)
        normalized = re.sub(r'</?p[^>]*>', '', normalized)
        normalized = re.sub(r'<li[^>]*>', '• ', normalized)
        normalized = re.sub(r'</li>', '\n', normalized)
        normalized = re.sub(r'</?(ul|ol|u)[^>]*>', '', normalized)
        # Final safety net — strips any remaining tag this editor
        # doesn't currently produce but could add in the future.
        normalized = re.sub(r'<[^>]+>', '', normalized)
        # Decode entities left by HTML summaries / rich-text edits
        # ("&amp;" -> "&", "&nbsp;" -> space) so they never print literally.
        import html as _html
        normalized = _html.unescape(normalized).replace("\u00a0", " ")
        # ALIGNMENT FIX: trim each line — a leading space (e.g. a summary
        # saved as " Experienced in ...") indented that line by one character.
        para_lines = [ln.strip() for ln in normalized.split('\n') if ln.strip()] or [""]
        first_p = None
        for para_text in para_lines:
            p = doc.add_paragraph(style=style)
            p.paragraph_format.space_after = Pt(space_after)
            # Body text (summary + every bullet) is justified like Word's
            # Ctrl+J; headings, role/date lines and the skill table are not.
            if justify or style == "List Bullet":
                p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            if first_p is None:
                first_p = p
            parts = re.split(r'(\*\*.*?\*\*|\*.*?\*)', para_text)
            for part in parts:
                if part.startswith("**") and part.endswith("**") and len(part) > 4:
                    run = p.add_run(part[2:-2])
                    run.bold = True
                elif part.startswith("*") and part.endswith("*") and len(part) > 2:
                    run = p.add_run(part[1:-1])
                    run.italic = True
                else:
                    p.add_run(part)
        return first_p

    # 1. HEADER & CONTACT
    # BUG FIX ("failed ... 'dict' object has no attribute 'strip'"):
    # resume_data.get("name", "") only falls back to "" when the key is
    # ABSENT — if "name" is present but isn't a plain string (a caller
    # passing something malformed, or a future caller passing a nested
    # value), .strip() on that raised AttributeError with no useful
    # context. str(...) first makes this safe for any input shape.
    name = str(resume_data.get("name") or "").strip() or "FULL NAME"
    p_name = doc.add_paragraph()
    p_name.paragraph_format.space_after = Pt(2)
    # FORMAT FIX: header centered for every template, like the preview.
    p_name.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run_name = p_name.add_run(name)
    run_name.bold = True
    run_name.font.size = Pt(22)
    run_name.font.color.rgb = RGBColor.from_string(accent_hex or "0F172A")
    if cfg["header"] == "banner":
        run_name.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        shd = OxmlElement('w:shd')
        shd.set(qn('w:val'), 'clear')
        shd.set(qn('w:fill'), '1E293B')
        p_name._p.get_or_add_pPr().append(shd)

    contact_parts = []
    if resume_data.get("email"):
        contact_parts.append(resume_data["email"])
    if resume_data.get("phone"):
        contact_parts.append(f"Contact: {resume_data['phone']}")
    if resume_data.get("location"):
        contact_parts.append(resume_data["location"])
    if resume_data.get("linkedin"):
        contact_parts.append(resume_data["linkedin"])
    if resume_data.get("github"):
        contact_parts.append(resume_data["github"])

    if contact_parts:
        p_contact = doc.add_paragraph()
        p_contact.paragraph_format.space_after = Pt(14)
        p_contact.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run_contact = p_contact.add_run(" | ".join(contact_parts))
        run_contact.font.size = Pt(10.5)
        run_contact.font.color.rgb = RGBColor(0x47, 0x55, 0x69)
        if cfg["header"] == "banner":
            run_contact.font.color.rgb = RGBColor(0xE2, 0xE8, 0xF0)
            shd2 = OxmlElement('w:shd')
            shd2.set(qn('w:val'), 'clear')
            shd2.set(qn('w:fill'), '1E293B')
            p_contact._p.get_or_add_pPr().append(shd2)

    # FORMAT FIX: no separate rule under the header — the preview has none
    # (each section heading carries its own rule).
    if not contact_parts:
        p_name.paragraph_format.space_after = Pt(14)

    # 2. PROFESSIONAL SUMMARY (data key stays "career_objective"; only the
    # visible heading changed — every reader of the data is untouched).
    career_obj = resume_data.get("career_objective") or resume_data.get("summary")
    if career_obj:
        add_section_header("PROFESSIONAL SUMMARY:", is_objective=True)
        obj_p = None
        for block_text, is_bullet in _summary_blocks(career_obj):
            p_blk = (add_formatted_paragraph(block_text, style="List Bullet") if is_bullet
                     else add_formatted_paragraph(block_text, space_after=6, justify=True))
            obj_p = obj_p or p_blk
        if obj_p:
            if cfg["objective"] == "centered":
                obj_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            elif cfg["objective"] == "boxed":
                box_border = OxmlElement('w:pBdr')
                for side in ("top", "left", "bottom", "right"):
                    edge = OxmlElement(f'w:{side}')
                    edge.set(qn('w:val'), 'single')
                    edge.set(qn('w:sz'), '6')
                    edge.set(qn('w:space'), '4')
                    edge.set(qn('w:color'), '94A3B8')
                    box_border.append(edge)
                obj_p._p.get_or_add_pPr().append(box_border)

    # 4. EXPERIENCE — layout per job:
    #     Client – Location                         (bold)
    #     Role                         Start – End  (bold, dates right-aligned)
    #     Project: <name>                           (bold, when known)
    #     Roles & Responsibilities                  (bold)
    #     • bullets
    experience = resume_data.get("experience", [])
    if experience:
        add_section_header("EXPERIENCE:")
        _sec = doc.sections[0]
        right_tab_pos = _sec.page_width - _sec.left_margin - _sec.right_margin

        def _style_first_line(par):
            """Template accents (accent-box / timeline) on a job's first line."""
            if cfg["experience"] == "accent-box":
                bdr = OxmlElement('w:pBdr')
                edge = OxmlElement('w:left')
                edge.set(qn('w:val'), 'single')
                edge.set(qn('w:sz'), '18')
                edge.set(qn('w:space'), '4')
                edge.set(qn('w:color'), accent_hex or '6366F1')
                bdr.append(edge)
                par._p.get_or_add_pPr().append(bdr)
            elif cfg["experience"] == "timeline":
                bdr = OxmlElement('w:pBdr')
                edge = OxmlElement('w:left')
                edge.set(qn('w:val'), 'single')
                edge.set(qn('w:sz'), '8')
                edge.set(qn('w:space'), '4')
                edge.set(qn('w:color'), accent_hex or '334155')
                bdr.append(edge)
                par._p.get_or_add_pPr().append(bdr)

        def _bold_line(text: str, color_accent: bool = False):
            par = doc.add_paragraph()
            par.paragraph_format.space_after = Pt(0)
            r = par.add_run(text)
            r.bold = True
            if color_accent and cfg["experience"] == "accent-box" and accent_hex:
                r.font.color.rgb = RGBColor.from_string(accent_hex)
            return par

        for exp in experience:
            company = exp.get("client") or exp.get("company") or ""
            role = exp.get("role") or exp.get("title") or ""
            location = exp.get("location") or ""
            start = exp.get("start") or exp.get("start_date") or ""
            end = exp.get("end") or exp.get("end_date") or ""
            date_str = f"{start} – {end}".strip(" –")
            project, other_desc = _split_project(exp)

            first_par = None
            # Line 1: Client – Location
            company_line = " – ".join(v for v in (company, location) if v)
            if company_line:
                if cfg["experience"] == "timeline":
                    company_line = f"\u2022 {company_line}"
                first_par = _bold_line(company_line, color_accent=True)
                first_par.paragraph_format.space_before = Pt(6)

            # No role: put the dates on the client line instead of a line of
            # their own.
            if not role and date_str and first_par is not None:
                first_par.paragraph_format.tab_stops.add_tab_stop(right_tab_pos, WD_TAB_ALIGNMENT.RIGHT)
                r_d = first_par.add_run(f"\t{date_str}")
                r_d.bold = True
                date_str = ""

            # Line 2: Role ........ dates (right-aligned via a right tab stop)
            if role or date_str:
                p_role = doc.add_paragraph()
                p_role.paragraph_format.space_after = Pt(0)
                p_role.paragraph_format.tab_stops.add_tab_stop(right_tab_pos, WD_TAB_ALIGNMENT.RIGHT)
                if role:
                    r_role = p_role.add_run(role)
                    r_role.bold = True
                if date_str:
                    r_date = p_role.add_run(f"\t{date_str}")
                    r_date.bold = True
                if first_par is None:
                    first_par = p_role
                    p_role.paragraph_format.space_before = Pt(6)

            # Line 3: Project
            if project:
                _bold_line(f"Project: {project}")

            if first_par is not None:
                _style_first_line(first_par)

            if other_desc:
                add_formatted_paragraph(other_desc, space_after=2)

            bullets = [b for b in (exp.get("bullets") or []) if b]
            if bullets:
                _bold_line("Roles & Responsibilities")
                for bullet in bullets:
                    add_formatted_paragraph(bullet, style="List Bullet")

    # 3. TECHNICAL PROFICIENCIES — after Experience (same order as the View/Edit preview); was right after Career
    # Objective and before Experience, to match the web preview/editor's
    # section order. Rendered as a real bordered table (was a
    # colon-padded bullet list before, which is why it looked nothing
    # like the bordered category/skills table shown in the preview).
    tech_profs = resume_data.get("technical_proficiencies", [])
    skills_list = resume_data.get("skills", [])
    if tech_profs or skills_list:
        add_section_header("TECHNICAL PROFICIENCIES:")
        if tech_profs and isinstance(tech_profs, list) and cfg["skills"] in ("table", "zebra"):
            is_zebra = cfg["skills"] == "zebra"
            table = doc.add_table(rows=0, cols=2)
            # BUG FIX: this always applied "Table Grid" (visible borders)
            # regardless of template — but compact's scoped CSS removes
            # table borders too (`.tpl-compact table, .tpl-compact table
            # td { border: none }`), same as modern, and timeline's
            # "zebra" style (`border-collapse`, no border classes at all)
            # never had a grid to begin with. Only classic/executive/etc.
            # (which use a real bordered <table>) keep "Table Grid".
            if not (skills_table_borderless or is_zebra):
                table.style = "Table Grid"
            table.autofit = False
            # ALIGNMENT FIX: was 1.9" + 4.6" = 6.5", but the text area is
            # 7.0" (8.5" page, 0.75" margins) — the table stopped short of
            # the right margin. Second column now takes the rest of the width.
            _sec_t = doc.sections[0]
            _skills_w = (_sec_t.page_width - _sec_t.left_margin - _sec_t.right_margin) - Inches(1.9)
            table.columns[0].width = Inches(1.9)
            table.columns[1].width = _skills_w
            for idx, tp in enumerate(tech_profs):
                cat = tp.get("category", "Skills")
                # BUG FIX: skills can now be a list of {"name","isPrimary"}
                # dicts (per-skill tier tag), not just plain strings —
                # ", ".join(...) crashed on dict items. Extract the
                # display name regardless of shape; the DOCX itself never
                # needs to show the tier, only the skill name.
                _raw_skills = tp.get("skills", [])
                skills_val = ", ".join(
                    (s.get("name", "") if isinstance(s, dict) else str(s)) for s in _raw_skills
                ) if isinstance(_raw_skills, list) else str(_raw_skills or "")
                row = table.add_row()
                cell_cat, cell_skills = row.cells
                cell_cat.width = Inches(1.9)
                cell_skills.width = _skills_w
                r_cat = cell_cat.paragraphs[0].add_run(cat)
                r_cat.bold = True
                r_cat.font.size = Pt(9)
                if tint_bg_hex:
                    cat_shd = OxmlElement('w:shd')
                    cat_shd.set(qn('w:val'), 'clear')
                    cat_shd.set(qn('w:fill'), tint_bg_hex)
                    cell_cat._tc.get_or_add_tcPr().append(cat_shd)
                elif is_zebra and idx % 2 == 0:
                    # BUG FIX: "zebra" (timeline template) never had its
                    # namesake alternating-row shading — it fell through
                    # to the plain table branch and looked identical to
                    # "table". Matches the frontend's `bg-slate-100` on
                    # even rows.
                    for cell in (cell_cat, cell_skills):
                        row_shd = OxmlElement('w:shd')
                        row_shd.set(qn('w:val'), 'clear')
                        row_shd.set(qn('w:fill'), 'F1F5F9')
                        cell._tc.get_or_add_tcPr().append(row_shd)
                if tint_text_hex:
                    r_cat.font.color.rgb = RGBColor.from_string(tint_text_hex)
                r_sk = cell_skills.paragraphs[0].add_run(skills_val)
                r_sk.font.size = Pt(9)
            # Spacer after the table so the next section header isn't
            # crammed against it.
            spacer = doc.add_paragraph()
            spacer.paragraph_format.space_after = Pt(4)
        elif skills_list:
            p_sk = doc.add_paragraph(style="List Bullet")
            r_cat = p_sk.add_run(f"{'Core Skills':<25} : ")
            r_cat.bold = True
            p_sk.add_run(", ".join(skills_list))

    # 5. KEY PROJECTS
    key_projects = resume_data.get("key_projects", [])
    if key_projects:
        add_section_header("KEY PROJECTS:")
        for idx, proj in enumerate(key_projects, 1):
            title = proj.get("title") or proj.get("game_name") or f"Project {idx}"
            p_proj = doc.add_paragraph()
            p_proj.paragraph_format.space_after = Pt(2)
            r_t = p_proj.add_run(f"{idx}) Project Title: {title}")
            r_t.bold = True

            if proj.get("description"):
                add_formatted_paragraph(f"Description: {proj['description']}")
            if proj.get("role"):
                add_formatted_paragraph(f"Role: {proj['role']}")

            resps = proj.get("responsibilities", [])
            if resps:
                add_formatted_paragraph("Responsibilities:")
                for resp in resps:
                    add_formatted_paragraph(resp, style="List Bullet")

            if proj.get("team_size"):
                add_formatted_paragraph(f"Team Size: {proj['team_size']}")
            if proj.get("duration"):
                add_formatted_paragraph(f"Duration: {proj['duration']}")
            if proj.get("technical_tools") or proj.get("tools"):
                tools = proj.get("technical_tools") or proj.get("tools")
                tools_str = ", ".join(tools) if isinstance(tools, list) else str(tools)
                add_formatted_paragraph(f"Technical Tools: {tools_str}")

    # 6. OTHER PROJECTS
    other_projects = resume_data.get("other_projects")
    if other_projects:
        add_section_header("OTHER PROJECTS:")
        if isinstance(other_projects, str):
            add_formatted_paragraph(other_projects)
        elif isinstance(other_projects, list):
            for op in other_projects:
                if isinstance(op, str):
                    add_formatted_paragraph(op, style="List Bullet")
                elif isinstance(op, dict):
                    add_formatted_paragraph(f"{op.get('title', '')}: {op.get('description', '')}")

    # 7. ACADEMIC PROJECTS
    academic_projects = resume_data.get("academic_projects", [])
    if academic_projects:
        add_section_header("ACADEMIC PROJECTS:")
        for idx, proj in enumerate(academic_projects, 1):
            title = proj.get("title") or f"Project {idx}"
            p_proj = doc.add_paragraph()
            p_proj.paragraph_format.space_after = Pt(2)
            r_t = p_proj.add_run(f"{idx}) Project Title: {title}")
            r_t.bold = True

            if proj.get("platform"):
                add_formatted_paragraph(f"Platform: {proj['platform']}")
            if proj.get("description"):
                add_formatted_paragraph(f"Description: {proj['description']}")
            if proj.get("role"):
                add_formatted_paragraph(f"Role: {proj['role']}")

            resps = proj.get("responsibilities", [])
            if resps:
                for resp in resps:
                    add_formatted_paragraph(resp, style="List Bullet")

            if proj.get("team_size"):
                add_formatted_paragraph(f"Team Size: {proj['team_size']}")
            if proj.get("duration"):
                add_formatted_paragraph(f"Duration: {proj['duration']}")
            if proj.get("technical_tools"):
                tools_str = ", ".join(proj["technical_tools"]) if isinstance(proj["technical_tools"], list) else str(proj["technical_tools"])
                add_formatted_paragraph(f"Technical Tools: {tools_str}")

    # 8. EDUCATIONAL BACKGROUND
    education = resume_data.get("education") or resume_data.get("educational_background")
    if education:
        add_section_header("EDUCATIONAL BACKGROUND:")
        if isinstance(education, list) and cfg["education"] == "table":
            edu_table = doc.add_table(rows=0, cols=2)
            edu_table.style = "Table Grid"
            edu_table.autofit = False
            edu_table.columns[0].width = Inches(0.9)
            # ALIGNMENT FIX: full text width (was 0.9" + 5.6" = 6.5" of 7.0").
            _sec_e = doc.sections[0]
            _deg_w = (_sec_e.page_width - _sec_e.left_margin - _sec_e.right_margin) - Inches(0.9)
            edu_table.columns[1].width = _deg_w
            for edu in education:
                if isinstance(edu, dict):
                    deg = edu.get("degree", "")
                    inst = edu.get("institution") or edu.get("college", "")
                    yr = edu.get("year", "")
                    line = deg
                    if inst:
                        line += f" - {inst}"
                    row = edu_table.add_row()
                    cell_yr, cell_deg = row.cells
                    cell_yr.width = Inches(0.9)
                    cell_deg.width = _deg_w
                    r_yr = cell_yr.paragraphs[0].add_run(str(yr))
                    r_yr.font.size = Pt(9)
                    r_deg = cell_deg.paragraphs[0].add_run(line)
                    r_deg.font.size = Pt(9)
            spacer2 = doc.add_paragraph()
            spacer2.paragraph_format.space_after = Pt(4)
        elif isinstance(education, list):
            for edu in education:
                if isinstance(edu, dict):
                    deg = edu.get("degree", "")
                    inst = edu.get("institution") or edu.get("college", "")
                    yr = edu.get("year", "")
                    det = edu.get("details") or edu.get("percentage", "")
                    # BUG FIX: this only ever showed the year when
                    # institution was ALSO present — an entry with just
                    # Degree + Year (no institution filled in) silently
                    # lost the year entirely. Build from whichever pieces
                    # actually exist, independently of each other.
                    line = deg
                    if inst:
                        line += f" - {inst}"
                    if yr:
                        line += f" ({yr})"
                    if det:
                        line += f" | {det}"
                    if cfg["education"] == "centered":
                        p_edu = add_formatted_paragraph(line)
                        if p_edu:
                            p_edu.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    else:
                        add_formatted_paragraph(line, style="List Bullet")
                else:
                    add_formatted_paragraph(str(edu), style="List Bullet")
        elif isinstance(education, str):
            add_formatted_paragraph(education)

    # 8.5 CERTIFICATIONS
    # BUG FIX: resume_data["certifications"] was already being populated
    # earlier in this pipeline (see the profile_json merge above) and
    # rendered correctly in the frontend's live preview — but there was
    # never a section here to actually write it into the generated
    # DOCX/PDF, so it silently disappeared from the downloaded file even
    # though it showed up while editing.
    certifications = resume_data.get("certifications")
    if certifications:
        add_section_header("CERTIFICATIONS:")
        if isinstance(certifications, list) and cfg["certifications"] == "centered":
            p_cert = doc.add_paragraph()
            p_cert.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p_cert.add_run(" • ".join(str(c) for c in certifications))
        elif isinstance(certifications, list):
            for cert in certifications:
                add_formatted_paragraph(str(cert), style="List Bullet")
        else:
            add_formatted_paragraph(str(certifications))

    # 9. NON-TECHNICAL PROFICIENCIES
    non_tech = resume_data.get("non_technical_proficiencies")
    if non_tech:
        add_section_header("NON-TECHNICAL PROFICIENCIES:")
        if isinstance(non_tech, list):
            for nt in non_tech:
                add_formatted_paragraph(str(nt), style="List Bullet")
        else:
            add_formatted_paragraph(str(non_tech))

    # 10. ACHIEVEMENTS
    achievements = resume_data.get("achievements")
    if achievements:
        add_section_header("ACHIEVEMENTS:")
        if isinstance(achievements, list):
            for ach in achievements:
                add_formatted_paragraph(str(ach), style="List Bullet")
        else:
            add_formatted_paragraph(str(achievements))

    # 11. HOBBIES & INTEREST
    hobbies = resume_data.get("hobbies_and_interests") or resume_data.get("hobbies")
    if hobbies:
        add_section_header("HOBBIES & INTEREST:")
        if isinstance(hobbies, list):
            for h in hobbies:
                add_formatted_paragraph(str(h), style="List Bullet")
        else:
            add_formatted_paragraph(str(hobbies))

    # BUG FIX ("Skills Gap ... shouldn't be in the downloadable resume at
    # all"): this used to write a literal "SKILLS GAP (NOT IN PROFILE):
    # Skills requested in job description: X, Y, Z" section into the
    # actual DOCX — but the frontend's version of this (the orange Skills
    # Gap panel in ResumeRichPreview.tsx) is explicitly marked
    # `print:hidden` specifically because it's a generation-time review
    # aid ("here's what to still add before finalizing"), never meant to
    # reach the real document a consultant sends out. Handing a hiring
    # manager a resume that itself lists its own missing skills would be
    # actively counterproductive. Dropped entirely — resume_router.py
    # also now strips missing_skills from resume.data at finalize time,
    # so this is belt-and-suspenders for any other caller.

    _apply_resume_font(doc)
    doc.save(str(output_path))


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


async def _generate_docx_to_s3(resume_data, template, consultant_id, requirement_id, base_stem) -> str:
    """S3-ONLY FIX: build the DOCX in a throwaway temp dir, upload it to
    Spaces, and return the S3 KEY (stored in GeneratedResume.docx_path).
    Nothing is left on the server's disk. download_resume() and phase5's
    apply flow already fall back to download_file_from_s3() whenever
    docx_path is not a local file, so they work unchanged with a key."""
    from s3_service import upload_file_to_s3
    key = f"generated-resumes/{consultant_id}/{requirement_id}/{uuid.uuid4().hex}/{base_stem}.docx"
    err: list = []
    with tempfile.TemporaryDirectory(prefix="gen_resume_") as tmp:
        local = Path(tmp) / f"{base_stem}.docx"
        _generate_docx(resume_data, local, template=template)
        with open(local, "rb") as f:
            ok = await asyncio.to_thread(upload_file_to_s3, f, key, _DOCX_MIME, err)
    if not ok:
        raise RuntimeError(f"Spaces upload failed for {key}: {err[0] if err else 'unknown'}")
    return key


def _convert_to_pdf(docx_path: Path, pdf_path: Path) -> bool:
    """
    LibreOffice headless first (production), reportlab fallback (local dev).
    Returns True if PDF was created successfully.
    """
    # Try LibreOffice headless
    try:
        # BUG FIX: LibreOffice headless defaults to a single shared user
        # profile. When two conversions run concurrently (realistic here —
        # requests are handled via asyncio.to_thread on a thread pool,
        # and preview conversion now runs on every base-resume/tracker/
        # email-queue "View" click, not just resume generation), the
        # second invocation can fail to acquire the profile lock and
        # exit non-zero — a well-known LibreOffice headless failure mode.
        # That failure was previously indistinguishable from "LibreOffice
        # isn't installed" and silently fell back to the external-viewer
        # path with no visible error. Giving every call its own throwaway
        # profile directory removes the lock contention entirely.
        import tempfile
        with tempfile.TemporaryDirectory(prefix="lo_profile_") as profile_dir:
            result = subprocess.run(
                ["libreoffice", "--headless",
                 f"-env:UserInstallation=file://{profile_dir}",
                 "--convert-to", "pdf",
                 "--outdir", str(pdf_path.parent), str(docx_path)],
                capture_output=True, timeout=30, text=True,
            )
        if result.returncode == 0:
            lo_output = pdf_path.parent / (docx_path.stem + ".pdf")
            if lo_output.exists() and lo_output != pdf_path:
                lo_output.rename(pdf_path)
            elif lo_output.exists():
                pass  # already at correct path
            return pdf_path.exists()
        # BUG FIX: was result.stderr[:200] — too short to show the actual
        # LibreOffice error in most cases, making failures unfixable from
        # the logs alone.
        logger.warning(
            "LibreOffice failed (exit %s): %s | stdout: %s",
            result.returncode, result.stderr, result.stdout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("LibreOffice not available (%s), using reportlab fallback.", exc)

    # reportlab fallback
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
        from docx import Document as DocxDocument

        # Extract text from DOCX for the PDF
        try:
            docx_doc = DocxDocument(str(docx_path))
            paragraphs_text = [p.text for p in docx_doc.paragraphs if p.text.strip()]
        except Exception:
            paragraphs_text = ["Resume content — install LibreOffice for formatted PDF."]

        pdf_doc = SimpleDocTemplate(str(pdf_path), pagesize=letter)
        styles = getSampleStyleSheet()
        story = []
        for text in paragraphs_text[:50]:  # limit for safety
            story.append(Paragraph(text, styles["Normal"]))
            story.append(Spacer(1, 6))
        pdf_doc.build(story)
        return True
    except ImportError:
        logger.error("Neither LibreOffice nor reportlab available for PDF.")
        return False


# ---------------------------------------------------------------------------
# Download URL helpers
# ---------------------------------------------------------------------------

def _build_download_url(requirement_id: int, file_type: str) -> str:
    """Build the download endpoint URL for a file type (pdf or docx)."""
    return f"{BASE_URL}/api/consultant/requirements/{requirement_id}/resume/download/{file_type}"


def _build_download_urls(requirement_id: int) -> dict:
    """
    Build fresh download URLs.
    Frontend spec: 'fresh presigned URLs generated on every fetchResumeData call'
    and 'staleTime: 0 — NO URL caching allowed per spec'.
    URLs expire in 24h (displayed in DownloadButtonGroup component).
    """
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    return {
        "pdfUrl": _build_download_url(requirement_id, "pdf"),
        "docxUrl": _build_download_url(requirement_id, "docx"),
        "expiresAt": expires_at,
    }


# ---------------------------------------------------------------------------
# Response builders — exactly matching frontend DTO contracts
# ---------------------------------------------------------------------------

def _build_resume_data_dto(
    generated: GeneratedResume,
    requirement: Requirement,
) -> dict:
    """
    Build ResumeDataDTO matching frontend types/index.ts:
    { requirementId, requirementRole, clientName, jdText,
      atsScore, atsBreakdown, skillMatch, downloadUrls,
      generationAttempts, generated }
    """
    return {
        "requirementId": str(requirement.id),
        "requirementRole": requirement.role,
        "clientName": requirement.client or "",
        "jdText": requirement.job_description or "",
        "atsScore": float(generated.ats_score or 0),
        "atsBreakdown": {
            "keywordMatch": float(generated.ats_keyword_score or 0),
            "roleTitleMatch": float(generated.ats_role_score or 0),
            "formatScore": float(generated.ats_format_score or 0),
        },
        "skillMatch": {
            "matched": generated.ats_matched_keywords or [],
            "missing": generated.ats_missing_keywords or [],
        },
        "downloadUrls": _build_download_urls(requirement.id),
        "generationAttempts": generated.generation_attempt,
        "generated": True,
        "template": generated.template or "classic",
    }


def _build_generate_result_dto(
    generated: GeneratedResume,
    requirement_id: int,
) -> dict:
    """
    Build GenerateResumeResultDTO matching frontend types/index.ts:
    { requirementId, atsScore, atsBreakdown, skillMatch,
      downloadUrls, generationAttempts }
    """
    return {
        "requirementId": str(requirement_id),
        "atsScore": float(generated.ats_score or 0),
        "atsBreakdown": {
            "keywordMatch": float(generated.ats_keyword_score or 0),
            "roleTitleMatch": float(generated.ats_role_score or 0),
            "formatScore": float(generated.ats_format_score or 0),
        },
        "skillMatch": {
            "matched": generated.ats_matched_keywords or [],
            "missing": generated.ats_missing_keywords or [],
        },
        "downloadUrls": _build_download_urls(requirement_id),
        "generationAttempts": generated.generation_attempt,
        "template": generated.template or "classic",
    }


# ---------------------------------------------------------------------------
# Core generation pipeline
# ---------------------------------------------------------------------------

async def _run_generation_pipeline(
    db: AsyncSession,
    consultant: Consultant,
    requirement: Requirement,
    match: RequirementConsultantMatch,
    current_user: User,
    attempt: int = 1,
    template: str = "classic",
) -> GeneratedResume:
    """
    Full Phase 6 pipeline per doc flow:
    AI Tailor → Validate → ATS Score → if <80 retry once → DOCX → PDF → store
    Max attempts: 3 (matching frontend MAX_ATTEMPTS = 3).
    """
    # Load experiences (batch — no N+1)
    exp_result = await db.execute(
        select(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == consultant.id)
        .order_by(ConsultantExperience.sort_order.asc())
    )
    experiences = exp_result.scalars().all()

    matched_skills = match.matched_skills or []
    missing_skills = match.missing_skills or []

    logger.info(
        "AI resume generation: consultant_id=%s requirement_id=%s attempt=%d",
        consultant.id, requirement.id, attempt,
    )

    # ── Step 1: Call AI ───────────────────────────────────────────────────
    resume_data = await _call_ai_tailoring(
        consultant, experiences, requirement, matched_skills, missing_skills, db
    )

    # ── Step 2: Validate — reject invented skills ─────────────────────────
    resume_data, generation_notes = _validate_resume_output(resume_data, consultant)

    # ── Step 3: Build resume text for ATS scoring ─────────────────────────
    resume_text_parts = [
        resume_data.get("summary", ""),
        " ".join(resume_data.get("skills", [])),
        requirement.role,
    ]
    for exp in resume_data.get("experience", []):
        resume_text_parts.append(exp.get("role", ""))
        resume_text_parts.append(" ".join(exp.get("bullets", [])))
    resume_text = " ".join(resume_text_parts)

    # ── Step 4: ATS score ─────────────────────────────────────────────────
    jd_skills = matched_skills + missing_skills
    ats_total, kw_score, role_score, fmt_score, ats_matched, ats_missing = _ats_score(
        jd_skills, resume_text, requirement.role
    )
    logger.info("ATS score=%s attempt=%d consultant_id=%s", ats_total, attempt, consultant.id)

    # ── Step 5: One retry if below threshold (per doc Task 3) ─────────────
    if ats_total < ATS_PASS_THRESHOLD and attempt < MAX_GENERATION_ATTEMPTS:
        logger.info("ATS %s < %s — retrying (attempt %d)", ats_total, ATS_PASS_THRESHOLD, attempt + 1)
        return await _run_generation_pipeline(
            db, consultant, requirement, match, current_user, attempt=attempt + 1, template=template
        )

    final_status = "READY" if ats_total >= ATS_PASS_THRESHOLD else "NEEDS_REVIEW"
    if final_status == "NEEDS_REVIEW":
        logger.warning(
            "ATS %s < %s after %d attempts — NEEDS_REVIEW consultant_id=%s",
            ats_total, ATS_PASS_THRESHOLD, attempt, consultant.id,
        )

    # ── Step 6: Build filename (Task 5) ──────────────────────────────────
    full_name = (consultant.full_name or "").strip()
    name_parts = full_name.split() if full_name else ["", ""]
    first_name = name_parts[0] if name_parts else ""
    last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""

    base_filename_with_ext = _build_resume_filename(
        first_name=first_name,
        last_name=last_name,
        role=requirement.role,
        client_name=requirement.client,
        vendor_name=requirement.vendor,
        years_exp=consultant.total_experience_years,
    )
    # base_filename_with_ext ends in .pdf per doc — strip for DOCX variant
    base_stem = base_filename_with_ext.removesuffix(".pdf")

    # ── Step 7: Generate DOCX ─────────────────────────────────────────────
    # BUG FIX ("need all in DOCX only for consistency"): this used to also
    # run _convert_to_pdf() (LibreOffice) and upload a second PDF artifact
    # right after — that's a second lossy conversion step (per the same
    # reasoning already applied to resume_router.py's Resume model: DOCX
    # preserves template formatting, a LibreOffice PDF conversion doesn't
    # reliably), plus a whole extra failure mode ("Install LibreOffice on
    # the server for PDF generation") for a file nothing downstream
    # actually needs once DOCX is the only supported format. DOCX is now
    # the only artifact this pipeline produces.
    try:
        docx_path = await _generate_docx_to_s3(resume_data, template, consultant.id, requirement.id, base_stem)
        logger.info("DOCX uploaded to Spaces: %s", docx_path)
    except Exception as exc:
        logger.error("DOCX generation failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to generate DOCX: {exc}")

    # ── Step 9: Mark previous versions non-final ─────────────────────────
    await db.execute(
        update(GeneratedResume)
        .where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement.id,
            GeneratedResume.is_final == True,
        )
        .values(is_final=False)
    )

    # ── Step 10: Save generated_resume record ────────────────────────────
    generated = GeneratedResume(
        consultant_id=consultant.id,
        requirement_id=requirement.id,
        created_by_user_id=current_user.id,
        ai_model=ANTHROPIC_MODEL,
        generation_notes=generation_notes,
        generation_attempt=attempt,
        resume_content=resume_data,
        ats_score=ats_total,
        ats_keyword_score=kw_score,
        ats_role_score=role_score,
        ats_format_score=fmt_score,
        ats_matched_keywords=ats_matched,
        ats_missing_keywords=ats_missing,
        docx_path=str(docx_path),
        pdf_path=None,
        pdf_url=None,
        filename=base_filename_with_ext,
        status=final_status,
        generation_status="COMPLETED" if final_status == "READY" else final_status,
        is_final=True,
        template=template,
    )
    db.add(generated)

    # ── Step 11: Update resume status ────────────────────────────────────
    # resume_status is independent of `status` now — this only ever tracks
    # resume-generation progress. It never overwrites `status`, so the
    # matching engine's MATCHING/APPLIED/REJECTED/NOT_ELIGIBLE state can't
    # be clobbered by a resume being generated, and vice versa.
    match.resume_status = "READY_TO_APPLY" if final_status == "READY" else "RESUME_GENERATED"

    await db.commit()
    await db.refresh(generated)

    logger.info(
        "Generation complete: id=%s ats=%s status=%s match_status=%s resume_status=%s",
        generated.id, ats_total, final_status, match.status, match.resume_status,
    )
    return generated


# ---------------------------------------------------------------------------
# Task 1 — Generate Resume API
# ---------------------------------------------------------------------------

@router.post(
    "/api/consultant/requirements/{requirement_id}/generate-resume",
    summary="Generate AI-tailored resume (Task 1) — returns GenerateResumeResultDTO",
)
async def generate_resume(
    requirement_id: int,
    template: str = "classic",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    CONSULTANT role only — per doc code example: require_role('CONSULTANT').
    Returns GenerateResumeResultDTO matching frontend types/index.ts.

    BUG FIX ("tailored resume — missing experience style, consider all
    templates"): `template` used to not exist as a parameter anywhere in
    this endpoint at all — every generation was hardcoded to "classic" no
    matter what. Query param (not a request body) so existing callers
    that POST with no body at all keep working unchanged.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)
    match = await _get_match_or_404(db, requirement_id, consultant.id)

    # Check max attempts — frontend MAX_ATTEMPTS = 3
    existing_count_result = await db.execute(
        select(func.count()).select_from(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
        )
    )
    existing_count = existing_count_result.scalar_one() or 0
    if existing_count >= MAX_GENERATION_ATTEMPTS:
        raise HTTPException(
            status_code=422,
            detail=f"Maximum {MAX_GENERATION_ATTEMPTS} generation attempts reached for this requirement.",
        )

    # Validate prerequisites
    # BUG FIX: this only checked base_resume_text/primary_skills — it never
    # looked at experience or education at all, so a consultant with a
    # skills list but no experience/education entries sailed through this
    # check and got an AI call that produced a mostly-empty resume. Build
    # the same resume_info the AI call itself will use and check all three
    # required sections (skills, experience, education) up front.
    exp_result = await db.execute(
        select(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == consultant.id)
        .order_by(ConsultantExperience.sort_order.asc())
    )
    experiences_for_check = exp_result.scalars().all()
    profile_resume_info = _build_profile_resume_info(
        consultant, experiences_for_check, current_user.resume_info or {}
    )
    missing_fields = get_missing_resume_fields(profile_resume_info)
    if missing_fields:
        raise HTTPException(
            status_code=422,
            detail={
                "message": missing_fields_message(missing_fields),
                "missing_fields": missing_fields,
            },
        )
    if not requirement.job_description:
        raise HTTPException(
            status_code=422,
            detail="This requirement has no job description. Cannot generate a tailored resume.",
        )

    generated = await _run_generation_pipeline(
        db=db,
        consultant=consultant,
        requirement=requirement,
        match=match,
        current_user=current_user,
        attempt=existing_count + 1,
        template=template,
    )

    try:
        from phase5 import _broadcast_event
        await _broadcast_event("resume_generated", {
            "resume_id": str(generated.id),
            "consultant_id": str(consultant.id),
            "requirement_id": str(requirement_id),
            "status": generated.generation_status,
            "ats_score": float(generated.ats_score) if generated.ats_score is not None else None,
        })
    except ImportError:
        pass

    return _build_generate_result_dto(generated, requirement_id)


# ---------------------------------------------------------------------------
# Task 6 — Resume Preview APIs (GET endpoints)
# ---------------------------------------------------------------------------

@router.get(
    "/api/consultant/requirements/{requirement_id}/resume",
    summary="Get current resume data — returns ResumeDataDTO (fresh download URLs every call)",
)
async def get_resume(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns ResumeDataDTO exactly matching frontend types/index.ts.
    staleTime: 0 in frontend — fresh download URLs on every call per spec.
    Returns null-equivalent (404) if no resume exists → frontend redirects to dashboard.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    return _build_resume_data_dto(generated, requirement)


class GeneratedResumeContentDTO(BaseModel):
    resumeContent: dict
    requirementRole: str
    clientName: str
    # BUG FIX ("tailored resume — after finalize, view/download missing
    # experience style"): this DTO never included template at all, so
    # GeneratedResumeEditorPage.tsx's `resume?.template` was always
    # undefined and silently fell back to "classic" in its own preview —
    # completely independent of whatever the actual saved resume used,
    # even after every other piece of this fix. Last missing link.
    template: str = "classic"


@router.get(
    "/api/consultant/requirements/{requirement_id}/resume/content",
    response_model=GeneratedResumeContentDTO,
    summary="Get the editable structured content behind a tailored resume",
)
async def get_resume_content(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    NEW: powers the dashboard's Edit action for tailored resumes. Nothing
    previously exposed resume_content — only the PDF/DOCX and ATS
    breakdown, via get_resume above. Same authorization lookup as that
    endpoint, just returning the structured JSON instead of file links.
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    return GeneratedResumeContentDTO(
        resumeContent=generated.resume_content or {},
        requirementRole=requirement.role,
        clientName=requirement.client or "",
        template=generated.template or "classic",
    )


class UpdateGeneratedResumeRequest(BaseModel):
    resumeContent: dict
    # BUG FIX ("tailored resume — missing experience style, consider all
    # templates"): same gap as generate_resume — no way to ever set or
    # change a template for this resume. Optional so existing callers
    # that only send resumeContent keep the resume's current template
    # unchanged rather than silently resetting it.
    template: Optional[str] = None


@router.put(
    "/api/consultant/requirements/{requirement_id}/resume/content",
    summary="Save edits to a tailored resume and regenerate its PDF/DOCX",
)
async def update_resume_content(
    requirement_id: int,
    request: UpdateGeneratedResumeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    NEW: the dashboard previously had no way to edit a tailored resume at
    all — this saves the edited content AND regenerates the actual
    downloadable files, so the PDF/DOCX a consultant downloads always
    matches what they last edited. Re-scores ATS against the same
    requirement/match so the score stays meaningful after edits, using
    the same pipeline as initial generation (_generate_docx,
    _convert_to_pdf, upload_file_to_s3).
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)
    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    resume_data = request.resumeContent
    generated.resume_content = resume_data

    # Re-score against the same requirement/match this resume was
    # originally tailored for, so editing doesn't silently zero the score.
    match_result = await db.execute(
        select(RequirementConsultantMatch).where(
            RequirementConsultantMatch.consultant_id == consultant.id,
            RequirementConsultantMatch.requirement_id == requirement_id,
        )
    )
    match = match_result.scalars().first()
    matched_skills = (match.matched_skills if match else None) or []
    missing_skills = (match.missing_skills if match else None) or []
    jd_skills = matched_skills + missing_skills

    resume_text_parts = [
        resume_data.get("summary", ""),
        " ".join(resume_data.get("skills", [])),
        requirement.role,
    ]
    for exp in resume_data.get("experience", []):
        resume_text_parts.append(exp.get("role", ""))
        resume_text_parts.append(" ".join(exp.get("bullets", [])))
    resume_text = " ".join(resume_text_parts)

    if jd_skills:
        ats_total, kw_score, role_score, fmt_score, ats_matched, ats_missing = _ats_score(
            jd_skills, resume_text, requirement.role
        )
        generated.ats_score = ats_total
        generated.ats_keyword_score = kw_score
        generated.ats_role_score = role_score
        generated.ats_format_score = fmt_score
        generated.ats_matched_keywords = ats_matched
        generated.ats_missing_keywords = ats_missing

    # Rebuild the actual files from the edited content — same file layout
    # and naming as initial generation, so download links keep working.
    full_name = (consultant.full_name or "").strip()
    name_parts = full_name.split() if full_name else ["", ""]
    first_name = name_parts[0] if name_parts else ""
    last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""

    base_filename_with_ext = _build_resume_filename(
        first_name=first_name,
        last_name=last_name,
        role=requirement.role,
        client_name=requirement.client,
        vendor_name=requirement.vendor,
        years_exp=consultant.total_experience_years,
    )
    base_stem = base_filename_with_ext.removesuffix(".pdf")

    # BUG FIX ("tailored resume — missing experience style"): update the
    # stored template if the caller sent one, then always regenerate
    # using generated.template (never the hardcoded classic default) —
    # same read-after-write pattern the admin Resume model already uses.
    if request.template is not None:
        generated.template = request.template

    try:
        docx_path = await _generate_docx_to_s3(
            resume_data, generated.template or "classic", consultant.id, requirement.id, base_stem
        )
    except Exception as exc:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to regenerate DOCX: {exc}")

    generated.filename = base_filename_with_ext
    generated.docx_path = str(docx_path)
    generated.pdf_path = None
    generated.generation_status = "COMPLETED"

    await db.commit()
    await db.refresh(generated)

    return _build_resume_data_dto(generated, requirement)


@router.get(
    "/api/consultant/requirements/{requirement_id}/resume/history",
    summary="Get all generation attempts — returns ResumeHistoryDTO",
)
async def get_resume_history(
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns ResumeHistoryDTO matching frontend types/index.ts:
    { requirementId, attempts: [{ attemptNumber, atsScore, generatedAt }] }
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    result = await db.execute(
        select(GeneratedResume)
        .where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
        )
        .order_by(GeneratedResume.created_at.asc())
    )
    resumes = result.scalars().all()

    attempts = [
        {
            "attemptNumber": r.generation_attempt,
            "atsScore": float(r.ats_score or 0),
            "generatedAt": r.created_at.isoformat() if r.created_at else "",
        }
        for r in resumes
    ]

    return {
        "requirementId": str(requirement_id),
        "attempts": attempts,
    }


@router.get(
    "/api/consultant/requirements/{requirement_id}/resume/download/{file_type}",
    summary="Download resume file (pdf or docx) — serves actual file",
    response_class=FileResponse,
)
async def download_resume(
    requirement_id: int,
    file_type: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Serves the actual DOCX file.
    Frontend DownloadButtonGroup and ResumeActionCell both link to this URL.
    file_type must be 'docx' — PDF generation was removed (DOCX-only now,
    for consistency with the admin Resume model's file handling, which
    dropped its own LibreOffice PDF-conversion step for the same reason:
    it didn't reliably preserve template formatting).
    """
    _require_role(current_user, "CONSULTANT")
    consultant = await _get_consultant_for_user(db, current_user)

    if file_type == "pdf":
        raise HTTPException(
            status_code=410,
            detail="PDF downloads have been removed — resumes are now DOCX-only. Use file_type=docx.",
        )
    if file_type != "docx":
        raise HTTPException(status_code=422, detail="file_type must be 'docx'")

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant.id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    file_path = generated.docx_path

    # generated.filename is always stored ending in ".pdf" (see
    # _build_resume_filename — it hardcodes the suffix, a leftover from
    # when PDF was the primary format); force the extension to .docx
    # regardless of what's stored, since that's the only format served now.
    stored_name = generated.filename or Path(file_path).name
    stem = stored_name.rsplit(".", 1)[0] if "." in stored_name else stored_name
    correct_filename = f"{stem}.docx"

    if file_path and not Path(file_path).exists():
        from s3_service import download_file_from_s3
        body, content_type = await asyncio.to_thread(download_file_from_s3, file_path)
        if body:
            from fastapi.responses import Response
            return Response(
                content=body,
                media_type=content_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={
                    "Content-Disposition":
                        f'attachment; filename="{correct_filename}"'
                },
            )

    if not file_path or not Path(file_path).exists():
        raise HTTPException(
            status_code=404,
            detail="DOCX file not available.",
        )

    return FileResponse(
        path=file_path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=correct_filename,
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/api/recruiter/consultants/{consultant_id}/requirements/{requirement_id}/resume",
    summary="Get resume data for a consultant (recruiter/admin view) — returns ResumeDataDTO",
)
async def get_resume_recruiter_view(
    consultant_id: int,
    requirement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Recruiter/Admin view. Enforces recruiter→consultant mapping for RECRUITER role.
    Returns same ResumeDataDTO shape as the consultant endpoint.
    """
    _require_role(current_user, "RECRUITER", "ADMIN")

    if current_user.role == "RECRUITER":
        mapping_result = await db.execute(
            select(RecruiterConsultant).where(
                RecruiterConsultant.recruiter_id == current_user.id,
                RecruiterConsultant.consultant_id == consultant_id,
                RecruiterConsultant.is_active == True,
            )
        )
        if not mapping_result.scalars().first():
            raise HTTPException(status_code=403, detail="Consultant not assigned to this recruiter")

    requirement = await _get_requirement_or_404(db, requirement_id)

    result = await db.execute(
        select(GeneratedResume).where(
            GeneratedResume.consultant_id == consultant_id,
            GeneratedResume.requirement_id == requirement_id,
            GeneratedResume.is_final == True,
        )
    )
    generated = result.scalars().first()
    if not generated:
        raise HTTPException(status_code=404, detail="No generated resume found.")

    return _build_resume_data_dto(generated, requirement)