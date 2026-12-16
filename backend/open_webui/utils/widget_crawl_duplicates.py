"""Find addresses that show the same page, so the widget crawler visits it once.

Many sites add parameters that do not change the page: where the visitor came from, a campaign, a
breadcrumb label. The same parameter name can matter in one part of a site and not in another, so no
list of names is used. The crawler compares pages that share a path and learns, per section of the
site, which parameters never changed the content.

A parameter is ignored only after it made no difference on CONFIRM_PAGES different pages of the
section and a difference on none. One page where it alone changed the content is enough to keep it.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Optional
from urllib.parse import parse_qsl, urlsplit

CONFIRM_PAGES = 5
# One of two copies may lack a block that had not loaded yet, but not most of the page.
MIN_SHARED_LINES = 0.7

Query = dict[str, tuple[str, ...]]


def _split(url: str) -> tuple[str, str, Query]:
    """Return (page address without the query, section of the site, query parameters)."""
    parts = urlsplit(url)
    query: dict[str, list[str]] = defaultdict(list)
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        query[key].append(value)
    page = f'{parts.scheme}://{parts.netloc}{parts.path}'
    return page, page.rsplit('/', 1)[0], {key: tuple(values) for key, values in query.items()}


def _lines(text: str) -> frozenset[str]:
    return frozenset(line for raw in text.splitlines() if (line := ' '.join(raw.split())))


def same_content(a: frozenset[str], b: frozenset[str]) -> bool:
    """True when neither page says something the other lacks, apart from a block missing in one of them."""
    small, large = sorted((a, b), key=len)
    return bool(small) and small <= large and len(small) >= MIN_SHARED_LINES * len(large)


class DuplicatePages:
    """Shared by all pages of one crawl run."""

    def __init__(self):
        # page address -> [(url, query, lines)]
        self._pages: dict[str, list[tuple[str, Query, frozenset[str]]]] = defaultdict(list)
        self._no_effect: dict[tuple[str, str], set[str]] = defaultdict(set)
        self._matters: set[tuple[str, str]] = set()
        self.skipped = 0

    def _ignored(self, section: str, key: str) -> bool:
        return (section, key) not in self._matters and len(self._no_effect.get((section, key), ())) >= CONFIRM_PAGES

    def known(self, url: str) -> bool:
        """True when a page already crawled differs from this address only in parameters without effect."""
        page, section, query = _split(url)
        return any(
            all(self._ignored(section, key) for key in _changed(query, other)) for _, other, _ in self._pages.get(page, ())
        )

    def add(self, url: str, text: str) -> Optional[str]:
        """Remember a crawled page. Returns the address of an earlier page with the same content, if any."""
        page, section, query = _split(url)
        lines = _lines(text)
        duplicate_of = None
        for other_url, other_query, other_lines in self._pages[page]:
            changed = _changed(query, other_query)
            if same_content(lines, other_lines):
                duplicate_of = duplicate_of or other_url
                for key in changed:
                    self._no_effect[section, key].add(page)
            elif len(changed) == 1:
                # With several changed parameters it is unknown which one made the difference.
                self._matters.add((section, next(iter(changed))))
        self._pages[page].append((url, query, lines))
        return duplicate_of


def _changed(a: Query, b: Query) -> set[str]:
    return {key for key in a.keys() | b.keys() if a.get(key) != b.get(key)}
