"""Server-side checks for dashboard forms, mirroring hash-dashboard lib/validation.ts.

Each check returns the cleaned value or raises FieldInvalid with a message fit to show staff.
Routes turn FieldInvalid into a 400 with that message, so bad data never reaches the database
even when a request does not come from the dashboard form.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation  # noqa: F401  (Decimal is used by callers as fv.Decimal)
from typing import Optional
from urllib.parse import urlparse


class FieldInvalid(ValueError):
    """A submitted field failed validation. str(err) is the message for staff."""


_MOBILE = re.compile(r"^[6-9]\d{9}$")
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[A-Za-z]{2,}$")
_PHONE_CHARS = re.compile(r"^[+\d\s()-]+$")
_CONTROL = re.compile(r"[\x00-\x1f<>]")
_FILLERS = {"1234567890", "9876543210", "0123456789"}


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def indian_mobile(value, *, label: str = "Phone", required: bool = False) -> Optional[str]:
    """10-digit Indian mobile, accepting +91 / 91 / 0 in front and spaces or dashes. Returns the 10 digits."""
    if _blank(value):
        if required:
            raise FieldInvalid(f"{label} is required")
        return None
    raw = str(value).strip()
    digits = re.sub(r"\D", "", raw)
    if _PHONE_CHARS.match(raw):
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if _MOBILE.match(digits) and not re.match(r"^(\d)\1+$", digits) and digits not in _FILLERS:
            return digits
    raise FieldInvalid(f"{label} must be a valid 10-digit Indian mobile number (starts with 6-9)")


def phone_or_landline(value, *, label: str = "Phone") -> Optional[str]:
    """A mobile (returned as 10 digits) or an Indian landline with STD code (returned as typed, trimmed)."""
    if _blank(value):
        return None
    try:
        return indian_mobile(value, label=label)
    except FieldInvalid:
        raw = str(value).strip()
        digits = re.sub(r"\D", "", raw)
        if digits.startswith("91") and len(digits) == 12:
            digits = "0" + digits[2:]
        if _PHONE_CHARS.match(raw) and re.match(r"^0[1-9]\d{8,9}$", digits):
            return raw
        raise FieldInvalid(f"{label} must be a 10-digit mobile number or a landline with STD code")


def email(value, *, label: str = "Email", required: bool = False) -> Optional[str]:
    if _blank(value):
        if required:
            raise FieldInvalid(f"{label} is required")
        return None
    cleaned = str(value).strip().lower()
    if len(cleaned) > 254 or not _EMAIL.match(cleaned):
        raise FieldInvalid(f"{label} is not a valid email")
    return cleaned


def name(value, *, label: str = "Name", required: bool = True, min_len: int = 2, max_len: int = 60) -> Optional[str]:
    """Trimmed, single-spaced, with at least one letter and no control characters or angle brackets."""
    if _blank(value):
        if required:
            raise FieldInvalid(f"{label} is required")
        return None
    if not isinstance(value, str):
        raise FieldInvalid(f"{label} must be text")
    cleaned = " ".join(value.split())
    if len(cleaned) < min_len:
        raise FieldInvalid(f"{label} must be at least {min_len} characters")
    if len(cleaned) > max_len:
        raise FieldInvalid(f"{label} must be at most {max_len} characters")
    if not any(ch.isalpha() for ch in cleaned):
        raise FieldInvalid(f"{label} must contain letters")
    if _CONTROL.search(cleaned):
        raise FieldInvalid(f"{label} has characters that are not allowed")
    if re.search(r"(.)\1{5,}", cleaned):
        raise FieldInvalid(f"{label} looks like junk, please check it")
    return cleaned


def text(value, *, label: str = "Text", max_len: int = 500, min_len: int = 0, required: bool = False) -> Optional[str]:
    if _blank(value):
        if required:
            raise FieldInvalid(f"{label} is required")
        return None if value is None else ""
    if not isinstance(value, str):
        raise FieldInvalid(f"{label} must be text")
    cleaned = value.strip()
    if len(cleaned) < min_len:
        raise FieldInvalid(f"{label} must be at least {min_len} characters")
    if len(cleaned) > max_len:
        raise FieldInvalid(f"{label} must be at most {max_len} characters")
    return cleaned


def money(value, *, label: str = "Amount", required: bool = True, minimum: Decimal = Decimal("0"),
          maximum: Decimal = Decimal("100000"), allow_zero: bool = True) -> Optional[Decimal]:
    """Rupees: non-negative, at most two decimals, within [minimum, maximum]."""
    if _blank(value):
        if required:
            raise FieldInvalid(f"{label} is required")
        return None
    if isinstance(value, bool):
        raise FieldInvalid(f"{label} must be a number")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise FieldInvalid(f"{label} must be a number")
    if not amount.is_finite():
        raise FieldInvalid(f"{label} must be a number")
    if amount < 0:
        raise FieldInvalid(f"{label} cannot be negative")
    if amount != amount.quantize(Decimal("0.01")):
        raise FieldInvalid(f"{label} can have at most 2 decimals")
    if not allow_zero and amount == 0:
        raise FieldInvalid(f"{label} must be more than 0")
    if amount < minimum:
        raise FieldInvalid(f"{label} must be at least {minimum}")
    if amount > maximum:
        raise FieldInvalid(f"{label} must be at most {maximum}")
    return amount


def whole(value, *, label: str = "Value", required: bool = True, minimum: int = 0, maximum: int = 100000) -> Optional[int]:
    if _blank(value):
        if required:
            raise FieldInvalid(f"{label} is required")
        return None
    if isinstance(value, bool):
        raise FieldInvalid(f"{label} must be a whole number")
    if isinstance(value, float):
        if not value.is_integer():
            raise FieldInvalid(f"{label} must be a whole number")
        value = int(value)
    raw = str(value).strip()
    if not re.match(r"^-?\d+$", raw):
        raise FieldInvalid(f"{label} must be a whole number")
    number = int(raw)
    if number < minimum or number > maximum:
        raise FieldInvalid(f"{label} must be between {minimum} and {maximum}")
    return number


def website(value, *, label: str = "Website") -> Optional[str]:
    if _blank(value):
        return None
    raw = str(value).strip()
    candidate = raw if re.match(r"^https?://", raw, re.I) else f"https://{raw}"
    host = urlparse(candidate).hostname or ""
    if " " in raw or len(raw) > 200 or not re.search(r"\.[a-z]{2,}$", host, re.I):
        raise FieldInvalid(f"{label} must be a valid website, like example.com")
    return raw
