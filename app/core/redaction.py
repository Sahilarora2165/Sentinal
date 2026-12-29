import re

from app.core.settings import settings

REDACTED = "[REDACTED]"
CREDENTIAL_VALUE = (
    r"""(?:"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*'|[^\s"',;<>{}\[\]]+)"""
)
CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(\b(?:(?:[a-z0-9]+[-_])?api[-_ ]?key|aws[-_]secret[-_]access[-_]key|password|passwd|secret|client[-_]?secret|"""
    r"""(?:access|refresh|session|github)[-_]?token|token|authorization|cookie)["']?[ \t]*[:=][ \t]*)"""
    rf"((?:Bearer[ \t]+|Basic[ \t]+)?{CREDENTIAL_VALUE})",
    re.IGNORECASE,
)
COOKIE_HEADER = re.compile(
    r"(\b(?:set-cookie|cookie)[ \t]*:[ \t]*)[^\r\n]+", re.IGNORECASE
)
BEARER = re.compile(r"\bBearer[ \t]+[A-Za-z0-9._~+/-]{8,}=*", re.IGNORECASE)
CREDENTIAL_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AIza[A-Za-z0-9_-]{35}|AKIA[A-Z0-9]{16}|"
    r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b"
)
URL_CREDENTIAL = re.compile(r"(://)[^/\s@]+:[^/\s@]+@")
EMAIL = re.compile(
    r"(?<![\w.!#$%&'*+/=?^_{}|~-])[\w.!#$%&'*+/=?^_{}|~-]+@[\w-]+(?:\.[\w-]+)+"
)
PHONE = re.compile(
    r"(?<![\w.])(?:\+\d{1,3}[ .-]?)?(?:\(\d{3}\)[ .-]?|\d{3}[ .-])"
    r"\d{3}[ .-]\d{4}(?![\w.])"
)


def _replace_assignment(match: re.Match[str]) -> str:
    label, value = match.groups()
    if value.startswith(("'", '"')):
        return f"{label}{value[0]}{REDACTED}{value[0]}"
    return f"{label}{REDACTED}"


def redact_text(text: str) -> str:
    """Mask configured keys and recognizable credentials and personal identifiers."""
    text = COOKIE_HEADER.sub(rf"\1{REDACTED}", text)
    text = CREDENTIAL_ASSIGNMENT.sub(_replace_assignment, text)
    text = URL_CREDENTIAL.sub(r"\1[REDACTED]@", text)
    text = BEARER.sub(f"Bearer {REDACTED}", text)
    text = CREDENTIAL_TOKEN.sub(REDACTED, text)
    text = EMAIL.sub(REDACTED, text)
    text = PHONE.sub(REDACTED, text)

    keys = (
        settings.sentinel_submitter_key,
        settings.sentinel_reviewer_key,
        settings.google_api_key,
        settings.github_token,
        settings.langsmith_api_key,
    )
    for key in sorted(filter(None, keys), key=len, reverse=True):
        text = text.replace(key, REDACTED)
    return text
