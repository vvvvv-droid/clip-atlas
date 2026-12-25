from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Protocol


class WhichFn(Protocol):
    def __call__(self, cmd: str, *, path: str | None = None) -> str | None: ...


def _explicit_path_dirs() -> list[Path]:
    raw_path = os.environ.get("PATH", "")
    dirs: list[Path] = []
    for entry in raw_path.split(os.pathsep):
        cleaned = entry.strip()
        if cleaned and cleaned != ".":
            dirs.append(Path(cleaned).resolve())
    return dirs


def _is_cwd_shadowed(found: str, allowed_dirs: list[Path]) -> bool:
    cwd = Path.cwd().resolve()
    return Path(found).resolve().parent == cwd and cwd not in allowed_dirs


def resolve_safe_binary(
    name: str,
    *,
    which_fn: WhichFn = shutil.which,
    allow_explicit_path: bool = True,
) -> str | None:
    """Resolve an external binary safely without implicit Windows CWD binary planting."""
    os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")
    if allow_explicit_path and Path(name).name != name:
        candidate = Path(name)
        return str(candidate) if candidate.is_file() else None

    path_dirs = _explicit_path_dirs()
    found = which_fn(name)
    if found and not _is_cwd_shadowed(found, path_dirs):
        return found
    if found:
        for entry in path_dirs:
            direct = which_fn(str(entry / name))
            if direct:
                return direct

    sibling_dir = Path(sys.executable).resolve().parent
    sibling_hit = which_fn(name, path=str(sibling_dir))
    if sibling_hit and not _is_cwd_shadowed(sibling_hit, [sibling_dir]):
        return sibling_hit
    return None
