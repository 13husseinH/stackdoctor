"""Commit-msg hook: refuse a commit message that credits an AI tool.

pre-commit runs it with the message file as its argument
(.pre-commit-config.yaml). Naming a model or provider in normal text, such as
"feat: add a Claude provider", is allowed; only credit lines are refused.
"""

import re
import sys
from pathlib import Path

TOOLS = (
    r"(?:claude|anthropic|openai|chatgpt|gpt-?\d|codex|copilot|cursor|gemini"
    r"|devin|aider|windsurf|jules|cline|amazon q|coderabbit(?:ai)?|ai)\b"
)
CREDITS = re.compile(
    # Trailers such as "Co-authored-by: Claude <noreply@anthropic.com>".
    rf"^\W*[\w-]+-by:.*\b{TOOLS}"
    # "Generated with [Claude Code](...)", with or without an emoji.
    rf"|^\W*(?:co-)?(?:generated|created|written|authored|made|built|assisted)"
    rf"\s+(?:with|by|using)\W+(?:\w+\W+){{0,2}}?{TOOLS}"
    # Session links and trailers.
    r"|^\W*[\w-]+-session:"
    r"|https?://(?:claude\.ai/(?:code|chat|share)|chatgpt\.com/(?:c|codex|share))\b",
    re.IGNORECASE,
)


def credit_lines(message: str) -> list[str]:
    """The lines of a commit message that credit an AI tool."""
    return [line for line in message.splitlines() if CREDITS.search(line)]


def main() -> int:
    found = credit_lines(Path(sys.argv[1]).read_text(encoding="utf-8"))
    if found:
        print("Remove the AI credit from the commit message:")
        print("\n".join(f"  {line.strip()}" for line in found).encode("ascii", "replace").decode())
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
