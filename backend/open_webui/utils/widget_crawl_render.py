"""JavaScript rendering for the widget crawler (React, Vite, Vue and other client-rendered sites).

Pages are fetched with plain HTTP first. App shells and hydration-based pages, including partial server rendering,
are loaded again in headless Chromium. The browser starts on the first page that needs it.
Public JSON download links are collected alongside the rendered DOM.

Every request the browser makes goes through route interception and is fetched by an SSRF-safe
aiohttp session, so the browser can never reach an address the crawler itself may not.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlsplit

import aiohttp
from open_webui.config import PLAYWRIGHT_WS_URL
from open_webui.env import AIOHTTP_CLIENT_SESSION_SSL
from open_webui.retrieval.web.utils import (
    _forwardable_request_headers,
    _fulfillable_response_headers,
    get_ssrf_safe_session,
    validate_url,
)
from open_webui.utils.widget_crawl_fetch import widget_http_session
from open_webui.utils.widget_crawl_clicks import INCOMPLETE_WARNING, INIT_SCRIPT, ClickDiscovery, blocks_request, new_guard, refuse
from open_webui.utils.widget_crawl_discovery import json_links, discovery_html
from open_webui.utils.widget_crawl_urls import MAX_REDIRECTS, MIN_PAGE_TEXT_CHARS, MAX_LINKED_ITEMS, CONTENT_TYPE_TO_FILE_TYPE

log = logging.getLogger(__name__)

RENDER_MODES = ('auto', 'always', 'never')
# Not needed for text, and usually most of a page's bytes.
BLOCKED_RESOURCE_TYPES = {'image', 'media', 'font'}
# JavaScript bundles can be far larger than the HTML page itself.
MAX_RESOURCE_BYTES = 20 * 1024 * 1024
# After the DOM is ready, how long to wait for the app to fetch its data and render.
MAX_SETTLE_MS = 8000
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
# Every page of an app loads the same bundles; keep them for the whole run instead of per page.
CACHED_RESOURCE_TYPES = {'script', 'stylesheet'}
MAX_CACHE_BYTES = 100 * 1024 * 1024
BROWSER_CHANNELS = (None, 'chrome', 'msedge')

UNAVAILABLE_MESSAGE = (
    'JavaScript rendering is not available. Install the browser with "playwright install chromium", '
    'or set PLAYWRIGHT_WS_URL to a Playwright server.'
)

# A mount point such as <div id="root"></div> plus a module script is the shape of a SPA shell.
_APP_ROOT_RE = re.compile(
    r'<div[^>]+id=["\'](?:root|app|__next|__nuxt|svelte|main)["\'][^>]*>\s*</div>',
    re.IGNORECASE,
)
_MODULE_SCRIPT_RE = re.compile(r'<script[^>]+type=["\']module["\']', re.IGNORECASE)
# Controls that may open pages without a URL. Without any script on the page they cannot do that.
_CLICKABLE_RE = re.compile(r'<button\b|\brole=["\'](?:button|link|tab|menuitem)["\']|\bonclick\s*=', re.IGNORECASE)
_SCRIPT_RE = re.compile(r'<script\b|\bonclick\s*=', re.IGNORECASE)


def needs_rendering(mode: str, html: str, text: str, click_discovery: bool = False) -> bool:
    """Decide whether a page fetched over plain HTTP should be loaded again in the browser."""
    if mode == 'never':
        return False
    if mode == 'always':
        return True
    if click_discovery and _CLICKABLE_RE.search(html) and _SCRIPT_RE.search(html):
        return True
    if len(text.strip()) < MIN_PAGE_TEXT_CHARS:
        return True
    # SSR can provide both text and a few anchors while hydration adds document
    # lists or navigation later. Do not use initial text as proof of completeness.
    if re.search(r'__NEXT_DATA__|__next_f|__NUXT_DATA__|data-reactroot', html):
        return True
    if _MODULE_SCRIPT_RE.search(html) and re.search(
        r'id=["\'](?:root|app|__next|__nuxt)["\']', html, re.IGNORECASE
    ):
        return True
    # Extracted hydration data can contain text while the DOM still has no navigation.
    if not re.search(r'<a\b[^>]*\bhref\s*=', html, re.IGNORECASE) and re.search(
        r'__NEXT_DATA__|__next_f|<script[^>]+type=["\']module["\']', html, re.IGNORECASE
    ):
        return True
    # Some shells ship a little static text (a "loading" line, a noscript notice) next to the app.
    return bool(_APP_ROOT_RE.search(html) and _MODULE_SCRIPT_RE.search(html) and len(text.strip()) < 500)


CONNECT_SECONDS = 5
CONNECT_RETRIES = 2


@dataclass
class RenderResult:
    url: str
    status: str  # ok | http_error | timeout | failed | unavailable
    http_status: Optional[int] = None
    html: str = ''
    error: Optional[str] = None
    bytes_downloaded: int = 0


class CrawlRenderer:
    """Lazily started headless browser shared by all pages of one crawl run."""

    def __init__(self, timeout_seconds: int, click_discovery: bool = False, could_be_crawled=None):
        self.clicks = ClickDiscovery(could_be_crawled) if click_discovery else None
        self.timeout_ms = timeout_seconds * 1000
        # A connection that does not open within a few seconds is retried instead of waiting for the whole timeout.
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds, sock_connect=min(CONNECT_SECONDS, timeout_seconds))
        self.available: Optional[bool] = None
        self.error: Optional[str] = None
        self.engine: Optional[str] = None
        self.pages_rendered = 0
        self.discovery_warnings: set[str] = set()
        self.bytes_downloaded = 0
        self._lock = asyncio.Lock()
        self._playwright = None
        self._browser = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._cache: dict[str, tuple[int, dict, bytes]] = {}
        self._cache_bytes = 0

    async def __aenter__(self) -> 'CrawlRenderer':
        return self

    async def __aexit__(self, *exc) -> None:
        for close in (
            lambda: self._browser.close() if self._browser else None,
            lambda: self._playwright.stop() if self._playwright else None,
            lambda: self._session.close() if self._session else None,
        ):
            try:
                awaitable = close()
                if awaitable is not None:
                    await awaitable
            except Exception as e:
                log.debug('Widget crawl renderer cleanup failed: %s', e)

    async def _start(self) -> bool:
        async with self._lock:
            if self.available is not None:
                return self.available
            try:
                from playwright.async_api import async_playwright
            except ImportError:
                return self._unavailable('Playwright is not installed')

            try:
                self._playwright = await async_playwright().start()
            except Exception as e:
                return self._unavailable(f'Playwright failed to start: {e}')

            ws_url = await _playwright_ws_url()
            if ws_url:
                try:
                    self._browser = await self._playwright.chromium.connect(ws_url)
                    self.engine = 'remote'
                except Exception as e:
                    return self._unavailable(f'Could not connect to PLAYWRIGHT_WS_URL: {e}')
            else:
                # Bundled Chromium first; an installed Chrome or Edge works as well.
                last_error = None
                for channel in BROWSER_CHANNELS:
                    try:
                        self._browser = await self._playwright.chromium.launch(headless=True, channel=channel)
                        self.engine = channel or 'chromium'
                        break
                    except Exception as e:
                        last_error = e
                if not self._browser:
                    log.debug('Widget crawl renderer launch failed: %s', last_error)
                    return self._unavailable(UNAVAILABLE_MESSAGE)

            self._session = widget_http_session()
            self.available = True
            log.info('Widget crawl: JavaScript rendering enabled (%s browser)', self.engine)
            return True

    def _unavailable(self, message: str) -> bool:
        self.available = False
        self.error = message
        log.warning('Widget crawl: %s', message)
        return False

    async def render(self, url: str) -> RenderResult:
        if not await self._start():
            return RenderResult(url=url, status='unavailable', error=self.error)

        context = await self._browser.new_context(java_script_enabled=True, service_workers='block', accept_downloads=False)
        # Pages render in parallel, so each counts its own downloads.
        downloaded = [0]
        discovered_links = {}
        failed_resources: list[str] = []
        try:
            if self.clicks:
                await context.add_init_script(INIT_SCRIPT)
            page = await context.new_page()
            guard = new_guard(page)
            # Requests still open; click discovery waits for the app to finish what a click started.
            inflight: set = set()
            # Images, media and fonts are never fetched, so they are not work a click waits for.
            page.on('request', lambda request: request.resource_type in BLOCKED_RESOURCE_TYPES or inflight.add(request))
            page.on('requestfinished', lambda request: inflight.discard(request))
            page.on('requestfailed', lambda request: inflight.discard(request))
            page.on('dialog', lambda dialog: asyncio.ensure_future(dialog.dismiss()))
            def record_failure(request):
                if request.resource_type in {'document', 'script', 'stylesheet', 'fetch', 'xhr'} and len(failed_resources) < 3:
                    address = urlsplit(request.url)._replace(query='', fragment='').geturl()
                    failed_resources.append(address)
            page.on('requestfailed', record_failure)
            await page.route('**/*', lambda route: self._intercept(route, downloaded, discovered_links, guard))
            await page.route_web_socket('**/*', lambda ws_route: ws_route.close())

            try:
                # A slow third-party script can hold DOMContentLoaded past the request
                # timeout even though the document arrived successfully. Keep that
                # document and allow outstanding resource requests to finish or time out.
                response = await page.goto(url, wait_until='commit', timeout=self.timeout_ms)
            except Exception as e:
                if 'Timeout' in type(e).__name__:
                    return RenderResult(
                        url=url, status='timeout',
                        error=f'JavaScript page load timed out after {self.timeout_ms // 1000} seconds.',
                    )
                return RenderResult(url=url, status='failed', error=str(e)[:500])

            if response is None:
                return RenderResult(url=url, status='failed', error='No response')
            if response.status >= 400:
                return RenderResult(url=page.url, status='http_error', http_status=response.status)

            try:
                await page.wait_for_load_state('domcontentloaded', timeout=self.timeout_ms)
            except Exception as e:
                if 'Timeout' not in type(e).__name__:
                    raise
                log.info('Widget crawl: DOM load timed out for %s; checking rendered content', url)

            await self._settle(page)
            # Unknown click-only controls cannot be inferred safely from HTML.
            unresolved = await page.locator('button:not([disabled]), [role="button"], [role="link"]:not(a), [onclick]').evaluate_all(
                "els => els.filter(e => !e.closest('form') && !e.querySelector('a[href]') && !e.hasAttribute('data-href') && !e.hasAttribute('data-url')).length"
            )
            if unresolved and not self.clicks:
                self.discovery_warnings.add('Some pages contain interactive controls without declared URLs. Click-only navigation or downloads may require additional page URLs or a site integration.')
            # The page's own content is taken before any click; clicks only add the URLs they lead to.
            html = await page.content()
            rendered_url = page.url
            if self.clicks:
                async def reload() -> bool:
                    try:
                        await page.goto(rendered_url, wait_until='commit', timeout=self.timeout_ms)
                        # A new document: what it sends while loading is an ordinary page view again.
                        guard['read_only'] = False
                        await page.wait_for_load_state('domcontentloaded', timeout=self.timeout_ms)
                    except Exception as e:
                        log.info('Widget crawl click discovery: reloading %s failed: %s', rendered_url, e)
                        return False
                    await self._settle(page)
                    return True
                try:
                    for link, label in (await self.clicks.discover(page, rendered_url, guard, inflight, reload)).items():
                        if len(discovered_links) >= MAX_LINKED_ITEMS:
                            break
                        discovered_links.setdefault(link, label)
                except Exception as e:
                    self.clicks.pages_incomplete += 1
                    self.clicks.warnings.add(INCOMPLETE_WARNING)
                    log.info('Widget crawl click discovery stopped on %s: %s', rendered_url, e)
                finally:
                    guard['clicking'] = False
                self.discovery_warnings |= self.clicks.warnings
            html += discovery_html(discovered_links)
            self.pages_rendered += 1
            return RenderResult(
                url=rendered_url, status='ok', http_status=response.status, html=html, bytes_downloaded=downloaded[0],
                error=('Page resources failed to load: ' + ', '.join(failed_resources)) if failed_resources else None,
            )
        except Exception as e:
            return RenderResult(url=url, status='failed', error=str(e)[:500])
        finally:
            try:
                await context.close()
            except Exception:
                pass

    async def _settle(self, page) -> None:
        """Give the app time to fetch its data and render, without waiting forever on polling apps."""
        budget = min(self.timeout_ms, MAX_SETTLE_MS)
        try:
            await page.wait_for_load_state('networkidle', timeout=budget)
        except Exception:
            pass
        try:
            await page.wait_for_function(
                'min => !!document.body && document.body.innerText.trim().length >= min',
                arg=MIN_PAGE_TEXT_CHARS,
                timeout=min(budget, 3000),
            )
        except Exception:
            pass

    async def _intercept(self, route, downloaded: list[int], discovered_links: dict | None = None,
                         guard: dict | None = None) -> None:
        request = route.request
        if request.resource_type in BLOCKED_RESOURCE_TYPES or not request.url.startswith(('http://', 'https://')):
            await route.abort()
            return
        if blocks_request(guard, request):
            await refuse(route)
            return

        cacheable = request.method == 'GET' and request.resource_type in CACHED_RESOURCE_TYPES
        cached = self._cache.get(request.url) if cacheable else None
        if cached:
            status, headers, body = cached
            await route.fulfill(status=status, headers=headers, body=body)
            return

        stage = 'request headers'
        try:
            headers = _forwardable_request_headers(await request.all_headers())
            post_data = request.post_data_buffer
            current = request.url
            hop_cookies: list[tuple[str, str]] = []
            for _ in range(MAX_REDIRECTS + 1):
                # The browser would resolve the hostname again after our check, so we fetch it ourselves.
                stage = 'URL validation'
                await asyncio.to_thread(validate_url, current)
                stage = 'resource download'
                # Unstable networks drop some connections; reading requests are tried again.
                for attempt in range(CONNECT_RETRIES + 1):
                    try:
                        response = await self._session.request(
                            request.method,
                            current,
                            headers=headers,
                            data=post_data,
                            allow_redirects=False,
                            timeout=self.timeout,
                            ssl=AIOHTTP_CLIENT_SESSION_SSL,
                        )
                        break
                    except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
                        if request.method not in ('GET', 'HEAD') or attempt == CONNECT_RETRIES:
                            raise
                        await asyncio.sleep(0.5 * (attempt + 1))
                async with response:
                    stage = 'resource body'
                    location = response.headers.get('Location')
                    if response.status in REDIRECT_STATUSES and location:
                        hop_cookies += [('set-cookie', value) for value in response.headers.getall('Set-Cookie', [])]
                        current = urljoin(str(response.url), location)
                        continue

                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        body.extend(chunk)
                        if len(body) > MAX_RESOURCE_BYTES:
                            raise ValueError('Resource too large')
                    if discovered_links is not None and len(discovered_links) < MAX_LINKED_ITEMS and response.status == 200:
                        mime = response.headers.get('Content-Type', '').split(';')[0].lower()
                        disposition = response.headers.get('Content-Disposition', '').lower()
                        if mime in CONTENT_TYPE_TO_FILE_TYPE or disposition.startswith('attachment'):
                            discovered_links[current] = ''
                    if (discovered_links is not None and len(discovered_links) < MAX_LINKED_ITEMS
                            and request.resource_type in {'fetch', 'xhr'} and response.status == 200
                            and 'json' in response.headers.get('Content-Type', '').lower()):
                        for link, title in json_links(bytes(body), current).items():
                            if len(discovered_links) >= MAX_LINKED_ITEMS:
                                break
                            discovered_links[link] = title
                    self.bytes_downloaded += len(body)
                    downloaded[0] += len(body)
                    fulfilled_headers = _fulfillable_response_headers(hop_cookies + list(response.headers.items()))
                    if cacheable and response.status == 200 and self._cache_bytes + len(body) <= MAX_CACHE_BYTES:
                        self._cache[request.url] = (response.status, fulfilled_headers, bytes(body))
                        self._cache_bytes += len(body)
                    stage = 'browser delivery'
                    await route.fulfill(status=response.status, headers=fulfilled_headers, body=bytes(body))
                    return
            raise ValueError('Too many redirects')
        except Exception as e:
            log.debug('Widget crawl renderer blocked or failed %s at %s: %s: %s', urlsplit(request.url)._replace(query='', fragment='').geturl(), stage, type(e).__name__, e)
            try:
                await route.abort()
            except Exception:
                pass


async def _playwright_ws_url() -> str:
    """The admin-saved Web Loader value wins over the environment, as for web search."""
    try:
        from open_webui.retrieval.utils import get_loader_config

        value = (await get_loader_config()).get('playwright_ws_url')
        if value:
            return value
    except Exception as e:
        log.debug('Widget crawl renderer could not read loader config: %s', e)
    return PLAYWRIGHT_WS_URL or ''
