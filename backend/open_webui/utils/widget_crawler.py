"""Crawl job for chat widget website knowledge. Discovers pages, files and resources. Never embeds."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from open_webui.utils.widget_crawl_next_data import extract_metasolutions_page
from open_webui.utils.widget_crawl_discovery import html_data_links
from open_webui.models.chat_widget_crawl import ChatWidgetCrawlItems, ChatWidgetCrawlRuns, ChatWidgetCrawlSettings
from open_webui.utils.widget_crawl_fetch import CrawlFetcher, FetchResult
from open_webui.utils.widget_crawl_vip import fetch_vip
from open_webui.utils.widget_crawl_render import CrawlRenderer, needs_rendering
from open_webui.utils.widget_crawl_urls import (
    HTML_CONTENT_TYPES,
    CONTENT_TYPE_TO_FILE_TYPE,
    KEEP_RUNS_PER_WIDGET,
    MAX_CONTEXT_CHARS,
    MAX_ERROR_ITEMS,
    MAX_LINK_TEXT_CHARS,
    MAX_LINKED_ITEMS,
    MAX_PAGE_BYTES,
    MAX_PAGE_TEXT_CHARS,
    MIN_PAGE_TEXT_CHARS,
    MAX_SITEMAP_BYTES,
    MAX_SITEMAP_URLS,
    MAX_SITEMAPS,
    MAX_TITLE_CHARS,
    CrawlCancelled,
    classify_content_type,
    classify_url,
    is_same_site,
    normalize_url,
    path_allowed,
    resolve_href,
    url_file_name,
)

log = logging.getLogger(__name__)

REMOVED_TAGS = ['script', 'style', 'noscript', 'template', 'svg', 'iframe', 'nav', 'header', 'footer', 'form', 'aside']


@dataclass
class ParsedLink:
    url: str
    text: str
    context: str
    download: bool = False


@dataclass
class ParsedPage:
    title: str
    canonical: Optional[str]
    links: list[ParsedLink]
    text: str


def _clean(value: str) -> str:
    return ' '.join((value or '').split())


def parse_html_page(html: str, page_url: str) -> ParsedPage:
    soup = BeautifulSoup(html, 'lxml')
    embedded = extract_metasolutions_page(html, page_url)

    base_tag = soup.find('base', href=True)
    base_url = urljoin(page_url, base_tag['href']) if base_tag else page_url

    title = _clean(soup.title.string) if soup.title and soup.title.string else ''
    if not title:
        og_title = soup.find('meta', attrs={'property': 'og:title'})
        if og_title and og_title.get('content'):
            title = _clean(og_title['content'])
    if not title:
        h1 = soup.find('h1')
        if h1:
            title = _clean(h1.get_text(' ', strip=True))
    title = title[:MAX_TITLE_CHARS]

    canonical = None
    for link_tag in soup.find_all('link', href=True):
        rel = link_tag.get('rel') or []
        if isinstance(rel, str):
            rel = rel.split()
        if 'canonical' in [value.lower() for value in rel]:
            canonical = resolve_href(page_url, link_tag['href'])
            break

    links: list[ParsedLink] = []
    seen_on_page: set[str] = set()
    for anchor in soup.select('a[href], area[href], [data-href], [data-url], [data-download-url], [data-file-url], link[rel=alternate][href], link[rel=attachment][href], iframe[src], embed[src], object[data]'):
        href = anchor.get('href') or anchor.get('data-href') or anchor.get('data-url') or anchor.get('data-download-url') or anchor.get('data-file-url') or anchor.get('src') or anchor.get('data')
        url = resolve_href(base_url, href)
        if not url or url in seen_on_page:
            continue
        seen_on_page.add(url)
        text = _clean(anchor.get_text(' ', strip=True))[:MAX_LINK_TEXT_CHARS]
        parent = anchor.find_parent(['p', 'li', 'td', 'dd', 'figcaption', 'div'])
        context = _clean(parent.get_text(' ', strip=True))[:MAX_CONTEXT_CHARS] if parent else ''
        links.append(ParsedLink(url=url, text=text, context=context,
                                download=anchor.has_attr('download') or anchor.has_attr('data-download-url') or anchor.has_attr('data-file-url') or anchor.get('type', '').lower() in CONTENT_TYPE_TO_FILE_TYPE))

    for url, label in html_data_links(soup, base_url).items():
        if url not in seen_on_page:
            seen_on_page.add(url)
            links.append(ParsedLink(url=url, text=label, context=''))

    for tag in soup(REMOVED_TAGS):
        tag.decompose()
    root = soup.find('main') or soup.find('article') or soup.body or soup
    lines = [_clean(line) for line in root.get_text('\n').splitlines()]
    text = '\n'.join(line for line in lines if line)[:MAX_PAGE_TEXT_CHARS]

    if embedded and len(text.strip()) < MIN_PAGE_TEXT_CHARS:
        text = embedded['content_text'][:MAX_PAGE_TEXT_CHARS]
        title = (embedded['title'] or title)[:MAX_TITLE_CHARS]
    if embedded:
        # Preserve embedded links even when the page already has readable text.
        content = BeautifulSoup(embedded['content_html'], 'lxml')
        for anchor in content.find_all('a', href=True):
            url = resolve_href(base_url, anchor['href'])
            if url and url not in seen_on_page:
                seen_on_page.add(url)
                links.append(ParsedLink(url=url,
                    text=_clean(anchor.get_text(' ', strip=True))[:MAX_LINK_TEXT_CHARS],
                    context=_clean(anchor.parent.get_text(' ', strip=True))[:MAX_CONTEXT_CHARS]))

    return ParsedPage(title=title, canonical=canonical, links=links, text=text)


def decode_html(body: bytes, content_type: str) -> str:
    charset = 'utf-8'
    for part in (content_type or '').split(';')[1:]:
        key, _, value = part.strip().partition('=')
        if key.lower() == 'charset' and value:
            charset = value.strip('"\' ').lower()
    try:
        return body.decode(charset, errors='replace')
    except LookupError:
        return body.decode('utf-8', errors='replace')


def new_item(
    kind: str,
    url: str,
    *,
    title: Optional[str] = None,
    name: Optional[str] = None,
    file_type: Optional[str] = None,
    size: Optional[int] = None,
    depth: int = 0,
    found_on: Optional[str] = None,
    found_on_title: Optional[str] = None,
    link_text: Optional[str] = None,
    context: Optional[str] = None,
    status: str = 'ok',
    http_status: Optional[int] = None,
    content_text: Optional[str] = None,
) -> dict:
    return {
        'kind': kind,
        'url': url,
        'title': title,
        'name': name,
        'file_type': file_type or None,
        'size': size,
        'depth': depth,
        'found_on': found_on,
        'found_on_title': found_on_title,
        'link_text': link_text or None,
        'context': context or None,
        'status': status,
        'http_status': http_status,
        'selected': False,
        'content_text': content_text,
        'extract_status': None,
        'extract_error': None,
    }


def is_selectable(item: dict) -> bool:
    return (item['kind'] == 'page' and item['status'] == 'ok') or (
        item['kind'] == 'file' and item['status'] == 'supported'
    )


class WidgetCrawler:
    def __init__(self, run_id: str, settings: ChatWidgetCrawlSettings, cancel_event: asyncio.Event):
        self.run_id = run_id
        self.settings = settings
        self.cancel_event = cancel_event
        self.start_url = settings.start_url
        self.extra_urls = set(settings.extra_urls) - {self.start_url}
        self.max_total_bytes = settings.max_total_size_mb * 1024 * 1024
        self.max_file_bytes = settings.max_file_size_mb * 1024 * 1024
        self.items: dict[str, dict] = {}
        self.seen: set[str] = set()
        self.files_to_probe: list[str] = []
        self.pages_attempted = 0
        self.linked_count = 0
        self.error_count = 0
        self.bytes_downloaded = 0
        self.limit_reached: Optional[str] = None
        self.phase = 'starting'
        self.queued = 0
        self.fetcher: Optional[CrawlFetcher] = None
        self.renderer: Optional[CrawlRenderer] = None

    @property
    def progress(self) -> dict:
        counts = {'page': 0, 'file': 0, 'resource': 0, 'error': 0}
        for item in self.items.values():
            counts[item['kind']] += 1
        return {
            'phase': self.phase,
            'pages': counts['page'],
            'files': counts['file'],
            'resources': counts['resource'],
            'errors': counts['error'],
            'pages_attempted': self.pages_attempted,
            'queued': self.queued,
            'bytes_downloaded': self.bytes_downloaded,
            'limit_reached': self.limit_reached,
            'rendered': self.renderer.pages_rendered if self.renderer else 0,
            'render_error': self.renderer.error if self.renderer else None,
            'discovery_warnings': sorted(getattr(self.renderer, 'discovery_warnings', set())),
        }

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise CrawlCancelled()

    async def save_progress(self) -> None:
        if await ChatWidgetCrawlRuns.update_progress(self.run_id, self.progress):
            self.cancel_event.set()
        self.check_cancel()

    def set_limit(self, name: str) -> None:
        if self.limit_reached is None:
            self.limit_reached = name

    async def crawl(self) -> None:
        async with (
            CrawlFetcher(self.settings.request_timeout, self.settings.request_delay_ms, self.settings.max_retries) as fetcher,
            CrawlRenderer(self.settings.request_timeout) as renderer,
        ):
            self.fetcher = fetcher
            self.renderer = renderer

            sitemap_entries: list[tuple[str, str]] = []
            if self.settings.follow_sitemap and self.settings.max_depth >= 1:
                self.phase = 'sitemap'
                await self.save_progress()
                sitemap_entries = await self.discover_sitemap_urls()

            self.phase = 'pages'
            self.seen.add(self.start_url)
            level: list[tuple[str, Optional[str], Optional[str]]] = [(self.start_url, None, None)]
            # Explicit external pages are visited once; their links do not broaden the crawl.
            for extra_url in self.settings.extra_urls:
                if extra_url not in self.seen:
                    self.seen.add(extra_url)
                    level.append((extra_url, None, None))
            depth = 0
            while level and depth <= self.settings.max_depth:
                self.check_cancel()
                self.queued = len(level)
                await self.save_progress()

                semaphore = asyncio.Semaphore(1 if self.settings.crawl_provider == 'vip' else self.settings.max_concurrency)

                async def crawl_entry(entry, entry_depth=depth):
                    async with semaphore:
                        links, _ = await self.crawl_page(entry, entry_depth)
                        return links

                next_level = []
                for links in await asyncio.gather(*(crawl_entry(entry) for entry in level)):
                    next_level.extend(links)

                if depth == 0:
                    for sitemap_url, page_url in sitemap_entries:
                        candidate = self.handle_link(page_url, 1, sitemap_url, 'Sitemap', '', '')
                        if candidate:
                            next_level.append(candidate)

                level = next_level
                depth += 1

            self.queued = 0
            if self.settings.discover_files and self.files_to_probe:
                self.phase = 'files'
                await self.save_progress()
                await self.probe_files()

            self.phase = 'saving'
            await self.save_progress()

    async def discover_sitemap_urls(self) -> list[tuple[str, str]]:
        from open_webui.utils.widget_security.budgets import parse_in_job

        parts = urlsplit(self.start_url)
        origin = f'{parts.scheme}://{parts.netloc}'
        queue = [f'{origin}/sitemap.xml']
        robots = await self.fetcher.get_robots(origin)
        if robots:
            for sitemap in robots.site_maps() or []:
                normalized = normalize_url(sitemap)
                if normalized and normalized not in queue:
                    queue.append(normalized)

        entries: list[tuple[str, str]] = []
        visited: set[str] = set()
        while queue and len(visited) < MAX_SITEMAPS and len(entries) < MAX_SITEMAP_URLS:
            self.check_cancel()
            sitemap_url = queue.pop(0)
            if sitemap_url in visited:
                continue
            visited.add(sitemap_url)

            result = await self.fetcher.fetch(sitemap_url, max_bytes=MAX_SITEMAP_BYTES)
            self.bytes_downloaded += len(result.body)
            if result.status != 'ok':
                continue

            soup = await parse_in_job(BeautifulSoup, result.body, 'xml')
            for sitemap_tag in soup.find_all('sitemap'):
                loc = sitemap_tag.find('loc')
                normalized = normalize_url(loc.get_text(strip=True)) if loc else None
                if normalized and normalized not in visited:
                    queue.append(normalized)
            for url_tag in soup.find_all('url'):
                loc = url_tag.find('loc')
                normalized = normalize_url(loc.get_text(strip=True)) if loc else None
                if normalized:
                    entries.append((sitemap_url, normalized))
                if len(entries) >= MAX_SITEMAP_URLS:
                    break
        return entries

    def handle_link(
        self,
        url: str,
        depth: int,
        found_on: str,
        found_on_title: str,
        link_text: str,
        context: str,
        download: bool = False,
    ) -> Optional[tuple[str, str, str]]:
        """Record a discovered link. Returns a page entry to crawl next, or None."""
        if url in self.seen:
            return None

        kind, type_value = classify_url(url, self.settings.allowed_file_types)
        if kind == 'page' and download:
            if self.settings.discover_files:
                self.seen.add(url)
                self.add_linked_item('resource', 'Other', url, depth, found_on, found_on_title, link_text, context)
                if url in self.items:
                    self.files_to_probe.append(url)
            return None
        if kind == 'page':
            if depth > self.settings.max_depth:
                return None
            if self.settings.same_domain_only and not is_same_site(url, self.start_url):
                return None
            if not path_allowed(url, self.settings.include_paths, self.settings.exclude_paths):
                return None
            self.seen.add(url)
            return (url, found_on, found_on_title)

        if not self.settings.discover_files:
            return None
        self.seen.add(url)
        self.add_linked_item(kind, type_value, url, depth, found_on, found_on_title, link_text, context)
        if kind == 'file' and url in self.items:
            self.files_to_probe.append(url)
        return None

    def add_linked_item(
        self,
        kind: str,
        type_value: str,
        url: str,
        depth: int,
        found_on: Optional[str],
        found_on_title: Optional[str],
        link_text: str,
        context: str,
        size: Optional[int] = None,
    ) -> None:
        if not self.settings.discover_files:
            return
        if self.linked_count >= MAX_LINKED_ITEMS:
            self.set_limit('max_linked_items')
            return
        self.linked_count += 1

        status = 'ok'
        if kind == 'file':
            status = 'too_large' if size is not None and size > self.max_file_bytes else 'supported'

        self.items[url] = new_item(
            kind,
            url,
            name=url_file_name(url),
            file_type=type_value,
            size=size,
            depth=depth,
            found_on=found_on,
            found_on_title=found_on_title,
            link_text=link_text,
            context=context,
            status=status,
        )

    def add_error(
        self,
        url: str,
        status: str,
        http_status: Optional[int],
        depth: int,
        found_on: Optional[str],
        found_on_title: Optional[str],
        detail: Optional[str] = None,
    ) -> None:
        log.warning('Widget crawl %s: %s failed (%s, HTTP %s): %s',
                    self.run_id, url, status, http_status, detail or status)
        if self.error_count >= MAX_ERROR_ITEMS:
            return
        self.error_count += 1
        self.items[url] = new_item(
            'error',
            url,
            name=url_file_name(url),
            depth=depth,
            found_on=found_on,
            found_on_title=found_on_title,
            status=status,
            http_status=http_status,
            context=detail,
        )

    async def crawl_page(self, entry: tuple[str, Optional[str], Optional[str]], depth: int) -> tuple[list, bool]:
        from open_webui.utils.widget_security.budgets import parse_in_job

        """Crawl one page. Returns (next page entries, whether an HTTP request was made)."""
        url, found_on, found_on_title = entry
        self.check_cancel()

        if self.pages_attempted >= self.settings.max_pages:
            self.set_limit('max_pages')
            return [], False
        if self.bytes_downloaded >= self.max_total_bytes:
            self.set_limit('max_total_size')
            return [], False

        self.pages_attempted += 1
        if self.pages_attempted % 10 == 0:
            await self.save_progress()

        if self.settings.respect_robots and not await self.fetcher.robots_allows(url):
            self.add_error(url, 'robots_disallowed', None, depth, found_on, found_on_title)
            return [], False

        result, already_rendered = await self.fetch_page(url)
        self.bytes_downloaded += len(result.body)
        if result.status == 'too_large':
            kind, type_value = classify_content_type(result.content_type, result.url,
                self.settings.allowed_file_types, content_disposition=getattr(result, 'content_disposition', ''))
            if kind != 'page':
                self.add_linked_item(kind, type_value, result.url, depth, found_on, found_on_title, '', '', size=result.content_length)
                return [], True
        if result.status != 'ok':
            self.add_error(url, result.status, result.http_status, depth, found_on, found_on_title, result.error)
            return [], True

        final_url = result.url
        if final_url != url:
            if final_url in self.seen:
                return [], True
            if self.settings.same_domain_only and not is_same_site(final_url, url if url in self.extra_urls else self.start_url):
                destination = urlsplit(final_url)
                detail = (
                    f'The website redirected to {destination._replace(query="", fragment="").geturl()}. '
                    'This is outside the configured website domain.'
                )
                if destination.hostname == 'validate.perfdrive.com':
                    detail += ' Radware bot protection is requesting verification. The website owner must allow crawler access.'
                self.add_error(
                    url, 'redirect_off_site', result.http_status, depth, found_on, found_on_title,
                    detail,
                )
                return [], True
            self.seen.add(final_url)

        kind, type_value = classify_content_type(
            result.content_type, final_url, self.settings.allowed_file_types, result.body[:1024],
            getattr(result, 'content_disposition', '')
        )
        if kind != 'page':
            self.add_linked_item(
                kind, type_value, final_url, depth, found_on, found_on_title, '', '', size=result.content_length
            )
            return [], True

        html = decode_html(result.body, result.content_type)
        page = await parse_in_job(parse_html_page, html, final_url)
        if not already_rendered and self.settings.crawl_provider != 'vip':
            page = await self.render_if_needed(html, page, final_url)

        if page.canonical and page.canonical != final_url and is_same_site(page.canonical, final_url):
            if page.canonical in self.seen:
                return [], True
            self.seen.add(page.canonical)
            final_url = page.canonical

        title = page.title or final_url
        if not page.text.strip():
            detail = 'No readable text was extracted after processing the page.'
            if self.settings.render_js == 'never':
                detail += ' Enable JavaScript rendering for sites that require it.'
            elif self.renderer and self.renderer.error:
                detail += f' JavaScript rendering: {self.renderer.error}'
            self.add_error(final_url, 'no_text', result.http_status, depth, found_on, found_on_title, detail)
            if url in self.extra_urls:
                return [], True
            return [candidate for link in page.links if (candidate := self.handle_link(
                link.url, depth + 1, final_url, title, link.text, link.context, getattr(link, 'download', False)
            ))], True
        self.items[final_url] = new_item(
            'page',
            final_url,
            title=title,
            size=len(result.body),
            depth=depth,
            found_on=found_on,
            found_on_title=found_on_title,
            status='ok',
            http_status=result.http_status,
            content_text=page.text,
        )

        if url in self.extra_urls:
            return [], True
        candidates = []
        for link in page.links:
            candidate = self.handle_link(link.url, depth + 1, final_url, title, link.text, link.context, getattr(link, 'download', False))
            if candidate:
                candidates.append(candidate)
        return candidates, True

    async def fetch_page(self, url: str) -> tuple[FetchResult, bool]:
        if self.settings.crawl_provider == 'vip':
            await self.fetcher._pace()
            return await fetch_vip(url, self.settings.vip_wait_selector, MAX_PAGE_BYTES, self.check_cancel), True
        if self.settings.render_js != 'always':
            result = await self.fetcher.fetch(url, max_bytes=MAX_PAGE_BYTES)
            # Auto rendering must remain reachable when the preliminary HTTP request fails.
            if self.settings.render_js == 'never' or result.status not in {'timeout', 'connection_error'}:
                return result, False
        self.check_cancel()
        await self.fetcher._pace()
        rendered = await self.renderer.render(url)
        self.bytes_downloaded += rendered.bytes_downloaded
        body = rendered.html.encode('utf-8')
        if len(body) > MAX_PAGE_BYTES:
            return FetchResult(url=rendered.url, status='too_large'), True
        return FetchResult(url=rendered.url, status=rendered.status,
                           http_status=rendered.http_status, content_type='text/html; charset=utf-8',
                           body=body, content_length=len(body), error=rendered.error), True

    async def render_if_needed(self, html: str, page: ParsedPage, url: str) -> ParsedPage:
        from open_webui.utils.widget_security.budgets import parse_in_job

        """Load client-rendered pages (React, Vite, Vue...) in a browser; keep the plain HTML result otherwise."""
        if not needs_rendering(self.settings.render_js, html, page.text):
            return page

        rendered = await self.renderer.render(url)
        self.bytes_downloaded += rendered.bytes_downloaded
        if rendered.status != 'ok':
            self.renderer.error = rendered.error or f'JavaScript rendering failed ({rendered.status})'
            if rendered.status != 'unavailable':
                log.info(
                    'Widget crawl %s: rendering %s failed (%s) %s',
                    self.run_id,
                    url,
                    rendered.status,
                    rendered.error or '',
                )
            # The shell's canonical is the same for every route (see below), so it is not this page's.
            return ParsedPage(title=page.title, canonical=None, links=page.links, text=page.text)

        rendered_page = await parse_in_job(parse_html_page, rendered.html, url)
        if not rendered_page.text.strip() and rendered.error:
            self.renderer.error = rendered.error
        log.debug(
            'Widget crawl %s: rendered %s (%d -> %d chars)', self.run_id, url, len(page.text), len(rendered_page.text)
        )

        # A SPA serves the same index.html for every route, often with one fixed canonical URL. If the
        # app did not change it, it is not this page's canonical and would merge every page into one.
        canonical = rendered_page.canonical
        if canonical and canonical == page.canonical:
            canonical = None

        links = list(rendered_page.links)
        known = {link.url for link in links}
        links.extend(link for link in page.links if link.url not in known)
        return ParsedPage(
            title=rendered_page.title or page.title,
            canonical=canonical,
            links=links,
            text=rendered_page.text if len(rendered_page.text) >= len(page.text) else page.text,
        )

    async def probe_files(self) -> None:
        semaphore = asyncio.Semaphore(1 if self.settings.crawl_provider == 'vip' else self.settings.max_concurrency)

        async def probe(url: str) -> None:
            async with semaphore:
                self.check_cancel()
                await self.probe_file(url)

        await asyncio.gather(*(probe(url) for url in self.files_to_probe))

    async def probe_file(self, url: str) -> None:
        item = self.items[url]
        if self.settings.respect_robots and not await self.fetcher.robots_allows(url):
            item['status'] = 'robots_disallowed'
            return

        result = await self.fetcher.fetch(url, method='HEAD')
        if result.status == 'http_error' and result.http_status in (403, 405, 501):
            result = await self.fetcher.fetch(url, method='GET', read_body=False)

        if result.status != 'ok':
            item['kind'] = 'error'
            item['context'] = result.error
            log.warning('Widget crawl %s: file %s failed (%s, HTTP %s): %s',
                        self.run_id, url, result.status, result.http_status, result.error or result.status)
            item['status'] = result.status
            item['http_status'] = result.http_status
            return

        base_content_type = result.content_type.split(';')[0].strip().lower()
        if base_content_type in HTML_CONTENT_TYPES:
            item['status'] = 'not_a_file'
            return

        kind, file_type = classify_content_type(result.content_type, result.url,
            self.settings.allowed_file_types, content_disposition=getattr(result, 'content_disposition', ''))
        if kind != 'page':
            item['kind'] = kind
            item['file_type'] = file_type
            item['status'] = 'supported' if kind == 'file' else 'ok'
        item['size'] = result.content_length
        if result.content_length is not None and result.content_length > self.max_file_bytes:
            item['status'] = 'too_large'

    def build_items(self, previous_selection: dict[tuple[str, str], bool]) -> list[dict]:
        from open_webui.utils.widget_security.delivery import text_is_approved
        from urllib.parse import parse_qsl, urlsplit

        items = []
        for original in self.items.values():
            item = dict(original)
            held = False
            for key, limit in (('url', 2048), ('found_on', 2048), ('title', 512), ('name', 512),
                               ('found_on_title', 512), ('link_text', 1000), ('context', 2000),
                               ('content_text', 60 * 1024)):
                value = item.get(key)
                if not value:
                    continue
                private_url = key in {'url', 'found_on'} and any(
                    field.lower() in {'token', 'access_token', 'api_key', 'password', 'signature'}
                    for field, _ in parse_qsl(urlsplit(value).query)
                )
                if private_url or not text_is_approved(value) or len(value.encode('utf-8')) > limit:
                    item[key] = '' if key == 'url' else None
                    held = True
            if held:
                item.update(status='held', selected=False, content_text=None, extract_status='quarantined',
                            extract_error='Discovery preview was withheld')
                items.append(item)
                continue
            item['selected'] = is_selectable(item) and previous_selection.get((item['kind'], item['url']), True)
            items.append(item)
        return items


async def run_crawl(run_id: str, cancel_event: asyncio.Event) -> None:
    from fastapi import HTTPException
    from open_webui.utils.widget_evidence import publish_discovery
    from open_webui.utils.widget_security.connections import effect_context

    run = await ChatWidgetCrawlRuns.get_run_by_id(run_id)
    if not run:
        return

    crawler = WidgetCrawler(run.id, run.settings, cancel_event)
    try:
        await ChatWidgetCrawlRuns.mark_running(run.id)
        await crawler.crawl()

        previous_run = await ChatWidgetCrawlRuns.get_latest_completed_run(run.widget_id, exclude_run_id=run.id)
        previous_selection = await ChatWidgetCrawlItems.get_selection_map(previous_run.id) if previous_run else {}
        crawler.check_cancel()
        crawler.phase = 'done'
        await publish_discovery(effect_context.get(), crawler.build_items(previous_selection), crawler.progress)
        await ChatWidgetCrawlRuns.delete_old_runs(run.widget_id, KEEP_RUNS_PER_WIDGET)
    except CrawlCancelled:
        await ChatWidgetCrawlRuns.finish_run(run.id, 'cancelled', crawler.progress)
    except HTTPException as error:
        await ChatWidgetCrawlRuns.finish_run(run.id, 'cancelled' if error.status_code == 409 else 'failed',
                                            crawler.progress, error='Widget crawl publication was withheld')
    except Exception as e:
        log.exception('Widget crawl %s failed', run.id)
        await ChatWidgetCrawlRuns.finish_run(run.id, 'failed', crawler.progress, error=(str(e) or 'Crawl failed')[:1000])
