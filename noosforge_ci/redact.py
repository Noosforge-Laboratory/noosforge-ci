"""Token redaction for logs, statuses and the status page.

Redaction is a safety net: no token is ever passed into a container, so a log should not contain one. If PR code
prints something that looks like a credential anyway (or a literal secret the bot itself holds, such as an App
installation token), it is replaced before it reaches a log file, a status or the web page.
"""
from __future__ import annotations

import re

MASK = "[REDACTED]"

_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),          # JWT (also an App JWT)
    re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)\S+"),
    re.compile(r"(?i)(x-access-token:)[^@\s]+(@)"),
    re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+(@)"),
    re.compile(r"(?i)\b((?:[a-z0-9_]*(?:token|secret|passw(?:or)?d|api[_-]?key|private[_-]?key))\s*[=:]\s*)(?!\[REDACTED\])[^\s\"']{6,}"),
]

_literals: set[str] = set()


def add_literal(value: str):
    """Register a secret value the bot holds in memory; it is masked wherever it shows up."""
    if value and len(value) >= 8:
        _literals.add(value)


def clear_literals():
    _literals.clear()


def redact(text: str) -> str:
    if not text:
        return text
    for lit in _literals:
        if lit in text:
            text = text.replace(lit, MASK)
    for pat in _PATTERNS:
        if pat.groups == 0:
            text = pat.sub(MASK, text)
        else:
            text = pat.sub(lambda m: m.group(1) + MASK + (m.group(2) if pat.groups >= 2 else ""), text)
    return text
