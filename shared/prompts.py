"""Loader for the canonical prompt base in ``prompts/``.

Every solution builds its system prompts through this module so the
composition (base + guardrails + playbook) is byte-identical everywhere.
Visual platforms paste the composed output; ``PROMPT_VERSION`` is recorded in
their docs.
"""

from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from shared.config import REPO_ROOT

PROMPTS_DIR = REPO_ROOT / "prompts"
_VERSION_PREFIX = "PROMPT_VERSION:"

PROMPT_NAMES = (
    "system_base",
    "guardrails",
    "state_greeting",
    "state_verification",
    "state_negotiation",
    "state_closing",
    "single_agent",
    "aux_greeting_intent",
    "aux_identity_extract",
)

_STATE_TO_PLAYBOOK = {
    "GREETING": "state_greeting",
    "VERIFICATION": "state_verification",
    "NEGOTIATION": "state_negotiation",
    "CLOSING": "state_closing",
}


class Prompt(NamedTuple):
    """A prompt's version header and its text with the header stripped."""

    version: str
    text: str


@lru_cache(maxsize=32)
def load_prompt(name: str, prompts_dir: Path = PROMPTS_DIR) -> Prompt:
    """Load one prompt file by name (without the ``.md`` suffix).

    Args:
        name: One of ``PROMPT_NAMES``.
        prompts_dir: Override for tests only.

    Raises:
        ValueError: On unknown names or a missing/malformed version header.
    """
    if name not in PROMPT_NAMES:
        raise ValueError(f"Unknown prompt {name!r}; expected one of {PROMPT_NAMES}")
    raw = (prompts_dir / f"{name}.md").read_text().strip()
    first_line, _, rest = raw.partition("\n")
    if not first_line.startswith(_VERSION_PREFIX):
        raise ValueError(f"{name}.md must start with a '{_VERSION_PREFIX} <x.y>' line")
    version = first_line.removeprefix(_VERSION_PREFIX).strip()
    if not version:
        raise ValueError(f"{name}.md has an empty PROMPT_VERSION")
    return Prompt(version=version, text=rest.strip())


def prompt_version() -> str:
    """Return the single PROMPT_VERSION shared by all prompt files.

    Raises:
        ValueError: If the files disagree — they must be bumped together.
    """
    versions = {name: load_prompt(name).version for name in PROMPT_NAMES}
    unique = set(versions.values())
    if len(unique) != 1:
        raise ValueError(f"PROMPT_VERSION mismatch across prompt files: {versions}")
    return unique.pop()


def build_system_prompt(state: str | None = None) -> Prompt:
    """Compose the canonical system prompt for a state (or the combined variant).

    Args:
        state: ``"GREETING"`` … ``"CLOSING"`` for per-state agents; ``None``
            returns the single-agent variant (base + guardrails + state
            discipline + all four playbooks) used by single-prompt solutions
            and visual platforms.

    Returns:
        The composed prompt; ``{debtor_name}`` placeholders are left for the
        solution to substitute.
    """
    version = prompt_version()
    base = load_prompt("system_base").text
    guardrails = load_prompt("guardrails").text
    if state is not None:
        if state not in _STATE_TO_PLAYBOOK:
            raise ValueError(
                f"Unknown state {state!r}; expected one of {sorted(_STATE_TO_PLAYBOOK)}"
            )
        parts = [base, guardrails, load_prompt(_STATE_TO_PLAYBOOK[state]).text]
    else:
        parts = [base, guardrails, load_prompt("single_agent").text]
        parts += [load_prompt(_STATE_TO_PLAYBOOK[s]).text for s in _STATE_TO_PLAYBOOK]
    return Prompt(version=version, text="\n\n".join(parts))
