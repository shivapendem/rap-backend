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
from .skill_scoring import _build_resume_filename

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

    # 3. TECHNICAL PROFICIENCIES — after Professional Summary, before
    # Experience (order: Summary, Skills, Experience, Education,
    # Certifications — same as the View/Edit preview). Rendered as a real bordered table (was a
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
    # BE-5: DOCX files are now built in threads, so write to a private file and
    # swap it in. A reader never sees a half-written document.
    tmp_path = f"{output_path}.{uuid.uuid4().hex}.tmp"
    doc.save(tmp_path)
    os.replace(tmp_path, str(output_path))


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