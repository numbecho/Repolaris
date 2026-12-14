"""Unit tests for PHI-safe GUI crash reporting and GitHub issue prompt utilities."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

from repolaris.i18n import TRANSLATIONS
from repolaris.utils.crash_reporting import (
    GITHUB_ISSUES_NEW_URL,
    MAX_URL_BODY_CHARS,
    build_diagnostics_report,
    build_github_issue_url,
    consume_previous_crash_log,
    is_keyboard_interrupt,
    sanitize_traceback,
)


def test_sanitize_traceback_redacts_os_user_paths() -> None:
    raw = (
        'File "/home/alice/patients/john_doe.ecg", line 10\n'
        'File "/Users/bob/Desktop/holter.edf", line 22\n'
        'File "C:\\Users\\carol\\Documents\\case.pecg", line 5\n'
    )
    cleaned = sanitize_traceback(raw)
    assert "alice" not in cleaned
    assert "bob" not in cleaned
    assert "carol" not in cleaned
    assert cleaned.count("<USER_HOME>") == 3


def test_build_diagnostics_report_and_github_url_truncation() -> None:
    try:
        raise RuntimeError("Synthetic failure at /home/clinician/secret.ecg")
    except RuntimeError as exc:
        title, body = build_diagnostics_report(type(exc), exc, exc.__traceback__)

    assert title.startswith("[Crash] RuntimeError:")
    assert "clinician" not in title
    assert "clinician" not in body
    assert "Repolaris:" in body

    url = build_github_issue_url(title, body + ("x" * 3000))
    assert url.startswith(GITHUB_ISSUES_NEW_URL + "?")
    qs = parse_qs(urlparse(url).query)
    assert qs["labels"] == ["bug"]
    assert len(qs["body"][0]) <= MAX_URL_BODY_CHARS + 5
    assert "Truncated for URL length" in qs["body"][0]


def test_consume_previous_crash_log_reads_sanitizes_and_clears(tmp_path: Path) -> None:
    log_file = tmp_path / "last_crash.log"
    assert consume_previous_crash_log(log_file) is None

    log_file.write_text("Fatal Python error: Segmentation fault\n/home/dr_smith/run.py", encoding="utf-8")
    dump = consume_previous_crash_log(log_file)
    assert dump is not None
    assert "dr_smith" not in dump
    assert "<USER_HOME>" in dump
    assert not log_file.exists()

    title, body = build_diagnostics_report(native_dump=dump)
    assert "Native GUI crash" in title
    assert "Segmentation fault" in body


def test_keyboard_interrupt_is_not_treated_as_crash() -> None:
    assert is_keyboard_interrupt(KeyboardInterrupt)
    assert is_keyboard_interrupt(SystemExit)
    assert not is_keyboard_interrupt(RuntimeError)


def test_crash_reporting_i18n_parity_all_5_locales() -> None:
    required_keys = {
        "menu_report_bug",
        "crash_dialog_title",
        "crash_prev_dialog_title",
        "crash_dialog_header",
        "crash_prev_dialog_header",
        "crash_dialog_privacy_note",
        "crash_btn_copy",
        "crash_btn_copied",
        "crash_btn_report_github",
        "crash_btn_close",
    }
    for lang, table in TRANSLATIONS.items():
        missing = required_keys - set(table.keys())
        assert not missing, f"Locale {lang!r} missing crash keys: {missing}"
