import os
import io
import json
import re
import uuid
import math
import asyncio
from collections import OrderedDict as _OrderedDict
from typing import Optional, List
from pathlib import Path
from datetime import datetime, timezone, date, timedelta
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
from fastapi.responses import Response
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import true, func, or_, and_
from sqlalchemy.orm import load_only

from database import get_db
from models import User, Resume, ConsultantExperience, Consultant, RecruiterConsultant
from experience_order import renumber_experiences_chronologically, sort_experiences_chronologically
from auth import get_current_user
from s3_service import upload_file_to_s3, generate_presigned_url, delete_file_from_s3, download_file_from_s3, get_s3_file_metadata
from claude_service import generate_tailored_resume, categorize_skills_with_tier
from phase8_ai_usage_service import save_openai_rate_limits
from resume_validation import get_missing_resume_fields, missing_fields_message
from phase3 import _extract_text_from_docx
from contact_format import format_us_phone, normalize_linkedin_url
from permission_service import RECRUITER_CAN_TARGET_ANY_CONSULTANT
from .schemas import BaseResumeContentDTO, BaseResumeContentUpdateRequest
from .helpers import _build_resume_info, _regen_in_flight

_HEURISTIC_SECTION_HEADERS = [
    ("career_objective", re.compile(r'^(?:career\s+objective|professional\s+summary)\s*:?$', re.I)),
    ("technical_proficiencies", re.compile(r'^technical\s+proficienc(?:y|ies)\s*:?$', re.I)),
    ("experience", re.compile(r'^(?:experience|work\s+experience|professional\s+experience)\s*:?$', re.I)),
    ("educational_background", re.compile(r'^educational\s+background\s*:?$|^education\s*:?$', re.I)),
]
_HEURISTIC_ASSOCIATED_RE = re.compile(r'^Associated with\s+(.+?)\s*\(([^)]*)\)\s*$', re.I)
_HEURISTIC_DESIGNATION_RE = re.compile(r'^Designation:\s*(.+)$', re.I)
_HEURISTIC_EDU_LINE_RE = re.compile(
    r'(university|college|institute|bachelor|master|b\.?tech|m\.?tech|b\.?s\.?c?\b|m\.?s\.?c?\b|ph\.?d|diploma).*\(\d{4}\)\s*$',
    re.I,
)


_GENERIC_SECTION_ALIASES = {
    "summary": (
        "professional summary", "summary", "career summary", "profile", "professional profile",
        "profile summary", "executive summary", "career objective", "objective", "about me",
        "summary of qualifications", "professional overview", "overview", "highlights",
        "key highlights", "career highlights",
    ),
    "skills": (
        "technical skills", "skills", "key skills", "core competencies", "technical proficiencies",
        "technical proficiency", "skill set", "skillset", "technical expertise", "areas of expertise",
        "tools & technologies", "tools and technologies", "technologies", "technical summary",
    ),
    "experience": (
        "professional experience", "work experience", "experience", "employment history",
        "work history", "career history", "relevant experience", "employment",
    ),
    "education": (
        "education", "educational background", "academic background", "academic qualifications",
        "educational qualifications", "education & certifications", "education and certifications",
        "academics", "education details", "academic details", "educational details",
    ),
    "certifications": (
        "certifications", "certification", "certificates", "licenses & certifications",
        "licenses and certifications", "professional certifications",
    ),
    "projects": ("projects", "key projects", "academic projects", "personal projects"),
}
_GENERIC_HEADER_LOOKUP = {alias: key for key, aliases in _GENERIC_SECTION_ALIASES.items() for alias in aliases}

_G_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
_G_DATE = rf"(?:{_G_MONTH}\s*[,']?\s*\d{{2,4}}|\d{{1,2}}/\d{{2,4}}|\d{{4}})"
_G_END = rf"(?:{_G_DATE}|(?:to\s+)?(?:present|current|now|ongoing|date)|till\s+date)"
_G_RANGE_RE = re.compile(rf"\(?\b({_G_DATE})\s*(?:–|—|-|to|until|till)\s*({_G_END})\b\)?", re.I)
_G_TITLE_WORDS_RE = re.compile(
    r"\b(engineer|developer|analyst|manager|consultant|architect|lead|scientist|specialist|"
    r"administrator|admin|intern|designer|director|tester|associate|officer|programmer|head|"
    r"owner|master|coordinator|executive|support|sre|devops|qa)\b", re.I)
_G_EMAIL_RE = re.compile(r"[\w.\-+]+@[\w\-]+(?:\.[\w\-]+)+")
_G_PHONE_RE = re.compile(r"(\+?\d[\d\s\-().]{7,}\d)")
_G_LINKEDIN_RE = re.compile(r"(?:https?://)?(?:[\w-]+\.)?linkedin\.com/\S+", re.I)
_G_GITHUB_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/\S+", re.I)
_G_BULLET_PREFIX_RE = re.compile(r"^[\u2022\u25cf\u25aa\u25a0\u2023\u2043\u27a2\u2713\u2714\-\*\u00b7o]\s+")
_G_RESP_MARKER_RE = re.compile(r"^(?:roles?\s*(?:&|and)\s*)?responsibilities\s*:?$", re.I)
_G_PROJECT_RE = re.compile(r"^project(?:\s+name)?\s*[:\-–]\s*(.+)$", re.I)
_G_COMPANY_PREFIX_RE = re.compile(r"^(?:client|company|employer|organization)\s*:\s*", re.I)
_G_ROLE_PREFIX_RE = re.compile(r"^(?:role|designation|title|position|job\s+title)\s*:\s*", re.I)
_G_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z.'\-]*(?:\s+[A-Za-z][A-Za-z.'\-]*){1,4}$")
_G_EDU_WORDS_RE = re.compile(
    r"\b(university|college|institute|school|bachelor|master|b\.?\s?tech|m\.?\s?tech|b\.?e\b|"
    r"m\.?e\b|b\.?sc?|m\.?sc?|mba|mca|bca|ph\.?d|diploma|degree)\b", re.I)


_MONTH_YEAR_FORMATS = ("%b %Y", "%B %Y")


_BASE_STYLE_OK_MAX = 2000
_BASE_STYLE_OK: _OrderedDict[tuple, bool] = _OrderedDict()


def _deep_extract_text_from_docx(file_bytes: bytes) -> str:
    """
    FALLBACK ONLY -- used when phase3._extract_text_from_docx returns
    nothing. That extractor reads doc.paragraphs + doc.tables, which misses
    text living in text boxes/shapes, content controls (w:sdt), nested
    tables and page headers/footers -- common in designed resume templates
    (name/contact in the header, sections in text boxes). For those files
    it returned "", the upload stored data={"raw_text": ""}, the GET
    backfill skipped it (nothing to parse), and the Edit page rendered a
    completely blank form.

    This walks every w:t in the XML in document order (headers first, then
    body, then footers), groups runs by their nearest enclosing paragraph,
    and skips mc:Fallback branches so text boxes aren't duplicated. It is
    never used when the normal extractor finds text, so every resume that
    already extracted fine keeps byte-identical raw_text.
    """
    try:
        from docx import Document
        from docx.oxml.ns import qn

        doc = Document(io.BytesIO(file_bytes))
        W_P, W_T, W_TAB, W_BR = qn("w:p"), qn("w:t"), qn("w:tab"), qn("w:br")
        MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"

        def _lines_from(root) -> list:
            paras = {}   # nearest w:p element -> list of text pieces (insertion-ordered)
            for node in root.iter(W_T, W_TAB, W_BR):
                if any(anc.tag == MC_FALLBACK for anc in node.iterancestors()):
                    continue
                para = next(node.iterancestors(W_P), None)
                if para is None:
                    continue
                if node.tag == W_T:
                    piece = node.text or ""
                elif node.tag == W_TAB:
                    piece = "\t"
                else:
                    piece = "\n"
                paras.setdefault(para, []).append(piece)
            out = []
            for pieces in paras.values():
                for line in "".join(pieces).split("\n"):
                    line = line.strip()
                    if line:
                        out.append(line)
            return out

        header_lines, footer_lines, seen_parts = [], [], set()
        for section in doc.sections:
            for hf, bucket in ((section.header, header_lines), (section.footer, footer_lines)):
                try:
                    if hf.is_linked_to_previous:
                        continue
                    part_id = id(hf.part)
                    if part_id in seen_parts:
                        continue
                    seen_parts.add(part_id)
                    bucket.extend(_lines_from(hf._element))
                except Exception:
                    continue

        lines = header_lines + _lines_from(doc.element.body) + footer_lines
        deduped = [l for i, l in enumerate(lines) if i == 0 or l != lines[i - 1]]
        return "\n".join(deduped).replace("\x00", "")
    except Exception as exc:
        print(f"Deep DOCX text extraction failed: {exc}")
        return ""


def _heuristic_parse_resume_text(text: str) -> Optional[dict]:
    """
    Free, non-AI fallback for turning base_resume_text into the same
    structured shape parse_resume_text_to_structured_data produces —
    used when the Claude call is unavailable (e.g. billing/credits, no
    API key). Only understands the specific template these base resumes
    follow: Name / contact line / "CAREER OBJECTIVE:" / "TECHNICAL
    PROFICIENCIES:" (a table, so its actual content — regardless of
    where the header sits — is appended after every other paragraph by
    phase3.py's _extract_text_from_docx; see the pairs picked up at the
    end below) / "EXPERIENCE:" ("Associated with X (dates)" +
    "Designation: Y" + bullet lines per role) / "EDUCATIONAL
    BACKGROUND:". Returns None if the text doesn't contain any of these
    headers, so the caller knows to leave base_resume_content unset
    (and retry via AI later) rather than saving a bad guess.
    """
    if not text or not text.strip():
        return None
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if len(lines) < 3:
        return None

    header_positions = []
    for idx, line in enumerate(lines):
        for key, pattern in _HEURISTIC_SECTION_HEADERS:
            if pattern.match(line):
                header_positions.append((key, idx))
                break
    if not header_positions:
        return None

    first_header_idx = header_positions[0][1]
    name = lines[0] if first_header_idx > 0 else "Unknown"
    contact_line = lines[1] if first_header_idx > 1 else ""

    email = ""
    phone = ""
    linkedin = ""
    if contact_line:
        m = re.search(r'[\w.\-+]+@[\w.\-]+\.\w+', contact_line)
        if m:
            email = m.group(0)
        m = re.search(r'(\+?\d[\d\s\-().]{7,}\d)', contact_line)
        if m:
            phone = m.group(1).strip()
        m = re.search(r'https?://\S+', contact_line)
        if m:
            linkedin = m.group(0).rstrip('.,')

    boundaries = header_positions + [("__end__", len(lines))]
    sections: dict = {}
    for i, (key, start) in enumerate(header_positions):
        _, end = boundaries[i + 1]
        sections[key] = lines[start + 1:end]

    career_objective = " ".join(sections.get("career_objective", [])).strip()

    experience = []
    current = None
    for line in sections.get("experience", []):
        m = _HEURISTIC_ASSOCIATED_RE.match(line)
        if m:
            if current:
                experience.append(current)
            dates = m.group(2).strip()
            start_date, sep, end_date = dates.partition("–")
            if not sep:
                start_date, sep, end_date = dates.partition("-")
            current = {
                "client": m.group(1).strip(),
                "role": "",
                # ResumeRichPreview/ResumeEditorPage's ResumeData type reads
                # exp.start/exp.end (not start_date/end_date) — using the
                # wrong keys here meant dates parsed fine but silently never
                # rendered anywhere.
                "start": start_date.strip(),
                "end": end_date.strip() if sep else "",
                "location": "",
                "bullets": [],
            }
            continue
        m = _HEURISTIC_DESIGNATION_RE.match(line)
        if m and current is not None:
            current["role"] = m.group(1).strip()
            continue
        if current is not None:
            current["bullets"].append(line)
    if current:
        experience.append(current)

    # Resumes generated in the newer layout ("Client – Location" / "Role
    # <tab> dates" / "Project: ..." / "Roles & Responsibilities") have no
    # "Associated with" lines. Rather than return a result with every job
    # lost, hand those to the generic parser, which understands that
    # layout (None from it still lets callers fall back to the AI parser).
    if sections.get("experience") and not experience:
        return _generic_parse_resume_text(text)

    # Whatever's left after the last recognized section's content is the
    # flattened technical-proficiencies table (see docstring above). When
    # "Educational Background" is that last section there's no header to
    # bound where the degree entries end and the table begins, so only
    # lines that actually look like a degree entry (mentions a
    # university/degree and ends in a "(YYYY)") are kept as education;
    # everything after the run of those is treated as trailing table
    # content instead of being swallowed into education.
    last_key, last_start = header_positions[-1]
    last_section_lines = sections.get(last_key, [])

    if last_key == "educational_background":
        education = []
        consumed = 0
        for line in last_section_lines:
            if _HEURISTIC_EDU_LINE_RE.search(line):
                education.append({"degree": line, "institution": "", "year": ""})
                consumed += 1
            else:
                break
        if not education and last_section_lines:
            education.append({"degree": last_section_lines[0], "institution": "", "year": ""})
            consumed = 1
        trailing = last_section_lines[consumed:]
    else:
        education = [
            {"degree": line, "institution": "", "year": ""}
            for line in sections.get("educational_background", [])
        ]
        trailing = last_section_lines

    technical_proficiencies = []
    if trailing and len(trailing) % 2 == 0:
        for i in range(0, len(trailing), 2):
            technical_proficiencies.append({"category": trailing[i], "skills": trailing[i + 1]})
    elif trailing:
        technical_proficiencies.append({"category": "Skills", "skills": ", ".join(trailing)})

    return {
        "name": name,
        "email": email,
        "phone": phone,
        "location": "",
        "linkedin": linkedin,
        "github": "",
        "career_objective": career_objective,
        "summary": "",
        "technical_proficiencies": technical_proficiencies,
        "skills": [],
        "experience": experience,
        "education": education,
        "certifications": [],
        "generation_notes": "Parsed automatically from plain text (no AI used) — please review for accuracy.",
    }


def _generic_header_key(line: str) -> Optional[str]:
    norm = re.sub(r"\s+", " ", line.strip().strip(":").strip()).lower()
    if len(norm.split()) > 6:
        return None
    return _GENERIC_HEADER_LOOKUP.get(norm)


def _generic_looks_like_unknown_header(line: str) -> bool:
    # ALL-CAPS short line with no separators, e.g. "AWARDS", "PUBLICATIONS".
    s = line.strip().strip(":")
    letters = re.sub(r"[^A-Za-z]", "", s)
    return (
        bool(letters) and letters.isupper() and len(s.split()) <= 4
        and not re.search(r"[–—|,@\d]|\s-\s", s)
    )


def _generic_clean_bullet(line: str) -> str:
    return _G_BULLET_PREFIX_RE.sub("", line).strip()


def _generic_parse_resume_text(text: str) -> Optional[dict]:
    if not text or not text.strip():
        return None
    lines = [re.sub(r"[ \t]+", " ", l).strip() for l in text.replace("\r", "").split("\n")]
    lines = [l for l in lines if l]
    n = len(lines)
    if n < 5:
        return None

    placed = set()

    # --- name --------------------------------------------------------------
    # Usually line 0. Some templates put contact details first and the name
    # in a header table (which the extractor appends at the very END), so
    # otherwise accept a name-like line whose words all appear in the
    # email's local part (e.g. "DIVYA KATTA" <-> divyareddykatta99@...).
    def _name_like(l):
        return (
            len(l) <= 60 and _G_NAME_RE.match(l) is not None
            and _generic_header_key(l) is None and not _G_TITLE_WORDS_RE.search(l)
        )
    name, name_idx = "", None
    if _name_like(lines[0]):
        name_idx = 0
    else:
        em = next((m.group(0) for l in lines[:6] for m in [_G_EMAIL_RE.search(l)] if m), "")
        local = re.sub(r"[^a-z]", "", em.split("@")[0].lower())
        if local:
            for idx, l in enumerate(lines):
                if _name_like(l):
                    words = [re.sub(r"[^a-z]", "", w.lower()) for w in l.split()]
                    if all(len(w) >= 2 and w in local for w in words):
                        name_idx = idx
                        break
    if name_idx is None:
        return None
    name = lines[name_idx].title() if lines[name_idx].isupper() else lines[name_idx]
    placed.add(name_idx)
    # A job-title line right after a name found in a header table is the
    # headline (e.g. "DIVYA KATTA" / "Azure Data Engineer").
    headline_after_name = None
    if name_idx > 0 and name_idx + 1 < n and _G_TITLE_WORDS_RE.search(lines[name_idx + 1]) and len(lines[name_idx + 1].split()) <= 8:
        headline_after_name = name_idx + 1
        placed.add(headline_after_name)

    # --- section headers -----------------------------------------------------
    section_of = [None] * n        # section key for each line (None = before first header)
    current = None
    for i in range(0, n):
        if i in placed:
            continue
        key = _generic_header_key(lines[i])
        if key:
            current = key
            placed.add(i)
            section_of[i] = "__header__"
            continue
        if _generic_looks_like_unknown_header(lines[i]):
            current = "__unknown__"
            section_of[i] = "__header__"
            continue            # left unplaced on purpose -> trips the safety gate
        section_of[i] = current

    role_zone = {None, "experience", "skills"}

    # --- trailing 2-column table (skills), appended after all paragraphs ---
    # by the DOCX extractor. Walk back from the end in (category, values) pairs.
    table_pairs = []
    table_start = n
    i = n - 1
    while i - 1 >= 0:
        cat, val = lines[i - 1], lines[i]
        if i in placed or (i - 1) in placed:
            break
        if (
            section_of[i] not in ("summary", "__header__") and section_of[i - 1] not in ("summary", "__header__")
            and len(cat.split()) <= 6 and len(cat) <= 60 and not cat.endswith(".")
            and ":" not in cat.rstrip(":")
            and not _G_RANGE_RE.search(cat) and not _G_RANGE_RE.search(val)
            and not _G_EDU_WORDS_RE.search(cat)
            and ("," in val or len(val.split()) <= 8)
        ):
            table_pairs.insert(0, {"category": cat.rstrip(":"), "skills": val})
            table_start = i - 1
            i -= 2
        else:
            break
    # Only trust it as a flattened skills table when it really looks like
    # one: 2+ rows, and most value cells are comma-separated lists.
    listy = sum(1 for p in table_pairs if p["skills"].count(",") >= 2)
    if len(table_pairs) < 2 or listy < 0.7 * len(table_pairs):
        table_pairs, table_start = [], n
    placed.update(range(table_start, n))

    # --- experience roles ----------------------------------------------------
    def _role_split(line):
        m = _G_RANGE_RE.search(line)
        if not m:
            return None
        rest = (line[:m.start()] + " " + line[m.end():]).strip(" \t|,-–—()")
        rest = re.sub(r"\s*\b(?:to)\s*$", "", rest).strip(" \t|,-–—()")
        rest = re.sub(r"\s+", " ", rest)
        if len(rest.split()) > 12:
            return None                     # a sentence that merely mentions dates
        return rest, m.group(1).strip(), re.sub(r"^to\s+", "", m.group(2).strip(), flags=re.I)

    def _company_like(idx):
        if idx < 1 or idx >= table_start or idx in placed:
            return False
        l = lines[idx]
        return (
            section_of[idx] in role_zone and len(l.split()) <= 12 and not l.endswith(".")
            and not _G_RANGE_RE.search(l) and not _G_RESP_MARKER_RE.match(l)
            and not _G_PROJECT_RE.match(l) and _generic_header_key(l) is None
        )

    def _split_company(l):
        l = _G_COMPANY_PREFIX_RE.sub("", l).strip()
        parts = re.split(r"\s+[–—|]\s+|\s+-\s+", l, maxsplit=1)
        if len(parts) == 2 and ("," in parts[1] or len(parts[1].split()) <= 4):
            return parts[0].strip(), parts[1].strip()
        if "," in l:                              # "Acme Corp, Dallas, TX" / "Walgreens, Dallas TX"
            company, loc = l.split(",", 1)
            if l.count(",") >= 2 or (
                len(loc.split()) <= 4 and not re.search(r"\b(inc|llc|ltd|corp|pvt|co)\b\.?", loc, re.I)
            ):
                return company.strip(), loc.strip()
        return l.strip(), ""

    role_idxs = [
        i for i in range(0, table_start)
        if section_of[i] in role_zone and i not in placed and _role_split(lines[i])
    ]
    if not role_idxs:
        return None

    blocks = []   # (start_idx_inclusive, role_idx, body_start, dict)
    for r in role_idxs:
        rest, start, end = _role_split(lines[r])
        entry = {"client": "", "role": "", "start": start, "end": end,
                 "location": "", "description": "", "bullets": []}
        block_start, body_start = r, r + 1
        if rest and _G_TITLE_WORDS_RE.search(rest) and not _G_COMPANY_PREFIX_RE.match(rest):
            entry["role"] = _G_ROLE_PREFIX_RE.sub("", rest).strip()
            if _company_like(r - 1):
                entry["client"], entry["location"] = _split_company(lines[r - 1])
                block_start = r - 1
            elif _company_like(r + 1) and len(lines[r + 1].split()) <= 8 and not _G_TITLE_WORDS_RE.search(lines[r + 1]):
                entry["client"], entry["location"] = _split_company(lines[r + 1])
                body_start = r + 2
        else:
            # "Company  Dates" with the title on the next line
            entry["client"], entry["location"] = _split_company(rest) if rest else ("", "")
            if _company_like(r + 1) and _G_TITLE_WORDS_RE.search(lines[r + 1]):
                entry["role"] = _G_ROLE_PREFIX_RE.sub("", lines[r + 1]).strip()
                body_start = r + 2
            elif _company_like(r - 1) and _G_TITLE_WORDS_RE.search(lines[r - 1]):
                entry["role"] = _G_ROLE_PREFIX_RE.sub("", lines[r - 1]).strip()
                block_start = r - 1
        if not entry["client"] and not entry["role"]:
            return None
        blocks.append([block_start, r, body_start, entry])

    for k, (block_start, r, body_start, entry) in enumerate(blocks):
        placed.update(range(block_start, body_start))
        stop = blocks[k + 1][0] if k + 1 < len(blocks) else table_start
        for j in range(body_start, stop):
            if section_of[j] not in role_zone:      # hit another section
                break
            if j in placed:
                continue
            l = lines[j]
            placed.add(j)
            if _G_RESP_MARKER_RE.match(l):
                continue
            pm = _G_PROJECT_RE.match(l)
            if pm and not entry["description"]:
                entry["description"] = f"Project: {pm.group(1).strip()}"
                continue
            cleaned = _generic_clean_bullet(l)
            if cleaned:
                entry["bullets"].append(cleaned)
    experience = [b[3] for b in blocks]

    # --- header block: contact + headline --------------------------------------
    first_section_idx = next((i for i in range(1, n) if section_of[i] is not None), n)
    header_end = min(first_section_idx, blocks[0][0], table_start)
    email = phone = linkedin = github = ""
    headline_lines = []
    for i in range(0, header_end):
        if i in placed:
            continue
        l = lines[i]
        found = False
        m = _G_LINKEDIN_RE.search(l)
        if m and not linkedin:
            linkedin, found = m.group(0).rstrip(".,"), True
        m = _G_GITHUB_RE.search(l)
        if m and not github:
            github, found = m.group(0).rstrip(".,"), True
        m = _G_EMAIL_RE.search(l)
        if m and not email:
            email, found = m.group(0), True
        m = _G_PHONE_RE.search(_G_LINKEDIN_RE.sub("", l))
        if m and not phone and len(re.sub(r"\D", "", m.group(1))) >= 10:
            phone, found = m.group(1).strip(), True
        if not found:
            headline_lines.append(l)
        placed.add(i)
    if headline_after_name is not None:
        headline_lines.insert(0, lines[headline_after_name])
    headline = " ".join(headline_lines)
    headline = re.sub(r"\s*\|\s*\|\s*", " | ", re.sub(r"\s*\|\s*", " | ", headline)).strip(" |")

    # --- other sections -----------------------------------------------------------
    summary_lines, education, certifications, projects, extra_skills = [], [], [], [], []
    for i in range(0, table_start):
        if i in placed:
            continue
        sec, l = section_of[i], lines[i]
        if sec == "summary":
            summary_lines.append(_generic_clean_bullet(l))
        elif sec == "skills":
            if ":" in l and len(l.split(":", 1)[0].split()) <= 6:
                cat, vals = l.split(":", 1)
                extra_skills.append({"category": _generic_clean_bullet(cat).strip(), "skills": vals.strip()})
            else:
                extra_skills.append({"category": "Skills", "skills": _generic_clean_bullet(l)})
        elif sec == "education":
            yr = re.findall(r"\b(?:19|20)\d{2}\b", l)
            education.append({"degree": _generic_clean_bullet(l), "institution": "", "year": yr[-1] if yr else ""})
        elif sec == "certifications":
            certifications.append(_generic_clean_bullet(l))
        elif sec == "projects":
            cleaned = _generic_clean_bullet(l)
            is_title = len(cleaned.split()) <= 12 and not cleaned.endswith(".") and cleaned == l
            if is_title or not projects:
                projects.append({"title": cleaned, "description": "", "responsibilities": []})
            else:
                projects[-1]["responsibilities"].append(cleaned)
        else:
            continue                                  # unknown -> stays unplaced
        placed.add(i)

    # --- safety gate: never return a lossy parse --------------------------------
    unplaced = [i for i in range(n) if i not in placed and section_of[i] != "__header__"]
    unknown_headers = [i for i in range(n) if section_of[i] == "__header__" and i not in placed]
    if unknown_headers or len(unplaced) > max(1, n // 50):
        return None
    if not any(e["bullets"] for e in experience):
        return None

    summary = "\n".join(summary_lines)
    career_objective = (headline + "\n" + summary).strip() if headline else summary

    result = {
        "name": name,
        "email": email,
        "phone": phone,
        "location": "",
        "linkedin": linkedin,
        "github": github,
        "career_objective": career_objective,
        "summary": "",
        "technical_proficiencies": extra_skills + table_pairs,
        "skills": [],
        "experience": experience,
        "education": education,
        "certifications": certifications,
        "generation_notes": "Parsed automatically from plain text (no AI used) — please review for accuracy.",
    }
    if projects:
        result["key_projects"] = projects
    return result


def _flatten_base_resume_content_to_text(data: dict) -> str:
    """
    Plain-text projection of the structured base resume content, kept in
    base_resume_text so nothing that already reads it (AI tailoring in
    claude_service.py, candidate matching in matching_router.py) has to
    change or even know this structured editor exists.
    """
    if not data:
        return ""
    parts: List[str] = []

    def add(label: Optional[str], value):
        if value is None:
            return
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(v) for v in value if v)
        value = str(value).strip()
        if not value:
            return
        parts.append(f"{label}: {value}" if label else value)

    add(None, data.get("name"))
    add("Professional Summary", data.get("career_objective") or data.get("summary"))

    # BUG FIX: skills can now be a list of {"name","isPrimary"} tag
    # objects, not just plain strings — the `add()` helper's
    # ", ".join(str(v) for v in value ...) would str() each dict
    # directly, embedding literal Python dict-repr text (e.g.
    # "{'name': 'Python', 'isPrimary': True}") into base_resume_text —
    # which feeds AI tailoring and TF-IDF matching, so this would
    # silently degrade both rather than crash outright. Extract just
    # the display name regardless of shape.
    def _skill_display_names(skills_val):
        if isinstance(skills_val, list):
            return [
                (s.get("name") if isinstance(s, dict) else s)
                for s in skills_val
            ]
        return skills_val

    tech = data.get("technical_proficiencies")
    if isinstance(tech, list) and tech:
        for tp in tech:
            skills = _skill_display_names(tp.get("skills")) if isinstance(tp, dict) else None
            add(tp.get("category") if isinstance(tp, dict) else None, skills)
    else:
        add("Skills", data.get("skills"))

    for exp in data.get("experience") or []:
        if not isinstance(exp, dict):
            continue
        header = " - ".join(
            str(v) for v in [exp.get("client") or exp.get("company"), exp.get("role") or exp.get("title")] if v
        )
        add(None, header)
        add(None, exp.get("description"))
        add(None, exp.get("bullets"))

    for proj in (data.get("key_projects") or []) + (data.get("academic_projects") or []):
        if not isinstance(proj, dict):
            continue
        add(None, proj.get("title") or proj.get("game_name"))
        add(None, proj.get("description"))
        add(None, proj.get("responsibilities"))

    edu = data.get("education") or data.get("educational_background")
    if isinstance(edu, list):
        for e in edu:
            if isinstance(e, dict):
                add(None, " - ".join(str(v) for v in [e.get("degree"), e.get("institution") or e.get("college"), e.get("year")] if v))
            else:
                add(None, e)
    elif edu:
        add(None, edu)

    add("Certifications", data.get("certifications"))
    add("Non-Technical Proficiencies", data.get("non_technical_proficiencies"))
    add("Achievements", data.get("achievements"))

    return "\n".join(parts)


def _parse_month_year(value: Optional[str]) -> Optional[date]:
    """Parse the Base Resume editor's free-text 'Mon YYYY' / 'Month YYYY'
    fields into a real date (day fixed to 1). Returns None on anything
    unparseable rather than raising."""
    if not value or not value.strip():
        return None
    cleaned = value.strip()
    for fmt in _MONTH_YEAR_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date().replace(day=1)
        except ValueError:
            continue
    return None


def _parse_resume_editor_dates(start: Optional[str], end: Optional[str]):
    start_date = _parse_month_year(start)
    end_stripped = (end or "").strip().lower()
    if not end_stripped or end_stripped in ("present", "current"):
        return start_date, None, True
    return start_date, _parse_month_year(end), False


def _format_month_year(d: Optional[date]) -> str:
    return d.strftime("%b %Y") if d else ""


def _build_base_career_objective(consultant: Consultant) -> str:
    """Builds a plain, factual 2-3 line Career Objective straight from the
    consultant's own stored profile fields (years, preferred role, primary
    skills) — used only when there's no stored `summary` to show. Without
    this, the Base Resume preview simply skipped the whole CAREER
    OBJECTIVE section (ResumeRichPreview only renders it when non-empty),
    which is why Base Resume and Generated Resume looked structurally
    different side by side even though they render through the exact same
    component. Never invents a title, employer, or skill the profile
    doesn't already have — same no-fabrication rule as the AI-tailored
    path in claude_service.py, just without a JD to match against.
    """
    years = consultant.total_experience_years
    years_str = None
    if years is not None:
        try:
            years_num = float(years)
            years_str = f"{years_num:.0f}+ years" if years_num == int(years_num) else f"{years_num}+ years"
        except (TypeError, ValueError):
            years_str = None

    # BUG FIX ("DevOps Engineer Senior DevOps Engineer Cloud Engineer Cloud
    # Infrastructure Engineer Site Reliability Engineer (SRE)..." showing
    # up as one garbled title): this only ever split preferred_roles on
    # commas. Several consultants' `preferred_roles` are actually stored
    # as a space-separated list of alternative titles with no commas at
    # all — in that case split(",")[0] returns the ENTIRE string, so the
    # whole list got concatenated into the objective as if it were one
    # job title. Split on comma/slash/semicolon/" and " (whichever
    # delimiter is actually present) first; if the result is still one
    # long undivided blob, cap it to a handful of words so it reads as a
    # single reasonable title instead of a run-on sentence.
    role_raw = re.split(r",|/|;|\band\b", consultant.preferred_roles or "")[0].strip()
    role_words = role_raw.split()
    role = " ".join(role_words[:5]) if len(role_words) > 5 else role_raw
    role = role or None
    skills = [s.strip() for s in (consultant.primary_skills or "").split(",") if s.strip()][:3]

    opener_bits = []
    if role:
        opener_bits.append(role)
    if years_str:
        opener_bits.append(f"with {years_str} of experience" if role else f"Technology professional with {years_str} of experience")
    line_a = (" ".join(opener_bits).strip() + ".") if opener_bits else "Technology professional."

    line_b = f"Skilled in {', '.join(skills)}." if skills else ""
    line_c = f"Brings hands-on experience with {', '.join(skills)} to deliver reliable, high-quality outcomes." if skills else ""

    return " ".join(p for p in (line_a, line_b, line_c) if p)


def _split_bullets_for_save(bullets, existing_achievements):
    """Map the editor's flat bullet list back onto the Responsibilities /
    Achievements columns (each a newline-separated text block).

    If the role's existing Achievements lines are still the tail of the
    list, they stay in Achievements and the rest is Responsibilities.
    Otherwise everything is stored as Responsibilities."""
    lines = []
    for b in bullets or []:
        for line in str(b if b is not None else "").split("\n"):
            if line.strip():
                lines.append(line.strip())
    ach = [l.strip() for l in str(existing_achievements or "").split("\n") if l.strip()]
    if ach and len(lines) > len(ach) and lines[-len(ach):] == ach:
        return "\n".join(lines[:-len(ach)]), "\n".join(ach)
    return ("\n".join(lines) or None), None


async def build_base_resume_content(
    db: AsyncSession,
    consultant: Consultant,
    resume_info: Optional[dict] = None,
) -> dict:
    """Overlay the profile-derived fields (Skills, Experience, Education,
    Name/Phone/Location/LinkedIn) fresh from Consultant/ConsultantExperience/
    User.resume_info onto whatever resume-only extras (Certifications,
    career objective wording, etc.) were previously saved. This is the
    single source of truth both GET /base/content and the auto-sync below
    use — nothing here is ever read from a stale cached blob.

    PERF FIX ("saving profile takes a long time"): callers that already
    have the just-written resume_info in hand (phase3.py's
    update_own_profile sets current_user.resume_info a few lines before
    calling this, in the same request) can now pass it directly instead
    of this function re-querying User.resume_info from the database —
    a full extra DB round-trip on every single profile save for data the
    caller already has in memory. Callers without it in hand (the
    background regen task in sync_base_resume_text below, GET
    /base/content) simply omit it and get the old DB-fetch behavior."""
    extra_content = dict(consultant.base_resume_content or {})
    for _stale_key in (
        "name", "email", "phone", "location", "linkedin",
        "career_objective", "summary", "technical_proficiencies",
        "experience", "education",
    ):
        extra_content.pop(_stale_key, None)

    if resume_info is None:
        resume_info = {}
        if consultant.user_id:
            info_result = await db.execute(select(User.resume_info).where(User.id == consultant.user_id))
            resume_info = info_result.scalar_one_or_none() or {}
    # No auto-built summary: only the user's own saved summary. None saved =
    # no Professional Summary section (resume starts with Technical Proficiencies).
    summary_text = resume_info.get("summary") or ""

    # BUG FIX ("technical proficiencies want category type, not a flat
    # Primary/Secondary split"): this used to emit exactly two rows —
    # "Primary Skills" and "Secondary Skills" — each with ALL of that
    # tier's skills dumped in one unsorted blob, with no grouping by
    # technology type at all (Java and PostgreSQL sitting in the same
    # "Primary Skills" cell). Also: `skills` here was the raw
    # comma-separated STRING column, not a list, inconsistent with the
    # {"category": str, "skills": string[]} shape used everywhere else.
    # Now grouped by technology type (same categories/keywords as
    # generate_tailored_resume's table) with primary skills bolded within
    # each row, matching the categorized format used there.
    primary_list = [s.strip().replace("**", "") for s in (consultant.primary_skills or "").split(",") if s.strip()]
    await db.commit()
    technical_proficiencies = (
        categorize_skills_with_tier(primary_list, [])
        if primary_list else []
    )

    exp_rows_result = await db.execute(
        select(ConsultantExperience)
        .where(ConsultantExperience.consultant_id == consultant.id)
        .order_by(ConsultantExperience.sort_order.asc())
    )
    experience_list = []
    # Chronological (current/most recent first) — see experience_order.py.
    for exp in sort_experiences_chronologically(exp_rows_result.scalars().all()):
        # responsibilities / achievements are newline-separated text blocks;
        # split them so each line is its own bullet (the editor and preview
        # both expect one array item per bullet).
        bullets = [
            line.strip()
            for block in (exp.responsibilities, exp.achievements) if block
            for line in str(block).split("\n")
            if line.strip()
        ]
        experience_list.append({
            "id": str(exp.id),
            "role": exp.role_title or "",
            "client": exp.client_name or "",
            "start": _format_month_year(exp.start_date),
            "end": "Present" if exp.is_present else _format_month_year(exp.end_date),
            "location": exp.location or "",
            "project": exp.project_title or "",
            "bullets": bullets,
            "technologies": exp.technologies or [],
        })

    return {
        **extra_content,
        "name": consultant.full_name or "",
        "email": consultant.email or "",
        "phone": consultant.phone or "",
        "location": consultant.current_location or "",
        "linkedin": consultant.linkedin_url or "",
        "career_objective": summary_text,
        "summary": summary_text,
        "technical_proficiencies": technical_proficiencies,
        "experience": experience_list,
        "education": consultant.education or [],
    }


async def _regenerate_base_resume_docx_file(db: AsyncSession, consultant: Consultant, content: dict) -> None:
    """Rebuild the actual downloadable/viewable DOCX from `content` and
    overwrite it in place at consultant.base_resume_file_path (or create
    one if none exists yet) — same logic update_base_resume_content below
    already runs on every editor save, extracted here so
    sync_base_resume_text can trigger it too. Best-effort: logs and
    returns on failure rather than raising, matching the try/except
    already wrapping this same logic at its original call site."""
    import io
    import tempfile
    from phase6 import _generate_docx
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            docx_path = Path(tmp_dir) / "base_resume.docx"
            await asyncio.to_thread(_generate_docx, content, docx_path)
            docx_bytes = docx_path.read_bytes()

        stored = consultant.base_resume_file_path
        await db.commit()
        if stored and os.path.isfile(stored):
            # S3-ONLY FIX: legacy local file -> upload to Spaces (same key
            # string), then delete it from the server disk.
            key = stored if stored.lower().endswith(".docx") else str(Path(stored).with_suffix(".docx"))
            uploaded = await asyncio.to_thread(
                upload_file_to_s3,
                io.BytesIO(docx_bytes), key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            if not uploaded:
                raise RuntimeError(f"Failed to upload base resume to DigitalOcean Spaces: {key}")
            consultant.base_resume_file_path = key
            try:
                os.remove(stored)
            except OSError:
                pass
        elif stored:
            key = stored if stored.lower().endswith(".docx") else str(Path(stored).with_suffix(".docx"))
            # PERF FIX ("taking long time to save" / requests timing out at
            # exactly the client's 30s timeout, unrelated endpoints like
            # /api/notifications also stalling): this is the S3 key branch
            # — the one actually hit in production, since base_resume_
            # file_path there is an S3 key, not a real local path. This
            # runs inside a background task (_regen_in_background, fired
            # by sync_base_resume_text on EVERY profile save) that holds
            # its own AsyncSessionLocal() session for the task's whole
            # duration — with DB_POOL_SIZE=2/DB_MAX_OVERFLOW=0 per worker
            # (see database.py), a synchronous, blocking upload_fileobj()
            # call here (no await/thread offload) freezes the entire
            # event loop AND occupies one of only 2 DB connections for
            # however long the upload to Spaces takes — starving every
            # other concurrent request on that worker, save-related or
            # not. Same fix as get_s3_file_metadata's head_object call.
            uploaded = await asyncio.to_thread(
                upload_file_to_s3,
                io.BytesIO(docx_bytes), key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            if uploaded:
                consultant.base_resume_file_path = key
        else:
            key = f"uploads/resumes/{consultant.id}/{uuid.uuid4().hex}.docx"
            uploaded = await asyncio.to_thread(
                upload_file_to_s3,
                io.BytesIO(docx_bytes),
                key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            if not uploaded:
                raise RuntimeError(f"Failed to upload generated base resume to DigitalOcean Spaces: {key}")
            consultant.base_resume_file_path = key
        await db.commit()
    except Exception as e:
        print(f"Base resume DOCX regeneration (background sync) failed for consultant {consultant.id}: {e}")
        from error_logger import log_db_error
        await log_db_error(
            stage="base_resume_docx_regen_on_profile_sync",
            error=e,
            source_type="consultant",
            source_id=str(consultant.id),
        )


async def sync_base_resume_text(
    db: AsyncSession,
    consultant: Consultant,
    resume_info: Optional[dict] = None,
    background_tasks: Optional[BackgroundTasks] = None,
) -> None:
    """Regenerate and stage consultant.base_resume_text from CURRENT
    profile fields — called by phase3.py whenever Skills, Experience,
    Education, or contact info changes on My Profile, so base_resume_text
    (read by both the completeness check and matching_router.py's TF-IDF
    scoring) never sits stale waiting for someone to manually open and
    save the Base Resume editor. Stages the change on consultant only —
    caller still owns db.commit().

    PERF FIX ("saving profile takes a long time"): accepts the caller's
    already-in-hand resume_info (see build_base_resume_content above) so
    the synchronous save path skips a redundant DB round-trip. Passed
    through only to the foreground build below — the background regen
    task re-fetches its own consultant row from a separate session
    anyway, so it re-queries resume_info there rather than trying to
    carry this dict across sessions.

    BUG FIX ("edit Full Name on My Profile, View still shows the old
    name"): this used to only update base_resume_text (the flat text used
    for matching) — the actual downloadable/viewable DOCX file at
    base_resume_file_path was never touched here, only when someone
    explicitly opened and saved the Base Resume EDITOR (which is why the
    editor always showed live data — it reads fresh from the database
    every time — but View kept serving that same stale, unregenerated
    file). Now also fires off a background regeneration of that file, so
    View reflects a My Profile edit without requiring a detour through
    the editor first. Runs as a genuinely separate background task with
    its own DB session (not awaited inline here) — a DOCX build + S3
    upload is real, unpredictable I/O latency that a routine profile save
    shouldn't have to wait on synchronously, same reasoning already
    applied to the re-matching background task in phase3.py's
    update_own_profile."""
    content = await build_base_resume_content(db, consultant, resume_info)
    consultant.base_resume_text = _flatten_base_resume_content_to_text(content)

    consultant_id = consultant.id

    async def _regen_in_background(cid: int):
        # BUG FIX ("Task exception was never retrieved" / unhandled
        # sqlalchemy.exc.TimeoutError crashing this fire-and-forget task
        # silently): _regenerate_base_resume_docx_file already wraps ITS
        # own logic in a try/except, but that only covers the DOCX
        # build/upload step — the very first line here (opening the
        # session and fetching the consultant) was completely
        # unprotected. Nothing awaits or checks the result of this task
        # (see _run_background above), so any exception at that first
        # step — a connection-pool timeout under load, a transient DB
        # blip, anything — propagated all the way up unhandled and only
        # ever surfaced as an opaque asyncio "Task exception was never
        # retrieved" warning with no entry in error_logger, instead of
        # being logged the same way every other background failure in
        # this codebase already is.
        try:
            from database import AsyncSessionLocal
            async with AsyncSessionLocal() as bg_session:
                bg_consultant_result = await bg_session.execute(
                    select(Consultant).where(Consultant.id == cid)
                )
                bg_consultant = bg_consultant_result.scalars().first()
                if not bg_consultant:
                    return
                bg_content = await build_base_resume_content(bg_session, bg_consultant)
                await _regenerate_base_resume_docx_file(bg_session, bg_consultant, bg_content)
        except Exception as e:
            print(f"Background base resume regen failed to even start for consultant {cid}: {e}")
            from error_logger import log_db_error
            await log_db_error(
                stage="base_resume_docx_regen_background_setup",
                error=e,
                source_type="consultant",
                source_id=str(cid),
            )
        finally:
            _regen_in_flight.discard(cid)

    # PERMANENT FIX ("QueuePool limit ... connection timed out" under
    # rapid repeated saves): see _regen_in_flight's definition above —
    # skip firing a redundant overlapping regen for a consultant who
    # already has one in flight, rather than stacking DB sessions.
    if consultant_id not in _regen_in_flight:
        _regen_in_flight.add(consultant_id)
        if background_tasks:
            background_tasks.add_task(_regen_in_background, consultant_id)
        else:
            # Fallback if no background_tasks provided (should not happen in normal flows)
            # We must use asyncio.create_task here but we warn about it.
            import logging
            logging.getLogger(__name__).warning("sync_base_resume_text called without BackgroundTasks!")
            asyncio.create_task(_regen_in_background(consultant_id))


async def _ensure_base_resume_style(db: AsyncSession, consultant: Consultant) -> None:
    stored = consultant.base_resume_file_path if consultant else None
    if not stored or (consultant.id, stored) in _BASE_STYLE_OK:
        return
    try:
        from phase6 import is_current_resume_docx
        if os.path.isfile(stored):
            with open(stored, "rb") as fh:
                body = fh.read()
        else:
            await db.commit()
            body, _ = await asyncio.to_thread(download_file_from_s3, stored)
        if not body:
            return  # mid-upload or missing; let the normal path handle it
        if is_current_resume_docx(body):
            _BASE_STYLE_OK[(consultant.id, stored)] = True
            _BASE_STYLE_OK.move_to_end((consultant.id, stored))
            if len(_BASE_STYLE_OK) > _BASE_STYLE_OK_MAX:
                _BASE_STYLE_OK.popitem(last=False)
            return
        # Own session: _regenerate_base_resume_docx_file commits, and the
        # caller (apply / confirm-send) may have uncommitted work pending.
        from database import AsyncSessionLocal
        async with AsyncSessionLocal() as own_db:
            own = (await own_db.execute(
                select(Consultant).where(Consultant.id == consultant.id)
            )).scalars().first()
            if not own:
                return
            content = await build_base_resume_content(own_db, own)
            if not (content.get("experience") or content.get("technical_proficiencies")):
                return
            await _regenerate_base_resume_docx_file(own_db, own, content)
            new_path = own.base_resume_file_path
        if new_path:
            if new_path != consultant.base_resume_file_path:
                consultant.base_resume_file_path = new_path
            _BASE_STYLE_OK[(consultant.id, new_path)] = True
            _BASE_STYLE_OK.move_to_end((consultant.id, new_path))
            if len(_BASE_STYLE_OK) > _BASE_STYLE_OK_MAX:
                _BASE_STYLE_OK.popitem(last=False)
    except Exception as e:
        print(f"[base-resume-style] rebuild skipped for consultant {getattr(consultant, 'id', None)}: {e}")


__all__ = ['_HEURISTIC_SECTION_HEADERS', '_HEURISTIC_ASSOCIATED_RE', '_HEURISTIC_DESIGNATION_RE', '_HEURISTIC_EDU_LINE_RE', '_GENERIC_SECTION_ALIASES', '_GENERIC_HEADER_LOOKUP', '_G_MONTH', '_G_DATE', '_G_END', '_G_RANGE_RE', '_G_TITLE_WORDS_RE', '_G_EMAIL_RE', '_G_PHONE_RE', '_G_LINKEDIN_RE', '_G_GITHUB_RE', '_G_BULLET_PREFIX_RE', '_G_RESP_MARKER_RE', '_G_PROJECT_RE', '_G_COMPANY_PREFIX_RE', '_G_ROLE_PREFIX_RE', '_G_NAME_RE', '_G_EDU_WORDS_RE', '_MONTH_YEAR_FORMATS', '_BASE_STYLE_OK_MAX', '_BASE_STYLE_OK', '_deep_extract_text_from_docx', '_heuristic_parse_resume_text', '_generic_header_key', '_generic_looks_like_unknown_header', '_generic_clean_bullet', '_generic_parse_resume_text', '_flatten_base_resume_content_to_text', '_parse_month_year', '_parse_resume_editor_dates', '_format_month_year', '_build_base_career_objective', '_split_bullets_for_save', 'build_base_resume_content', '_regenerate_base_resume_docx_file', 'sync_base_resume_text', '_ensure_base_resume_style']