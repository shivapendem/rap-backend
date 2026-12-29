from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, Field

class AuditLogRowDTO(BaseModel):
    id: str
    actor_name: Optional[str] = None
    actor_role: Optional[str] = None
    action: str
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    metadata_preview: str = ""
    ip_address: Optional[str] = None
    created_at: str
    # Readable form (dashboard Recent activity / Audit Logs): actor's name,
    # "assigned 8 consultants to" + target name + " · Surya P., +6",
    # a tag label and Field/Before/After changes for the detail popup.
    actor_display: Optional[str] = None
    verb: Optional[str] = None
    target: Optional[str] = None
    extra: Optional[str] = None
    tag: Optional[str] = None
    changes: List[dict] = []


class PaginatedAuditLogsDTO(BaseModel):
    data: List[AuditLogRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class CSVExportResponseDTO(BaseModel):
    success: bool
    message: str


class ProcessingErrorRowDTO(BaseModel):
    id: str
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    error_stage: str
    error_message: str
    occurred_at: str
    resolved_at: Optional[str] = None
    # Exposed so the Error Queue can show state, the real stack trace and how
    # many times a row has already been retried. All are existing columns on
    # processing_errors that this endpoint simply never returned.
    status: Optional[str] = None
    stack_trace: Optional[str] = None
    retry_count: int = 0
    category: Optional[str] = None


class ErrorGroupDTO(BaseModel):
    """One cause, with every occurrence of it folded into a single row."""
    signature: str
    error_stage: str
    category: str
    count: int
    last_occurred: str
    sample_message: str
    sample_id: str
    source_type: Optional[str] = None


class ErrorGroupsDTO(BaseModel):
    data: List[ErrorGroupDTO]
    total_groups: int
    total_errors: int
    # True when the grouping was computed over a capped sample instead of the
    # whole table (the SQLite dev path, which has no split_part).
    approximate: bool = False


class ErrorSummaryDTO(BaseModel):
    total: int
    by_category: dict


class ErrorActionResultDTO(BaseModel):
    success: bool
    affected: int = 0
    requeued: int = 0
    message: str = ""


class ErrorBulkBody(BaseModel):
    action: str                       # "retry" | "dismiss"
    ids: Optional[List[str]] = None
    signature: Optional[str] = None   # with error_stage, acts on a whole group
    error_stage: Optional[str] = None
    date_filter: Optional[str] = None


class PaginatedErrorsDTO(BaseModel):
    data: List[ProcessingErrorRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class ReviewQueueRowDTO(BaseModel):
    id: str
    error_id: str
    status: str
    review_notes: Optional[str] = None
    created_at: str


class PaginatedReviewDTO(BaseModel):
    data: List[ReviewQueueRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class ReviewActionRequest(BaseModel):
    notes: Optional[str] = None
    correction_data: Optional[dict] = None


class OpenAIUsageDTO(BaseModel):
    tokens_limit: str
    tokens_remaining: str
    tokens_used_pct: float
    tokens_reset: str


class AIUsageStatsDTO(BaseModel):
    total_cost_usd: float
    total_calls: int
    budget_usd: float
    budget_used_pct: float
    # AI-USAGE FIX: optional extras (defaults keep older clients working)
    total_tokens: int = 0
    resume_generation_tokens: int = 0
    resume_generation_cost_usd: float = 0.0
    resume_generation_count: int = 0
    period: str = "month_to_date"


class SetBudgetRequest(BaseModel):
    budget_usd: float = Field(..., gt=0, description="AI spend budget in USD, must be greater than 0")


class EmailIntakeDayDTO(BaseModel):
    day: str
    Parsed: int = 0
    Parsed_NR: int = Field(0, alias="Parsed - NR")
    Parsed_Dup: int = Field(0, alias="Parsed - Dup")
    Failed: int = 0
    Pending: int = 0

    class Config:
        populate_by_name = True


class ErrorStageDTO(BaseModel):
    stage: str
    rate_pct: float    # errors in this stage / emails in the period * 100
    share_pct: float   # share of all errors in the period


class ErrorRateDTO(BaseModel):
    error_rate_pct: float
    trend: str
    prev_pct: float
    # Dashboard line + stage bars (last 7 days). Optional so older clients ignore them.
    daily: List[float] = []
    stages: List[ErrorStageDTO] = []


class AIUsageLogRowDTO(BaseModel):
    id: str
    timestamp: str
    purpose: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float
    consultant_id: Optional[str] = None
    consultant_name: Optional[str] = None
    requirement_id: Optional[str] = None


class PaginatedAIUsageDTO(BaseModel):
    data: list[AIUsageLogRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class CostPerConsultantDTO(BaseModel):
    consultant_id: str
    consultant_name: str
    total_cost_usd: float
    total_resumes_generated: int
    avg_cost_per_resume_usd: float


class AdminStatsDTO(BaseModel):
    total_audit_events: int
    open_errors: int
    pending_reviews: int
    total_ai_cost_usd: float


class DashboardReportSummaryDTO(BaseModel):
    # Today (America/Chicago) only. emails_processed = real requirements
    # (gmail_emails.status_desc = 'Parsed') = public + private.
    emails_processed: int = 0
    emails_processed_public: int = 0
    emails_processed_private: int = 0
    jobs_applied: int = 0
    emails_sent: int = 0


class AdminDashboardSummaryDTO(BaseModel):
    # Top 6 stat cards
    emails_ingested_today: int
    unique_requirements_7d: int
    new_matches_7d: int
    applications_sent_7d: int
    open_errors: int
    ai_cost_month_usd: float
    # 4 sub-row stat cards
    classifier_health: "ClassifierHealthDTO"
    pending_applications_count: int
    openai_usage: "OpenAIUsageDTO"
    reports_summary: DashboardReportSummaryDTO


class ClassifierHealthDTO(BaseModel):
    unclassified_count: int
    processed_last_5_min: int
    last_classified_at: Optional[datetime] = None
    minutes_since_last_cycle: Optional[float] = None
    status: str  # "healthy" | "stuck" | "no_recent_activity"


class HealthIndicator(BaseModel):
    name: str
    status: str
    detail: Optional[str] = None


class SystemHealthDTO(BaseModel):
    status: str
    indicators: List[HealthIndicator]
    # Real measurements for the dashboard's "System health" widget. All
    # optional/defaulted so anything that only reads status/indicators is
    # unaffected. *_status are traffic lights: "green" | "amber" | "red".
    api_latency_ms: Optional[float] = None       # 5-minute average
    api_latency_samples: int = 0                 # requests behind that average
    api_latency_status: Optional[str] = None
    queue_depth: Optional[int] = None            # jobs waiting for a cron worker
    queue_breakdown: Optional[dict] = None
    queue_status: Optional[str] = None
    db_connections_used: Optional[int] = None
    db_connections_max: Optional[int] = None
    db_pool_usage_pct: Optional[float] = None
    db_pool_status: Optional[str] = None


class DuplicateGroupDTO(BaseModel):
    dedup_key: str
    role: str
    vendor_email: Optional[str] = None
    count: int
    first_seen: str
    last_seen: str
    raw_email_ids: List[str] = []


class PaginatedDuplicatesDTO(BaseModel):
    data: List[DuplicateGroupDTO]
    total: int
    page: int
    page_size: int
    total_pages: int


class ApplicationSentRowDTO(BaseModel):
    id: str
    timestamp: str
    consultant_name: str
    consultant_id: str
    requirement_id: str
    role: str
    vendor_email: str
    ats_score: Optional[float] = None
    resume_id: Optional[str] = None
    status: str
    candidate_id: Optional[str] = None
    job_posting_id: Optional[str] = None
    match_score: Optional[float] = None
    applied_at: Optional[str] = None
    # BUG FIX: client and gmail_message_id were UI table columns with no
    # backing field at all — always blank regardless of real data.
    # sent_by_name/role were completely missing too (frontend hardcoded
    # sentBy: ""). All populated below from real columns/joins.
    client: Optional[str] = None
    gmail_message_id: Optional[str] = None
    sent_by_name: Optional[str] = None
    sent_by_role: Optional[str] = None
    # False once the time to apply has passed: a failed send can't be retried.
    retry_open: bool = True
    # Real file name of the attached resume (Resume column pill).
    resume_filename: Optional[str] = None
    # BUG FIX: "Applications Sent (7d)" undercounted real sends — the
    # frontend's date filter (admin.api.ts) already checked `sent_at`
    # first, before falling back to `timestamp` (created_at) or
    # `applied_at`, but this endpoint never returned sent_at at all. That
    # matters because created_at is set once at row creation and never
    # changes, and applied_at is preserved as-is on updates
    # (`existing_app.applied_at or now`) — neither refreshes when an
    # existing consultant+requirement Application row gets re-sent. Only
    # Application.sent_at is genuinely updated to "now" on every real
    # send, so it's the only field that correctly reflects recent activity
    # when re-applying to an existing match (which is the common case with
    # a large pre-existing match backlog).
    sent_at: Optional[str] = None
    # BUG FIX: resume_id alone (generated_resume_id) missed every
    # application sent via the email-queue/Apply flow, which never links
    # a GeneratedResume — only a raw attachment path. resume_available
    # reflects either source so the Resume column shows correctly for all
    # of them, not just the ATS-gated recruiter confirm-send flow.
    resume_available: bool = False
    # Shown in the tracker row and its email popup.
    consultant_email: Optional[str] = None
    error_message: Optional[str] = None


class PaginatedApplicationsDTO(BaseModel):
    data: List[ApplicationSentRowDTO]
    total: int
    page: int
    page_size: int
    total_pages: int
    # Counts per status for the tracker's "All Statuses" dropdown — same
    # filters as the list, ignoring status. Keys: ALL, SENT, PENDING, FAILED.
    status_counts: Optional[dict] = None


class AuditLogFacetsDTO(BaseModel):
    actions: List[str]
    entity_types: List[str]