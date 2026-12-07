"""Contact fields: US phone number + LinkedIn URL.

Backend mirror of the frontend's src/lib/contactFormat.ts. Phone: every
phone field -- a CONSULTANT's phone (profile save, admin/recruiter
consultant edits, admin consultant create, Base Resume save) and an
Admin/Recruiter's mobile number + extension base number (User Management
create/edit, Email Signature settings). LinkedIn: consultant LinkedIn only
(Admin/Recruiter LinkedIn is NOT touched).

Regression rule: these helpers only ever ADD formatting. A value that is a
valid US number / LinkedIn URL is stored in the standard form; anything
else is returned unchanged so each request model's EXISTING checks decide
exactly as they did before. The frontend's own profile saves re-send the
consultant's stored phone/LinkedIn with unrelated edits (Skills, Work
Auth, Employment Type), so a stricter backend rejection here would block
every save for a consultant whose stored value predates this rule.
"""
import os
import re
from typing import Optional
from urllib.parse import urlsplit

DEFAULT_PHONE_COUNTRY_CODE = os.getenv("DEFAULT_PHONE_COUNTRY_CODE", "1").strip().lstrip("+") or "1"


_PHONE_CHARS = re.compile(r"^\+?[\d\s\-().]+$")
_US_TEN_DIGITS = re.compile(r"^[2-9]\d{2}[2-9]\d{6}$")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*:", re.I)
_LINKEDIN_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*linkedin\.com$")


def format_us_phone(raw: Optional[str]) -> Optional[str]:
    """Normalize a phone number:
    - US/NANP 10-digit numbers (or +1 + 10 digits) -> '+1 (XXX) XXX-XXXX'
    - International numbers with leading '+' (8-15 digits) -> '+<digits>'
    - Local 10-digit numbers when DEFAULT_PHONE_COUNTRY_CODE != '1' -> '+<cc> <digits>'
    Returns None when empty or not a recognizable phone number."""
    s = (raw or "").strip()
    if not s or not _PHONE_CHARS.match(s):
        return None
    digits = re.sub(r"\D", "", s)
    if s.startswith("+"):
        if len(digits) == 11 and digits[0] == "1" and _US_TEN_DIGITS.match(digits[1:]):
            d = digits[1:]
            return f"+1 ({d[:3]}) {d[3:6]}-{d[6:]}"
        if 8 <= len(digits) <= 15:
            return f"+{digits}"
        return None
    if DEFAULT_PHONE_COUNTRY_CODE == "1":
        if len(digits) == 11 and digits[0] == "1":
            digits = digits[1:]
        if _US_TEN_DIGITS.match(digits):
            return f"+1 ({digits[:3]}) {digits[3:6]}-{digits[6:]}"
        return None
    if 7 <= len(digits) <= 15:
        return f"+{DEFAULT_PHONE_COUNTRY_CODE}{digits}"
    return None


def normalize_linkedin_url(raw: Optional[str]) -> Optional[str]:
    """'https://<host>/<path>' when the input is a LinkedIn profile URL
    (with or without http(s):// and www.), else None. The real host must
    be linkedin.com or a subdomain of it, and a profile path is required."""
    s = (raw or "").strip()
    if not s or re.search(r"\s", s):
        return None
    if not re.match(r"^https?://", s, re.I):
        if _SCHEME.match(s) or s.startswith("//"):
            return None
        s = "https://" + s
    try:
        parts = urlsplit(s)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if parts.username or parts.password or port:
        return None
    host = (parts.hostname or "").lower()
    # linkedin.com itself or a real subdomain of it (www., in., uk. ...)
    if not _LINKEDIN_HOST.match(host):
        return None
    if not parts.path.replace("/", ""):
        return None
    out = f"https://{host}{parts.path}"
    if parts.query:
        out += "?" + parts.query
    if parts.fragment:
        out += "#" + parts.fragment
    return out


def phone_for_storage(value: Optional[str]) -> Optional[str]:
    """US-formatted when valid; otherwise the value unchanged (None stays None)."""
    if value is None:
        return None
    return format_us_phone(value) or value


def linkedin_for_storage(value: Optional[str]) -> Optional[str]:
    """Normalized https:// URL when valid; otherwise the value unchanged."""
    if value is None:
        return None
    return normalize_linkedin_url(value) or value


_EXT_SEPARATOR = " EXT "


def extension_for_storage(value: Optional[str]) -> Optional[str]:
    """Admin/Recruiter extension column ("<base number> EXT <digits>", or
    just the base number): formats the base number like phone_for_storage;
    the EXT part and any other value are kept exactly as sent."""
    if value is None:
        return None
    idx = value.find(_EXT_SEPARATOR)
    if idx == -1:
        return phone_for_storage(value)
    return phone_for_storage(value[:idx]) + value[idx:]