import hashlib
import json
import re
from urllib.parse import urlsplit

_UNKNOWN = {
    "",
    "-",
    "?",
    "n/a",
    "na",
    "none",
    "null",
    "unknown",
    "unspecified",
    "[redacted]",
}
_HTTP_METHOD = re.compile(
    r"^(GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS|CONNECT|TRACE)\s+", re.IGNORECASE
)
_PARAMETER = re.compile(r"\{[\w.:-]+\}|:[\w.-]+|<[\w.:-]+>")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_VERSION_PARENTS = {"api", "v", "version", "versions"}

_PYTHON_FRAME = re.compile(
    r'^\s*File "([^"]+)", line [0-9]+, in ([\w<>]+)', re.MULTILINE
)
_AT_FRAME = re.compile(
    r"\b(?:at[ \t]+(?:async[ \t]+)?|(?:stack_)?frame[ \t]*[:=][ \t]*)"
    r"([\w.$<>/-]+)(?:[ \t]*\(([^()\r\n]*)\))?[ \t]*$",
    re.MULTILINE,
)
_QUALIFIED_FRAME = re.compile(r"[\w$<>]+(?:\.[\w$<>]+)+")
_LIBRARY_PREFIXES = (
    "java.",
    "javax.",
    "jdk.",
    "sun.",
    "kotlin.",
    "org.springframework.",
    "org.apache.tomcat.",
    "node.internal.",
)
_LIBRARY_PATHS = {"site-packages", "dist-packages", "node_modules"}
_PYTHON_STDLIB = re.compile(r"(?:^|/)lib/python[0-9.]+/")


def compute_fingerprint(
    service_name: str | None, error_type: str | None, endpoint: str | None
) -> str:
    """Keep the legacy parsed-incident fingerprint for existing consumers."""
    key = f"{service_name or ''}|{error_type or ''}|{endpoint or ''}".lower().strip()
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _identity(value: str | None) -> str | None:
    normalized = " ".join((value or "").casefold().split())
    return None if normalized in _UNKNOWN else normalized


def _route(endpoint: str | None) -> tuple[str | None, tuple[str | None, ...]] | None:
    value = (endpoint or "").strip()
    method = _HTTP_METHOD.match(value)
    if method:
        value = value[method.end() :]
    if not value.startswith(("/", "http://", "https://")) or any(
        character.isspace() for character in value
    ):
        return None
    try:
        segments = urlsplit(value).path.removeprefix("/").split("/")
    except ValueError:
        return None

    has_template = any(_PARAMETER.fullmatch(segment) for segment in segments)
    normalized: list[str | None] = []
    for index, segment in enumerate(segments):
        # A leading number and an explicit version slot can identify API versions.
        numeric_parameter = (
            index > 0
            and not has_template
            and segment.isascii()
            and segment.isdecimal()
            and segments[index - 1].casefold() not in _VERSION_PARENTS
        )
        if (
            numeric_parameter
            or _PARAMETER.fullmatch(segment)
            or _UUID.fullmatch(segment)
        ):
            normalized.append(None)
        else:
            normalized.append(segment)
    if not any(normalized):
        return None
    return method[1].upper() if method else None, tuple(normalized)


def _source_path(path: str) -> str | None:
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    if (
        _LIBRARY_PATHS.intersection(parts)
        or normalized.startswith("node:")
        or _PYTHON_STDLIB.search(normalized)
    ):
        return None
    for index, part in enumerate(parts):
        if part in {"app", "src"}:
            return "/".join(parts[index:])
    return "/".join(parts[-2:])


def _top_application_frame(stack_trace: str | None) -> str | None:
    trace = (stack_trace or "").strip()
    if _identity(trace) is None:
        return None

    # Python tracebacks list the most recent call last.
    for file_path, function in reversed(_PYTHON_FRAME.findall(trace)):
        source = _source_path(file_path)
        if source:
            return f"{source}:{function}"

    for symbol, location in _AT_FRAME.findall(trace):
        symbol = symbol.rsplit("/", 1)[-1]  # Drop the JVM module prefix, if any.
        source = _source_path(re.sub(r"(?::[0-9]+)+$", "", location))
        if symbol.startswith(_LIBRARY_PREFIXES) or source is None:
            continue
        # A JavaScript function name can recur in several source files.
        if source.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")):
            return f"{source}:{symbol}"
        if _QUALIFIED_FRAME.fullmatch(symbol):
            return symbol

    if _QUALIFIED_FRAME.fullmatch(trace) and not trace.startswith(_LIBRARY_PREFIXES):
        return trace
    return None


def compute_recurrence_fingerprint(
    *,
    service_name: str | None,
    environment: str | None,
    error_type: str | None,
    endpoint: str | None,
    stack_trace: str | None,
) -> str | None:
    """Return an exact grouping key only when the extracted evidence identifies a group."""
    service = _identity(service_name)
    environment_key = _identity(environment)
    error = _identity(error_type)
    route = _route(endpoint)
    frame = _top_application_frame(stack_trace)
    if not (service and environment_key and error and (route or frame)):
        return None
    key = json.dumps(
        (service, environment_key, error, route, frame), separators=(",", ":")
    )
    return hashlib.sha256(key.encode()).hexdigest()
