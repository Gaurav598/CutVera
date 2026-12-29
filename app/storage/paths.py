"""Filesystem path validation helpers (UNC/network, symlinks, Windows reparse points)."""

from __future__ import annotations

import ctypes
import os
import stat
from pathlib import Path

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
DRIVE_REMOTE = 4


class UnsafePathError(ValueError):
    """Raised when a path violates local safety rules (UNC, symlink, reparse point, escape)."""


def is_unc_or_network_string(raw: str) -> bool:
    """Return True if raw path looks like a UNC, device, or network path."""
    cleaned = raw.strip()
    if cleaned.startswith(("\\\\", "//")):
        return True
    # Windows extended/device prefixes like \\?\UNC\...
    upper = cleaned.upper()
    if upper.startswith(("\\\\?\\UNC\\", "//?/UNC/")):
        return True
    return False


def is_remote_drive(path: Path) -> bool:
    """Return True when a Windows drive letter refers to a mapped network drive."""
    if os.name != "nt":
        return False
    drive = path.drive
    if not drive:
        return False
    root = f"{drive}\\"
    try:
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(root)
    except (AttributeError, OSError):
        return False
    return int(drive_type) == DRIVE_REMOTE


def is_symlink_or_reparse_point(path: Path) -> bool:
    """Check without following links whether `path` is a symlink or Windows reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def has_reparse_point_in_chain(path: Path, *, stop_at: Path | None = None) -> bool:
    """Check target and ancestors (stopping at `stop_at` if given) for symlinks/reparse points."""
    stop_resolved = stop_at.resolve() if stop_at is not None else None
    current = path
    visited: set[str] = set()
    while True:
        key = str(current)
        if key in visited:
            break
        visited.add(key)
        if is_symlink_or_reparse_point(current):
            return True
        if stop_resolved is not None:
            try:
                if current.resolve() == stop_resolved:
                    break
            except OSError:
                break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return False


def ensure_safe_contained_path(target: Path, root: Path, *, label: str = "path") -> Path:
    """Verify `target` stays inside `root` and contains no symlink/reparse points inside `root`."""
    resolved_root = root.resolve()
    if not target.is_absolute():
        candidate = resolved_root / target
    else:
        candidate = target

    # Check relative chain inside root before resolving links.
    rel_check = os.path.abspath(str(candidate))
    rel_root = os.path.abspath(str(resolved_root))
    try:
        Path(rel_check).relative_to(Path(rel_root))
    except ValueError as exc:
        raise UnsafePathError(f"{label} escapes allowed root directory.") from exc

    if has_reparse_point_in_chain(Path(rel_check), stop_at=Path(rel_root)):
        raise UnsafePathError(f"{label} traverses a symlink or Windows reparse point.")

    resolved_target = candidate.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise UnsafePathError(f"{label} resolves outside allowed root directory.") from exc
    return resolved_target


def validate_local_source_path(raw_path: str) -> Path:
    """Strictly validate a user-supplied local input path for media import."""
    if not isinstance(raw_path, str):
        raise UnsafePathError("Source path must be a string.")
    cleaned = raw_path.strip()
    if not cleaned:
        raise UnsafePathError("Source path is empty.")
    if "\x00" in cleaned:
        raise UnsafePathError("Source path contains a NUL byte.")
    if is_unc_or_network_string(cleaned):
        raise UnsafePathError("UNC and network paths are disabled by default.")

    candidate = Path(cleaned)
    if not candidate.is_absolute():
        # Resolve relative paths strictly without trusting remote drives.
        candidate = Path(os.path.abspath(cleaned))
    if is_remote_drive(candidate):
        raise UnsafePathError("Mapped network drives are disabled by default.")
    if not os.path.lexists(str(candidate)):
        raise UnsafePathError("Source file does not exist.")
    if is_symlink_or_reparse_point(candidate):
        raise UnsafePathError("Symlinks and Windows reparse points are not permitted as source files.")
    if has_reparse_point_in_chain(candidate.parent):
        raise UnsafePathError("Source path traverses a symlink or Windows reparse point.")
    if not candidate.is_file():
        raise UnsafePathError("Source path must refer to a regular file, not a directory or device.")
    return candidate.resolve()
