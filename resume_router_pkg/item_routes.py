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
from .schemas import *
from .helpers import *
from .text_parser import (
    _deep_extract_text_from_docx,
    _heuristic_parse_resume_text,
    _generic_parse_resume_text,
)

router = APIRouter()

@router.get("/{resume_id}/ai-status")
async def get_ai_resume_status(
    resume_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Light poll for an AI tailoring job: status only (no data/S3 work)
    until the cron finishes; then the client loads GET /api/resume/{id}."""
    resume = await _get_resume_for_user(db, resume_id, current_user)
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")
    job = (resume.data or {}).get("ai_job") or {}
    return {
        "id": resume.id,
        "status": resume.status,  # ai_queued | ai_running | draft (done) | ai_failed
        "done": resume.status not in ("ai_queued", "ai_running"),
        "ats_score": resume.ats_score,
        "base_match": job.get("base_match"),
        "tailored_match": job.get("tailored_match"),
        # AI cost of THIS resume (GPT-6 Luna), written by rap_python_cron.
        "model": job.get("model"),
        "cost_usd": job.get("cost_usd"),
        "cost_inr": job.get("cost_inr"),
        "error": job.get("error"),
    }


@router.post("/{resume_id}/finalize", response_model=ResumeResponse)
async def finalize_resume(
    resume_id: int,
    request: FinalizeResumeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    resume = await _get_resume_for_user(db, resume_id, current_user)
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    # BUG FIX ("Skills Gap panel still shows after finalize"):
    # missing_skills lives inside resume.data, the same JSON the preview
    # reads everywhere (Edit, View, future re-opens) — ResumeRichPreview's
    # Skills Gap panel is marked print:hidden specifically because it's a
    # generation-time aid ("here's what to still add"), not something
    # meant to persist once the resume is done. Nothing ever stripped it
    # from storage before, so a resume finalized with unresolved gaps kept
    # showing that orange panel forever afterward. Drop it here, once,
    # at the point the resume is actually being finalized.
    finalized_data = dict(request.data)
    finalized_data.pop("missing_skills", None)
    # jd_added only drives the review dialog's highlight/✕ list; the
    # added skills/bullets/summary points themselves stay in the resume.
    finalized_data.pop("jd_added", None)
    # AI tailoring bookkeeping (cron job inputs/stats) — not resume content.
    finalized_data.pop("ai_job", None)

    resume.data = finalized_data
    resume.template = request.template or "classic"
    resume.status = 'generating'
    await db.commit()
    await db.refresh(resume)

    # BUG FIX ("template picked at finalize, but View/Download show a
    # different look than Edit's preview"): this used to build the DOCX
    # correctly with `template`, then LibreOffice-convert it to a PDF and
    # store THAT as resume.s3_key. LibreOffice headless doesn't reliably
    # preserve template-specific OOXML formatting (banner header shading,
    # boxed objective, accent-box experience blocks) on conversion, so the
    # PDF View/Download actually served came out flatter/plainer than the
    # DOCX it was built from — while Edit's preview (rendered client-side
    # from `data`, never touching that PDF) always looked right. Dropping
    # the PDF step entirely and storing the DOCX itself as resume.s3_key
    # means every screen reads the one same rendering.
    from phase6 import _generate_docx

    resume_dir = Path("/tmp/resumes") / str(resume.user_id) / str(resume.id)
    resume_dir.mkdir(parents=True, exist_ok=True)
    docx_path = resume_dir / "resume.docx"

    try:
        await asyncio.to_thread(_generate_docx, resume.data, docx_path, template=resume.template)
        docx_s3_key = f"users/{resume.user_id}/resumes/{resume.id}/resume.docx"
        await db.commit()
        with open(docx_path, "rb") as f:
            # PERF FIX: blocking boto3 upload off the event loop.
            if await asyncio.to_thread(
                upload_file_to_s3,
                f, docx_s3_key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ):
                resume.s3_key = docx_s3_key
                resume.status = 'completed'
            else:
                resume.status = 'failed_upload'
    except Exception as e:
        resume.status = 'failed_generation'
        print(f"Resume generation failed: {e}")
        from error_logger import log_db_error
        await log_db_error(
            stage="resume_finalize_docx",
            error=e,
            source_type="resume",
            source_id=str(resume.id),
        )
    finally:
        # S3-ONLY FIX: never leave the resume copy on the server disk
        import shutil as _shutil
        _shutil.rmtree(resume_dir, ignore_errors=True)

    await db.commit()
    await db.refresh(resume)

    return resume


@router.get("/{id}/text", response_model=BaseResumeTextDTO)
async def get_resume_text(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Plain-text counterpart to the structured GET /{id} — for a manually
    uploaded resume (see /upload above), `data` only ever holds
    {"raw_text": "..."}, never the structured personal_info/experience/
    education fields the JSON editor (GET /{id} + ResumeEditorPage.tsx)
    expects. Reusing that editor for these resumes rendered a blank
    template with every field empty and no error anywhere — this endpoint
    (and PUT below) back a dedicated plain-text editor instead, mirroring
    GET/PUT /base/text for the base resume.
    """
    resume = await _get_resume_for_user(db, id, current_user)
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    return BaseResumeTextDTO(
        text=(resume.data or {}).get("raw_text", "") or "",
        filename=resume.title,
    )


@router.put("/{id}/text")
async def update_resume_text(
    id: int,
    request: BaseResumeTextUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    resume = await _get_resume_for_user(db, id, current_user)
    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    # Reassign (rather than mutate in place) so SQLAlchemy's change
    # tracking reliably picks up the JSONB column update — mutating a
    # dict in place on some backends/drivers doesn't always mark the
    # attribute dirty for JSON columns.
    existing = dict(resume.data or {})
    existing["raw_text"] = request.text
    resume.data = existing
    # BUG FIX: this only ever updated data["raw_text"] — the actual file
    # streamed back by View (/{id}/view) and Download (/{id}/download,
    # /{id}/download/file) reads resume.s3_key, which was never touched
    # here. Saving an edit had no effect on what View/Download served; it
    # kept returning the exact original uploaded file forever — same class
    # of bug as update_base_resume_text above, same fix: regenerate a DOCX
    # from the edited text and overwrite the object at the same s3_key, so
    # nothing else that already references s3_key needs to change.
    if resume.s3_key:
        import io
        from docx import Document
        try:
            doc = Document()
            for line in (request.text or "").split("\n"):
                doc.add_paragraph(line)
            buf = io.BytesIO()
            doc.save(buf)
            docx_bytes = buf.getvalue()
            # Uploads always write s3_key ending in .docx (see /upload
            # above) — force it here too in case this endpoint is ever
            # reached for an older/differently-keyed record, so the
            # extension-based media-type detection in the download
            # endpoints doesn't end up mislabeling the content.
            key = resume.s3_key if resume.s3_key.lower().endswith(".docx") else resume.s3_key.rsplit(".", 1)[0] + ".docx"
            await db.commit()
            # PERF FIX: blocking boto3 upload off the event loop.
            await asyncio.to_thread(
                upload_file_to_s3,
                io.BytesIO(docx_bytes), key,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            resume.s3_key = key
        except Exception as e:
            # Don't fail the save over a DOCX regen hiccup — the raw_text
            # edit itself already committed below.
            print(f"Resume DOCX regeneration on text save failed for resume {resume.id}: {e}")
            from error_logger import log_db_error
            await log_db_error(
                stage="resume_docx_regen_on_text_save",
                error=e,
                source_type="resume",
                source_id=str(resume.id),
            )
    await db.commit()
    return {"success": True, "message": "Resume text updated successfully"}


@router.get("/{id}", response_model=ResumeResponse)
async def get_resume(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # BUG FIX: was owner-only (Resume.user_id == current_user.id) — same
    # class of bug as /download. Uses the shared role-scoped helper instead.
    resume = await _get_resume_for_user(db, id, current_user)

    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    # BACKFILL: manually-uploaded resumes only ever got data={"raw_text":
    # ...} at upload time (see /upload above) — no structured fields, so
    # the frontend routes these to the plain-text editor forever, even
    # after this same backfill was added for the base resume. Mirrors
    # get_base_resume_content's approach exactly: try the free,
    # synchronous heuristic parser first (these resumes reliably follow
    # one template, so this resolves instantly for the common case), and
    # only fall back to a real AI call when that doesn't match. raw_text
    # is kept alongside the parsed fields (not replaced) so the plain-text
    # editor and AI tailoring/matching, which both still read raw_text,
    # keep working unchanged.
    def _is_raw_text_only(d: dict) -> bool:
        return bool(d) and set(d.keys()) <= {"raw_text"}

    # RECOVERY ("Edit on an uploaded resume shows a blank form"): resumes
    # uploaded before _deep_extract_text_from_docx existed can be stuck
    # with data={"raw_text": ""} -- their text lived in text boxes/headers
    # the old extractor couldn't see, so the backfill below had nothing to
    # parse. Re-read the original DOCX once and store the recovered text,
    # then let the normal backfill run. Scoped to raw_text-only records
    # with EMPTY raw_text (i.e. uploads only -- generated resumes never
    # carry raw_text), so nothing else is affected.
    if (
        _is_raw_text_only(resume.data or {})
        and not (resume.data.get("raw_text") or "").strip()
        and resume.s3_key
        and resume.s3_key.lower().endswith(".docx")
    ):
        try:
            await db.commit()
            file_body, _ = await asyncio.to_thread(download_file_from_s3, resume.s3_key)
            if file_body:
                recovered = (
                    await asyncio.to_thread(_extract_text_from_docx, file_body)
                    or await asyncio.to_thread(_deep_extract_text_from_docx, file_body)
                )
                if (recovered or "").strip():
                    resume.data = {"raw_text": recovered}
                    await db.commit()
                    await db.refresh(resume)
        except Exception as e:
            print(f"Resume raw_text recovery from S3 failed for resume {resume.id}: {e}")

    # REPAIR for uploads already saved with that bad template parse. Only
    # touches a record when ALL of these hold, so nothing a user has
    # edited is ever overwritten:
    #   - it still carries the automatic-parse note and its raw_text,
    #   - it has no jobs, and
    #   - its fields are exactly what the template parser produces from its
    #     raw_text today (i.e. nobody has saved edits since).
    # It's reset to raw_text-only so the corrected backfill below re-runs.
    try:
        _d = resume.data or {}
        _raw = _d.get("raw_text") or ""
        if (
            _raw.strip()
            and _d.get("generation_notes") == "Parsed automatically from plain text (no AI used) — please review for accuracy."
            and not _d.get("experience")
        ):
            _fresh = _heuristic_parse_resume_text(_raw)
            _stored = {k: v for k, v in _d.items() if k != "raw_text"}
            if _fresh is not None and json.dumps(_fresh, sort_keys=True, default=str) == json.dumps(_stored, sort_keys=True, default=str):
                resume.data = {"raw_text": _raw}
                await db.commit()
                await db.refresh(resume)
    except Exception as e:
        print(f"Resume bad-parse repair check failed for resume {resume.id}: {e}")

    if _is_raw_text_only(resume.data or {}) and (resume.data.get("raw_text") or "").strip():
        raw_text = resume.data["raw_text"]
        try:
            # In-house template parser first (unchanged), then the generic
            # parser for common vendor layouts -- both free, no AI. The
            # generic one returns None unless it placed every line, so
            # anything it can't handle still falls through to AI below.
            # BUG FIX ("uploaded resumes open with phone number as the name
            # and job bullets inside the skills table"): the in-house
            # template parser accepts ANY resume that merely contains a
            # heading like "Education" or "Experience", and on a non-
            # template resume it finds zero jobs and dumps the bullets into
            # technical_proficiencies. Only trust it when it actually found
            # jobs ("Associated with ..." entries); otherwise use the
            # generic parser.
            template_data = _heuristic_parse_resume_text(raw_text)
            if template_data and template_data.get("experience"):
                heuristic_data = template_data
            else:
                heuristic_data = _generic_parse_resume_text(raw_text)
            if heuristic_data:
                resume.data = {**heuristic_data, "raw_text": raw_text}
                await db.commit()
                await db.refresh(resume)
        except Exception as e:
            print(f"Resume content backfill (heuristic) failed for resume {resume.id}: {e}")

    if _is_raw_text_only(resume.data or {}) and (resume.data.get("raw_text") or "").strip():
        raw_text = resume.data["raw_text"]
        from claude_service import parse_resume_text_to_structured_data
        try:
            parsed_data, rate_limits, usage_info = await asyncio.to_thread(
                parse_resume_text_to_structured_data, raw_text
            )
            if rate_limits:
                await save_openai_rate_limits(db, rate_limits)
            if usage_info:
                # Only persist when the AI call actually succeeded — see
                # the matching comment in get_base_resume_content for why
                # (a blank "parsing unavailable" skeleton would otherwise
                # look identical to a completed backfill and permanently
                # block every future retry).
                from phase8_ai_usage_service import log_ai_usage
                await log_ai_usage(
                    db,
                    purpose="resume_backfill",
                    model="claude-sonnet-4-6",
                    input_tokens=usage_info["input_tokens"],
                    output_tokens=usage_info["output_tokens"],
                    consultant_id=str(resume.user_id),
                )
                resume.data = {**parsed_data, "raw_text": raw_text}
                await db.commit()
                await db.refresh(resume)
            else:
                print(f"Resume content backfill returned no usage_info (AI call unavailable) for resume {resume.id}.")
        except Exception as e:
            print(f"Resume content backfill (AI) failed for resume {resume.id}: {e}")
            from error_logger import log_db_error
            await log_db_error(
                stage="resume_content_backfill",
                error=e,
                source_type="resume",
                source_id=str(resume.id),
            )

    return resume


@router.put("/{id}", response_model=ResumeResponse)
async def update_resume(
    id: int,
    request: ResumeUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # BUG FIX: was owner-only (Resume.user_id == current_user.id) — same
    # class of bug as /download. Uses the shared role-scoped helper instead.
    resume = await _get_resume_for_user(db, id, current_user)

    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    if request.title is not None:
        resume.title = request.title
    if request.target_role is not None:
        resume.target_role = request.target_role
    if request.job_description is not None:
        resume.job_description = request.job_description
    if request.data is not None:
        resume.data = request.data
    if request.status is not None:
        status_val = request.status.strip().lower()
        if status_val not in RESUME_STATUS_IDS:
            raise HTTPException(
                status_code=422,
                detail=f"status must be one of: {sorted(RESUME_STATUS_IDS)}",
            )
        resume.status = status_val
    template_changed = False
    if request.template is not None:
        if request.template not in RESUME_TEMPLATE_IDS:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown template '{request.template}'. Allowed: {', '.join(sorted(RESUME_TEMPLATE_IDS))}",
            )
        template_changed = request.template != (resume.template or "classic")
        resume.template = request.template

    await db.commit()
    await db.refresh(resume)

    # BUG FIX: this endpoint only ever updated the `data` JSON column —
    # the actual downloadable file sitting in S3 was generated once at
    # creation time and never touched again. Editing a resume (adding a
    # LinkedIn URL, fixing a typo, or picking up a template fix like the
    # Declaration section removal) had zero effect on what "Download"
    # actually served — it kept returning the exact same stale file
    # forever. Regenerate and re-upload whenever the content changed, so
    # Save Changes and Download never drift apart again.
    #
    # BUG FIX ("view/download resume doesn't load the expected template
    # after editing"): this used to regenerate a PDF (via LibreOffice) as
    # the primary artifact and only patch up a separate .docx key as an
    # afterthought — LibreOffice doesn't reliably preserve template-
    # specific formatting (shading, borders) on conversion, so the PDF
    # View/Download served could look plainer than the template actually
    # selected. Generating and storing the DOCX itself as resume.s3_key
    # removes that lossy conversion step entirely.
    # Rebuild the DOCX when the content changed, or when only the template
    # changed (e.g. Download right after picking a new template), so
    # View/Download always use the chosen layout.
    if request.data is not None or template_changed:
        from phase6 import _generate_docx
        from pathlib import Path

        resume_dir = Path("/tmp/resumes") / str(resume.user_id) / str(resume.id)
        resume_dir.mkdir(parents=True, exist_ok=True)
        docx_path = resume_dir / "resume.docx"

        try:
            await asyncio.to_thread(_generate_docx, resume.data, docx_path, template=resume.template or "classic")
            docx_key = resume.s3_key or f"users/{resume.user_id}/resumes/{resume.id}/resume.docx"
            await db.commit()
            with open(docx_path, "rb") as f:
                # PERF FIX: blocking boto3 upload off the event loop.
                if await asyncio.to_thread(
                    upload_file_to_s3,
                    f, docx_key,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ):
                    resume.s3_key = docx_key
                    resume.status = 'completed'
                    await db.commit()
                    await db.refresh(resume)
        except Exception as e:
            # Don't fail the save over a regen hiccup — the data edit
            # itself already succeeded and committed above. The next save
            # (or the lazy self-heal in download_resume) will retry.
            print(f"DOCX regeneration on save failed for resume {resume.id}: {e}")
            from error_logger import log_db_error
            await log_db_error(
                stage="resume_docx_regen_on_save",
                error=e,
                source_type="resume",
                source_id=str(resume.id),
            )
        finally:
            # S3-ONLY FIX: never leave the resume copy on the server disk
            import shutil as _shutil
            _shutil.rmtree(resume_dir, ignore_errors=True)

    return resume


@router.delete("/{id}")
async def delete_resume(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # BUG FIX: was owner-only (Resume.user_id == current_user.id) — same
    # class of bug as /download. Uses the shared role-scoped helper instead.
    resume = await _get_resume_for_user(db, id, current_user)

    if not resume or resume.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Resume not found")

    resume.deleted_at = datetime.now(timezone.utc)
    await db.commit()

    return {"success": True}


@router.get("/{id}/download")
async def download_resume(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # BUG FIX: was `select(Resume).where(Resume.id == id, Resume.user_id ==
    # current_user.id)` — only ever matched when the CALLER owned the resume.
    # /admin/apply/:reqId and /recruiter/apply/:reqId reuse this same page to
    # apply on behalf of a consultant, so current_user is the admin/recruiter,
    # not the consultant who owns the resume — this 404'd every single time
    # for them ("Preparing resume attachment..." -> "Failed to download and
    # attach resume"). Now uses the shared role-scoped helper (same one
    # get_resume/update_resume/delete_resume already use above) instead of
    # duplicating the ADMIN/RECRUITER/owner query logic inline: ADMIN sees
    # any resume, RECRUITER sees their own + assigned consultants', everyone
    # else only their own.
    resume = await _get_resume_for_user(db, id, current_user)

    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    # BUG FIX ("View shows a different template than Edit/Download"): this
    # used to store a LibreOffice-converted PDF as the canonical s3_key and
    # separately patch up a matching .docx as a rendering source — the PDF
    # conversion doesn't reliably preserve template-specific formatting
    # (shading, borders), so View (which preferred the PDF whenever the
    # .docx companion was missing) could show a flatter look than the
    # template actually selected. resume.s3_key now always points straight
    # at the DOCX — same file Edit's Save Changes and Download both write
    # — so there's nothing left to reconcile here.
    if not resume.s3_key and resume.data:
        # SELF-HEAL: some resumes have tailored content (resume.data) but
        # never got a file — the earlier generate/finalize call hit a
        # transient failure and left status as 'failed_generation'/
        # 'failed_upload' with no s3_key. Previously this just 400'd
        # forever, which is what the frontend's generic catch turns into
        # "Failed to download and attach resume" — the user has no way to
        # recover short of clicking "Generate Tailored Resume" again from
        # scratch. Instead, retry building the DOCX from the data that's
        # already there before giving up.
        from phase6 import _generate_docx
        from pathlib import Path

        resume_dir = Path("/tmp/resumes") / str(resume.user_id) / str(resume.id)
        resume_dir.mkdir(parents=True, exist_ok=True)
        docx_path = resume_dir / "resume.docx"

        upload_error: list = []
        try:
            await asyncio.to_thread(_generate_docx, resume.data, docx_path, template=resume.template or "classic")
            docx_key = f"users/{resume.user_id}/resumes/{resume.id}/resume.docx"
            await db.commit()
            with open(docx_path, "rb") as f:
                # PERF FIX: blocking boto3 upload off the event loop.
                if await asyncio.to_thread(upload_file_to_s3, f, docx_key, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", _error_out=upload_error):
                    resume.s3_key = docx_key
                    resume.status = 'completed'
                    await db.commit()
                    await db.refresh(resume)
        except Exception as e:
            print(f"Lazy DOCX regeneration failed for resume {resume.id}: {e}")
            upload_error = [str(e)]
            from error_logger import log_db_error
            await log_db_error(
                stage="resume_lazy_docx_regen",
                error=e,
                source_type="resume",
                source_id=str(resume.id),
            )
        finally:
            # S3-ONLY FIX: never leave the resume copy on the server disk
            import shutil as _shutil
            _shutil.rmtree(resume_dir, ignore_errors=True)

        if not resume.s3_key:
            # BUG FIX ("View gives a generic 400 with no way to diagnose
            # it without server log access"): the real reason (a boto3/
            # Spaces error, most often a permissions issue scoped to a
            # specific key prefix — this "users/" prefix is only ever
            # used by resume generation, unlike prefixes used elsewhere
            # in the app that may have broader write access) used to only
            # ever reach a print() statement. Surfacing it in the 400
            # detail itself makes this self-diagnosable from the browser
            # alone.
            detail = "This resume doesn't have a generated file yet. Click 'Generate Tailored Resume' to create one."
            if upload_error:
                detail += f" (Storage error: {upload_error[0]})"
            raise HTTPException(status_code=400, detail=detail)

    if not resume.s3_key:
        raise HTTPException(status_code=400, detail="This resume doesn't have a generated file yet. Click 'Generate Tailored Resume' to create one.")

    url = generate_presigned_url(resume.s3_key)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to generate download link.")

    # Update download stats
    resume.download_count += 1
    resume.last_downloaded = datetime.now(timezone.utc)
    await db.commit()

    safe_title = "".join(
        c for c in (resume.title or f"Resume_{id}") if c.isalnum() or c in " -_"
    ).strip() or f"Resume_{id}"

    return {
        "url": url,
        "filename": f"{safe_title}.docx",
        "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }


@router.get("/{id}/download/file")
async def download_resume_file(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Stream the resume PDF bytes through the API.

    Why this exists alongside /{id}/download (which returns a presigned URL):
    presigned Spaces URLs work for window.open()/navigation, but a browser
    fetch() of one is a cross-origin XHR and is blocked unless the Space has
    a CORS policy. The compose/apply screens need the actual bytes to build a
    File for attachment, so they call this instead - same origin as the rest
    of the API, auth enforced, no bucket CORS required.
    """
    resume = await _get_resume_for_user(db, id, current_user)

    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    if not resume.s3_key:
        raise HTTPException(status_code=400, detail="Resume does not have a generated file.")

    await db.commit()
    body, content_type = await asyncio.to_thread(download_file_from_s3, resume.s3_key)
    if body is None:
        raise HTTPException(status_code=502, detail="Could not retrieve the resume file from storage.")

    safe_title = "".join(c for c in (resume.title or f"Resume_{id}") if c.isalnum() or c in " -_").strip()
    # BUG FIX: filename extension was hardcoded to ".pdf" regardless of the
    # actual stored file — now that uploads are DOCX-only (see /upload
    # above), this was saving downloaded files as "Title.pdf" while the
    # bytes inside were actually a .docx, which most apps then fail to open.
    # Derive it from the real stored key instead.
    ext = os.path.splitext(resume.s3_key)[1] or ".docx"
    filename = f"{safe_title or f'Resume_{id}'}{ext}"

    resume.download_count += 1
    resume.last_downloaded = datetime.now(timezone.utc)
    await db.commit()

    return Response(
        content=body,
        media_type=content_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{id}/download/file/docx")
async def download_resume_docx(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """DOCX counterpart of download_resume_file above. Derives the key
    from s3_key's own naming pattern (extension swapped) rather than a
    separate column, since the upload above always writes it that way."""
    resume = await _get_resume_for_user(db, id, current_user)

    if not resume:
        raise HTTPException(status_code=404, detail="Resume not found")

    # BUG FIX ("View/Download both open the browser print dialog instead
    # of DOCX"): this used to 400 immediately with "Resume does not have
    # a generated file" whenever s3_key was empty — which is exactly the
    # case for a resume that only has structured `data` and was never
    # uploaded/finalized to an actual file. The frontend's fallback for
    # that 400 was to render the resume client-side and trigger the
    # browser's print dialog (Save as PDF), which is what was showing up
    # instead of a DOCX. Now: only attempt the S3 lookup when a s3_key
    # actually exists: no key at all skips straight to generating from
    # resume.data below, same as the "found a key but the DOCX at that
    # key is missing" self-heal case already handles.
    docx_key = resume.s3_key.rsplit(".", 1)[0] + ".docx" if resume.s3_key else None
    await db.commit()
    body, content_type = (
        await asyncio.to_thread(download_file_from_s3, docx_key) if docx_key else (None, None)
    )

    if body is None:
        # SELF-HEAL ("Resume does not have a generated DOCX" — this was the
        # error the Apply page's "Choose Resume" attach step surfaced):
        # generate/finalize_resume upload the DOCX to S3 in a try/except
        # that only logs on failure ("DOCX upload failed (PDF result
        # unaffected)") rather than failing the whole request — so a
        # resume can end up with a working PDF (resume.s3_key) but no
        # DOCX ever actually landed at docx_key. Previously that meant
        # this endpoint 400'd forever with no way to recover short of
        # regenerating the resume from scratch. Same self-heal pattern as
        # download_resume's missing-PDF case above: rebuild the DOCX from
        # resume.data (still in the DB either way) and upload it to the
        # expected key, then serve those freshly-generated bytes directly
        # instead of round-tripping back through S3.
        if resume.data:
            from phase6 import _generate_docx
            from pathlib import Path

            resume_dir = Path("/tmp/resumes") / str(resume.user_id) / str(resume.id)
            resume_dir.mkdir(parents=True, exist_ok=True)
            docx_path = resume_dir / "resume.docx"

            try:
                await asyncio.to_thread(_generate_docx, resume.data, docx_path, template=resume.template or "classic")
                with open(docx_path, "rb") as f:
                    docx_bytes = f.read()
                # Only upload back to S3 if there's actually a key to put
                # it at — a resume with no s3_key at all has nowhere
                # established to store it yet, so just serve the bytes
                # this once rather than inventing a storage location.
                if docx_key:
                    with open(docx_path, "rb") as f:
                        # PERF FIX: blocking boto3 upload off the event loop.
                        await asyncio.to_thread(
                            upload_file_to_s3,
                            f, docx_key,
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        )
                body = docx_bytes
                content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            except Exception as e:
                print(f"Lazy DOCX regeneration failed for resume {resume.id}: {e}")
                from error_logger import log_db_error
                await log_db_error(
                    stage="resume_lazy_docx_regen",
                    error=e,
                    source_type="resume",
                    source_id=str(resume.id),
                )
            finally:
                # S3-ONLY FIX: never leave the resume copy on the server disk
                import shutil as _shutil
                _shutil.rmtree(resume_dir, ignore_errors=True)

        if body is None:
            raise HTTPException(status_code=400, detail="Resume does not have a generated DOCX.")

    safe_title = "".join(c for c in (resume.title or f"Resume_{id}") if c.isalnum() or c in " -_").strip()
    filename = f"{safe_title or f'Resume_{id}'}.docx"

    return Response(
        content=body,
        media_type=content_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )