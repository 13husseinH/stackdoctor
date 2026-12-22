"""Links and images in the documentation point to files that exist.

The README is also the PyPI project page, where relative links and in-page
anchors do not work, so its links and images are absolute URLs to the
repository's main branch: those must name files in this repository. The
other Markdown files are read on GitHub and use relative links.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
README = ROOT / "README.md"
RELATIVE_DOCS = sorted(
    [
        *(ROOT / "docs").rglob("*.md"),
        ROOT / "AGENTS.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "SECURITY.md",
        ROOT / "CHANGELOG.md",
    ]
)

BLOB = "https://github.com/13husseinH/stackdoctor/blob/main/"
RAW = "https://raw.githubusercontent.com/13husseinH/stackdoctor/main/"
REPOSITORY = re.compile(
    r"https://(?:github\.com/13husseinH/stackdoctor/(?:blob|tree|raw)/"
    r"|raw\.githubusercontent\.com/13husseinH/stackdoctor/)"
)

FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
INLINE_CODE = re.compile(r"`[^`\n]+`")
MARKDOWN_TARGET = re.compile(r"\]\(([^)\s]+)\)")
HTML_TARGET = re.compile(r'\b(?:href|src|srcset)="([^"]+)"')
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*$", re.MULTILINE)


def _prose(path: Path) -> str:
    """The Markdown without code: fenced blocks and inline code spans."""
    text = FENCE.sub("", path.read_text(encoding="utf-8"))
    return INLINE_CODE.sub("", text)


def targets(path: Path) -> list[str]:
    """Every link and image target in a Markdown file, outside code."""
    text = _prose(path)
    found = MARKDOWN_TARGET.findall(text)
    for value in HTML_TARGET.findall(text):
        # srcset is "url [descriptor], ..."; only the URLs matter here.
        found.extend(part.split()[0] for part in value.split(",") if part.strip())
    return found


def anchors(path: Path) -> set[str]:
    """The heading anchors GitHub generates for a Markdown file."""
    text = FENCE.sub("", path.read_text(encoding="utf-8"))
    return {
        re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        for heading in HEADING.findall(text)
    }


def check_target(source: Path, file: Path, anchor: str) -> str | None:
    """Why a target is broken, or None."""
    if not file.exists():
        return f"{source.name}: {file.relative_to(ROOT).as_posix()} does not exist"
    if anchor and file.suffix == ".md" and anchor not in anchors(file):
        return f"{source.name}: no heading #{anchor} in {file.relative_to(ROOT).as_posix()}"
    return None


@pytest.mark.parametrize("doc", RELATIVE_DOCS, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_relative_links_resolve(doc: Path) -> None:
    broken = []
    for target in targets(doc):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, anchor = target.partition("#")
        problem = check_target(doc, (doc.parent / path).resolve() if path else doc, anchor)
        if problem:
            broken.append(f"{target}: {problem}")

    assert broken == []


def test_readme_links_are_absolute() -> None:
    # PyPI resolves neither relative paths nor GitHub's heading anchors.
    relative = [
        target for target in targets(README) if not target.startswith(("https://", "mailto:"))
    ]

    assert relative == []


def test_readme_repository_urls_point_to_files_on_main() -> None:
    urls = [target for target in targets(README) if REPOSITORY.match(target)]
    broken = []
    for url in urls:
        if url.startswith(BLOB):
            path = url.removeprefix(BLOB)
        elif url.startswith(RAW):
            path = url.removeprefix(RAW)
        else:
            broken.append(f"{url}: not a file on main ({BLOB}... or {RAW}...)")
            continue
        path, _, anchor = path.partition("#")
        problem = check_target(README, ROOT / path, anchor)
        if problem:
            broken.append(f"{url}: {problem}")

    assert urls, "the README links to files in the repository"
    assert broken == []


def test_readme_images_are_raw_files() -> None:
    # Images must be served as images: raw.githubusercontent.com sends SVGs as
    # image/svg+xml, while a github.com/.../blob/... URL is an HTML page.
    text = _prose(README)
    images = [
        part.split()[0]
        for value in re.findall(r'\b(?:src|srcset)="([^"]+)"', text)
        for part in value.split(",")
        if part.strip()
    ]
    images += re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", text)

    assert images
    allowed = (RAW, "https://img.shields.io/")  # the badges
    assert [image for image in images if not image.startswith(allowed)] == []
