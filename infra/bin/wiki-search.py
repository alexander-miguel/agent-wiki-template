#!/usr/bin/env python3
"""Rank vault pages against a query, so one call replaces three greps.

Grep answers "which lines contain this word". The question actually being
asked is nearly always "which pages are about this", and answering it with
grep costs several round trips and still misses a page whose title is the
match and whose body never repeats the word.

Scoring, highest first: a hit in the page title, then its tags, then its
`related` links, then the body. Frontmatter dates break ties, so a fresher
page wins over a stale one that says the same thing. Words are matched after
stemming, so `watches` finds a page about a watch and `rest` does not find a
restaurant.

    wiki-search.py deep work
    wiki-search.py --type concept sleep
    wiki-search.py --limit 3 --full habits

Exits 1 when nothing matches, so a caller can tell "no page on this" from
"here are the pages".
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wiki_rank  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("terms", nargs="+")
    parser.add_argument("--type", dest="want_type", help="only this frontmatter type")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument(
        "--full", action="store_true", help="print each matching page in full"
    )
    args = parser.parse_args()

    if not wiki_rank.WIKI.is_dir():
        print(f"No wiki directory at {wiki_rank.WIKI}", file=sys.stderr)
        return 1

    # An explicit search is trusted as typed: keep every word the caller gave,
    # unless that leaves nothing to search for.
    terms = wiki_rank.tokenize(" ".join(args.terms), filter_filler=False)
    results = wiki_rank.rank(terms, want_type=args.want_type)
    if not results:
        print("No matching pages.")
        return 1

    for result in results[: args.limit]:
        print(
            f"wiki/{result['path'].name}  [{result['type']}]"
            f"  updated {result['updated'] or '?'}  score {result['score']}"
        )
        if args.full:
            print(result["body"].strip())
            print("-" * 60)
        else:
            line = wiki_rank.best_line(result["body"], terms)
            if line:
                print(f"    {line}")
    remaining = len(results) - args.limit
    if remaining > 0:
        print(f"({remaining} more below the cut)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
