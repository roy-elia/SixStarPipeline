"""Parse authorized Telegram replies into typed, validated action instructions.

Pure: this module decides what a reply *means*, never what happens next. That
split is deliberate. Commands that publish or destroy work are recognized and
recorded here but marked as needing confirmation, so the Approve button stays
the only path to a live post.

Arguments are validated against allowlists rather than denylists. A video id
reaches a registry lookup and a search query is operator-authored text that may
one day reach a subprocess; both are narrowed here, at the boundary.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from pydantic import Field

from models import StrictSchema


MAX_QUERY_LENGTH = 120
MAX_COMMAND_NAME_LENGTH = 20

_COMMAND_NAME_PATTERN = re.compile(rf"[a-z_]{{1,{MAX_COMMAND_NAME_LENGTH}}}")
# Ids are render-id prefixes: hex-ish, plus the separators our own ids can carry.
_VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{3,64}")
# Letters, digits, spaces and the punctuation a human search phrase needs. Every
# shell metacharacter is absent by construction.
_QUERY_PATTERN = re.compile(r"[A-Za-z0-9 '\-_.,]+")

HELP_TEXT = (
    "Commands:\n"
    "/status [id] — pipeline or one video\n"
    "/actions — reviews and Inbox handoffs needing you\n"
    "/search [keywords] — start a new video search\n"
    "/report — this week's numbers\n"
    "/proposals — performance review proposals awaiting a decision\n"
    "/proposal <id> approve|reject|defer — records your decision only\n"
    "/tiktok_published <id>, /tiktok_failed <id> — reconcile an Inbox handoff\n"
    "/retry <id>, /approve <id>, /reject <id> — asks you to confirm\n"
    "Reply to a video to skip typing its id. Anything else is saved as feedback."
)


class CommandAction(str, Enum):
    """The vocabulary a reply can express."""

    PIPELINE_STATUS = "pipeline_status"
    SEARCH_VIDEOS = "search_videos"
    WEEKLY_REPORT = "weekly_report"
    HELP = "help"
    APPROVE_VIDEO = "approve_video"
    REJECT_VIDEO = "reject_video"
    RETRY_VIDEO = "retry_video"
    ACTION_CENTER = "action_center"
    TIKTOK_PUBLISHED = "tiktok_published"
    TIKTOK_FAILED = "tiktok_failed"
    PROPOSALS = "proposals"
    PROPOSAL_DECISION = "proposal_decision"


class ActionInstruction(StrictSchema):
    """What the operator asked for, in a shape something else can execute."""

    action: CommandAction
    video_id: str | None = None
    query: str | None = None
    proposal_id: int | None = Field(default=None, ge=1, le=10_000_000)
    decision: Literal["approve", "reject", "defer"] | None = None

    def as_dict(self) -> dict[str, str]:
        """Serialize to the documented instruction shape, omitting absent fields."""

        payload = {"action": self.action.value}
        if self.video_id is not None:
            payload["video_id"] = self.video_id
        if self.query is not None:
            payload["query"] = self.query
        if self.proposal_id is not None:
            payload["proposal_id"] = str(self.proposal_id)
        if self.decision is not None:
            payload["decision"] = self.decision
        return payload


@dataclass(frozen=True, slots=True)
class RecognizedCommand:
    """An understood command and whether it may run without confirmation."""

    instruction: ActionInstruction
    executes_immediately: bool


@dataclass(frozen=True, slots=True)
class AmbiguousCommand:
    """A command-shaped reply we refuse to guess at, and what to say back."""

    reason: str


@dataclass(frozen=True, slots=True)
class _CommandSpec:
    action: CommandAction
    executes_immediately: bool
    video: Literal["required", "optional", "none"]
    accepts_query: bool = False


_COMMANDS: dict[str, _CommandSpec] = {
    # Read-only or additive: safe to run the moment they are understood.
    "status": _CommandSpec(CommandAction.PIPELINE_STATUS, True, "optional"),
    "actions": _CommandSpec(CommandAction.ACTION_CENTER, True, "none"),
    "search": _CommandSpec(
        CommandAction.SEARCH_VIDEOS, True, "none", accepts_query=True
    ),
    "report": _CommandSpec(CommandAction.WEEKLY_REPORT, True, "none"),
    "proposals": _CommandSpec(CommandAction.PROPOSALS, True, "none"),
    "help": _CommandSpec(CommandAction.HELP, True, "none"),
    "tiktok_published": _CommandSpec(
        CommandAction.TIKTOK_PUBLISHED, True, "required"
    ),
    "tiktok_failed": _CommandSpec(CommandAction.TIKTOK_FAILED, True, "required"),
    # Outward-facing or destructive: recorded, then confirmed with a button.
    "approve": _CommandSpec(CommandAction.APPROVE_VIDEO, False, "required"),
    "reject": _CommandSpec(CommandAction.REJECT_VIDEO, False, "required"),
    "retry": _CommandSpec(CommandAction.RETRY_VIDEO, False, "required"),
}


def parse_command(
    text: str,
    *,
    reply_video_id: str | None = None,
) -> RecognizedCommand | AmbiguousCommand | None:
    """Classify one reply.

    Returns ``None`` when the text is not a command at all, so the caller can
    fall through to the existing reviewer-feedback path unchanged.
    """

    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None

    head, _, rest = stripped.partition(" ")
    name = head[1:].split("@", 1)[0].casefold()
    if not _COMMAND_NAME_PATTERN.fullmatch(name):
        # "/10 for that edit" is a review note, not a malformed command.
        return None

    if name == "proposal":
        return _proposal_decision(rest.split())

    spec = _COMMANDS.get(name)
    if spec is None:
        return AmbiguousCommand(
            f"Unknown command /{name}. Send /help for the list."
        )

    arguments = rest.split()

    if spec.accepts_query:
        return _with_query(spec, arguments)
    if spec.video == "none":
        if arguments:
            return AmbiguousCommand(f"/{name} takes no arguments. Send /help.")
        return RecognizedCommand(
            instruction=ActionInstruction(action=spec.action),
            executes_immediately=spec.executes_immediately,
        )
    return _with_video(spec, name, arguments, reply_video_id)


def _proposal_decision(arguments: list[str]) -> RecognizedCommand | AmbiguousCommand:
    """``/proposal 7 approve``: a record of the operator's call, nothing applied."""

    usage = "Use /proposal <number> approve, reject or defer. /proposals lists them."
    if len(arguments) != 2 or not arguments[0].isdecimal() or len(arguments[0]) > 7:
        return AmbiguousCommand(usage)
    decision = arguments[1].casefold()
    if decision not in {"approve", "reject", "defer"} or int(arguments[0]) < 1:
        return AmbiguousCommand(usage)
    return RecognizedCommand(
        instruction=ActionInstruction(
            action=CommandAction.PROPOSAL_DECISION,
            proposal_id=int(arguments[0]),
            decision=decision,  # type: ignore[arg-type]
        ),
        executes_immediately=True,
    )


def _with_query(
    spec: _CommandSpec,
    arguments: list[str],
) -> RecognizedCommand | AmbiguousCommand:
    query = " ".join(arguments) or None
    if query is not None:
        if len(query) > MAX_QUERY_LENGTH:
            return AmbiguousCommand(
                f"Search keywords must be {MAX_QUERY_LENGTH} characters or fewer."
            )
        if not _QUERY_PATTERN.fullmatch(query):
            return AmbiguousCommand(
                "Search keywords accept letters, numbers and simple punctuation only."
            )
    return RecognizedCommand(
        instruction=ActionInstruction(action=spec.action, query=query),
        executes_immediately=spec.executes_immediately,
    )


def _with_video(
    spec: _CommandSpec,
    name: str,
    arguments: list[str],
    reply_video_id: str | None,
) -> RecognizedCommand | AmbiguousCommand:
    if len(arguments) > 1:
        return AmbiguousCommand(
            f"/{name} takes one video id, like /{name} a1b2c3."
        )

    # An id typed on purpose beats the message that happened to be replied to.
    candidate = arguments[0] if arguments else reply_video_id
    if candidate is None:
        if spec.video == "optional":
            return RecognizedCommand(
                instruction=ActionInstruction(action=spec.action),
                executes_immediately=spec.executes_immediately,
            )
        return AmbiguousCommand(
            f"Which video? Reply to its review message, or name it: /{name} a1b2c3."
        )
    if not _VIDEO_ID_PATTERN.fullmatch(candidate):
        return AmbiguousCommand(
            "That does not look like a video id. Ids are 3-64 letters, "
            "numbers, dashes or underscores."
        )
    return RecognizedCommand(
        instruction=ActionInstruction(action=spec.action, video_id=candidate),
        executes_immediately=spec.executes_immediately,
    )
