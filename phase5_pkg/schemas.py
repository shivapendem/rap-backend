from __future__ import annotations
from typing import List, Optional
from pydantic import BaseModel

class RequirementDetailResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    role: str
    vendor: Optional[str] = None
    vendor_email: Optional[str] = None
    client: Optional[str] = None
    location: Optional[str] = None
    work_mode: Optional[str] = None
    employment_types: Optional[List[str]] = None
    rate: Optional[str] = None
    duration: Optional[str] = None
    job_description: Optional[str] = None
    status: str
    received_date: Optional[str] = None
    # False once the application window has passed (permission_service).
    apply_open: bool = True
    parse_confidence: Optional[float] = None
    skills: Optional[List[str]] = None
    # gmail_emails.id of the vendor email this requirement was parsed from
    # (Apply screen "Original email" tab).
    raw_email_id: Optional[str] = None


class GeneratedResumeDTO(BaseModel):
    id: str
    pdf_url: Optional[str] = None
    ats_score: Optional[float] = None
    is_final: bool
    generation_status: str


class ConsultantDashboardRow(BaseModel):
    """One row in the consultant dashboard table."""
    requirement_id: str
    role: str
    vendor: Optional[str] = None
    client: Optional[str] = None
    location: Optional[str] = None
    work_mode: Optional[str] = None
    employment_types: Optional[List[str]] = None
    rate: Optional[str] = None
    status: str
    match_score: float
    match_status: str
    matched_skills: List[str] = []
    missing_skills: List[str] = []
    received_date: Optional[str] = None
    # Resume column
    generated_resume: Optional[GeneratedResumeDTO] = None
    # Apply button
    can_apply: bool = False
    apply_reason: str = ""


class PaginatedConsultantDashboard(BaseModel):
    data: List[ConsultantDashboardRow]
    total: int
    page: int
    page_size: int
    total_pages: int


class RecruiterDashboardRow(BaseModel):
    """One row in the recruiter dashboard table."""
    requirement_id: str
    role: str
    vendor: Optional[str] = None
    client: Optional[str] = None
    location: Optional[str] = None
    work_mode: Optional[str] = None
    employment_types: Optional[List[str]] = None
    rate: Optional[str] = None
    status: str
    received_date: Optional[str] = None
    # Only present when consultant_id filter is active
    match_score: Optional[float] = None
    match_status: Optional[str] = None
    generated_resume: Optional[GeneratedResumeDTO] = None
    can_apply: bool = False
    apply_reason: str = ""


class PaginatedRecruiterDashboard(BaseModel):
    data: List[RecruiterDashboardRow]
    total: int
    page: int
    page_size: int
    total_pages: int


class ConsultantDropdownItem(BaseModel):
    id: str
    full_name: Optional[str] = None
    email: Optional[str] = None
    status: Optional[str] = None


class ApplicationHistoryRow(BaseModel):
    application_id: str
    requirement_id: str
    role: str
    vendor: Optional[str] = None
    vendor_email: Optional[str] = None
    application_status: str
    sent_at: Optional[str] = None
    resume_url: Optional[str] = None
    ats_score: Optional[float] = None
    # BUG FIX: resume_url comes from GeneratedResume.pdf_url, a real column
    # that is never actually written anywhere in this codebase — always
    # None. resume_id (used for the authenticated download endpoint, same
    # pattern as the admin Applications Tracker) is the field that
    # actually works.
    resume_id: Optional[str] = None
    resume_available: bool = False
    # BUG FIX: client was never returned (blank UI column); sent_by fields
    # let a consultant see whether they applied themselves or a
    # recruiter/admin sent it on their behalf.
    client: Optional[str] = None
    gmail_message_id: Optional[str] = None
    sent_by_name: Optional[str] = None
    sent_by_role: Optional[str] = None
    # Real filename, so the frontend can show "John_Doe_Resume.docx"
    # instead of a generic "PDF" label that's wrong for non-PDF uploads.
    # Falls back to the raw attachment path's basename for applications
    # sent via the email-queue/Apply-to-Requirement flow, which never
    # get a GeneratedResume row at all.
    resume_filename: Optional[str] = None
    # Why a FAILED send was not delivered (shown under the Failed badge).
    error_message: Optional[str] = None
    # False once the time to apply has passed: a failed send can't be retried.
    retry_open: bool = True


class PaginatedApplicationHistory(BaseModel):
    data: List[ApplicationHistoryRow]
    total: int
    page: int
    page_size: int
    total_pages: int
    # Counts per status for the tracker's status dropdown (every filter except status).
    status_counts: Optional[dict] = None


class RecruiterApplicationRow(BaseModel):
    """One row in the recruiter's cross-consultant applications view."""
    application_id: str
    consultant_name: Optional[str] = None
    consultant_id: str
    requirement_id: str
    role: str
    vendor: Optional[str] = None
    vendor_email: Optional[str] = None
    status: str
    sent_at: Optional[str] = None
    # BUG FIX: client, gmail_message_id, sent_by, and resume were all
    # missing — same UI gaps as the admin Applications Tracker.
    client: Optional[str] = None
    gmail_message_id: Optional[str] = None
    resume_id: Optional[str] = None
    resume_available: bool = False
    sent_by_name: Optional[str] = None
    sent_by_role: Optional[str] = None
    # Shown in the tracker row and its email popup.
    consultant_email: Optional[str] = None
    error_message: Optional[str] = None
    # False once the time to apply has passed: a failed send can't be retried.
    retry_open: bool = True


class PaginatedRecruiterApplications(BaseModel):
    data: List[RecruiterApplicationRow]
    total: int
    page: int
    page_size: int
    total_pages: int
    # Counts per status for the tracker's "All Statuses" dropdown — same
    # filters as the list (candidate, search, date) but ignoring status.
    # Keys: ALL, SENT, PENDING, FAILED (FAILED includes QUEUED replays).
    status_counts: Optional[dict] = None


class ApplyResponse(BaseModel):
    success: bool
    message: str
    application_id: Optional[str] = None


class GenerateResumeRequest(BaseModel):
    consultant_id: int
    requirement_id: int


class GenerateResumeResponse(BaseModel):
    success: bool
    message: str
    resume_id: Optional[str] = None
    generation_status: str


class DashboardStatsResponse(BaseModel):
    role: str
    # Consultant-specific
    total_assigned: Optional[int] = None
    total_applied: Optional[int] = None
    total_resumes_generated: Optional[int] = None
    # Recruiter-specific
    total_requirements: Optional[int] = None
    total_consultants: Optional[int] = None
    total_applications_sent: Optional[int] = None


class ResumeInfoDTO(BaseModel):
    """consultant.ts ResumeInfo."""
    generated: bool
    viewUrl: Optional[str] = None
    downloadPdfUrl: Optional[str] = None
    downloadDocxUrl: Optional[str] = None
    atsScore: Optional[float] = None
    # "generated" = tailored GeneratedResume (auto, ATS-scored against the
    # requirement's JD). "manual" = a Resume the consultant authored
    # themselves via the no-JD custom flow, linked by requirement_id.
    sourceType: Optional[str] = None
    resumeId: Optional[str] = None


class ConsultantRequirementResponse(BaseModel):
    """consultant.ts RequirementDTO — used by GET /api/consultant/requirements."""
    id: str
    role: str
    vendor: str
    client: str
    location: str
    workMode: str
    employmentTypes: List[str]
    matchScore: float
    status: str
    resume: ResumeInfoDTO
    vendorEmail: Optional[str] = None
    assignmentExists: bool
    appliedAt: Optional[str] = None
    skills: List[str] = []
    experience: Optional[str] = None
    # True when this requirement has no job_description at all — the
    # tailored GeneratedResume pipeline needs a JD to work from, so for
    # these the dashboard offers the manual custom-resume flow instead.
    hasJobDescription: bool = True


class ConsultantRequirementsListResponse(BaseModel):
    """consultant.ts PaginatedResponse<RequirementDTO> — flat, no meta wrapper."""
    data: List[ConsultantRequirementResponse]
    total: int
    page: int
    pageSize: int


class VendorContactDTO(BaseModel):
    name: str
    email: str
    phone: str


class RecruiterParsedFieldsDTO(BaseModel):
    experience: str = ""
    skills: List[str] = []
    education: str = ""
    budget: str = ""


class RecruiterRequirementResponse(BaseModel):
    """recruiter.types.ts RequirementDTO — used by GET /api/recruiter/requirements."""
    id: str
    role: str
    vendor: str
    client: str
    location: str
    employmentTypes: List[str]
    workMode: str
    receivedDate: str
    status: str
    jobDescription: str
    parsedFields: RecruiterParsedFieldsDTO
    vendorContact: VendorContactDTO
    # Consultants (from this recruiter's own roster) matched to this
    # requirement — batch-loaded per page, not per row, to avoid N+1
    # queries. Empty list if none matched yet.
    matchedConsultants: List[str] = []


class ConsultantFilteredRequirementResponse(RecruiterRequirementResponse):
    """recruiter.types.ts ConsultantRequirementDTO — extends RequirementDTO."""
    matchScore: float
    matchedSkills: List[str]
    missingSkills: List[str]
    matchReason: str
    resumeStatus: str  # "ready" | "not_generated"
    alreadyApplied: bool
    gmailConnected: bool
    atsScore: float


class PaginationMetaDTO(BaseModel):
    page: int
    pageSize: int
    total: int
    totalPages: int


class RecruiterRequirementsListResponse(BaseModel):
    """recruiter.types.ts PaginatedResponse<RequirementDTO> — meta wrapper."""
    data: List[RecruiterRequirementResponse]
    meta: PaginationMetaDTO


class ConsultantFilteredRequirementsListResponse(BaseModel):
    """recruiter.types.ts PaginatedResponse<ConsultantRequirementDTO> — meta wrapper."""
    data: List[ConsultantFilteredRequirementResponse]
    meta: PaginationMetaDTO