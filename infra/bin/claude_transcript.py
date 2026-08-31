#!/usr/bin/env python3
"""Read a Claude Code transcript. Shared by the journal and the chatlog.

Both readers ask the same question of the same JSONL file -- what did the owner
say, what came back, which tools ran -- so the format is known in one place
and nowhere else. Before this module they each had their own copy of the walk
and the copies had already drifted: one joined every assistant text block of a
turn, the other kept only the last, so a turn that acknowledged, worked, then
answered was recorded whole in the chatlog and truncated in the handover note.

What varies between the two readers is policy, not format, and it stays with
them: which prompts are worth keeping, what counts as a reply the owner could
actually see, how any of it is rendered. This module hands over turns and
takes no view.

Nothing here raises on a malformed transcript. A line that will not parse is
skipped and the rest of the file still reads.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

CHANNEL_RE = re.compile(r"<channel\s+source=\"([^\"]+)\"")
CHAT_ID_RE = re.compile(r"chat_id=\"([^\"]+)\"")
TAG_RE = re.compile(r"</?channel[^>]*>")
REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(stamp: str | None) -> datetime | None:
    """Parse a transcript timestamp. None for anything that will not parse."""
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None


def clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " ..."


def text_of(content) -> str:
    """Flatten a message content field to plain text."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block.get("text") or ""
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def is_tool_result(content) -> bool:
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def strip_injected(text: str) -> str:
    """Drop the harness's own additions: channel tags and system reminders."""
    return REMINDER_RE.sub("", TAG_RE.sub("", text)).strip()


@dataclass(frozen=True)
class ToolUse:
    name: str
    args: dict

    def __str__(self) -> str:
        return self.name


@dataclass
class Reply:
    """One assistant entry: what it said and what it ran, with its timestamp."""

    time: str | None
    text: str
    tools: list[ToolUse] = field(default_factory=list)


@dataclass
class Turn:
    """One prompt and everything that followed it before the next prompt."""

    time: str | None
    prompt: str
    channel: str | None = None
    chat_id: str | None = None
    replies: list[Reply] = field(default_factory=list)

    @property
    def clean_prompt(self) -> str:
        return strip_injected(self.prompt)

    @property
    def reply(self) -> str:
        """Every text block of the turn, not just the last.

        A turn that acknowledges, works, then answers has three of them, and
        the acknowledgement alone is not what was said.
        """
        return "\n\n".join(r.text for r in self.replies if r.text)

    @property
    def tools(self) -> list[ToolUse]:
        return [tool for reply in self.replies for tool in reply.tools]

    @property
    def tool_names(self) -> list[str]:
        return [tool.name for tool in self.tools]

    def first_reply_time(self, reached: Callable[[Reply], bool]) -> str | None:
        """Timestamp of the first reply the caller counts as having landed.

        What counts varies: on a channel it is the send, in a terminal it is
        the text. That is the caller's rule, so it arrives as one.
        """
        for reply in self.replies:
            if reached(reply):
                return reply.time
        return None

    def waited(self, reached: Callable[[Reply], bool]) -> float | None:
        """Seconds between the prompt and that first reply. None if unknown."""
        asked = moment(self.time)
        answered = moment(self.first_reply_time(reached))
        if asked is None or answered is None:
            return None
        seconds = (answered - asked).total_seconds()
        return seconds if seconds >= 0 else None


@dataclass
class Transcript:
    path: Path
    started: str | None
    channel: str | None
    turns: list[Turn]

    def __bool__(self) -> bool:
        return bool(self.turns)

    def __len__(self) -> int:
        return len(self.turns)

    def __iter__(self) -> Iterable[Turn]:
        return iter(self.turns)


def _entries(path: Path):
    """Yield the JSON objects of a transcript, skipping whatever will not parse."""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                yield entry


def _tool_uses(content) -> list[ToolUse]:
    if not isinstance(content, list):
        return []
    return [
        ToolUse(
            block.get("name") or "tool",
            block.get("input") if isinstance(block.get("input"), dict) else {},
        )
        for block in content
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]


def read(path: Path, *, starts_turn: Callable[[Turn], bool] | None = None) -> Transcript:
    """Reduce a transcript JSONL to turns, in order.

    `starts_turn` decides which prompts open a turn of their own; the default
    keeps all of them. A prompt it rejects is dropped and the replies that
    followed fold into the turn before it, which is what you want for the
    reminders and task notifications the harness injects mid-conversation:
    they are not conversation, and the work done after one still belongs to
    the question that prompted it.
    """
    turns: list[Turn] = []
    current: Turn | None = None
    channel: str | None = None
    started: str | None = None

    for entry in _entries(path):
        stamp = entry.get("timestamp")
        if stamp and started is None:
            started = stamp

        etype = entry.get("type")
        message = entry.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None

        if etype == "user":
            if is_tool_result(content):
                continue
            origin = entry.get("origin") or {}
            from_channel = isinstance(origin, dict) and origin.get("kind") == "channel"
            # Channel prompts arrive flagged isMeta:true. Dropping every isMeta
            # entry would lose every Telegram message.
            if entry.get("isMeta") and not from_channel:
                continue
            raw = text_of(content)
            if not raw.strip():
                continue
            if from_channel:
                channel = origin.get("server") or channel

            chat_id = None
            match = CHANNEL_RE.search(raw)
            if match:
                channel = match.group(1)
                chat = CHAT_ID_RE.search(raw)
                if chat:
                    chat_id = chat.group(1)
                raw = TAG_RE.sub("", raw)

            turn = Turn(
                time=stamp,
                prompt=raw.strip(),
                channel=channel,
                chat_id=chat_id,
            )
            if starts_turn is not None and not starts_turn(turn):
                continue
            if current:
                turns.append(current)
            current = turn

        elif etype == "assistant":
            if current is None:
                continue
            current.replies.append(
                Reply(
                    time=stamp,
                    text=text_of(content).strip(),
                    tools=_tool_uses(content),
                )
            )

    if current:
        turns.append(current)

    return Transcript(path=path, started=started, channel=channel, turns=turns)


def is_conversation(path: Path) -> bool:
    """A transcript the owner actually talked to, whichever way they reached it.

    Two origins count: `channel` is Telegram, `human` is Remote Control or a
    terminal. Scheduled jobs and subagents have neither, so they stay out
    without needing to know their session ids.

    This reads the entries rather than grepping for a marker string. The grep
    version happened to match Remote Control transcripts only because injected
    context mentioned a channel, which meant RC logging worked by accident and
    would have stopped silently the moment that text changed.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line or '"origin"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("type") != "user" or entry.get("isSidechain"):
                    continue
                origin = entry.get("origin")
                if isinstance(origin, dict) and origin.get("kind") in (
                    "channel",
                    "human",
                ):
                    return True
    except OSError:
        return False
    return False
