"""Protect flat, reproducible release contents and existing artifacts."""

import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts import build_release

from .common import COMPONENT


def test_release_is_flat_reproducible_complete_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    component = tmp_path / "component"
    component.mkdir()
    (component / "manifest.json").write_text('{"version":"2.0.17"}', encoding="utf-8")
    (component / "transport.py").write_bytes(b"# transport\n")
    (component / "translations").mkdir()
    (component / "translations" / "en.json").write_bytes(b"{}\n")
    (component / "__pycache__").mkdir()
    (component / "__pycache__" / "transport.pyc").write_bytes(b"not for release")
    monkeypatch.setattr(build_release, "COMPONENT", component)
    first = build_release.build_release(tmp_path / "first.zip")
    second = build_release.build_release(tmp_path / "second.zip")
    original = first.read_bytes()
    assert second.read_bytes() == original
    with ZipFile(first) as archive:
        assert set(archive.namelist()) == {"manifest.json", "transport.py", "translations/en.json"}
        assert archive.read("transport.py") == b"# transport\n"
    with pytest.raises(FileExistsError):
        build_release.build_release(first)
    assert first.read_bytes() == original


def test_the_real_release_contains_the_whole_integration(tmp_path: Path) -> None:
    release = build_release.build_release(tmp_path / "release.zip")
    with ZipFile(release) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["domain"] == COMPONENT.name
    assert {path.name for path in COMPONENT.glob("*.py")} <= names
    assert {
        "definitions.json",
        "icons.json",
        "manifest.json",
        "models.json",
        "quality_scale.yaml",
        "services.yaml",
        "translations/en.json",
    } <= names
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in names)
