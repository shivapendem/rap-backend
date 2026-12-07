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

logger = logging.getLogger("phase6")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
ATS_PASS_THRESHOLD = 80
MAX_GENERATION_ATTEMPTS = 3
RESUME_UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "uploads/resumes"))
BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")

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


def _skill_in_text(skill: str, text_lower: str) -> bool:
    s = (skill or "").strip().lower()
    if not s or not text_lower:
        return False
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(s) + r"(?![a-z0-9+#])", text_lower))


def _ats_score(
    jd_skills: List[str],
    resume_text: str,
    role: str,
) -> tuple[float, float, float, float, List[str], List[str]]:
    """
    Verbatim from Phase 6 doc Task 3 code example.
    Returns (total, keyword_score, role_score, format_score, matched, missing).
    """
    resume_lower = (resume_text or "").lower()
    matched = [s for s in jd_skills if _skill_in_text(s, resume_lower)]
    missing = [s for s in jd_skills if not _skill_in_text(s, resume_lower)]
    keyword_score = len(matched) / max(len(jd_skills), 1) * 70
    role_score = 15.0 if _skill_in_text(role, resume_lower) else 5.0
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

