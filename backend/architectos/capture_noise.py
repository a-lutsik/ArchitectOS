"""Text an agent harness wrote, not a person: kept out of memory capture.

An IDE hook sees every "user prompt" of a session, and most of them are
machine-generated: task notifications, system reminders, messages from other
sessions, scheduled-task prompts. The hook payload has no origin field, so only
the content tells. ``split_harness_prompt`` cuts that text off a prompt before
anything is extracted from it. Leaf module: ``re`` only.
"""
from __future__ import annotations

import re

# An IDE hook holds at most this much of a prompt until turn end; a longer one loses its tail.
HOOK_PROMPT_MAX_CHARS = 20000
_ATTACHED_TAG = r"system-reminder|side-sessions-event"
# Blocks the harness attaches to a prompt: a line that is one whole block, or an opening tag alone on its
# line through a closing tag alone on its line. A tag a person writes in a sentence is neither.
_ATTACHED_BLOCK_RE = re.compile(
    rf"^[ \t]*<(?P<tag>{_ATTACHED_TAG})\b[^>\n]*>"
    r"(?:[^\n]*?</(?P=tag)\s*>|[ \t]*\n.*?^[ \t]*</(?P=tag)\s*>)[ \t]*$",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
# The opening line of a block the hook's cut left unclosed.
_OPENING_LINE_RE = re.compile(rf"^[ \t]*<({_ATTACHED_TAG})\b[^>\n]*>[ \t]*$", re.IGNORECASE | re.MULTILINE)
# A prompt that opens with one of these, in the exact form the harness emits, is machine text as a whole.
# The same words in a person's sentence ("<task-notification> blocks should …") are not.
_MACHINE_PROMPT_RE = re.compile(
    r"\s*(?:<(?P<tag>task-notification)>[ \t]*(?:\n|<)"
    r"|<(?P<message>agent-message|cross-session-message)\s+from="
    r"|<(?P<task>scheduled-task)\s+name="
    r"|(?P<notification>\[SYSTEM NOTIFICATION - NOT USER INPUT\])"
    r"|(?P<session>Another Claude session sent a message:\s*<(?:agent-message|cross-session-message)\b))",
    re.IGNORECASE,
)


def split_harness_prompt(text: str) -> tuple[str, list[str]]:
    """The person's words of a prompt and the kinds of harness text cut from it, in order.

    System reminders and side-session events are cut where they stand as blocks of
    their own lines. An unclosed one is cut to the end only in a prompt the hook cut
    at ``HOOK_PROMPT_MAX_CHARS``: otherwise the text after it may be the person's.
    A prompt whose rest opens with a notification, a message of another agent or
    session, or a scheduled task is machine text as a whole (the person's words
    are then ""). Case and leading whitespace do not matter.
    """
    blocks = [match.group("tag").lower() for match in _ATTACHED_BLOCK_RE.finditer(text or "")]
    human = _ATTACHED_BLOCK_RE.sub("", text or "")
    unclosed = list(_OPENING_LINE_RE.finditer(human)) if len(text or "") >= HOOK_PROMPT_MAX_CHARS else []
    if unclosed:
        blocks.append(unclosed[-1].group(1).lower())
        human = human[:unclosed[-1].start()]
    human = human.strip()
    machine = _MACHINE_PROMPT_RE.match(human)
    if machine is None:
        return human, blocks
    name = str(machine.lastgroup)
    kind = {"notification": "system-notification", "session": "session-message"}.get(name) or machine.group(name).lower()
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
