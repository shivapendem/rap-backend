# phase5.py
# ---------------------------------------------------------------------------
# Phase 5 — Consultant and Recruiter Dashboards (facade over phase5_pkg/)
# ---------------------------------------------------------------------------

from fastapi import APIRouter

from phase5_pkg.schemas import *  # noqa: F401, F403
from phase5_pkg.helpers import *  # noqa: F401, F403
from phase5_pkg.consultant_routes import (  # noqa: F401
    router as _consultant_router,
    get_consultant_requirements,
    apply_to_requirement,
    get_consultant_applications,
)
from phase5_pkg.recruiter_routes import (  # noqa: F401
    router as _recruiter_router,
    _ws_connections,
    _ws_can_receive,
    _broadcast_event,
    get_all_requirements_for_recruiter,
    get_consultant_requirements_for_recruiter,
    get_requirement_detail,
    get_recruiter_applications,
    retry_failed_application,
    get_recruiter_application_consultants,
    generate_resume,
    dashboard_stats,
    dashboard_websocket,
)

router = APIRouter()
router.include_router(_consultant_router)
router.include_router(_recruiter_router)
