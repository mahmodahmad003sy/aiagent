"""Separate the text a website repeats on its pages from the text that belongs to one page.

A menu, a contact bar and a footer stand on every page. Indexed with each page they fill most of a short page's chunk, so
pages look alike to the search and the one that answers a question is not found. The shared text is indexed on its own
instead, once, because the contact data visitors ask for is often only there.

Only a run of lines that starts at the top or ends at the bottom of a page is compared, and only as a whole. Counting single
lines would also take away real content that many pages have in common, such as a technology several projects use.
"""

from __future__ import annotations

from collections import Counter
from typing import Optional

# A run is shared when this many pages, and this part of all pages, have it. The part is low because every language of a
# website has a menu of its own.
MIN_PAGES = 5
MIN_PAGES_SHARE = 0.1
# Shorter runs are more often a fact, such as "In stock" under the last product, than a menu.
MIN_LINES = 3


def _lines(text: str) -> list[str]:
    return [line for raw in text.splitlines() if (line := ' '.join(raw.split()))]


class SharedText:
    """Built from the text of all pages that are going to be indexed, in crawl order."""

    def __init__(self, pages: dict[str, str]):
        self._min_pages = max(MIN_PAGES, round(len(pages) * MIN_PAGES_SHARE))
        lines = {url: _lines(text) for url, text in pages.items()}
        tops = self._shared_lengths(lines)
        bottoms = self._shared_lengths({url: page[::-1] for url, page in lines.items()})

        edges: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        self._bodies: dict[str, list[str]] = {}
        for url, page in lines.items():
            start = tops[url]
            end = max(start, len(page) - bottoms[url])
            edges[url] = tuple(page[:start]), tuple(page[end:])
            self._bodies[url] = page[start:end]

        # One document for each menu and footer that brings something new.
        blocks: list[list[str]] = []
        kept: set[str] = set()
        counts = Counter(edges.values())
        for edge, count in counts.most_common():
            block = list(dict.fromkeys(edge[0] + edge[1]))
            if count < self._min_pages or kept.issuperset(block):
                continue
            kept.update(block)
            blocks.append(block)

        # Each document links to the first page with that menu and footer. The start page comes first and often misses a line
        # or two that other pages have, so the closest document counts, not an equal one.
        self.documents: dict[str, str] = {}
        linked: set[int] = set()
        for url, (top, bottom) in edges.items():
            shown = set(top + bottom)
            if len(linked) == len(blocks) or not shown:
                continue
            closest = max(range(len(blocks)), key=lambda i: len(shown & set(blocks[i])) / len(shown | set(blocks[i])))
            if closest not in linked:
                linked.add(closest)
                self.documents[url] = '\n'.join(blocks[closest])

        # What no such document has stays on the first page that shows it, so no line of the website is lost.
        for url, (top, bottom) in edges.items():
            new_top = [line for line in top if line not in kept]
            new_bottom = [line for line in bottom if line not in kept]
            kept.update(new_top, new_bottom)
            self._bodies[url] = new_top + self._bodies[url] + new_bottom

    def _shared_lengths(self, pages: dict[str, list[str]]) -> dict[str, int]:
        """How many lines from the start of each page are a run that enough other pages start with too."""
        run_ids: dict[tuple[int, str], int] = {}
        counts: Counter[int] = Counter()
        runs: dict[str, list[int]] = {}
        for url, page in pages.items():
            run, runs[url] = 0, []
            for line in page:
                run = run_ids.setdefault((run, line), len(run_ids) + 1)
                runs[url].append(run)
            counts.update(runs[url])
        lengths = {url: sum(counts[run] >= self._min_pages for run in page_runs) for url, page_runs in runs.items()}
        return {url: length if length >= MIN_LINES else 0 for url, length in lengths.items()}

    def body(self, url: str) -> Optional[str]:
        """The page's own text, or None for a page that was not given."""
        body = self._bodies.get(url)
        return None if body is None else '\n'.join(body)
