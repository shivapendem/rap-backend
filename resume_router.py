# resume_router.py
# ---------------------------------------------------------------------------
# Resume Router (facade over resume_router_pkg/)
# ---------------------------------------------------------------------------

from fastapi import APIRouter

from resume_router_pkg.schemas import *  # noqa: F401, F403
from resume_router_pkg.helpers import *  # noqa: F401, F403
from resume_router_pkg.text_parser import *  # noqa: F401, F403
from resume_router_pkg.static_routes import (  # noqa: F401
    router as _static_router,
    get_resume_completeness,
    generate_resume_from_template,
    generate_resume,
    upload_resume,
    list_resumes,
    get_base_resume_text,
    update_base_resume_text,
    get_base_resume_content,
    update_base_resume_content,
    download_base_resume,
    get_consultants_for_resumes,
)
from resume_router_pkg.item_routes import (  # noqa: F401
    router as _item_router,
    get_ai_resume_status,
    finalize_resume,
    get_resume_text,
    update_resume_text,
    get_resume,
    update_resume,
    delete_resume,
    download_resume,
    download_resume_file,
    download_resume_docx,
)

router = APIRouter(prefix="/api/resume", tags=["resume"])
router.include_router(_static_router)
router.include_router(_item_router)
