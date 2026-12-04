"""PHI-safe crash diagnostics and GitHub issue reporter utilities for Repolaris GUI."""

from __future__ import annotations

import contextlib
import faulthandler
import os
import platform
import re
import stat
import traceback
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import repolaris

GITHUB_ISSUES_NEW_URL: str = "https://github.com/numbecho/Repolaris/issues/new"
MAX_URL_BODY_CHARS: int = 1500
MAX_CRASH_LOG_BYTES: int = 256 * 1024

_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'[A-Za-z]:\\Users\\[^\\\s"\']+'), "<USER_HOME>"),
    (re.compile(r'[A-Za-z]:/Users/[^/\s"\']+'), "<USER_HOME>"),
    (re.compile(r'/Users/[^/\s"\']+'), "<USER_HOME>"),
    (re.compile(r'/home/[^/\s"\']+'), "<USER_HOME>"),
)


def get_crash_log_path() -> Path:
    """Return the local path used for native faulthandler crash dumps."""
    override = os.environ.get("REPOLARIS_CRASH_LOG", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".repolaris" / "last_crash.log"


def sanitize_traceback(text: str) -> str:
    """Redact local home directories and OS usernames from tracebacks before sharing."""
    if not text:
        return ""
    cleaned = text
    with contextlib.suppress(Exception):
        home_str = str(Path.home())
        if home_str and len(home_str) > 1:
            cleaned = cleaned.replace(home_str, "<USER_HOME>")
            cleaned = cleaned.replace(home_str.replace("\\", "/"), "<USER_HOME>")
    for pattern, repl in _PATH_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def _pyside_version() -> str:
    try:
        import PySide6  # type: ignore[import-not-found]

        return str(getattr(PySide6, "__version__", "unknown"))
    except Exception:
        return "not installed"


def build_environment_block() -> str:
    """Build a PHI-free environment metadata block for bug reports."""
    return (
        f"- **Repolaris:** `{repolaris.__version__}`\n"
        f"- **Python:** `{platform.python_version()}`\n"
        f"- **PySide6:** `{_pyside_version()}`\n"
        f"- **OS:** `{platform.system()} {platform.release()} ({platform.machine()})`"
    )


def build_diagnostics_report(
    exc_type: type[BaseException] | None = None,
    exc_value: BaseException | None = None,
    exc_tb: Any = None,
    *,
    native_dump: str | None = None,
) -> tuple[str, str]:
    """Build a sanitized (title, markdown_body) pair for a crash or manual bug report."""
    env_block = build_environment_block()
    if native_dump is not None:
        sanitized = sanitize_traceback(native_dump.strip())
        title = f"[Crash] Native GUI crash in Repolaris {repolaris.__version__}"
        body = (
            "## Environment\n"
            f"{env_block}\n\n"
            "## What happened\n"
            "Repolaris detected a native crash log from the previous session.\n\n"
            "## Sanitized Crash Dump\n"
            "```text\n"
            f"{sanitized}\n"
            "```\n\n"
            "## Steps to reproduce\n"
            "1. \n"
        )
        return title, body

    if exc_type is not None and exc_value is not None:
        raw_tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        sanitized = sanitize_traceback(raw_tb.strip())
        exc_name = getattr(exc_type, "__name__", "Exception")
        msg_preview = sanitize_traceback(str(exc_value).strip()).splitlines()[0] if str(exc_value).strip() else ""
        short_msg = (msg_preview[:80] + "...") if len(msg_preview) > 80 else msg_preview
        title = f"[Crash] {exc_name}: {short_msg}" if short_msg else f"[Crash] {exc_name} in Repolaris {repolaris.__version__}"
        body = (
            "## Environment\n"
            f"{env_block}\n\n"
            "## Sanitized Traceback\n"
            "```text\n"
            f"{sanitized}\n"
            "```\n\n"
            "## Steps to reproduce\n"
            "1. \n"
        )
        return title, body

    title = f"[Bug] Repolaris {repolaris.__version__}: "
    body = (
        "## Environment\n"
        f"{env_block}\n\n"
        "## Description\n"
        "Describe what happened and what you expected.\n\n"
        "## Steps to reproduce\n"
        "1. \n"
    )
    return title, body


def build_github_issue_url(title: str, body: str, *, labels: str = "bug") -> str:
    """Return a pre-filled GitHub New Issue URL with safe length truncation."""
    clipped_body = body
    if len(clipped_body) > MAX_URL_BODY_CHARS:
        suffix = "\n\n*(Truncated for URL length — use 'Copy Diagnostics' in Repolaris and paste the full traceback here.)*"
        clipped_body = clipped_body[: max(0, MAX_URL_BODY_CHARS - len(suffix))] + suffix
    params = urlencode({"title": title, "body": clipped_body, "labels": labels})
    return f"{GITHUB_ISSUES_NEW_URL}?{params}"


def consume_previous_crash_log(path: Path | None = None) -> str | None:
    """Read and clear a non-empty native crash log from the previous session, if present."""
    log_path = get_crash_log_path() if path is None else Path(path)
    try:
        st = log_path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return None
    try:
        with log_path.open("rb") as fh:
            raw = fh.read(MAX_CRASH_LOG_BYTES)
        log_path.unlink(missing_ok=True)
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    return sanitize_traceback(text)


def enable_native_crash_handler(path: Path | None = None) -> Any | None:
    """Enable Python faulthandler writing native crashes to a local log file."""
    log_path = get_crash_log_path() if path is None else Path(path)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = log_path.open("w", encoding="utf-8")
        faulthandler.enable(file=fh, all_threads=True)
        return fh
    except OSError:
        return None


def is_keyboard_interrupt(exc_type: type[BaseException] | None) -> bool:
    """Return True for KeyboardInterrupt / SystemExit so normal exits are not flagged as crashes."""
    return exc_type is not None and issubclass(exc_type, (KeyboardInterrupt, SystemExit))
