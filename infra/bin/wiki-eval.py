#!/usr/bin/env python3
"""Measure the retrieval hook against cases with a known right answer.

Two numbers matter, and the second matters more:

  found    the right page ranked first
  misled   a page ranked first, above the injection floor, and it is the
           wrong one

A miss costs a search. Being misled costs an answer built on the wrong page,
which is pasted into context looking exactly like the right one. Optimising
`found` while `misled` climbs is a regression, so both are always printed.

Three sets:

  semantic   questions phrased the way the owner talks, each with a page in
             the vault that answers it. Written by hand, not drawn from the
             log, so treat them as a design target rather than as evidence
             about what they actually ask. **This set ships nearly empty on
             purpose: it encodes your vault, so it is yours to write.**
  negative   real prompts from the chat log that no page should answer. They
             are instructions, not questions. Any retrieval here is noise.
  corpus     every real prompt in the chat log. No labels, so it reports the
             fire rate only, to catch a change that quietly stops retrieving.

    wiki-eval.py                 # all three sets
    wiki-eval.py --verbose       # per-case detail for the semantic set
    wiki-eval.py --floor 40      # try a different injection floor

Exits 1 if the semantic set regresses below --min-found.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wiki_rank  # noqa: E402

DEFAULT_FLOOR = int(os.environ.get("AGENT_WIKI_RECALL_MIN_SCORE", "80"))
CHATLOG = Path(
    os.environ.get("AGENT_WIKI_CHATLOG_DIR")
    or Path.home() / ".local/state/agent-wiki/chatlog"
)

# Question, and the page that answers it. This is the only part of the harness
# that encodes intent, so it is the part you write. Add a case every time
# retrieval misses something it should have found, using the page slug without
# the `.md`, and the harness turns that failure into a regression test.
#
# The two below only exercise the example pages the template ships with.
# Replace them as your vault fills up.
SEMANTIC: list[tuple[str, str]] = [
    ("when should I make a concept page", "example-concept"),
    ("what should a source page contain", "2026-01-15-example-source"),
]

# Real prompts from your log that no page should answer: instructions rather
# than questions about the vault. Any retrieval on these is noise, and this
# set is what stops a change that improves `found` by firing on everything.
NEGATIVE: list[str] = [
    "run it for me",
    "commit and push those two files",
    "sounds good, do it",
    "thanks, that worked",
    "yes please go ahead",
]


def top_result(prompt: str):
    terms = wiki_rank.tokenize(prompt)[:12]
    if not terms:
        return None, 0, []
    results = wiki_rank.rank(terms)
    if not results:
        return None, 0, []
    return results[0]["name"], results[0]["score"], results


def run_semantic(floor: int, verbose: bool) -> tuple[int, int, int]:
    found = misled = 0
    rows = []
    for query, target in SEMANTIC:
        name, score, results = top_result(query)
        rank = next(
            (i + 1 for i, r in enumerate(results) if r["name"] == target), None
        )
        hit = name == target
        bad = (name is not None) and (not hit) and score >= floor
        found += hit
        misled += bad
        rows.append((query, name, score, rank, hit, bad))
    if verbose:
        print(f"  {'query':46} {'top':30} {'score':>6} {'target':>7}")
        for query, name, score, rank, hit, bad in rows:
            mark = "ok " if hit else ("BAD" if bad else "   ")
            print(
                f"  {mark} {query[:44]:44} {str(name)[:30]:30} "
                f"{score:6d} {str(rank) if rank else '-':>7}"
            )
    return found, misled, len(SEMANTIC)


def run_negative(floor: int) -> tuple[int, int]:
    fired = 0
    for prompt in NEGATIVE:
        _, score, _ = top_result(prompt)
        if score >= floor:
            fired += 1
    return fired, len(NEGATIVE)


def load_prompts() -> list[str]:
    prompts = []
    for path in glob.glob(str(CHATLOG / "*.jsonl")):
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                text = (entry.get("prompt") or "").strip()
                if text and not text.startswith("/"):
                    prompts.append(text)
    return prompts


def run_corpus(floor: int) -> tuple[int, int]:
    prompts = load_prompts()
    fired = sum(1 for p in prompts if top_result(p)[1] >= floor)
    return fired, len(prompts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--floor", type=int, default=DEFAULT_FLOOR)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--min-found", type=int, default=0)
    args = parser.parse_args()

    print(f"floor = {args.floor}\n")

    print("semantic (right page first, wrong page pasted)")
    found, misled, total = run_semantic(args.floor, args.verbose)
    if total:
        print(f"  found  {found}/{total}  ({found / total * 100:.0f}%)")
        print(f"  misled {misled}/{total}  ({misled / total * 100:.0f}%)\n")
    else:
        print("  no cases yet: add your own to SEMANTIC\n")

    fired, total_neg = run_negative(args.floor)
    print("negative (should retrieve nothing)")
    print(f"  fired  {fired}/{total_neg}\n")

    corpus_fired, corpus_total = run_corpus(args.floor)
    print("corpus (all logged prompts, fire rate only)")
    if corpus_total:
        print(
            f"  fired  {corpus_fired}/{corpus_total} "
            f"({corpus_fired / corpus_total * 100:.0f}%)"
        )
    else:
        print("  no chat log found")

    return 1 if found < args.min_found else 0


if __name__ == "__main__":
    sys.exit(main())
