"""PII redaction (POR Track 1 Phase B1 / FR-7).

Centralised so there is exactly one place to add new patterns. Applied in
exactly two places: the request-logging middleware and the audit writer.

What this does
    * Phone numbers (incl. +91 prefix, 10-digit runs): mask all but last 4.
    * Email addresses: mask the local part, keep the domain.
    * PAN (ABCDE1234F): mask all but last 4.
    * Aadhaar (12 digits, optional spaces): mask all but last 4.
    * Bank account-like runs (9-18 digits, standalone): mask all but last 4.

What this does NOT do
    * customer_id — intentional. It is an internal identifier, not PII.
    * API response bodies — the frontend renders unmasked data to internal
      users; masking there would be a UX regression.
    * Names — too ambiguous to pattern-match. Logs do not include names today.

Keep the regexes strict (word boundaries, specific lengths). Over-matching
would eat legitimate ids and make logs unreadable.
"""
from __future__ import annotations

import re
from typing import Any

_MASK = lambda last4: f"***{last4}"

_PHONE = re.compile(r"\b(?:\+?91[-\s]?)?(\d{10})\b")
_EMAIL = re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_PAN = re.compile(r"\b([A-Z]{5})(\d{4})([A-Z])\b")
_AADHAAR = re.compile(r"\b(\d{4})[-\s]?(\d{4})[-\s]?(\d{4})\b")
# Bank accounts: 9–18 digit runs that aren't already masked by Aadhaar (12) or
# phone (10). Strict word boundaries keep this away from app/loan/customer ids,
# which use alpha prefixes (`CUST…`, `LN…`).
_ACCOUNT = re.compile(r"(?<![\w-])(\d{9}|\d{11}|\d{13,18})(?![\w-])")


def redact(text: str) -> str:
    """Return `text` with every PII pattern blurred to the sentinel form."""
    if not isinstance(text, str) or not text:
        return text
    text = _PHONE.sub(lambda m: _MASK(m.group(1)[-4:]), text)
    text = _EMAIL.sub(lambda m: f"{m.group(1)}*****{m.group(2)}", text)
    text = _PAN.sub(lambda m: f"*****{m.group(2)}{m.group(3)}", text)
    text = _AADHAAR.sub(lambda m: f"********{m.group(3)}", text)
    text = _ACCOUNT.sub(lambda m: _MASK(m.group(1)[-4:]), text)
    return text


def redact_mapping(obj: Any) -> Any:
    """Recursively redact every string leaf in a dict / list. Non-string
    leaves pass through. New dicts / lists are returned — the input is not
    mutated."""
    if isinstance(obj, dict):
        return {k: redact_mapping(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(redact_mapping(v) for v in obj)
    if isinstance(obj, str):
        return redact(obj)
    return obj
