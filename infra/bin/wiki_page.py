#!/usr/bin/env python3
"""Read a page out of the vault. Shared by the ranker, the hooks and the lint.

The vault schema in CLAUDE.md -- type, tags, created, updated, related -- used
to be parsed three times: a regex in the ranker, a split on the first colon in
the brief hook, and real YAML in the lint. Only the last one could actually
read the format it was checking, so a title containing a colon or a value
spilling over a line was read one way at retrieval time and another at lint
time, and the two never disagreed out loud.

One reading, here. Frontmatter is YAML because that is what it is. Callers get
typed fields and keep their own policy: what a valid `type` is belongs to the
lint, what a page is worth belongs to the ranker.

Nothing here raises. A page that cannot be read comes back with `error` set
and empty fields, so a broken page costs its own line in a lint report rather
than the whole run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# The C loader when libyaml is present. The retrieval hook parses the whole
# vault on every prompt, and the pure-Python parser costs about half a
# millisecond a page, which is the difference between a hook the owner cannot
# feel and one they can.
try:
    SafeLoader = yaml.CSafeLoader
except AttributeError:  # pragma: no cover - depends on the build
    SafeLoader = yaml.SafeLoader

# Tolerates a page that is nothing but frontmatter, with or without a
# trailing newline.
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---(?:\n|\Z)", re.DOTALL)
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")

SKIP = {"index.md", "log.md"}


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _as_text(value) -> str:
    """A scalar frontmatter value as the string it was written as.

    YAML turns an ISO date into a `date`, which is right for the lint and
    wrong for everyone comparing it to `2026-08-31`.
    """
    if value is None:
        return ""
    return str(value)


@dataclass
class Page:
    path: Path
    front: dict = field(default_factory=dict)
    front_text: str = ""
    body: str = ""
    error: str | None = None
    readable: bool = True

    @property
    def name(self) -> str:
        """The slug: the filename without its extension."""
        return self.path.stem

    @property
    def type(self) -> str:
        return _as_text(self.front.get("type")).strip()

    @property
    def tags(self) -> list[str]:
        return [_as_text(tag) for tag in _as_list(self.front.get("tags"))]

    @property
    def related(self) -> list[str]:
        """Wikilink targets in `related`, as written, aliases included."""
        return [
            match
            for item in _as_list(self.front.get("related"))
            for match in WIKILINK_RE.findall(_as_text(item))
        ]

    @property
    def created(self) -> str:
        return _as_text(self.front.get("created")).strip()

    @property
    def updated(self) -> str:
        return _as_text(self.front.get("updated")).strip()

    def field_text(self, key: str) -> str:
        """A frontmatter value flattened to lowercase text, for tokenizing."""
        return " ".join(_as_text(v) for v in _as_list(self.front.get(key))).lower()


def parse(text: str, path: Path | None = None) -> Page:
    """Split page text into frontmatter and body. Never raises."""
    page = Page(path=path or Path("<memory>"))
    match = FRONTMATTER_RE.match(text)
    if not match:
        page.body = text
        page.error = "missing or malformed YAML frontmatter"
        return page

    page.front_text = match.group(1)
    page.body = text[match.end():]
    try:
        value = yaml.load(page.front_text, Loader=SafeLoader)
    except (yaml.YAMLError, ValueError):
        # ValueError, not just YAMLError: PyYAML parses an ISO-looking date
        # itself, so `updated: 2026-13-99` raises out of `datetime.date`
        # rather than out of the parser. Before this it took the lint down
        # with it instead of costing that page one error line.
        #
        # Re-parse the failure in pure Python, which points at the offending
        # line and column instead of naming the problem alone. It costs
        # nothing on a vault that parses, which is every run but one.
        try:
            value = yaml.safe_load(page.front_text)
        except (yaml.YAMLError, ValueError) as exc:
            page.error = f"invalid YAML: {exc}"
            return page
    if not isinstance(value, dict):
        page.error = "frontmatter must be a mapping"
        return page
    page.front = value
    return page


def load(path: Path) -> Page:
    """One page from disk. Unreadable files come back with `error` set."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return Page(path=path, error=f"unreadable: {exc}", readable=False)
    return parse(text, path)


def load_all(wiki: Path) -> list[Page]:
    """Every page in a wiki directory, in filename order. `index` and `log`
    are the vault's own bookkeeping and are not pages."""
    if not wiki.is_dir():
        return []
    return [load(p) for p in sorted(wiki.glob("*.md")) if p.name not in SKIP]
