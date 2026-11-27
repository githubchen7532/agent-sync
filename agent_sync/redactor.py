"""Redact obvious secrets before writing synced conversation events."""
import re

PATTERNS = (
    # PEM private keys
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    # OpenAI / Anthropic style keys
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    # GitHub tokens
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    # AWS access key IDs
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    # Bearer tokens
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{24,}"), r"\1[REDACTED_TOKEN]"),
    # Credentials embedded in URLs: https://user:pass@host
    (re.compile(r"(https?://[^/\s:@]+:)([^/\s@]+)(@)"), r"\1[REDACTED]\3"),
    # Generic secret assignments like API_KEY=..., TOKEN=...
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|PASSWORD|PASSWD|ACCESS_TOKEN)\s*[=:]\s*['\"]?)([^\s'\"`]{12,})"), r"\1[REDACTED]"),
)


def redact_text(text: str) -> str:
    if not text:
        return ""
    out = text
    for pattern, repl in PATTERNS:
        out = pattern.sub(repl, out)
    return out
