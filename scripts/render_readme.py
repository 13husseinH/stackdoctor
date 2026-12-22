"""Draw the README's pictures into docs/assets/readme/.

All of them share the logo's idea: a working connection has a heartbeat, a
broken one is a flat line. The terminal picture shows the output of a real
`stackdoctor validate` run on scripts/demo, so this needs the Docker CLI with
Compose. Run it again after changing that output:

    uv run python scripts/render_readme.py

Pictures come in a light and a dark version. PyPI always shows the light one.
"""

import subprocess
import sys
import textwrap
from dataclasses import dataclass
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "scripts" / "demo"
OUTPUT = ROOT / "docs" / "assets" / "readme"
COLUMNS = 62

SANS = "ui-sans-serif,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"
GREEN = "#059669"


@dataclass(frozen=True)
class Theme:
    name: str
    ink: str
    soft: str
    panel: str
    line: str
    good: str
    bad: str


THEMES = (
    Theme("light", "#334155", "#526077", "#f8fafc", "#cbd5e1", "#059669", "#dc2626"),
    Theme("dark", "#cbd5e1", "#94a3b8", "#151b26", "#3b475a", "#34d399", "#f87171"),
)

# Moving parts stop for people who ask for less motion.
MOTION = """
    .run { stroke-dasharray: 14 86; animation: run 2.6s linear infinite; }
    .led { animation: led 2.6s ease-in-out infinite; }
    .cross { animation: cross 2.6s ease-in-out infinite; transform-box: fill-box; transform-origin: center; }
    @keyframes run { from { stroke-dashoffset: 100; } to { stroke-dashoffset: 0; } }
    @keyframes led { 50% { opacity: .35; } }
    @keyframes cross { 50% { transform: scale(1.18); } }
    @media (prefers-reduced-motion: reduce) {
      .run { display: none; }
      .led, .cross { animation: none; }
    }"""


def svg(width: int, height: int, title: str, body: str, style: str = "") -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-labelledby="title">\n'
        f'  <title id="title">{escape(title)}</title>\n'
        f"  <style>\n    text {{ font-family: {SANS}; }}\n    .mono {{ font-family: {MONO}; }}"
        f"{style}\n  </style>\n{body}\n</svg>\n"
    )


def logo(theme: Theme) -> str:
    ecg = "M4 60H46l6-6 6 6h6l7-13 9 26 7-13h8l6-5 6 5h49"
    line = 'fill="none" stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"'
    return f"""
    <rect x="24" y="14" width="112" height="20" rx="7" fill="{theme.ink}"/>
    <circle class="led" cx="37" cy="24" r="3.5" fill="{theme.good}"/>
    <rect x="24" y="42" width="112" height="36" rx="9" fill="none" stroke="{theme.ink}" stroke-width="4"/>
    <rect x="24" y="86" width="112" height="20" rx="7" fill="{theme.ink}"/>
    <circle class="led" cx="37" cy="96" r="3.5" fill="{theme.good}"/>
    <path d="{ecg}" {line} stroke="{theme.good}"/>"""


def banner(theme: Theme) -> str:
    body = f"""  <g transform="translate(62 14) scale(1.25)">{logo(theme)}
  </g>
  <text x="282" y="94" font-size="80" font-weight="800" letter-spacing="-2.5" fill="{theme.ink}">Stack<tspan fill="{theme.good}">Doctor</tspan></text>
  <text x="286" y="141" font-size="28" fill="{theme.soft}">Healthy containers. Broken connections?</text>"""
    return svg(840, 178, "StackDoctor. Healthy containers. Broken connections?", body, MOTION)


def container(theme: Theme, x: int, y: int, name: str) -> str:
    return f"""
  <g transform="translate({x} {y})">
    <rect width="216" height="112" rx="16" fill="{theme.panel}" stroke="{theme.ink}" stroke-width="4"/>
    <text class="mono" x="24" y="49" font-size="34" font-weight="700" fill="{theme.ink}">{name}</text>
    <circle class="led" cx="34" cy="80" r="8" fill="{theme.good}"/>
    <text x="52" y="89" font-size="27" fill="{theme.good}">healthy</text>
  </g>"""


def story(theme: Theme) -> str:
    line = 'fill="none" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"'
    beat = "M250 252H338l12-12 12 12h14l15-34 20 68 16-34h16l12-10 12 10H590"
    body = f"""{container(theme, 26, 20, "api")}{container(theme, 598, 20, "db")}
  <text class="mono" x="420" y="38" font-size="28" font-weight="600" text-anchor="middle" fill="{theme.bad}">localhost:5432</text>
  <path d="M250 76H392" {line} stroke="{theme.bad}"/>
  <path d="M452 76H590" {line} stroke="{theme.line}" stroke-dasharray="1 15"/>
  <g class="cross"><path d="M408 62l28 28m0-28l-28 28" {line} stroke="{theme.bad}"/></g>
  <text x="420" y="131" font-size="27" text-anchor="middle" fill="{theme.bad}">that is api itself</text>
{container(theme, 26, 196, "api")}{container(theme, 598, 196, "db")}
  <text class="mono" x="420" y="206" font-size="28" font-weight="600" text-anchor="middle" fill="{theme.good}">db:5432</text>
  <path d="{beat}" {line} stroke="{theme.good}" opacity=".45"/>
  <path class="run" d="{beat}" pathLength="100" {line} stroke="{theme.good}"/>
  <text x="420" y="312" font-size="27" text-anchor="middle" fill="{theme.good}">connected</text>"""
    title = (
        "Two pairs of containers, api and db, all marked healthy. In the first pair api looks "
        "for the database at localhost:5432, which is api itself, and the line between them is "
        "broken. In the second pair it uses db:5432 and the line has a heartbeat."
    )
    return svg(840, 330, title, body, MOTION)


# Drawn on a 24 x 24 grid.
ICONS = {
    # What it finds
    "host": "M4 6h11l5 6-5 6H4zM8.4 10.2a2 2 0 1 1 2.8 1.8c-.6.3-.8.6-.8 1.2M10.4 15.6v.1",
    "localhost": "M9 19H6a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3h9a5 5 0 0 1 0 14h-1M17 15.5L13.5 19l3.5 3.5",
    "network": "M7 12m-4 0a4 4 0 1 0 8 0a4 4 0 1 0-8 0M17 12m-4 0a4 4 0 1 0 8 0a4 4 0 1 0-8 0M12 3v3M12 18v3",
    "port": "M8 3v5M16 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4",
    "login": "M8 15m-4.5 0a4.5 4.5 0 1 0 9 0a4.5 4.5 0 1 0-9 0M11.3 11.7L20 3M16 7l3 3",
    "health": "M12 20C5 15 3 12 3 8.7A4.7 4.7 0 0 1 12 6.900a4.700 4.700 0 0 1 9 1.800C21 12 19 15 12 20zM6.500 12h3l1.500-2.500 2 5 1.500-2.500h3",
    # Why trust it
    "rules": "M4 6l1.500 1.500L8 5M4 12l1.500 1.500L8 11M4 18l1.500 1.500L8 17M12 6h8M12 12h8M12 18h8",
    "read": "M2.500 12C5 7.500 8 5.500 12 5.500s7 2 9.500 6.500c-2.500 4.500-5.500 6.500-9.500 6.500S5 16.500 2.500 12zM12 12m-3 0a3 3 0 1 0 6 0a3 3 0 1 0-6 0",
    "evidence": "M13 3H6v18h6M13 3l5 5v2M13 3v5h5M16 16m-3 0a3 3 0 1 0 6 0a3 3 0 1 0-6 0M18.200 18.200L21 21",
    "lock": "M5 11h14v10H5zM8 11V7.500a4 4 0 0 1 8 0V11M12 15v2",
    # More ways to use it
    "live": "M2.500 12H7l3-7 4 14 3-7h4.500",
    "scan": "M10.500 10.500m-6.500 0a6.500 6.500 0 1 0 13 0a6.500 6.500 0 1 0-13 0M15.300 15.300L21 21",
    "ai": "M11 4l1.900 5.100L18 11l-5.100 1.900L11 18l-1.900-5.100L4 11l5.100-1.900zM18.500 15.500v5M16 18h5",
    "action": "M12 12m-9 0a9 9 0 1 0 18 0a9 9 0 1 0-18 0M8 12.300l2.700 2.700L16 9.500",
    "mcp": "M9 7H6.500a5 5 0 0 0 0 10H9M15 7h2.500a5 5 0 0 1 0 10H15M8.500 12h7",
}  # fmt: skip


def icon(name: str) -> str:
    # One version: the tile brings its own background.
    body = (
        f'  <rect width="48" height="48" rx="12" fill="{GREEN}"/>\n'
        f'  <path transform="translate(9.6 9.6) scale(1.2)" d="{ICONS[name]}" fill="none" '
        'stroke="#fff" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>'
    )
    return svg(48, 48, f"Icon: {name}", body)


def steps(theme: Theme) -> str:
    nodes = (
        ("compose.yaml", "M6 3h8l4 4v14H6zM14 3v4h4M9 12h6M9 16h6"),
        ("hide secrets", ICONS["lock"]),
        ("check rules", ICONS["rules"]),
        ("show evidence", ICONS["evidence"]),
    )
    parts = []
    for index, (label, path) in enumerate(nodes):
        x = 105 + index * 210
        if index:
            start, end = x - 154, x - 62
            parts.append(
                f'  <path d="M{start} 66H{end}m-11-9l11 9-11 9" fill="none" stroke="{theme.good}" '
                'stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
            )
        parts.append(
            f'  <circle cx="{x}" cy="66" r="48" fill="{theme.panel}" stroke="{theme.ink}" '
            'stroke-width="4"/>\n'
            f'  <path transform="translate({x - 26} 40) scale(2.17)" d="{path}" fill="none" '
            f'stroke="{theme.good}" stroke-width="1.700" stroke-linecap="round" '
            'stroke-linejoin="round"/>\n'
            f'  <text x="{x}" y="152" font-size="27" text-anchor="middle" '
            f'fill="{theme.ink}">{label}</text>'
        )
    title = "How it works: read compose.yaml, hide secrets, check rules, show evidence."
    return svg(840, 170, title, "\n".join(parts))


def run_demo() -> list[str]:
    """The real output, wrapped at word boundaries as in a narrow terminal."""
    result = subprocess.run(
        [sys.executable, "-m", "stackdoctor", "validate"],
        cwd=DEMO,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    # The finding is a warning, so the exit code is 0.
    if result.returncode != 0 or "SD104" not in result.stdout:
        raise SystemExit(f"unexpected result (exit {result.returncode}):\n{result.stderr}")
    lines: list[str] = []
    for line in result.stdout.rstrip("\n").splitlines():
        indent = " " * (len(line) - len(line.lstrip()))
        lines += textwrap.wrap(line, COLUMNS, subsequent_indent=indent, break_on_hyphens=False) or [
            ""
        ]
    return lines


def terminal(output: list[str]) -> str:
    size, height, char = 21, 31, 12.65
    command = "stackdoctor validate"
    width, bottom = 840, 84 + (len(output) + 2) * height
    typing = 1.4
    rows = [
        f'  <rect x="1.500" y="1.500" width="{width - 3}" height="{bottom - 3}" rx="16" '
        'fill="#111827" stroke="#3b475a" stroke-width="3"/>',
        *(
            f'  <circle cx="{34 + i * 26}" cy="32" r="8" fill="{color}"/>'
            for i, color in enumerate(("#f87171", "#fbbf24", "#34d399"))
        ),
        f'  <text class="mono" x="28" y="82" font-size="{size}" fill="#34d399">$</text>',
    ]
    for index, letter in enumerate(command):
        if letter != " ":
            delay = 0.4 + typing * index / len(command)
            rows.append(
                f'  <text class="mono show" style="animation-delay:{delay:.2f}s" '
                f'x="{28 + (index + 2) * char:.1f}" y="82" font-size="{size}" font-weight="700" '
                f'fill="#fff">{letter}</text>'
            )
    for index, line in enumerate(output):
        if line:
            delay = 0.4 + typing + 0.5 + index * 0.12
            rows.append(
                f'  <text class="mono show" style="animation-delay:{delay:.2f}s" xml:space="preserve" '
                f'x="28" y="{82 + (index + 1) * height + 8}" font-size="{size}" '
                f'fill="#e2e8f0">{escape(line)}</text>'
            )
    style = """
    .show { animation: show .01s linear both; }
    @keyframes show { from { opacity: 0; } to { opacity: 1; } }
    @media (prefers-reduced-motion: reduce) { .show { animation: none; } }"""
    title = "Terminal: stackdoctor validate. " + " ".join(" ".join(output).split())
    return svg(width, bottom, title, "\n".join(rows), style)


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    pictures = {f"icon-{name}": icon(name) for name in ICONS}
    pictures["demo"] = terminal(run_demo())
    for theme in THEMES:
        for name, draw in (("banner", banner), ("story", story), ("steps", steps)):
            pictures[f"{name}-{theme.name}"] = draw(theme)
    for name, picture in pictures.items():
        (OUTPUT / f"{name}.svg").write_text(picture, encoding="utf-8", newline="\n")
    print(f"wrote {len(pictures)} pictures to {OUTPUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
