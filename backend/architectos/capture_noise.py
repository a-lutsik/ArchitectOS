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


# -- Statement level ---------------------------------------------------------
# Only what a person does not write: harness tags, ids and paths. Workflow words (rounds, runs,
# report headings, brief files) are left to the extractor prompt: people write them in rules too.
_HARNESS_TAG = (
    r"(?:task-notification|task-id|tool-use-id|output-file|system-reminder|side-sessions-event|scheduled-task"
    r"|cross-session-message|agent-message|command-name|command-message|command-args|local-command-stdout"
    r"|local-command-stderr|local-command-caveat)"
)
_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# Rule id -> (pattern, what it found), in the order they are tried. A statement matching one is no durable fact.
NOISE_RULES: dict[str, tuple[re.Pattern[str], str]] = {
    "harness_markup": (re.compile(
        rf"^\s*<(?:{_HARNESS_TAG}|ta\[REDACTED\])(?=[\s>/])"  # opens with a harness tag (also as an older redaction left it)
        rf"|</{_HARNESS_TAG}>\s*$",  # or ends with one's closing tag: a block cut off at its head
        re.IGNORECASE,
    ), "agent harness markup"),
    "harness_id": (re.compile(
        rf"\blocal_{_UUID}\b"  # desktop session id
        r"|\btoolu_[A-Za-z0-9]{16,}\b"  # tool-call id
    ), "a session or tool-call id of the agent harness"),
    "harness_path": (re.compile(
        r"/(?:private/)?tmp/claude-\d+\b"
        r"|\bside-session-notes\b"
        r"|/tasks/[a-z0-9]+\.output\b"
        rf"|\.claude[\w-]*/projects/\S*{_UUID}"
    ), "a scratch or transcript path of the agent harness"),
}


def statement_noise(statement: str) -> str:
    """``"<rule>: <what it found>"`` for the first noise rule a fact statement matches, else "".

    Looked for outside `code spans` only: a person may quote a tag, an id or a path.
    """
    bare = _CODE_SPAN_RE.sub(" ", statement)
    for rule, (pattern, found) in NOISE_RULES.items():
        if pattern.search(bare):
            return f"{rule}: {found}"
    return ""
