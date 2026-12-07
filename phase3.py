# phase3.py
# ---------------------------------------------------------------------------
# Phase 3 — Consultant Profiles, Resume Upload, Experience, Recruiter Mapping
# (facade over phase3_pkg/)
# ---------------------------------------------------------------------------

from fastapi import APIRouter

from phase3_pkg.schemas import *  # noqa: F401, F403
from phase3_pkg.helpers import *  # noqa: F401, F403
from phase3_pkg.profile_routes import (  # noqa: F401
    router as _profile_router,
    get_own_profile_version,
    get_consultant_profile_version,
    get_own_profile,
    update_own_profile,
    patch_own_profile,
    list_consultants,
    get_consultant_by_id,
    update_consultant_by_id,
    admin_create_consultant,
    deactivate_consultant,
    activate_consultant,
)
from phase3_pkg.experience_and_resume_routes import (  # noqa: F401
    router as _exp_resume_router,
    upload_resume,
    get_own_resume,
    admin_delete_resume,
    list_own_experience,
    create_experience,
    update_experience,
    delete_experience,
    reorder_experience,
    get_my_consultants,
    assign_consultant,
    unassign_consultant,
    list_recruiters_for_consultant,
    set_recruiters_for_consultant,
    update_consultant_resume_rich_text,
)

router = APIRouter()
router.include_router(_profile_router)
router.include_router(_exp_resume_router)
