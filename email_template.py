# email_template.py
# ---------------------------------------------------------------------------
# Phase 7 - Email Template Service
# Builds configurable email body for application emails
# ---------------------------------------------------------------------------

import os
from typing import Optional


# BUG FIX ("T: <company number> EXT +1 4693924030 EXT 107" — the extension
# repeating the whole phone number in an employer/recruiter's signature):
# the Signature Settings page (SignatureSettingsPage.tsx) stores a
# person's "Extension" as ONE combined column — "<extensionBase phone
# number> EXT <extensionNumber>" (see that page's joinExtension/
# splitExtension, EXT_SEPARATOR = " EXT ") — extensionBase there is a
# secondary/alternate phone number, unrelated to and never used by this
# signature's own "T: {COMPANY_LINE_NUMBER}" line. permission_service.py's
# get_handling_recruiter used to hand that WHOLE combined string straight
# through as employer_extension, so build_signature_text/html appended
# "EXT " in front of the entire stored value — extensionBase and all —
# instead of just the real extension digits after it. Splitting on the
# same separator and keeping only the part after it recovers just the
# actual extension.
EXTENSION_FIELD_SEPARATOR = " EXT "


def extract_extension_digits(raw: Optional[str]) -> Optional[str]:
    """Given a User.extension column value — which may be a bare
    extension ("107") or the combined "<base number> EXT <ext>" format
    the Signature Settings page stores — return just the actual
    extension digits to show after "EXT " in a signature. None/blank
    input returns None."""
    if not raw:
        return None
    idx = raw.find(EXTENSION_FIELD_SEPARATOR)
    ext = raw[idx + len(EXTENSION_FIELD_SEPARATOR):] if idx != -1 else raw
    ext = ext.strip()
    return ext or None


def extract_extension_base(raw: Optional[str]) -> Optional[str]:
    """The telephone-number half of a combined "<base number> EXT <ext>"
    User.extension value (shown on the signature's "T:" line). A bare
    extension ("107") has no telephone part, so None is returned."""
    if not raw:
        return None
    idx = raw.find(EXTENSION_FIELD_SEPARATOR)
    if idx == -1:
        return None
    base = raw[:idx].strip()
    return base or None


DEFAULT_TEMPLATE = """Hi {vendor_contact_name},

I hope you are doing well.

Please find attached my updated resume for the {role} position.

My background aligns well with this requirement, especially in {top_skills}.

Please let me know if you need any additional details.
"""
# FEATURE CHANGE: previously ended with "Thanks & Regards,\n" — removed
# now that the appended signature (build_signature_text/html) supplies
# its own "Best regards," line directly before the consultant's identity,
# positioned after the new Employer Details block. Keeping both would
# have shown two sign-off lines back to back with Employer Details
# sandwiched oddly between them.


# ---------------------------------------------------------------------------
# Signature block — sender's own contact card, appended after "Thanks &
# Regards,". Previously the sign-off was just three plain text lines
# (consultant_name/phone/email) baked into DEFAULT_TEMPLATE, and always
# showed the CONSULTANT's contact info even when an admin/recruiter sent
# the application on their behalf — the vendor had no way to know who to
# actually reply to. Now built from whoever is actually SENDING the email
# (current_user in phase7.py), with the consultant's own info used only
# when they're applying for themselves. HTML version matches the signature
# card design provided (name, title, LinkedIn, Email/Direct/Text/Address),
# plus the real company banner image supplied — embedded inline via CID
# (see COMPANY_BANNER_CID / BANNER_IMAGE_PATH), not as a regular
# attachment, so it renders inline in the signature like the sample.
# ---------------------------------------------------------------------------

COMPANY_LINE_NUMBER = os.getenv("COMPANY_LINE_NUMBER", "")
# Referenced as <img src="cid:{COMPANY_BANNER_CID}"> in build_signature_html
# below, and attached inline (Content-ID header, not a regular attachment)
# by gmail_send_service.build_mime_message — see BANNER_IMAGE_PATH there.
COMPANY_BANNER_CID = "company_banner_img"

COMPANY_BANNER_S3_KEY = os.getenv("COMPANY_BANNER_S3_KEY", "company-assets/banner.png")


# ---------------------------------------------------------------------------
# Sent-email signature layout (CHANGE, per the reference screenshots):
# plain stacked blocks instead of the old two-column card with a divider.
#
#   Employer Details:
#   <Name>                      (teal, bold)
#   Email: <email>              (link)
#   Mobile No: <phone>          (link, US format)
#   Telephone No: <tel> Ext <ext> (only when the recruiter has an extension;
#                                telephone = their saved number, else
#                                COMPANY_LINE_NUMBER)
#
#   (one blank line)
#
#   Best regards,
#   <Consultant name>           (teal, bold; no "Consultant" label under it)
#   Email: <email>
#   Mobile No: <phone>
#   LinkedIn: <LinkedIn URL>
#
# Removed on purpose: the "A:" address line, the "T:/EXT" rows and the
# LinkedIn/website links in the Employer Details block, and the company
# name/tagline lines at the end of the plain-text version.
# ---------------------------------------------------------------------------
import re as _re_phone


def format_us_phone(raw: Optional[str]) -> str:
    """Format a US number as "+1 (XXX) XXX-XXXX". Accepts 10 digits or 11
    digits starting with 1, in any punctuation ("4696630621",
    "+1 469 663 0621", "(469) 663-0621"). Anything else -- a non-US number,
    an extension, a number with letters -- is returned exactly as stored
    (trimmed), never guessed at. Area codes can't start with 0 or 1, so a
    digit string that does is left alone too."""
    if not raw:
        return ""
    text = str(raw).strip()
    if _re_phone.search(r"[A-Za-z]", text):
        return text
    digits = _re_phone.sub(r"\D", "", text)
    # BUG FIX (country code): a number saved with "+<code>" keeps the
    # country it was entered with. Before, "+65 9123 4567" (10 digits
    # starting with 6) or a short "+49 ..." number was re-read as US and
    # sent as "+1 (659) 123-4567". Only "+1" numbers get the US format;
    # other codes are grouped the same way the app shows them.
    if text.startswith("+") and not (len(digits) == 11 and digits.startswith("1")):
        return _format_intl_phone(digits) or text
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "23456789":
        return f"+1 ({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return text


# Same countries and grouping as the frontend (src/lib/phoneCountries.ts):
# dial code -> (min national digits, max national digits, leading groups).
_INTL_PHONE_FORMATS = {
    "44": (9, 10, [4]),    # United Kingdom  +44 7911 123456
    "91": (10, 10, [5]),   # India           +91 98765 43210
    "49": (7, 12, [3]),    # Germany         +49 151 23456789
    "61": (9, 9, [3, 3]),  # Australia       +61 412 345 678
    "65": (8, 8, [4]),     # Singapore       +65 9123 4567
}


def _format_intl_phone(digits: str) -> Optional[str]:
    """"+<code> <grouped number>" for a supported country code, "+<digits>"
    for any other code, None when there are no digits."""
    if not digits:
        return None
    for code, (lo, hi, groups) in _INTL_PHONE_FORMATS.items():
        national = digits[len(code):]
        if digits.startswith(code) and lo <= len(national) <= hi:
            parts, i = [], 0
            for g in groups:
                if i >= len(national):
                    break
                parts.append(national[i:i + g])
                i += g
            if i < len(national):
                parts.append(national[i:])
            return f"+{code} {' '.join(parts)}"
    return f"+{digits}"


def _tel_href(raw: Optional[str]) -> Optional[str]:
    """tel: target for a phone as stored/formatted, or None when it has no
    digits. Keeps a leading "+" (international), adds +1 for US numbers."""
    if not raw:
        return None
    text = str(raw).strip()
    digits = _re_phone.sub(r"\D", "", text)
    if not digits:
        return None
    if text.startswith("+"):
        return "tel:+" + digits
    if len(digits) == 10:
        return "tel:+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "tel:+" + digits
    return "tel:" + digits


def _ext_line(extension: Optional[str], telephone: Optional[str] = None) -> str:
    """Value of the "T:" (telephone) line: "<telephone> Ext <extension>".
    The telephone is the recruiter's own saved number (base half of the
    Extension field on Email Signature), else COMPANY_LINE_NUMBER."""
    number = (telephone or "").strip() or COMPANY_LINE_NUMBER
    if number:
        return f"{format_us_phone(number)} Ext {extension}"
    return f"Ext {extension}"


def _employer_text_block(lines: list, name: str, title: Optional[str],
                         email: Optional[str], phone: Optional[str],
                         extension: Optional[str] = None,
                         telephone: Optional[str] = None) -> None:
    lines.append("Employer Details:")
    lines.append(name)
    if email:
        lines.append(f"Email: {email}")
    if phone:
        lines.append(f"Mobile No: {format_us_phone(phone)}")
    if extension:
        ext_val = _ext_line(extension, telephone)
        lines.append(ext_val if ext_val.startswith("Ext ") else f"Telephone No: {ext_val}")
    lines.append("")


def build_signature_text(
    name: str,
    title: Optional[str],
    email: Optional[str],
    direct_number: Optional[str],
    extension: Optional[str],
    linkedin_url: Optional[str],
    *,
    employer_name: Optional[str] = None,
    employer_title: Optional[str] = None,
    employer_email: Optional[str] = None,
    employer_phone: Optional[str] = None,
    employer_extension: Optional[str] = None,
    extra_employers: Optional[list] = None,
    employer_telephone: Optional[str] = None,
) -> str:
    """Plain-text fallback signature -- used as the multipart/plain part of
    the sent email, and shown in the (plain-text) preview UI. Same order and
    content as build_signature_html(): Employer Details block(s) first, one
    blank line, then "Best regards," and the consultant's own details.
    employer_extension is accepted but no longer shown (see the layout note
    above); the whole Employer Details block is omitted when employer_name
    isn't provided, e.g. a consultant with no assigned recruiter."""
    lines = []

    if employer_name:
        _employer_text_block(lines, employer_name, employer_title, employer_email, employer_phone, employer_extension, employer_telephone)

    # One more Employer Details block per additional recruiter in CC.
    for ex in (extra_employers or []):
        if not ex.get("employer_name"):
            continue
        _employer_text_block(
            lines, ex["employer_name"], ex.get("employer_title"),
            ex.get("employer_email"), ex.get("employer_phone"),
            ex.get("employer_extension"), ex.get("employer_telephone"),
        )

    lines.append("Best regards,")
    lines.append(name)
    if email:
        lines.append(f"Email: {email}")
    if direct_number:
        lines.append(f"Mobile No: {format_us_phone(direct_number)}")
    if linkedin_url:
        lines.append(f"LinkedIn: {linkedin_url}")
    return "\n".join(lines).rstrip()


_SIG_FONT = "font-family:Arial,Helvetica,sans-serif;"
_SIG_LINK = "color:#2563eb;text-decoration:underline;"


def _phone_row_html(esc, phone: Optional[str]) -> str:
    shown = format_us_phone(phone)
    href = _tel_href(shown)
    if href:
        return f'<div><b>Mobile No:</b> <a href="{esc(href)}" style="{_SIG_LINK}">{esc(shown)}</a></div>'
    return f'<div><b>Mobile No:</b> {esc(shown)}</div>'


def _employer_html_block(esc, name: str, title: Optional[str],
                         email: Optional[str], phone: Optional[str],
                         extension: Optional[str] = None,
                         telephone: Optional[str] = None) -> str:
    title_html = ''  # role/designation line removed from the signature
    email_html = (
        f'<div><b>Email:</b> <a href="mailto:{esc(email)}" style="{_SIG_LINK}">{esc(email)}</a></div>'
        if email else ""
    )
    phone_html = _phone_row_html(esc, phone) if phone else ""
    ext_val = _ext_line(extension, telephone) if extension else ""
    ext_html = (
        (f'<div>{esc(ext_val)}</div>' if ext_val.startswith("Ext ") else f'<div><b>Telephone No:</b> {esc(ext_val)}</div>')
        if ext_val else ""
    )
    rows_html = (
        f'<div style="margin-top:6px;line-height:1.6;">{email_html}{phone_html}{ext_html}</div>'
        if (email_html or phone_html or ext_html) else ""
    )
    # The closing spacer is the one blank line between this block and
    # whatever follows it (the next Employer Details block, or "Best regards,").
    return (
        f'<div style="{_SIG_FONT}font-size:13px;color:#000000;font-weight:600;margin-top:12px;">Employer Details:</div>'
        f'<div style="{_SIG_FONT}font-size:13px;color:#334155;margin-top:6px;">'
        f'<div style="font-weight:700;color:#0f766e;font-size:14px;">{esc(name)}</div>'
        f'{title_html}{rows_html}</div>'
        f'<div style="{_SIG_FONT}font-size:13px;line-height:20px;">&nbsp;</div>'
    )


def build_signature_html(
    name: str,
    title: Optional[str],
    email: Optional[str],
    direct_number: Optional[str],
    extension: Optional[str],
    linkedin_url: Optional[str],
    *,
    banner_src: str = f"cid:{COMPANY_BANNER_CID}",
    employer_name: Optional[str] = None,
    employer_title: Optional[str] = None,
    employer_email: Optional[str] = None,
    employer_phone: Optional[str] = None,
    employer_extension: Optional[str] = None,
    employer_linkedin_url: Optional[str] = None,
    extra_employers: Optional[list] = None,
    employer_telephone: Optional[str] = None,
) -> str:
    """Rich HTML signature in the stacked layout described above. Sent as the
    multipart/html part (see gmail_send_service.build_mime_message), so it
    only renders in HTML-capable clients; plain-text clients fall back to
    build_signature_text().

    Employer Details (the recruiter handling this consultant -- see
    permission_service.get_handling_recruiter) comes FIRST, then one blank
    line, then "Best regards," and the consultant's own details. The
    employer_* fields are optional; the whole block is omitted when
    employer_name isn't provided. employer_extension, employer_linkedin_url
    and banner_src are accepted so existing call sites keep working, but are
    no longer shown."""
    import html as _html

    def esc(s: Optional[str]) -> str:
        return _html.escape(s) if s else ""

    employer_block_html = ""
    if employer_name:
        employer_block_html += _employer_html_block(esc, employer_name, employer_title, employer_email, employer_phone, employer_extension, employer_telephone)

    # Additional recruiters in CC: same stacked block, one per recruiter.
    for ex in (extra_employers or []):
        if not ex.get("employer_name"):
            continue
        employer_block_html += _employer_html_block(
            esc, ex["employer_name"], ex.get("employer_title"),
            ex.get("employer_email"), ex.get("employer_phone"),
            ex.get("employer_extension"), ex.get("employer_telephone"),
        )

    title_html = ''  # role/designation line removed from the signature
    rows = []
    if email:
        rows.append(f'<div><b>Email:</b> <a href="mailto:{esc(email)}" style="{_SIG_LINK}">{esc(email)}</a></div>')
    if direct_number:
        rows.append(_phone_row_html(esc, direct_number))
    if linkedin_url:
        rows.append(f'<div style="margin-top:6px;"><b>LinkedIn:</b> <a href="{esc(linkedin_url)}" style="{_SIG_LINK}font-weight:600;">{esc(linkedin_url)}</a></div>')
    rows_html = f'<div style="margin-top:6px;line-height:1.6;">{"".join(rows)}</div>' if rows else ""

    # With an Employer Details block above, its closing spacer already is the
    # one blank line, so "Best regards," needs no extra top margin.
    best_regards_margin = "0" if employer_block_html else "12px"
    return f"""
{employer_block_html}<div style="{_SIG_FONT}font-size:13px;color:#000000;font-weight:600;margin-top:{best_regards_margin};">Best regards,</div>
<div style="{_SIG_FONT}font-size:13px;color:#334155;margin-top:6px;">
<div style="font-weight:700;color:#0f766e;font-size:14px;">{esc(name)}</div>
{title_html}{rows_html}
</div>
""".strip()


def render_email_template(
    template: Optional[str] = None,
    vendor_contact_name: Optional[str] = None,
    role: str = "",
    top_skills: str = "",
) -> str:
    """
    Render email template with safe variable replacement.
    Missing vendor name falls back to 'Team'.
    """
    t = template or DEFAULT_TEMPLATE

    safe_values = {
        "vendor_contact_name": vendor_contact_name or "Team",
        "role": role or "the position",
        "top_skills": top_skills or "relevant technologies",
    }

    try:
        return t.format(**safe_values)
    except KeyError:
        for key, val in safe_values.items():
            t = t.replace(f"{{{key}}}", val)
        return t


def build_email_subject(role: str, consultant_name: str) -> str:
    """Build standard email subject line."""
    return f"Application for {role} - {consultant_name}"


def extract_top_skills(primary_skills: Optional[str], max_skills: int = 3) -> str:
    """
    Extract top N skills from comma-separated primary_skills string.
    Returns natural language string like 'React, TypeScript, and Node.js'
    """
    if not primary_skills:
        return "relevant technologies"

    skills = [s.strip() for s in primary_skills.split(",") if s.strip()]
    top = skills[:max_skills]

    if not top:
        return "relevant technologies"
    if len(top) == 1:
        return top[0]
    if len(top) == 2:
        return f"{top[0]} and {top[1]}"
    return f"{', '.join(top[:-1])}, and {top[-1]}"


# ---------------------------------------------------------------------------
# Signature images — see the upload/serve endpoints in main.py. A saved
# custom signature holds real <img src=".../api/settings/signature-image/
# <key>"> URLs (works fine for in-browser previews), but the actual
# outbound email must never reference that URL directly — many clients
# block remote images by default, and a locally-running dev backend isn't
# even reachable by an external recipient's mail client at all. This
# rewrites each one to a cid: reference and returns the {cid, key} pairs
# so the caller (process_single_email_queue_item in email_queue.py, which
# already downloads/attaches the company banner the same way) can
# download the actual bytes from Spaces and attach them inline.
# ---------------------------------------------------------------------------
import re as _re_sigimg

SIGNATURE_IMAGE_URL_RE = _re_sigimg.compile(
    r'src="[^"]*?/api/settings/signature-image/(signature-images/[^"]+?)"'
)


def rewrite_signature_images_for_send(html: Optional[str]):
    """Returns (rewritten_html, [{"cid": str, "key": str}, ...])."""
    if not html:
        return html, []

    images = []
    seen = {}

    def _replace(match):
        key = match.group(1)
        if key not in seen:
            seen[key] = f"sig_img_{len(seen)}"
            images.append({"cid": seen[key], "key": key})
        return f'src="cid:{seen[key]}"'

    rewritten = SIGNATURE_IMAGE_URL_RE.sub(_replace, html)
    return rewritten, images


def resolve_sender_fields(current_user, consultant) -> dict:
    """Build the signature's identity — always the CONSULTANT's own
    profile details (name, email, phone, LinkedIn), regardless of who is
    actually sending the email (the consultant themselves, or an
    admin/recruiter applying on their behalf). The vendor is applying to
    work with the consultant, so the consultant's own details are what
    should represent them in the signature either way.

    FEATURE CHANGE: this previously showed the SENDER's (admin/
    recruiter's) own contact info instead of the consultant's when an
    admin/recruiter applied on the consultant's behalf — reverted per
    updated requirement. See permission_service.get_handling_recruiter
    for the separate "Employer Details" block that now carries the
    handling recruiter's contact info instead, wherever that's relevant,
    rather than folding it into this signature identity.

    current_user is intentionally unused now but kept as a parameter so
    call sites (email_queue.py, phase7.py) don't need updating.

    Always builds the default signature card from these fields — the
    custom signature editor/save feature was removed."""
    return {
        "sender_name": (consultant.full_name if consultant else "") or "",
        # No "Consultant" label under the consultant's name in the sent email.
        "sender_title": None,
        "sender_email": (consultant.email if consultant else "") or "",
        "sender_direct_number": consultant.phone if consultant else None,
        "sender_extension": None,
        "sender_linkedin_url": getattr(consultant, "linkedin_url", None) if consultant else None,
    }


def build_application_email(
    vendor_contact_name: Optional[str],
    role: str,
    consultant_name: str,
    consultant_email: str,
    consultant_phone: Optional[str],
    primary_skills: Optional[str],
    custom_template: Optional[str] = None,
    *,
    sender_name: str = "",
    sender_title: Optional[str] = None,
    sender_email: Optional[str] = None,
    sender_direct_number: Optional[str] = None,
    sender_extension: Optional[str] = None,
    sender_linkedin_url: Optional[str] = None,
    sender_signature: Optional[str] = None,
    for_preview: bool = False,
) -> dict:
    """
    Build complete email content for an application.

    The intro paragraph is still about the consultant (their resume, their
    background) — only the sign-off signature identifies the SENDER
    (whoever is actually applying: an admin/recruiter on the consultant's
    behalf, or the consultant themselves), since that's who the vendor
    should actually reply to.

    for_preview=True (used by get_email_preview in phase7.py) points the
    banner image at a real servable URL instead of a cid: reference, since
    a browser rendering the Email Preview modal can't resolve cid: — only
    an actual email client can, once gmail_send_service attaches the image
    inline under that Content-ID at send time.

    Returns:
        {"subject": str, "body": str, "html_body": str, "preview": str,
         "inline_images": [{"cid": str}]}
    """
    top_skills = extract_top_skills(primary_skills)
    subject = build_email_subject(role, consultant_name)
    intro = render_email_template(
        template=custom_template,
        vendor_contact_name=vendor_contact_name,
        role=role,
        top_skills=top_skills,
    )

    # Fall back to the consultant's own info if no sender identity was
    # given at all (keeps this function usable exactly as before for any
    # other caller that hasn't been updated to pass sender_* yet).
    sig_name = sender_name or consultant_name
    sig_email = sender_email or consultant_email
    sig_direct = sender_direct_number or consultant_phone

    if sender_signature:
        html_signature = f'<div style="margin-top:12px;">{sender_signature}</div>'
        # Simple tag strip to generate the plain text version of the custom signature
        import re
        clean_text_sig = re.sub(r'<[^>]*>', '', sender_signature)
        text_signature = f"\n\n{clean_text_sig.strip()}"
    else:
        text_signature = build_signature_text(
            sig_name, sender_title, sig_email, sig_direct, sender_extension, sender_linkedin_url,
        )
        html_signature = build_signature_html(
            sig_name, sender_title, sig_email, sig_direct, sender_extension, sender_linkedin_url,
        )

    body = intro + text_signature
    html_body = (
        "<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1e293b;white-space:pre-wrap;\">"
        + intro.rstrip("\n").replace("\n", "<br>")
        + "</div>"
        + html_signature
    )

    return {
        "subject": subject,
        "body": body,
        "html_body": html_body,
        "preview": body[:500],
        # FEATURE CHANGE: the company banner was removed from the
        # signature entirely — build_signature_html no longer emits an
        # <img> tag referencing it, so there's nothing left to attach
        # inline here either. Kept as an empty list (not removed from the
        # return shape) so any caller still doing `for img in
        # result["inline_images"]` doesn't break on a missing key.
        "inline_images": [],
    }