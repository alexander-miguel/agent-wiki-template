#!/usr/bin/env python3
"""Durable conversation log for agent-wiki sessions.

Telegram's Bot API exposes no history and no search: a session only ever sees
the message currently arriving. `agent-wiki-session.py` covers the last few
turns for continuity, but it clips to 700 characters, keeps 25 turns and gets
pruned. Nothing older survives.

This keeps the other half: every exchange, in full, forever, in a file that can
be read back on demand.

  record   Stop hook. Appends any turns of the live session not yet written.
  backfill Sweep every conversation transcript on disk for turns the hooks
           missed. Idempotent, so it is safe to run on a timer.
  recent   Print the last N exchanges.
  search   Rank exchanges against query terms, newest first within a score.
  on       Print everything from one date (YYYY-MM-DD).
  stats    Line counts per month, so the file size stays visible.

Stored as JSON lines in ~/.local/state/agent-wiki/chatlog/YYYY-MM.jsonl, one
object per exchange:

  {"ts", "session", "channel", "chat_id", "prompt", "reply", "tools"}

`reply` is the assistant's prose in full, every text block of the turn joined
in order. Tool calls are reduced to their names in `tools`; arguments, tool
results and file contents are never stored. That is the noise, and it is
already in the transcript if it is ever wanted.

`record` exits 0 whatever happens. A logging feature must never be able to
take down the session it is recording.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_transcript  # noqa: E402
from claude_transcript import utc_now  # noqa: E402
from wiki_rank import tokenize  # noqa: E402

STATE_DIR = Path(
    os.environ.get("AGENT_WIKI_CHATLOG_DIR")
    or Path.home() / ".local/state/agent-wiki/chatlog"
)
CURSOR_FILE = STATE_DIR / "cursors.json"
LOG_FILE = STATE_DIR / "chatlog.log"

PROMPT_WEIGHT = 3
REPLY_WEIGHT = 1


def log(message: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"{utc_now()} {message}\n")
    except Exception:
        pass


def clip(text: str, limit: int) -> str:
    return claude_transcript.clip(text, limit)


# Turns the harness injects, not things the owner said. They are a tenth of the
# log and none of the conversation, and they crowd out real exchanges in a
# search when a question reaches back.
MACHINE_PROMPT = (
    "<task-notification",
    "<system-reminder",
    "<local-command",
    "<command-name",
    "<command-message",
    "Caveat: The messages below were generated",
)


def is_machine_prompt(text: str) -> bool:
    return text.lstrip().startswith(MACHINE_PROMPT)


def is_conversation_turn(turn) -> bool:
    """Something the owner said, rather than something the harness injected.

    A rejected prompt does not end the previous turn: the work that followed
    a task notification still belongs to the question that prompted it.
    """
    text = turn.clean_prompt
    return bool(text) and not is_machine_prompt(text)


def parse_transcript(path: Path) -> list[dict]:
    """Reduce a transcript JSONL to full-text exchanges, in order."""
    return [
        {
            "ts": turn.time or utc_now(),
            "channel": turn.channel or "local",
            "chat_id": turn.chat_id,
            "prompt": turn.clean_prompt,
            "reply": turn.reply,
            "tools": turn.tool_names,
        }
        for turn in claude_transcript.read(path, starts_turn=is_conversation_turn)
    ]


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------


def month_file(ts: str) -> Path:
    return STATE_DIR / f"{ts[:7]}.jsonl"


def read_cursors() -> dict:
    try:
        return json.loads(CURSOR_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_cursors(cursors: dict) -> None:
    # Keep the file from growing without bound as sessions accumulate.
    trimmed = dict(sorted(cursors.items(), key=lambda kv: kv[1].get("at", ""))[-200:])
    tmp = CURSOR_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(trimmed, indent=1), encoding="utf-8")
    tmp.replace(CURSOR_FILE)


def append(entries: list[dict]) -> None:
    by_month: dict[Path, list[str]] = {}
    for entry in entries:
        by_month.setdefault(month_file(entry["ts"]), []).append(
            json.dumps(entry, ensure_ascii=False)
        )
    for path, lines in by_month.items():
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def load_all(since_month: str | None = None) -> list[dict]:
    entries = []
    for path in sorted(STATE_DIR.glob("*.jsonl")):
        if since_month and path.stem < since_month:
            continue
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    entries.sort(key=lambda e: e.get("ts", ""))
    return entries


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------


def mode_record(payload: dict) -> None:
    raw = payload.get("transcript_path")
    if not raw:
        return
    path = Path(str(raw)).expanduser()
    if not path.exists():
        return

    session = str(payload.get("session_id") or path.stem)
    turns = parse_transcript(path)
    cursors = read_cursors()
    done = int(cursors.get(session, {}).get("turns", 0))
    fresh = turns[done:]
    if not fresh:
        return

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    append([{"session": session, **turn} for turn in fresh])
    cursors[session] = {"turns": len(turns), "at": utc_now()}
    write_cursors(cursors)
    log(f"record +{len(fresh)} turn(s) from {session}")


VAULT = Path(
    os.environ.get("AGENT_WIKI_VAULT")
    or os.environ.get("CLAUDE_PROJECT_DIR")
    # Set by the installer in runtime.env, which is how the timers find the
    # vault: they run the installed copy under ~/.local/lib, so the path
    # relative to this file is not the repository.
    or os.environ.get("AGENT_WIKI_REPO")
    or Path(__file__).resolve().parents[2]
)


def transcript_dir() -> Path:
    """Where Claude Code keeps this project's transcripts.

    It names the directory after the project path with every separator turned
    into a dash, so the location follows from the vault path rather than
    having to be configured. Override with AGENT_WIKI_TRANSCRIPT_DIR if the
    vault is reached through a symlink and the two disagree.
    """
    override = os.environ.get("AGENT_WIKI_TRANSCRIPT_DIR")
    if override:
        return Path(override).expanduser()
    slug = str(VAULT.resolve()).replace("/", "-")
    return Path.home() / ".claude/projects" / slug


PROJECT_TRANSCRIPTS = transcript_dir()


is_conversation = claude_transcript.is_conversation


def mode_backfill(args) -> int:
    """Record what the Stop hook did not.

    A hook only runs if it was configured when the session started, and it
    never runs at all if the session is killed outright. Both have happened.
    The cursor makes re-recording a no-op, so sweeping costs nothing and the
    log stops depending on every hook firing exactly once.
    """
    if not PROJECT_TRANSCRIPTS.is_dir():
        print(f"No transcript directory at {PROJECT_TRANSCRIPTS}")
        return 1

    cursors = read_cursors()
    recorded = 0
    scanned = 0
    for path in sorted(PROJECT_TRANSCRIPTS.glob("*.jsonl")):
        session = path.stem
        if session not in cursors and not is_conversation(path):
            continue
        scanned += 1
        before = int(cursors.get(session, {}).get("turns", 0))
        mode_record({"session_id": session, "transcript_path": str(path)})
        after = int(read_cursors().get(session, {}).get("turns", 0))
        cursors = read_cursors()
        if after > before:
            recorded += after - before
    print(f"Swept {scanned} conversation transcript(s); added {recorded} exchange(s).")
    if recorded:
        log(f"backfill added {recorded} exchange(s) across {scanned} transcript(s)")
    return 0


def show(entries: list[dict], *, full: bool, limit_chars: int) -> None:
    if not entries:
        print("No matching exchanges.")
        return
    for entry in entries:
        ts = entry.get("ts", "")[:16].replace("T", " ")
        channel = entry.get("channel", "local")
        print(f"\n=== {ts} UTC | {channel} ===")
        if full:
            print(f"\nYou: {entry.get('prompt', '').strip()}")
            print(f"\nMe: {entry.get('reply', '').strip()}")
        else:
            print(f"You: {clip(entry.get('prompt', ''), limit_chars)}")
            print(f"Me:  {clip(entry.get('reply', ''), limit_chars)}")
        tools = entry.get("tools") or []
        if tools and full:
            seen = sorted(set(tools))
            print(f"\n[tools: {', '.join(seen)}]")


def mode_recent(args) -> int:
    entries = load_all()
    if args.channel:
        entries = [e for e in entries if args.channel in (e.get("channel") or "")]
    show(entries[-args.n :], full=args.full, limit_chars=args.chars)
    return 0 if entries else 1


def mode_on(args) -> int:
    entries = [e for e in load_all(args.date[:7]) if e.get("ts", "").startswith(args.date)]
    show(entries, full=args.full, limit_chars=args.chars)
    return 0 if entries else 1


def score(entry: dict, terms: list[str]) -> int:
    prompt = set(tokenize(entry.get("prompt", ""), filter_filler=False))
    reply = set(tokenize(entry.get("reply", ""), filter_filler=False))
    total = 0
    for term in terms:
        hit = 0
        if term in prompt:
            hit += PROMPT_WEIGHT
        if term in reply:
            hit += REPLY_WEIGHT
        if not hit:
            return 0  # every term must appear somewhere in the exchange
        total += hit
    return total


def mode_search(args) -> int:
    # tokenize already stems; fillers are dropped from the query only,
    # so "what did we decide about watches" searches on "decide" and "watch".
    terms = tokenize(" ".join(args.terms))
    if not terms:
        print("Nothing to search for.")
        return 1
    scored = []
    for entry in load_all():
        value = score(entry, terms)
        if value:
            scored.append((value, entry.get("ts", ""), entry))
    if not scored:
        print("No exchange mentions that. It was never said, or never logged.")
        return 1
    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    show([row[2] for row in scored[: args.n]], full=args.full, limit_chars=args.chars)
    return 0


def mode_stats(_args) -> int:
    files = sorted(STATE_DIR.glob("*.jsonl"))
    if not files:
        print("No log yet.")
        return 1
    total = 0
    for path in files:
        count = sum(1 for line in path.open(encoding="utf-8", errors="replace") if line.strip())
        total += count
        print(f"{path.stem}  {count:5d} exchanges  {path.stat().st_size / 1024:8.1f} KB")
    print(f"{'total':7} {total:5d} exchanges")
    return 0


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def recording_enabled() -> bool:
    """Log the two sessions the owner actually talks to, and nothing else.

    claude-telegram-session.sh exports AGENT_WIKI_SESSION_CONTINUITY=1 and the
    Remote Control unit sets AGENT_WIKI_CHATLOG=1. Subagents, claude-jobs runs
    and one-off terminal invocations set neither, so their turns stay out.
    """
    if os.environ.get("AGENT_WIKI_CHATLOG") == "0":
        return False
    return (
        os.environ.get("AGENT_WIKI_CHATLOG") == "1"
        or os.environ.get("AGENT_WIKI_SESSION_CONTINUITY") == "1"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    subs = parser.add_subparsers(dest="mode", required=True)

    subs.add_parser("record", help="Stop hook: append new turns (reads stdin)")

    def add_display(sub):
        sub.add_argument("--full", action="store_true", help="print exchanges in full")
        sub.add_argument("--chars", type=int, default=400, help="clip length when not --full")

    recent = subs.add_parser("recent", help="last N exchanges")
    recent.add_argument("-n", type=int, default=15)
    recent.add_argument("--channel", help="only this channel, e.g. telegram")
    add_display(recent)

    search = subs.add_parser("search", help="rank exchanges against terms")
    search.add_argument("terms", nargs="+")
    search.add_argument("-n", type=int, default=10)
    add_display(search)

    on = subs.add_parser("on", help="everything from one YYYY-MM-DD")
    on.add_argument("date")
    add_display(on)

    subs.add_parser("stats", help="exchanges and bytes per month")
    subs.add_parser("backfill", help="sweep transcripts for turns the hooks missed")
    return parser


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "record":
        if not recording_enabled():
            return 0
        try:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
            mode_record(payload if isinstance(payload, dict) else {})
        except Exception as error:  # never break the session being logged
            log(f"record error: {error!r}")
        return 0

    args = build_parser().parse_args()
    # backfill is what creates the log in the first place, so it runs before
    # the "is there a log" check the reading modes need.
    if args.mode == "backfill":
        return mode_backfill(args)
    if not STATE_DIR.exists():
        print("No log yet.")
        return 1
    return {
        "recent": mode_recent,
        "search": mode_search,
        "on": mode_on,
        "stats": mode_stats,
    }[args.mode](args)


if __name__ == "__main__":
    sys.exit(main())
