# phase8.py
# ---------------------------------------------------------------------------
# Phase 8 — Admin Monitoring & Observability (facade over phase8_pkg/)
# ---------------------------------------------------------------------------

from fastapi import APIRouter

from phase8_pkg.schemas import *  # noqa: F401, F403
from phase8_pkg.helpers import (  # noqa: F401
    REDIS_URL,
    check_redis_health,
    require_admin,
    record_api_latency,
    get_api_latency_5m,
    format_large_number,
)
from phase8_pkg.audit_and_apps import router as _audit_apps_router
from phase8_pkg.errors_and_review import router as _errors_review_router
from phase8_pkg.ai_usage_and_health import router as _ai_health_router

router = APIRouter(prefix="/api/v1/admin", tags=["Phase 8 - Admin Monitoring"])
router.include_router(_audit_apps_router)
router.include_router(_errors_review_router)
router.include_router(_ai_health_router)
