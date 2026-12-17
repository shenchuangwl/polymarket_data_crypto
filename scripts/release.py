#!/usr/bin/env python3
"""Release helper for pmresearch (stdlib only, Python >= 3.11).

Versioning follows Semantic Versioning (https://semver.org): tags look like v1.0.0, v1.0.1, v1.1.0,
or v1.1.0-rc.1 for a pre-release. The version lives in two places that must agree:
pyproject.toml [project].version and src/pmresearch/__init__.py __version__.
Release notes come from CHANGELOG.md (Keep a Changelog layout, Chinese section names).

Commands (run from the repository root):
  python scripts/release.py version             print the current version
  python scripts/release.py prepare 0.2.0       move "## [未发布]" into "## [0.2.0] - <UTC date>" and bump both versions
  python scripts/release.py check v0.2.0        verify tag == versions and the CHANGELOG section exists and is non-empty
  python scripts/release.py notes v0.2.0        print that version's CHANGELOG section (used as the GitHub Release body)

Typical flow:
  1. List changes under "## [未发布]" in CHANGELOG.md while you work.
  2. python scripts/release.py prepare 0.2.0 ; review the diff ; commit "chore(release): v0.2.0".
  3. git tag -a v0.2.0 -m "v0.2.0" ; git push origin main ; git push origin v0.2.0
  4. .github/workflows/release.yml runs the tests, builds the wheel and sdist, and creates the GitHub Release.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = "pyproject.toml"
INIT_PY = Path("src") / "pmresearch" / "__init__.py"
CHANGELOG = "CHANGELOG.md"
UNRELEASED = "未发布"

# semver 2.0.0 (no leading "v"); optional pre-release and build metadata
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
SECTION_RE = re.compile(r"^## \[(?P<ver>[^\]]+)\](?P<rest>.*)$", re.MULTILINE)
INIT_VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]*)"', re.MULTILINE)
PYPROJECT_VERSION_RE = re.compile(r'^(version\s*=\s*)"([^"]*)"', re.MULTILINE)


class ReleaseError(Exception):
    """A release check failed; the message says what to fix."""


def parse_tag(tag: str) -> str:
    """'v1.2.3' -> '1.2.3'. The tag must start with 'v' and be valid semver."""
    if not tag.startswith("v"):
        raise ReleaseError(f"tag {tag!r} must start with 'v', e.g. v1.0.0")
    version = tag[1:]
    if not SEMVER_RE.match(version):
        raise ReleaseError(f"tag {tag!r} is not semantic versioning (vMAJOR.MINOR.PATCH[-pre])")
    return version


def is_prerelease(version: str) -> bool:
    m = SEMVER_RE.match(version)
    return bool(m and m.group(4))


def read_pyproject_version(root: Path = ROOT) -> str:
    with open(root / PYPROJECT, "rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def read_init_version(root: Path = ROOT) -> str | None:
    path = root / INIT_PY
    if not path.exists():
        return None
    m = INIT_VERSION_RE.search(path.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def _sections(text: str) -> list[tuple[str, int, int]]:
    """(version label, start of body, end of body) for every '## [...]' heading."""
    heads = list(SECTION_RE.finditer(text))
    out = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        # stop before trailing link reference definitions such as "[0.1.0]: https://..."
        body = text[m.end():end]
        link_ref = re.search(r"^\[[^\]]+\]:\s*\S+", body, re.MULTILINE)
        if link_ref:
            end = m.end() + link_ref.start()
        out.append((m.group("ver").strip(), m.end(), end))
    return out


def extract_notes(changelog_text: str, version: str) -> str:
    """Body of '## [version] ...' without its heading, stripped. Raises if missing or empty."""
    for ver, start, end in _sections(changelog_text):
        if ver == version:
            body = changelog_text[start:end].strip()
            if not body:
                raise ReleaseError(f"CHANGELOG section [{version}] is empty")
            return body + "\n"
    raise ReleaseError(f"CHANGELOG has no section '## [{version}]'")


def section_date(changelog_text: str, version: str) -> str | None:
    for m in SECTION_RE.finditer(changelog_text):
        if m.group("ver").strip() == version:
            d = re.search(r"\d{4}-\d{2}-\d{2}", m.group("rest"))
            return d.group(0) if d else None
    return None


def check(tag: str, root: Path = ROOT) -> str:
    """All release checks for `tag`; returns the version on success."""
    version = parse_tag(tag)
    py_ver = read_pyproject_version(root)
    if py_ver != version:
        raise ReleaseError(f"tag {tag} but pyproject.toml version is {py_ver}")
    init_ver = read_init_version(root)
    if init_ver is not None and init_ver != version:
        raise ReleaseError(f"tag {tag} but {INIT_PY.as_posix()} __version__ is {init_ver}")
    text = (root / CHANGELOG).read_text(encoding="utf-8")
    extract_notes(text, version)
    if not section_date(text, version):
        raise ReleaseError(f"CHANGELOG heading for [{version}] needs a date: '## [{version}] - YYYY-MM-DD'")
    return version


def prepare(version: str, root: Path = ROOT, today: str | None = None) -> None:
    """Move the [未发布] notes into a new dated section and set both version strings."""
    if not SEMVER_RE.match(version):
        raise ReleaseError(f"{version!r} is not semantic versioning (MAJOR.MINOR.PATCH[-pre])")
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cl_path = root / CHANGELOG
    text = cl_path.read_text(encoding="utf-8")
    sections = _sections(text)
    if any(v == version for v, _, _ in sections):
        raise ReleaseError(f"CHANGELOG already has a section [{version}]")
    unreleased = next(((s, e) for v, s, e in sections if v == UNRELEASED), None)
    if unreleased is None:
        raise ReleaseError(f"CHANGELOG has no '## [{UNRELEASED}]' section")
    start, end = unreleased
    body = text[start:end].strip()
    if not body:
        raise ReleaseError(f"'## [{UNRELEASED}]' is empty: list the changes first")
    new_block = f"\n\n## [{version}] - {today}\n\n{body}\n\n"
    cl_path.write_text(text[:start] + new_block + text[end:].lstrip("\n"), encoding="utf-8")

    pp = root / PYPROJECT
    pp_text = pp.read_text(encoding="utf-8")
    pp_new, n = PYPROJECT_VERSION_RE.subn(rf'\g<1>"{version}"', pp_text, count=1)
    if n != 1:
        raise ReleaseError("could not find version = \"...\" in pyproject.toml")
    pp.write_text(pp_new, encoding="utf-8")

    init = root / INIT_PY
    if init.exists():
        init_text = init.read_text(encoding="utf-8")
        init.write_text(INIT_VERSION_RE.sub(f'__version__ = "{version}"', init_text, count=1), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="pmresearch release helper")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("version", help="print the current version")
    p = sub.add_parser("prepare", help="cut the [未发布] notes into a new version")
    p.add_argument("version", help="new version without 'v', e.g. 0.2.0")
    c = sub.add_parser("check", help="verify a tag before release")
    c.add_argument("tag", help="e.g. v0.2.0")
    n = sub.add_parser("notes", help="print the CHANGELOG section for a tag")
    n.add_argument("tag", help="e.g. v0.2.0")
    p_pre = sub.add_parser("is-prerelease", help="exit 0 if the tag is a pre-release (e.g. v1.0.0-rc.1)")
    p_pre.add_argument("tag")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "version":
            print(read_pyproject_version())
        elif args.cmd == "prepare":
            prepare(args.version)
            print(f"prepared {args.version}: review CHANGELOG.md, pyproject.toml and {INIT_PY.as_posix()}")
        elif args.cmd == "check":
            print(f"ok: {check(args.tag)}")
        elif args.cmd == "notes":
            text = (ROOT / CHANGELOG).read_text(encoding="utf-8")
            sys.stdout.write(extract_notes(text, parse_tag(args.tag)))
        elif args.cmd == "is-prerelease":
            return 0 if is_prerelease(parse_tag(args.tag)) else 1
    except ReleaseError as exc:
        print(f"release error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
