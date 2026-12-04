"""Security and CVE hardening regression tests for Repolaris."""

from __future__ import annotations

import os
import tomllib
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

from repolaris.io import e3c_reader
from repolaris.io.hl7_reader import read_hl7_aecg
from repolaris.plugins import base as plugins_base

_REPO_ROOT = Path(__file__).resolve().parents[1]

_VALID_HL7 = """<?xml version="1.0" encoding="UTF-8"?>
<AnnotatedECG xmlns="urn:hl7-org:v3">
  <component><series><component><sequenceSet>
    <component><sequence>
      <code code="TIME_ABSOLUTE"/>
      <value><increment value="0.002" unit="s"/></value>
    </sequence></component>
    <component><sequence>
      <code code="MDC_ECG_LEAD_II"/>
      <value><scale value="0.005" unit="mV"/><digits>0 10 20 10 0 -10 -20 -10 0 10</digits></value>
    </sequence></component>
  </sequenceSet></component></series></component>
</AnnotatedECG>
"""


def test_e3c_bounded_read_multichunk_qrs_and_exact_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(e3c_reader, "MAX_E3C_ECG_BYTES", 64)
    monkeypatch.setattr(e3c_reader, "MAX_E3C_QRS_BYTES", 16)
    monkeypatch.setattr(e3c_reader, "_E3C_READ_CHUNK_BYTES", 16)

    # Exact ceiling across multiple 16-byte chunks (64 bytes = 32 int16 samples) succeeds
    exact_zip = tmp_path / "exact.e3c"
    with zipfile.ZipFile(exact_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("current.ECG", b"\x00" * 64)
        zf.writestr("current.QRS", b"\x00" * 16)
    rec = e3c_reader.read_e3c(str(exact_zip), channels=1)
    sigs = rec["signals"] if isinstance(rec, dict) else rec[0]
    assert len(next(iter(sigs.values()))) == 32

    # Oversized ECG and oversized QRS both rejected by header and bounded streaming reader
    bomb_zip = tmp_path / "bomb.e3c"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("current.ECG", b"\x00" * 128)
        zf.writestr("current.QRS", b"\x00" * 32)
    with pytest.raises(ValueError, match="Security Alert"):
        e3c_reader.read_e3c(str(bomb_zip), channels=1)
    with zipfile.ZipFile(bomb_zip, "r") as zf:
        with pytest.raises(ValueError, match="Security Alert"):
            e3c_reader._read_zip_member_bounded(zf, "current.ECG", 64)
        with pytest.raises(ValueError, match="Security Alert"):
            e3c_reader._read_zip_member_bounded(zf, "current.QRS", 16)


def test_hl7_rejects_dtd_malformed_xml_and_allows_valid_xml(tmp_path: Path) -> None:
    valid_path = tmp_path / "valid.xml"
    valid_path.write_text(_VALID_HL7, encoding="utf-8")
    rec = read_hl7_aecg(str(valid_path))
    assert rec.num_leads == 1 and rec.num_samples == 10

    dtd_utf8 = tmp_path / "dtd_utf8.xml"
    dtd_utf8.write_text('<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><AnnotatedECG/>', encoding="utf-8")
    with pytest.raises(ValueError, match="DTD/entity"):
        read_hl7_aecg(str(dtd_utf8))

    dtd_utf16 = tmp_path / "dtd_utf16.xml"
    dtd_utf16.write_bytes('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE a><AnnotatedECG/>'.encode("utf-16"))
    with pytest.raises(ValueError, match="DTD/entity"):
        read_hl7_aecg(str(dtd_utf16))

    dtd_padded = tmp_path / "dtd_padded.xml"
    padding = "<!-- " + ("x" * 8192) + " -->"
    dtd_padded.write_text(f'<?xml version="1.0"?>{padding}<!DOCTYPE a><AnnotatedECG/>', encoding="utf-8")
    with pytest.raises(ValueError, match="DTD/entity"):
        read_hl7_aecg(str(dtd_padded))

    bad_xml = tmp_path / "malformed.xml"
    bad_xml.write_text("<AnnotatedECG><unclosed>", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed HL7 aECG XML"):
        read_hl7_aecg(str(bad_xml))


def test_weights_loader_enforces_extension_cbor_size_and_real_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plugins_base, "MAX_WEIGHTS_BYTES", 64)

    # Uppercase JSON and CBOR valid loads + exact ceiling
    ok_json = tmp_path / "WEIGHTS.JSON"
    payload_64 = '{"k":"' + ("a" * 56) + '"}'
    assert len(payload_64.encode()) == 64
    ok_json.write_text(payload_64, encoding="utf-8")
    assert plugins_base.load_weights_file(ok_json)["k"] == "a" * 56

    ok_cbor = tmp_path / "WEIGHTS.CBOR"
    ok_cbor.write_bytes(plugins_base.cbor_dumps({"ok": True}))
    assert plugins_base.load_weights_file(ok_cbor) == {"ok": True}

    # Disallowed extension rejected
    bad_ext = tmp_path / "weights.txt"
    bad_ext.write_text('{"a": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported weights file extension"):
        plugins_base.load_weights_file(bad_ext)

    # Oversized file rejected
    big_file = tmp_path / "big.json"
    big_file.write_text('{"x": "' + ("a" * 100) + '"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Security Alert"):
        plugins_base.load_weights_file(big_file)

    # Real POSIX named pipe (FIFO) must fail immediately without blocking
    if hasattr(os, "mkfifo"):
        fifo_path = tmp_path / "pipe.json"
        os.mkfifo(fifo_path)
        with pytest.raises(ValueError, match="not a regular file"):
            plugins_base.load_weights_file(fifo_path)


def test_pyproject_security_dependency_floors() -> None:
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_groups = [
        (data["project"]["optional-dependencies"]["gui"], {"pydicom", "pyside6"}),
        (data["project"]["optional-dependencies"]["wfdb"], {"pydicom"}),
        (data["tool"]["briefcase"]["app"]["repolaris"]["requires"], {"pydicom", "pyside6"}),
    ]
    for dep_list, required_names in expected_groups:
        reqs = {Requirement(r).name.lower(): Requirement(r) for r in dep_list}
        for req_name in required_names:
            assert req_name in reqs, f"Missing expected dependency '{req_name}'"
        if "pydicom" in required_names:
            assert not reqs["pydicom"].specifier.contains(Version("3.0.1"))
            assert reqs["pydicom"].specifier.contains(Version("3.0.2"))
        if "pyside6" in required_names:
            assert not reqs["pyside6"].specifier.contains(Version("6.11.3"))
            assert reqs["pyside6"].specifier.contains(Version("6.12.0"))
