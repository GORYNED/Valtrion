"""The text of `valtrion guide`: what an AI agent runs when a person asks for something in plain words.

It is `docs/agent-guide.md`, packed into the wheel, so an agent reads the guide of the version that is installed, without a network.
"""

from __future__ import annotations

from pathlib import Path


def guide_file() -> Path | None:
    """The copy packed into the wheel or, in a checkout, `docs/agent-guide.md` at the repository root."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "_agent_guide.md", here.parent.parent / "docs" / "agent-guide.md"):
        if candidate.is_file():
            return candidate
    return None
