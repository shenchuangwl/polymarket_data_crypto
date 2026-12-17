"""Tests for scripts/release.py (version tags, CHANGELOG notes, prepare)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

CHANGELOG = """# 更新日志

## [未发布]

### 新增
- 新功能 A

## [0.1.1] - 2026-12-20

### 修正
- 修好了 B

## [0.1.0] - 2026-12-17

首个版本。

[0.1.0]: https://example.invalid/releases/v0.1.0
"""


def _repo(tmp_path: Path, version: str = "0.1.1", changelog: str = CHANGELOG) -> Path:
    (tmp_path / "src" / "pmresearch").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "pmresearch"\nversion = "{version}"\n', encoding="utf-8")
    (tmp_path / "src" / "pmresearch" / "__init__.py").write_text(
        f'"""doc"""\n\n__version__ = "{version}"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("tag,version", [("v1.0.0", "1.0.0"), ("v1.0.1", "1.0.1"), ("v1.1.0-rc.1", "1.1.0-rc.1")])
def test_parse_tag_accepts_semver(tag, version):
    assert release.parse_tag(tag) == version


@pytest.mark.parametrize("tag", ["1.0.0", "v1.0", "v01.0.0", "v1.0.0.0", "release-1"])
def test_parse_tag_rejects_non_semver(tag):
    with pytest.raises(release.ReleaseError):
        release.parse_tag(tag)


def test_prerelease_detection():
    assert release.is_prerelease("1.1.0-rc.1")
    assert not release.is_prerelease("1.1.0")


def test_extract_notes_stops_at_next_section_and_link_refs():
    assert release.extract_notes(CHANGELOG, "0.1.1") == "### 修正\n- 修好了 B\n"
    assert release.extract_notes(CHANGELOG, "0.1.0") == "首个版本。\n"
    with pytest.raises(release.ReleaseError):
        release.extract_notes(CHANGELOG, "9.9.9")


def test_check_passes_and_catches_mismatches(tmp_path):
    root = _repo(tmp_path)
    assert release.check("v0.1.1", root) == "0.1.1"
    with pytest.raises(release.ReleaseError, match="pyproject"):
        release.check("v0.1.0", root)
    (root / "src" / "pmresearch" / "__init__.py").write_text('__version__ = "0.0.9"\n', encoding="utf-8")
    with pytest.raises(release.ReleaseError, match="__version__"):
        release.check("v0.1.1", root)


def test_check_requires_dated_non_empty_section(tmp_path):
    root = _repo(tmp_path, version="0.2.0", changelog="## [未发布]\n\n## [0.2.0]\n\n- x\n")
    with pytest.raises(release.ReleaseError, match="date"):
        release.check("v0.2.0", root)
    root2 = _repo(tmp_path / "b", version="0.2.0", changelog="## [0.2.0] - 2026-12-21\n\n## [0.1.0] - 2026-12-17\n- y\n")
    with pytest.raises(release.ReleaseError, match="empty"):
        release.check("v0.2.0", root2)


def test_prepare_moves_unreleased_and_bumps_versions(tmp_path):
    root = _repo(tmp_path)
    release.prepare("0.2.0", root, today="2026-12-24")
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [未发布]\n\n## [0.2.0] - 2026-12-24\n\n### 新增\n- 新功能 A\n\n## [0.1.1]" in text
    assert release.extract_notes(text, "0.1.1") == "### 修正\n- 修好了 B\n"
    assert release.read_pyproject_version(root) == "0.2.0"
    assert release.read_init_version(root) == "0.2.0"
    assert release.check("v0.2.0", root) == "0.2.0"
    with pytest.raises(release.ReleaseError, match="empty"):      # nothing left under 未发布
        release.prepare("0.3.0", root, today="2026-12-25")
    with pytest.raises(release.ReleaseError, match="already"):
        release.prepare("0.2.0", root)


def test_repository_versions_and_changelog_agree():
    version = release.read_pyproject_version(ROOT)
    assert release.check(f"v{version}", ROOT) == version
