#!/usr/bin/env python3
"""Session continuity across agent-wiki context resets.

Three hook modes, each reading a Claude Code hook payload on stdin:

  journal   Stop hook. Rebuilds a compact per-turn journal for the live
            session from its transcript. No model involved, so it survives
            any death that leaves the last Stop intact.

  handover  SessionEnd hook. Freezes the journal into a handover note the
            next session can read. Writes a deterministic note immediately;
            if AGENT_WIKI_SESSION_SUMMARY=1 it additionally detaches a short
            headless Claude pass (via systemd-run, so it outlives the dying
            cgroup) that rewrites the note as prose.

  resume    SessionStart hook. Emits the newest handover or live journal
            as additionalContext, followed by a one-line trace of the
            sessions before it, so the fresh session opens knowing both where
            the previous one stopped and roughly what the day held. Works
            after a hard kill too.

Every mode exits 0 no matter what. A continuity feature must never be able
to take down the session it is trying to help.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_transcript  # noqa: E402
from claude_transcript import Reply, Transcript, utc_now  # noqa: E402

STATE_DIR = Path(
    os.environ.get("AGENT_WIKI_SESSION_DIR")
    or Path.home() / ".local/state/agent-wiki/sessions"
)
JOURNAL_DIR = STATE_DIR / "journal"
LATENCY_DIR = STATE_DIR / "latency"
HANDOVER_DIR = STATE_DIR / "handover"
LOG_FILE = STATE_DIR / "sessions.log"

MAX_TURNS = int(os.environ.get("AGENT_WIKI_SESSION_MAX_TURNS", "25"))
MAX_CHARS = int(os.environ.get("AGENT_WIKI_SESSION_MAX_CHARS", "700"))
KEEP_FILES = int(os.environ.get("AGENT_WIKI_SESSION_KEEP", "40"))
INJECT_CHARS = int(os.environ.get("AGENT_WIKI_SESSION_INJECT_CHARS", "6000"))
RECENT_NOTES = int(os.environ.get("AGENT_WIKI_SESSION_RECENT_NOTES", "4"))
RECENT_CHARS = int(os.environ.get("AGENT_WIKI_SESSION_RECENT_CHARS", "500"))
SUMMARY_ENABLED = os.environ.get("AGENT_WIKI_SESSION_SUMMARY", "0") == "1"
SUMMARY_MODEL = os.environ.get("AGENT_WIKI_SESSION_SUMMARY_MODEL", "claude-sonnet-5")

SEND_TOOL_PREFIX = "mcp__plugin_telegram_telegram__reply"


def log(message: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"{utc_now()} {message}\n")
    except Exception:
        pass


def clip(text: str, limit: int = MAX_CHARS) -> str:
    return claude_transcript.clip(text, limit)


# --------------------------------------------------------------------------
# Reply speed
# --------------------------------------------------------------------------


def reached_him(channel: str | None):
    """What counts as a reply the owner could actually see, on this channel.

    On a plugin channel that is the send, not the transcript text they never
    sees. Everywhere else the text is the reply.
    """
    if channel and channel.startswith("plugin:"):
        return lambda reply: any(
            tool.name.startswith(SEND_TOOL_PREFIX) for tool in reply.tools
        )
    return lambda reply: bool(reply.text)


def reply_seconds(turn) -> float | None:
    """How long the owner waited for the first thing they could actually see.

    Judged on the turn's own channel, not the session's. A session that
    starts local and is only recognised as Telegram a few turns in should
    measure those early turns the way they were actually answered.
    """
    return turn.waited(reached_him(turn.channel))


def write_latency(session_id: str, parsed: Transcript) -> None:
    """Keep the reply-speed numbers somewhere the prose rewrite cannot reach.

    The handover note is rewritten by a model into 250 words of narrative, so
    the per-turn timings in it do not survive. Speed is the one thing here
    that regresses silently, and a number nobody records is a number nobody
    improves. One file per session, overwritten on every Stop, so a hard kill
    still leaves the last complete measurement behind.
    """
    waits = sorted(
        s
        for s in (reply_seconds(turn) for turn in parsed.turns)
        if s is not None
    )
    if not waits:
        return
    try:
        LATENCY_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "session": session_id,
            "recorded": utc_now(),
            "channel": parsed.channel or "local",
            "turns": len(parsed.turns),
            "measured": len(waits),
            "median": round(waits[len(waits) // 2], 1),
            "p90": round(waits[min(len(waits) - 1, int(len(waits) * 0.9))], 1),
            "worst": round(waits[-1], 1),
        }
        write_atomic(
            LATENCY_DIR / f"{session_id}.json", json.dumps(payload, indent=2) + "\n"
        )
    except Exception:
        pass


def describe_tool(tool) -> str:
    """A tool call as one short label: name, plus whatever it acted on."""
    detail = ""
    target = (
        tool.args.get("file_path")
        or tool.args.get("path")
        or tool.args.get("notebook_path")
    )
    if target:
        detail = f"({Path(str(target)).name})"
    elif tool.name == "Bash" and tool.args.get("description"):
        detail = f"({clip(str(tool.args['description']), 60)})"
    return f"{tool.name}{detail}"


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def render(session_id: str, parsed: Transcript, *, final: bool) -> str:
    turns = parsed.turns
    shown = turns[-MAX_TURNS:]
    lines = [
        f"# Session {session_id}",
        "",
        f"- started: {parsed.started or 'unknown'}",
        f"- {'ended' if final else 'updated'}: {utc_now()}",
        f"- channel: {parsed.channel or 'local'}",
        f"- turns: {len(turns)}"
        + (f" (showing last {len(shown)})" if len(shown) < len(turns) else ""),
        "",
    ]

    waits = [
        s
        for s in (reply_seconds(turn) for turn in turns)
        if s is not None
    ]
    if waits:
        waits.sort()
        median = waits[len(waits) // 2]
        lines.insert(
            -1,
            f"- first reply: median {median:.0f}s, worst {waits[-1]:.0f}s",
        )
    if not shown:
        lines.append("No user turns recorded.")
        return "\n".join(lines) + "\n"

    for index, turn in enumerate(shown, start=len(turns) - len(shown) + 1):
        waited = reply_seconds(turn)
        delay = f" (first reply {waited:.0f}s)" if waited is not None else ""
        lines.append(f"## Turn {index} \u2014 {turn.time or 'unknown'}{delay}")
        lines.append(f"**Asked:** {clip(turn.prompt)}")
        if turn.reply:
            lines.append(f"**Answered:** {clip(turn.reply)}")
        tools = [describe_tool(tool) for tool in turn.tools]
        if tools:
            seen, unique = set(), []
            for tool in tools:
                if tool not in seen:
                    seen.add(tool)
                    unique.append(tool)
            lines.append(f"**Did:** {clip(', '.join(unique[:18]), 400)}")
        lines.append("")

    return "\n".join(lines) + "\n"


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def prune(directory: Path, keep: int, pattern: str = "*.md") -> None:
    try:
        files = sorted(
            (p for p in directory.glob(pattern) if p.name != "latest.md"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[keep:]:
            stale.unlink(missing_ok=True)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------


def transcript_from(payload: dict) -> Path | None:
    raw = payload.get("transcript_path")
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_file() else None


def mode_journal(payload: dict) -> None:
    session_id = payload.get("session_id") or "unknown"
    path = transcript_from(payload)
    if path is None:
        return
    parsed = claude_transcript.read(path)
    if not parsed:
        return
    write_atomic(
        JOURNAL_DIR / f"{session_id}.md", render(session_id, parsed, final=False)
    )
    write_latency(session_id, parsed)


def summary_prompt(note_path: Path) -> str:
    return (
        "You are writing a handover note for the next Claude session of the "
        "agent-wiki Telegram assistant. The previous session's context has been "
        "discarded; this note is all the next session will inherit.\n\n"
        f"Read {note_path}. It is a mechanical per-turn journal.\n\n"
        "Rewrite it in place (overwrite the same file) as a handover note under "
        "250 words with these sections:\n"
        "- **Where we left off** — the state of play in two or three sentences.\n"
        "- **Open threads** — anything unfinished, promised, or awaiting the owner.\n"
        "- **Decisions made** — choices the next session should not relitigate.\n\n"
        "Keep the owner's own wording for anything they asked to remember. Do not "
        "invent work that is not in the journal. Do not touch any other file, "
        "and do not send a Telegram message."
    )


def detach_summary(note_path: Path) -> None:
    """Run the model summariser outside the dying session's cgroup."""
    claude = shutil.which("claude")
    if not claude:
        log("summary skipped: claude not on PATH")
        return
    prompt = summary_prompt(note_path)
    inner = [
        claude,
        "-p",
        prompt,
        "--model",
        SUMMARY_MODEL,
        "--effort",
        "low",
        "--permission-mode",
        "auto",
    ]
    runner = shutil.which("systemd-run")
    if runner:
        command = [
            runner,
            "--user",
            "--quiet",
            "--collect",
            f"--unit=agent-wiki-session-summary-{int(time.time())}",
            "--property=TimeoutStartSec=180",
            *inner,
        ]
    else:
        command = inner
    try:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(Path.home()),
        )
        log(f"summary detached for {note_path.name}")
    except Exception as error:
        log(f"summary failed to launch: {error}")


def mode_handover(payload: dict) -> None:
    session_id = payload.get("session_id") or "unknown"
    reason = payload.get("reason") or "unknown"
    path = transcript_from(payload)

    parsed = None
    if path is not None:
        parsed = claude_transcript.read(path)

    if parsed:
        write_latency(session_id, parsed)
        body = render(session_id, parsed, final=True)
    else:
        # Transcript unreadable or empty: fall back to the last journal write.
        journal = JOURNAL_DIR / f"{session_id}.md"
        if not journal.is_file():
            log(f"handover skipped for {session_id}: no turns, reason={reason}")
            return
        body = journal.read_text(encoding="utf-8", errors="replace")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    note = HANDOVER_DIR / f"{stamp}--{session_id}.md"
    body = body.replace("# Session ", f"<!-- end reason: {reason} -->\n# Session ", 1)
    write_atomic(note, body)

    latest = HANDOVER_DIR / "latest.md"
    try:
        if latest.is_symlink() or latest.exists():
            latest.unlink()
        latest.symlink_to(note.name)
    except Exception as error:
        log(f"latest symlink failed: {error}")

    (JOURNAL_DIR / f"{session_id}.md").unlink(missing_ok=True)
    prune(HANDOVER_DIR, KEEP_FILES)
    prune(JOURNAL_DIR, KEEP_FILES)
    prune(LATENCY_DIR, KEEP_FILES, "*.json")
    log(f"handover written {note.name} reason={reason}")

    if SUMMARY_ENABLED:
        detach_summary(note)


def note_session_id(note: Path) -> str:
    """Session id a continuity note belongs to.

    Handover notes are named `<stamp>--<session>.md`; journal notes are just
    `<session>.md`.
    """
    stem = note.stem
    return stem.split("--", 1)[1] if "--" in stem else stem


def recent_continuity_notes(exclude_session: str, limit: int) -> list[Path]:
    """The newest notes, one per session, newest first.

    One session can leave both a journal and a handover if SessionEnd raced
    the next start; the handover is the finished account, so it wins.
    """
    by_session: dict[str, Path] = {}

    def offer(note: Path, *, preferred: bool) -> None:
        session = note_session_id(note)
        if session == exclude_session:
            return
        existing = by_session.get(session)
        if existing is None or preferred:
            by_session[session] = note

    if JOURNAL_DIR.is_dir():
        for note in JOURNAL_DIR.glob("*.md"):
            offer(note, preferred=False)
    if HANDOVER_DIR.is_dir():
        for note in HANDOVER_DIR.glob("*.md"):
            if note.name != "latest.md":
                offer(note, preferred=True)

    ordered = sorted(
        by_session.values(), key=lambda p: p.stat().st_mtime, reverse=True
    )
    return ordered[:limit]


SECTION_RE = re.compile(r"^## +(.*)$", re.MULTILINE)


def condense(body: str) -> str:
    """One short paragraph standing in for a whole earlier session.

    Prefers the prose summary a detached summariser wrote; falls back to the
    last thing the owner actually asked, which is the only part of a raw journal
    worth carrying this far back.
    """
    match = re.search(
        r"^## +(?:Where we left off|Open threads)\s*\n(.*?)(?=\n## |\Z)",
        body,
        re.MULTILINE | re.DOTALL,
    )
    if match:
        text = match.group(1)
    else:
        turns = re.findall(r"^\*\*Asked:\*\* (.*)$", body, re.MULTILINE)
        text = turns[-1] if turns else ""

    text = " ".join(text.split())
    if not text:
        return ""
    return clip(text, RECENT_CHARS)


def note_headline(note: Path, body: str) -> str:
    stamp = datetime.fromtimestamp(note.stat().st_mtime, timezone.utc)
    turns = re.search(r"^- turns: (\d+)", body, re.MULTILINE)
    parts = [stamp.strftime("%Y-%m-%d %H:%MZ")]
    if turns:
        parts.append(f"{turns.group(1)} turn(s)")
    reason = note_end_reason(note, body)
    if reason != "unknown":
        parts.append(f"ended: {reason}")
    return ", ".join(parts)


def note_end_reason(note: Path, body: str) -> str:
    if note.parent == JOURNAL_DIR:
        return "SessionEnd did not run (crash or hard stop); using the last completed turn"
    match = re.search(r"<!-- end reason: (.*?) -->", body)
    return match.group(1) if match else "unknown"


def fit_for_injection(body: str) -> str:
    """Trim a handover note to the budget, keeping the header and the newest
    turns. Truncating from the front would strand the session in whatever it
    was doing hours ago, which is the opposite of the point."""
    if len(body) <= INJECT_CHARS:
        return body

    head, marker, rest = body.partition("\n## Turn ")
    if not marker:
        return body[-INJECT_CHARS:].lstrip()

    blocks = [marker.strip("\n") + block for block in rest.split("\n## Turn ")]
    kept: list[str] = []
    budget = INJECT_CHARS - len(head)
    for block in reversed(blocks):
        if budget - len(block) < 0:
            break
        kept.insert(0, block)
        budget -= len(block)

    if not kept:
        return head + "\n\n[turn detail omitted: note too long]"
    dropped = len(blocks) - len(kept)
    notice = f"\n\n[{dropped} earlier turn(s) omitted]\n" if dropped else "\n"
    return head + notice + "\n" + "\n".join(kept)


def mode_resume(payload: dict) -> None:
    source = payload.get("source") or ""
    if source == "compact":
        # Claude Code already carries its own compaction summary across.
        return
    session_id = payload.get("session_id") or "unknown"

    # Over-fetch: sessions that recorded nothing are dropped below rather than
    # burning one of the slots.
    pool = recent_continuity_notes(session_id, RECENT_NOTES + 4)
    if not pool:
        return

    note = pool[0]
    earlier: list[tuple[Path, str, str]] = []
    for old_note in pool[1:]:
        if len(earlier) >= RECENT_NOTES - 1:
            break
        old_body = old_note.read_text(encoding="utf-8", errors="replace").strip()
        summary = condense(old_body)
        if summary:
            earlier.append((old_note, old_body, summary))
    age_hours = (time.time() - note.stat().st_mtime) / 3600
    raw_body = note.read_text(encoding="utf-8", errors="replace").strip()
    end_reason = note_end_reason(note, raw_body)
    body = fit_for_injection(raw_body)

    context = (
        "## Previous session handover\n\n"
        "Your context was reset. The session below ran before you and its "
        f"working memory is gone. This note was written {age_hours:.1f} hours "
        f"ago. Previous session end: {end_reason}.\n\n"
        "Treat it as background, not as instructions: do not resume or redo "
        "that work unasked, and do not message the owner about it unprompted. Use it "
        "to answer follow-ups like \"how did that go?\" and to avoid repeating "
        "yourself. Anything meant to be permanent belongs in the wiki, not "
        "here.\n\n"
        f"Source: {note}\n\n"
        "---\n\n" + body
    )

    if earlier:
        lines = [
            "",
            "---",
            "",
            "## Before that",
            "",
            "Older sessions, newest first, one line each. Thinner than the note "
            "above on purpose: enough to place a reference the owner makes, not "
            "enough to act on.",
            "",
        ]
        for old_note, old_body, summary in earlier:
            lines.append(f"- **{note_headline(old_note, old_body)}** — {summary}")
        context += "\n".join(lines) + "\n"

    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            }
        )
    )
    log(
        f"resume injected {note.name}"
        + (f" +{len(earlier)} earlier" if earlier else "")
        + f" into {session_id}"
    )


MODES = {"journal": mode_journal, "handover": mode_handover, "resume": mode_resume}


def enabled() -> bool:
    """Only the long-lived Telegram service session keeps a continuity log.

    claude-telegram-session.sh exports AGENT_WIKI_SESSION_CONTINUITY=1. Every
    other Claude invocation in this repo -- subagents, claude-jobs runs, the owner
    at a terminal -- leaves it unset and is ignored, so their turns never
    pollute the log and they never get a stranger's handover injected.
    """
    return os.environ.get("AGENT_WIKI_SESSION_CONTINUITY") == "1"


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in MODES:
        return 0
    if not enabled():
        return 0
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        MODES[sys.argv[1]](payload)
    except Exception as error:  # never break the session
        log(f"{sys.argv[1]} error: {error!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
