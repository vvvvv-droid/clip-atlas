from __future__ import annotations

import re
from pathlib import Path

from clip_atlas.errors import AuditError, InputError

WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
FORBIDDEN_FILENAME_CHARS = frozenset('/\\:*?"<>|')
MIN_PRINTABLE_ORD = 0x20
DEL_CODEPOINT = 0x7F
MAX_C1_CONTROL_CODEPOINT = 0x9F
ALLOWED_CLI_SCHEMES = frozenset({"http", "https"})
URI_SCHEME_RE = re.compile(
    r"^(?:([a-zA-Z][a-zA-Z0-9+.-]+)://|(file|javascript|vbscript|data):)",
    re.IGNORECASE,
)


def is_windows_reserved_name(name: str) -> bool:
    """True if ``name`` (with or without extension/trailing spaces) is a Windows device name."""
    stem = name.strip().split(".", 1)[0].rstrip(" ").upper()
    return stem in WINDOWS_RESERVED_NAMES


def is_safe_filename_token(raw: str) -> bool:
    """True if ``raw`` is a safe single filename token across Windows and POSIX."""
    token = raw.strip()
    if not token or token in {".", ".."} or token.endswith("."):
        return False
    if any(
        ord(ch) < MIN_PRINTABLE_ORD
        or DEL_CODEPOINT <= ord(ch) <= MAX_C1_CONTROL_CODEPOINT
        or ch in FORBIDDEN_FILENAME_CHARS
        for ch in token
    ):
        return False
    return not is_windows_reserved_name(token)


def _check_path_components(path: Path, label: str) -> None:
    anchor = path.anchor
    for part in path.parts:
        if part == anchor:
            continue
        if is_windows_reserved_name(part):
            raise InputError(f"{label} contains Windows reserved device name '{part}': {path}")


def _check_parent_dirs(path: Path, label: str) -> None:
    for parent in path.parents:
        if parent.exists() and not parent.is_dir():
            raise InputError(f"{label} parent is not a directory: {parent}")


def validate_safe_output_path(path: Path, *, label: str = "Output path") -> Path:
    """Reject reserved device names, existing directories, and file-blocked parents."""
    _check_path_components(path, label)
    if path.exists() and path.is_dir():
        raise InputError(f"{label} points to an existing directory: {path}")
    _check_parent_dirs(path, label)
    return path


def validate_safe_work_dir(path: Path) -> Path:
    """Reject reserved device names and file-blocked paths for --work-dir."""
    _check_path_components(path, "Work directory")
    if path.exists() and not path.is_dir():
        raise InputError(f"Work directory points to an existing file: {path}")
    _check_parent_dirs(path, "Work directory")
    return path


def reject_unsupported_uri_scheme(raw: str) -> None:
    """Reject non-http(s) URI schemes (e.g. file://, ftp://) with a clear InputError."""
    match = URI_SCHEME_RE.match(raw.strip())
    if match is None:
        return
    scheme = (match.group(1) or match.group(2) or "").lower()
    if scheme not in ALLOWED_CLI_SCHEMES:
        raise InputError(
            f"Unsupported URI scheme '{scheme}:' (pass a local file path or http(s):// URL): "
            f"{raw!r}"
        )


def read_audit_html_text(html_path: Path, max_bytes: int) -> str:
    """Validate an HTML file exists, fits ``max_bytes``, and decode raw UTF-8 without CRLF loss."""
    if not html_path.is_file():
        raise InputError(f"HTML file not found: {html_path}")
    file_size = html_path.stat().st_size
    if file_size > max_bytes:
        raise AuditError(f"HTML file exceeds 2.5 MB limit ({file_size} > {max_bytes} bytes).")
    try:
        return html_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuditError(f"HTML file is not valid UTF-8: {exc}") from exc
