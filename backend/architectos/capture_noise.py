"""Text an agent harness wrote, not a person: kept out of memory capture.

An IDE hook sees every "user prompt" of a session, and most of them are
machine-generated: task notifications, system reminders, messages from other
sessions, scheduled-task prompts. The hook payload has no origin field, so only
the content tells. ``split_harness_prompt`` cuts that text off a prompt before
anything is extracted from it. Leaf module: ``re`` only.
"""
from __future__ import annotations

import re

# Blocks the harness attaches to a prompt; opened at the start of a line, an unclosed one runs to the end.
_ATTACHED_BLOCK_RE = re.compile(
    r"^[ \t]*<(system-reminder|side-sessions-event)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.IGNORECASE | re.MULTILINE | re.DOTALL
)
# A prompt that opens with one of these is machine text as a whole.
_MACHINE_PROMPT_RE = re.compile(
    r"\s*(?:<(?P<tag>task-notification|agent-message|cross-session-message|scheduled-task)\b"
    r"|(?P<notification>\[SYSTEM NOTIFICATION\b)"
    r"|(?P<session>Another Claude session sent a message\b))",
    re.IGNORECASE,
)


def split_harness_prompt(text: str) -> tuple[str, list[str]]:
    """The person's words of a prompt and the kinds of harness text cut from it, in order.

    System reminders and side-session events are cut wherever they open a line;
    a prompt whose rest opens with a notification, a message of another agent or
    session, or a scheduled task is machine text as a whole (the person's words
    are then ""). Case and leading whitespace do not matter.
    """
    blocks = [match.group(1).lower() for match in _ATTACHED_BLOCK_RE.finditer(text or "")]
    human = _ATTACHED_BLOCK_RE.sub("", text or "").strip()
    machine = _MACHINE_PROMPT_RE.match(human)
    if machine is None:
        return human, blocks
    if machine.group("tag"):
        kind = machine.group("tag").lower()
    elif machine.group("notification"):
        kind = "system-notification"
    else:
        kind = "session-message"
    return "", [*blocks, kind]
