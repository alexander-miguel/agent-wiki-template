#!/usr/bin/env python3
"""Rank vault pages against a query. Shared by the search CLI and the hooks.

The search CLI asks "which pages are about this" for a query the owner typed
deliberately. The turn hook asks the same question of a prompt they did not
write for a search engine, so the query arrives full of filler: "can you
remind me what I decided about the watch thing". Tokenizing is therefore part
of the ranking, not the caller's problem — stopwords out, plurals folded down,
so "watches" finds a page about a watch and "what" finds nothing.

Nothing here raises on a malformed page. A page that cannot be read scores
nothing and the rest of the vault still ranks.
"""

from __future__ import annotations

import math
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wiki_page  # noqa: E402

VAULT = Path(
    os.environ.get("AGENT_WIKI_VAULT")
    or os.environ.get("CLAUDE_PROJECT_DIR")
    # Set by the installer in runtime.env, which is how the timers find the
    # vault: they run the installed copy under ~/.local/lib, so the path
    # relative to this file is not the repository.
    or os.environ.get("AGENT_WIKI_REPO")
    or Path(__file__).resolve().parents[2]
)
WIKI = VAULT / "wiki"

WEIGHTS = {"title": 12, "tags": 8, "related": 3, "body": 1}
WORD_RE = re.compile(r"[a-z0-9']+")

# Filler that would otherwise match most of the vault. Deliberately short: the
# cost of keeping a rare word is one noisy page, the cost of dropping a real
# one is a missed answer.
STOPWORDS = {
    "about", "after", "again", "all", "already", "also", "and", "any", "anything",
    "are", "around", "back", "because", "been", "before", "being", "best", "both",
    "but", "can", "cant", "could", "did", "didnt", "does", "doing", "done", "dont",
    "down", "each", "else", "even", "ever", "every", "far", "few", "for", "from",
    "get", "gets", "getting", "give", "going", "good", "got", "had", "has", "have",
    "having", "hello", "her", "here", "hers", "hey", "him", "his", "hmm", "how",
    "however", "into", "isnt",
    "its", "just", "keep", "kind", "know", "last", "less", "let", "like", "long",
    "look", "looking", "made", "make", "makes", "many", "may", "maybe", "mean",
    "might", "mine", "more", "most", "much", "must", "need", "needs", "never",
    "new", "next", "nope", "not", "nothing", "now", "off", "one", "only", "onto",
    "other", "our",
    "out", "over", "own", "part", "per", "please", "put", "quite", "rather",
    "really", "remind", "right", "said", "same", "say", "see", "seem", "set",
    "should", "since", "some", "something", "soon", "sort", "still", "such",
    "sure", "take", "tell", "than", "thank", "thanks", "that", "the", "their",
    "them", "then",
    "there", "these", "they", "thing", "things", "think", "this", "those",
    "though", "through", "time", "too", "two", "under", "until", "use", "used",
    "using", "very", "want", "was", "way", "well", "were", "what", "whats",
    "when", "where", "which", "while", "who", "why", "will", "with", "without",
    "would", "yeah", "yep", "yes", "yet", "you", "your", "yours",
}


def undouble(word: str) -> str:
    """`running` -> `runn` -> `run`. Doubling is a spelling rule for the
    suffix, not part of the word, and half of the owner's vocabulary is verbs."""
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeiousl":
        return word[:-1]
    return word


def stem(word: str) -> str:
    """Fold the endings that separate a question from the page answering it.

    Conservative on purpose. Chopping too eagerly turns short words into
    prefixes that match everything, which is worse than missing a plural.

    The trailing `e` goes last and unconditionally, because the suffix rules
    above are otherwise asymmetric: `decided` loses its `ed` and `decide`
    keeps its `e`, so the two forms of the same word would never meet.
    """
    if len(word) > 6 and word.endswith("ing"):
        word = undouble(word[:-3])
    elif len(word) > 6 and word.endswith("ed"):
        word = undouble(word[:-2])
    elif len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 4 and word.endswith("es"):
        word = word[:-2]
    elif len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    if len(word) > 4 and word.endswith("e"):
        word = word[:-1]
    return word


def tokenize(
    text: str, *, filter_filler: bool = True, stem_words: bool = True
) -> list[str]:
    """Query terms, deduplicated, in the order they first appear.

    `stem_words=False` returns the words as the owner wrote them, which is what a
    command line printed back for a human to run needs: a stem is an internal
    matching artefact, not something to paste into a shell.
    """
    terms: list[str] = []
    for raw in WORD_RE.findall((text or "").lower()):
        word = raw.replace("'", "")
        if not word:
            continue
        if filter_filler and (len(word) < 3 or word in STOPWORDS):
            continue
        term = stem(word) if stem_words else word
        if len(term) < 3 or term in terms:
            continue
        terms.append(term)
    return terms


def token_counts(text: str) -> dict[str, int]:
    """Stemmed word counts. Both sides of a comparison go through this, so
    `marathons` in a page and `marathon` in a question meet in the middle."""
    counts: dict[str, int] = {}
    for raw in WORD_RE.findall(text.lower()):
        word = stem(raw.replace("'", ""))
        if word:
            counts[word] = counts.get(word, 0) + 1
    return counts


def loaded(page: wiki_page.Page, want_type: str | None = None):
    """One page, counted, ready to score against any query."""
    page_type = page.type.lower()
    if want_type and page_type != want_type:
        return None
    return {
        "path": page.path,
        "name": page.name,
        "type": page_type or "?",
        "updated": page.updated,
        "related": page.related,
        "body": page.body,
        "title": set(token_counts(page.name.replace("-", " "))),
        "tags": set(token_counts(page.field_text("tags"))),
        "links": set(token_counts(page.field_text("related"))),
        "counts": token_counts(page.body),
    }


def load_page(path: Path, want_type: str | None = None):
    """One page from disk. None when it will not read, or is the wrong type."""
    page = wiki_page.load(path)
    if not page.readable:
        return None
    return loaded(page, want_type)


def score_loaded(page: dict, terms: list[str], weight: dict[str, float]) -> int:
    score = 0.0
    matched = 0
    for term in terms:
        hits = 0
        if term in page["title"]:
            hits += WEIGHTS["title"]
        if term in page["tags"]:
            hits += WEIGHTS["tags"]
        if term in page["links"]:
            hits += WEIGHTS["related"]
        hits += WEIGHTS["body"] * min(page["counts"].get(term, 0), 8)
        if hits:
            matched += 1
        score += hits * weight.get(term, 1.0)
    if not score:
        return 0
    # A page matching every term beats one matching a single term loudly.
    return int(round(score * (1 + matched)))


def score_page(path: Path, terms: list[str], want_type: str | None = None):
    """Single-page scoring without corpus statistics. Kept for callers that
    have one file and no vault behind it."""
    page = load_page(path, want_type)
    if page is None:
        return None
    score = score_loaded(page, terms, {})
    if not score:
        return None
    page["score"] = score
    return page


def page_hits(page: dict, term: str) -> bool:
    return (
        term in page["title"]
        or term in page["tags"]
        or term in page["links"]
        or term in page["counts"]
    )


def all_pages(want_type: str | None = None, wiki: Path | None = None) -> list[dict]:
    directory = wiki or WIKI
    if not directory.is_dir():
        return []
    return [
        scored
        for scored in (
            loaded(page, want_type)
            for page in wiki_page.load_all(directory)
            if page.readable
        )
        if scored
    ]


def term_idf(terms: list[str], *, want_type: str | None = None, wiki: Path | None = None):
    """Inverse document frequency for terms, computed over the whole vault."""
    return term_weights(all_pages(want_type, wiki), terms)


def term_weights(pages: list[dict], terms: list[str]) -> dict[str, float]:
    """Inverse document frequency, so a rare word decides and a common one
    only breaks ties.

    Without this, a question pairing a rare word with a common one ranks on
    the common one, which half the vault says, instead of on the rare one,
    which is the actual question.
    """
    total = max(len(pages), 1)
    weight: dict[str, float] = {}
    for term in terms:
        seen = sum(
            1
            for p in pages
            if term in p["counts"] or term in p["title"] or term in p["tags"]
        )
        weight[term] = 1.0 + math.log(total / max(seen, 1))
    return weight


def rank(
    terms: list[str],
    *,
    want_type: str | None = None,
    wiki: Path | None = None,
    weights: dict[str, float] | None = None,
):
    """Every page that matches at least one term, best first.

    Pass `weights` to override the corpus term weighting, which is how the
    turn hook holds carried-over conversation terms below the words the owner
    actually just typed.
    """
    if not terms:
        return []
    pages = all_pages(want_type, wiki)
    weight = weights if weights is not None else term_weights(pages, terms)
    results = []
    for page in pages:
        score = score_loaded(page, terms, weight)
        if score:
            page["score"] = score
            results.append(page)
    results.sort(key=lambda r: (r["score"], r["updated"]), reverse=True)
    return results


def line_hits(line: str, terms: list[str]) -> bool:
    words = set(token_counts(line))
    return any(term in words for term in terms)


def best_line(body: str, terms: list[str]) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if len(stripped) < 20 or stripped.startswith("#"):
            continue
        if line_hits(stripped, terms):
            return stripped[:220]
    return ""


def matching_lines(body: str, terms: list[str], limit: int) -> list[str]:
    """The lines that earned the page its score, in page order."""
    out: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if len(stripped) < 20:
            continue
        if line_hits(stripped, terms):
            out.append(stripped)
            if len(out) >= limit:
                break
    return out
