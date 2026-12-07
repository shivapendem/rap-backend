import re
from typing import Optional, List
from datetime import datetime
from pydantic import BaseModel, field_validator
from contact_format import format_us_phone, normalize_linkedin_url

RESUME_TEMPLATE_IDS = {"classic", "compact", "modern", "executive", "timeline"}
RESUME_STATUS_IDS = {
    "draft",
    "completed",
    "generating",
    "failed_upload",
    "failed_generation",
    "ai_queued",
    "ai_running",
    "ai_failed",
}


class ResumeCreateRequest(BaseModel):
    title: str
    target_role: Optional[str] = None
    job_description: Optional[str] = None
    experience_ids: Optional[List[int]] = [] # IDs of ConsultantExperience to include
    draft: bool = False # If True, don't generate PDF yet
    user_id: Optional[int] = None # The candidate user_id to generate for
    # Set when generated from the dashboard's "no job description" custom
    # resume flow — links this Resume back to that specific requirement so
    # the dashboard can find it and unlock the Apply button.
    requirement_id: Optional[int] = None
    # BUG FIX ("experience style is missing" after generating): this
    # endpoint had no way to receive a template at all — Resume(...) below
    # never set `template=`, so it silently fell back to the "classic"
    # DB column default every time, regardless of what the caller
    # intended, and that default then stuck permanently (every later Save
    # Changes/regenerate reads resume.template right back out). Same class
    # of bug the finalize endpoint already had fixed for its own payload.
    template: Optional[str] = None
    # The requirement's own parsed skill list (requirement.parsed_fields
    # ["skills"]). Every one of these is added to the generated resume's
    # skill table, recent-project bullets and summary (skill_augment.py).
    # When omitted, skills are detected from job_description instead.
    jd_skills: Optional[List[str]] = None
    # AI tailoring (Apply screen): needs requirement_id and a base resume
    # that matches the JD's skills at AI_RESUME_MIN_BASE_MATCH% or more.
    # The draft is saved as status 'ai_queued'; rap_python_cron
    # (GPT-6 Luna) writes the summary/experience points and sets it to
    # 'draft' (cron_resume_ai.py / resume_ai_service.py). The client polls
    # GET /api/resume/{id}/ai-status until then.
    ai: bool = False


class ResumeUpdateRequest(BaseModel):
    title: Optional[str] = None
    target_role: Optional[str] = None
    job_description: Optional[str] = None
    data: Optional[dict] = None
    status: Optional[str] = None
    # Visual template for the DOCX/PDF (same ids as the frontend's
    # RESUME_TEMPLATES and phase6._generate_docx's TEMPLATE_CONFIG).
    # Optional: callers that don't send it keep the resume's current template.
    template: Optional[str] = None


class ResumeResponse(BaseModel):
    id: int
    user_id: int
    requirement_id: Optional[int] = None
    title: str
    target_role: Optional[str] = None
    job_description: Optional[str] = None
    data: dict
    template: Optional[str] = "classic"
    s3_key: Optional[str] = None
    s3_url: Optional[str] = None
    ats_score: Optional[int] = None
    status: str
    download_count: int
    last_downloaded: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    is_base: bool = False
    # JD match vs the requirement being applied to (only set when
    # /list is called with requirement_id) — not the stored ats_score,
    # which is vs the JD the resume was generated for.
    jd_match_score: Optional[int] = None
    jd_matched_count: Optional[int] = None
    jd_total: Optional[int] = None
    jd_missing: List[str] = []
    # PERF (Apply screen): /list?requirement_id=… drops the heavy `data`
    # JSON and job_description from each row; this flag tells the page
    # whether the resume has structured content (which editor to open).
    has_structured_data: Optional[bool] = None

    class Config:
        from_attributes = True


class PaginatedResumes(BaseModel):
    data: List[ResumeResponse]
    total: int
    page: int
    page_size: int
    total_pages: int
    # Apply screen (?requirement_id=&user_id=): the resume already generated
    # for this consultant + requirement, if any (one per pair — see
    # _existing_generated_resume). Includes AI jobs still queued/running.
    existing_generated: Optional[dict] = None


class FinalizeResumeRequest(BaseModel):
    data: dict
    # BUG FIX ("templates aren't saving their style — I want the same
    # template format saved after finalize"): the frontend's template
    # picker (ResumeRichPreview.tsx's 11 templates) has been sending this
    # field in the finalize payload for a while, but it wasn't in this
    # schema at all — Pydantic silently drops unknown request fields by
    # default, so it never reached _generate_docx, which always produced
    # the one original hardcoded layout regardless of which template was
    # selected in the review dialog. The in-app PREVIEW correctly showed
    # all 11 templates; only the actual attached PDF/DOCX never did.
    template: Optional[str] = None


class BaseResumeTextDTO(BaseModel):
    text: Optional[str] = ""
    filename: Optional[str] = None


class BaseResumeTextUpdateRequest(BaseModel):
    text: str


class BaseResumeContentDTO(BaseModel):
    content: dict
    filename: Optional[str] = None


class BaseResumeContentUpdateRequest(BaseModel):
    content: dict

    # BUG FIX (consistency with the consultant's own "My Profile" screen
    # and the admin's Consultant Detail / User Detail screens): this
    # endpoint writes Full Name, Phone, LinkedIn URL, and Education
    # straight into the same Consultant row those screens edit (see
    # update_base_resume_content below), but `content` was a completely
    # open, untyped dict with no validation at all — every required-field
    # rule enforced everywhere else could be silently bypassed just by
    # saving from this screen instead (delete every Education entry,
    # blank Phone/LinkedIn, save — no error, no warning).
    #
    # Unlike the partial-update DTOs elsewhere (UpdateConsultantRequestDTO
    # in phase_users_schema.py), this screen's Save button always submits
    # the FULL current form state in one shot, not a single changed
    # field — so there's no "field omitted vs explicitly cleared"
    # ambiguity to preserve here. These checks apply unconditionally
    # whenever this endpoint is called at all.
    #
    # Deliberately narrow: only validates the specific keys that map to
    # required profile fields. Every other key in `content`
    # (technical_proficiencies, experience, career_objective,
    # certifications, etc.) is left exactly as permissive as before —
    # none of those are required anywhere else in the system, so nothing
    # here should start rejecting them.
    @field_validator("content")
    @classmethod
    def validate_required_profile_fields(cls, v: dict) -> dict:
        if not isinstance(v, dict):
            return v

        name = str(v.get("name") or "").strip()
        if not name:
            raise ValueError("Full Name is required and cannot be cleared")

        phone = str(v.get("phone") or "").strip()
        if not phone:
            raise ValueError("Phone is required and cannot be cleared")
        if not re.match(r"^\+?[\d\s\-().]{7,20}$", phone):
            raise ValueError("Enter a valid phone number")
        # CHANGE: this content's phone is written to the Consultant row
        # (update_base_resume_content) -- store a valid US number as
        # "+1 (469) 392-4030", same as every other consultant phone save.
        # Any other value that passed the check above is kept as-is.
        formatted_phone = format_us_phone(phone)
        if formatted_phone:
            v["phone"] = formatted_phone

        linkedin = str(v.get("linkedin") or "").strip()
        if not linkedin:
            raise ValueError("LinkedIn is required and cannot be cleared")
        if "linkedin.com" not in linkedin.lower():
            raise ValueError("LinkedIn must include linkedin.com")
        # CHANGE: same for LinkedIn -- www./no-scheme accepted, stored as
        # "https://...". Anything else that passed above is kept as-is.
        normalized_linkedin = normalize_linkedin_url(linkedin)
        if normalized_linkedin:
            v["linkedin"] = normalized_linkedin

        education = v.get("education")
        if not isinstance(education, list) or len(education) == 0:
            raise ValueError("At least one education entry is required")
        for entry in education:
            if not isinstance(entry, dict):
                raise ValueError("Each education entry must be an object")
            degree = str(entry.get("degree") or "").strip()
            institution = str(entry.get("institution") or "").strip()
            year = str(entry.get("year") or "").strip()
            if not degree or not institution or not year:
                raise ValueError("Degree, institution, and year are all required for each education entry")

        # BUG FIX (this validator's own comment warned about exactly
        # this: "kept the exact same 'primary' substring rule so the
        # two can't drift apart" — they drifted apart anyway once the
        # endpoint body below moved to a per-skill {"name","isPrimary"}
        # tag instead of guessing tier from category text. Real
        # categories are technology-type labels ("Programming
        # Languages", "Cloud Platforms") that never contain the literal
        # word "primary", so has_primary here was permanently False —
        # this validator ran BEFORE the endpoint body, so it rejected
        # every save with a 422 before the correct, already-fixed
        # bucketing logic further down this file ever got a chance to
        # run. Mirrors that same per-skill tag now, with the same
        # legacy-string fallback, so the two genuinely can't drift
        # apart again — both read the identical shape.
        tech_rows = v.get("technical_proficiencies")
        tech_rows = tech_rows if isinstance(tech_rows, list) else []

        def _row_skill_items(row: dict) -> list:
            skills_val = row.get("skills")
            if isinstance(skills_val, list):
                return skills_val
            return [s.strip() for s in str(skills_val or "").split(",") if s.strip()]

        # CHANGE (secondary skills removed): there is no Primary/Secondary
        # tier any more -- the editor no longer shows a star toggle and every
        # skill is saved into the single primary_skills column. Require at
        # least one non-empty skill anywhere, whatever its isPrimary flag or
        # (legacy) category text says.
        has_any_skill = False
        for row in tech_rows:
            if not isinstance(row, dict):
                continue
            for item in _row_skill_items(row):
                name = item.get("name") if isinstance(item, dict) else item
                if str(name or "").strip():
                    has_any_skill = True
                    break
            if has_any_skill:
                break

        if not has_any_skill:
            raise ValueError("Add at least one skill in Technical Proficiencies")

        return v

