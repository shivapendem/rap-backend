# phase6.py
# ---------------------------------------------------------------------------
# Phase 6 — Resume Tailoring, ATS Scoring, Resume Storage (facade over phase6_pkg/)
# ---------------------------------------------------------------------------

from phase6_pkg.skill_scoring import (  # noqa: F401
    _clean_filename_part,
    _build_resume_filename,
    _skill_in_text,
    _ats_score,
    _SKILL_MATCH_AMBIGUOUS,
    _skill_terms,
    skill_match_terms,
    build_skill_matchers,
    skill_match_score,
)
from phase6_pkg.docx_generator import (  # noqa: F401
    RESUME_FONT_NAME,
    RESUME_STYLE_MARKER,
    _DOCX_MIME,
    _split_project,
    _summary_blocks,
    _apply_resume_font,
    is_current_resume_docx,
    _generate_docx,
    _generate_docx_to_s3,
)
from phase6_pkg.ai_tailoring import (  # noqa: F401
    SYSTEM_PROMPT,
    ATS_PASS_THRESHOLD,
    MAX_GENERATION_ATTEMPTS,
    ANTHROPIC_MODEL,
    RESUME_UPLOAD_DIR,
    BASE_URL,
    _build_profile_resume_info,
    _call_ai_tailoring,
    _validate_resume_output,
    _build_download_url,
    _build_download_urls,
    _build_resume_data_dto,
    _build_generate_result_dto,
    _run_generation_pipeline,
)
from phase6_pkg.routes import (  # noqa: F401
    router,
    _require_role,
    _get_consultant_for_user,
    _get_requirement_or_404,
    _get_match_or_404,
    GeneratedResumeContentDTO,
    UpdateGeneratedResumeRequest,
    generate_resume,
    get_resume,
    get_resume_content,
    update_resume_content,
    get_resume_history,
    download_resume,
    get_resume_recruiter_view,
)
