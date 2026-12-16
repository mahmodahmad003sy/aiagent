"""Click discovery for the widget crawler.

Many JavaScript sites open pages from controls that have no URL: cards, "See all" buttons and
pagination that call history.pushState (Next.js, React Router, Vue Router), window.open or set
location.href. A link-following crawler cannot see those pages. Click discovery clicks every such
control on a rendered page and records where the page tries to go. It is not specific to any site.

Safety while clicking (enforced by CrawlRenderer._intercept through the guard):
- from the first click until the page is closed or loaded anew, only GET/HEAD/OPTIONS requests are sent, so neither a click
  nor anything it starts later can submit a form or change data;
- controls that submit, switch a setting or are named after an action ("Delete", "Add to cart") are not clicked at all;
- a full-page navigation is recorded and cancelled, so the browser never leaves the page;
- window.open is recorded and returns null; dialogs are dismissed; downloads are refused.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# A control is clicked again on each page until it gave the same result on this many different pages.
KNOWN_AFTER_PAGES = 3
# Controls that appear only after a click (dropdown menu items) are clicked one level deep.
MAX_NESTING = 2
MAX_NESTED_PER_CONTROL = 40
MAX_CLICKS_PER_PAGE = 500
PAGE_BUDGET_SECONDS = 300
# After a click: wait at least this long, end once the network has been quiet, never longer than the maximum.
MIN_WAIT_SECONDS = 0.5
QUIET_SECONDS = 0.4
MAX_WAIT_SECONDS = 5.0
RESTORE_SECONDS = 5.0

INCOMPLETE_WARNING = (
    'Not every button could be checked on some pages (time or click limit, or the page could not be restored). '
    'Pages that open only from those buttons may be missing.'
)

ACTION_NAMES = [
    # English
    'delete', 'remove', 'remove item', 'log out', 'logout', 'sign out', 'add to cart', 'add to basket', 'add to bag',
    'buy', 'buy now', 'pay', 'pay now', 'order', 'order now', 'place order', 'submit', 'send', 'subscribe', 'unsubscribe',
    'accept', 'accept all', 'accept cookies', 'accept all cookies', 'allow all', 'agree', 'i agree', 'reject all', 'decline',
    # German
    'löschen', 'entfernen', 'abmelden', 'ausloggen', 'in den warenkorb', 'kaufen', 'jetzt kaufen', 'bezahlen', 'bestellen',
    'jetzt bestellen', 'senden', 'absenden', 'abonnieren', 'akzeptieren', 'alle akzeptieren', 'zustimmen', 'alle ablehnen',
    # Russian
    'удалить', 'выйти', 'в корзину', 'добавить в корзину', 'купить', 'оплатить', 'заказать', 'оформить заказ', 'отправить',
    'подписаться', 'отписаться', 'принять', 'принять все', 'согласен', 'отклонить',
    # Serbian
    'obriši', 'ukloni', 'odjavi se', 'dodaj u korpu', 'kupi', 'kupi odmah', 'plati', 'naruči', 'poruči', 'pošalji',
    'pretplati se', 'prihvati', 'prihvati sve', 'prihvatam', 'odbij',
]

INIT_SCRIPT = r"""
(() => {
  if (window.__wcClicks) return;
  const rec = { on: false, urls: [] };
  const note = (url) => {
    if (!rec.on || url === undefined || url === null || url === '') return;
    try { rec.urls.push(new URL(String(url), location.href).href); } catch (e) {}
  };
  for (const name of ['pushState', 'replaceState']) {
    const original = history[name];
    history[name] = function (state, title, url) { note(url); return original.apply(this, arguments); };
  }
  const open = window.open;
  window.open = function (url) {
    if (rec.on) { note(url); return null; }
    return open.apply(this, arguments);
  };

  const ACTIVE = 'button,[role=button],[role=link],[role=tab],[role=menuitem],[role=option],[role=treeitem],[onclick]';
  const CONTROL = ACTIVE + ',[tabindex]:not([tabindex="-1"])';
  // Switches and toggles change a setting of the page; they do not open another one.
  const TOGGLE = '[role=switch],[role=checkbox],[role=radio],[role=slider],[role=spinbutton],[role=textbox],[aria-pressed]';
  // The whole name must be one of these: "Order" alone is an action, "Process orders" may well be a page. This only adds to
  // the request rules, which hold in every language.
  const ACTIONS = new Set(ACTION_NAMES);
  const SKIP = 'input,select,textarea,option,label,video,audio,iframe,script,style,template,noscript,html,body';
  const text = (e) => (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  const action = (e) => [text(e), e.getAttribute('aria-label') || ''].some(
    (name) => ACTIONS.has(name.toLowerCase().replace(/[^\p{L}\p{N} ]+/gu, ' ').replace(/\s+/g, ' ').trim()));
  const pointer = (e) => { try { return getComputedStyle(e).cursor === 'pointer'; } catch (err) { return false; } };

  const candidates = () => {
    const out = [];
    for (const e of document.querySelectorAll('body *')) {
      if (e.matches(SKIP) || e.closest('a[href],[contenteditable="true"]') || e.querySelector('a[href]')) continue;
      if (e instanceof SVGElement && e.ownerSVGElement) continue;
      if (e.disabled || e.getAttribute('aria-disabled') === 'true') continue;
      // A submit button belongs to a form, also when it stands outside of it; forms are never submitted or cleared.
      if (e.form && (e.type === 'submit' || e.type === 'reset')) continue;
      const control = e.matches(CONTROL);
      if (!control && !pointer(e)) continue;
      if (e.closest(TOGGLE) || action(e)) continue;
      // Focus traps of open menus and dialogs: empty, zero-size elements that only catch the Tab key.
      if (!e.matches(ACTIVE) && !pointer(e) && !e.childElementCount && !text(e) && !e.getAttribute('aria-label')) {
        const box = e.getBoundingClientRect();
        if (!box.width || !box.height) continue;
      }
      // cursor:pointer is inherited: only the outermost element of a clickable block counts.
      if (!control && e.parentElement && pointer(e.parentElement)) continue;
      out.push(e);
    }
    return out;
  };
  // A key names a control by what it is and where it sits, not by its CSS classes: CSS-in-JS and
  // animation libraries generate class names that change on every render, which would make the
  // same control look new after going back.
  const where = (e) => {
    const tags = [];
    for (let a = e.parentElement; a && a !== document.body && tags.length < 4; a = a.parentElement) tags.push(a.tagName);
    return tags.join('<');
  };
  // Controls without a name are told apart by the drawing of their icon.
  const icon = (e) => {
    let hash = 0, size = 0;
    for (const p of e.querySelectorAll('path,polygon,polyline,use'))
      for (const c of p.getAttribute('d') || p.getAttribute('points') || p.getAttribute('href') || '') {
        hash = (hash * 31 + c.charCodeAt(0)) | 0; size++;
      }
    return size ? 'icon' + hash : '';
  };
  const keys = (list) => {
    const seen = {};
    return list.map((e) => {
      const sig = [e.tagName, e.getAttribute('role') || '', e.getAttribute('aria-label') || '', text(e) || icon(e), where(e)].join('|');
      seen[sig] = (seen[sig] || 0) + 1;
      return sig + '#' + seen[sig];
    });
  };
  const fire = (e) => {
    try { e.scrollIntoView({ block: 'center' }); } catch (err) {}
    // Real pointer sequence: some components open on mousedown, most act on click.
    for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
      const Event = type.startsWith('pointer') && window.PointerEvent ? PointerEvent : MouseEvent;
      e.dispatchEvent(new Event(type, { bubbles: true, cancelable: true, composed: true, view: window, button: 0 }));
    }
  };
  window.__wcClicks = {
    state: () => ({ href: location.href, keys: keys(candidates()) }),
    start: () => { rec.urls = []; rec.on = true; },
    stop: () => { rec.on = false; return rec.urls.splice(0); },
    recorded: () => rec.urls.length,
    click: (key) => {
      const list = candidates();
      const index = keys(list).indexOf(key);
      if (index < 0) return null;
      // Read the label first: the click may replace the element.
      const label = text(list[index]) || list[index].getAttribute('aria-label') || '';
      fire(list[index]);
      return label;
    },
  };
})();
""".replace('ACTION_NAMES', json.dumps(ACTION_NAMES))


class ClickDiscovery:
    """Shared by all pages of one crawl run; remembers controls that behave the same on every page."""

    def __init__(self, could_be_crawled: Optional[Callable[[str], bool]] = None):
        # Says whether the crawler would follow a URL. Links it never follows (share buttons, social
        # networks) contain the address of the current page and would make every page look different.
        self._could_be_crawled = could_be_crawled or (lambda url: True)
        # path of controls -> {outcome: set of page URLs where the control gave that outcome}
        self._outcomes: dict[tuple[str, ...], dict[tuple, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.pages_clicked = 0
        self.clicks = 0
        self.pages_incomplete = 0
        self.warnings: set[str] = set()

    def _known(self, path: tuple[str, ...]) -> bool:
        """True when the control, and everything it opens, gave the same result on enough pages."""
        if not path[-1].split('|', 2)[2].rsplit('|', 1)[0].strip('|'):
            # No name and no icon: on another page the same key may well be another control.
            return False
        outcomes = self._outcomes.get(path)
        if not outcomes or len(outcomes) != 1:
            return False
        (targets, opened), pages = next(iter(outcomes.items()))
        if len(pages) < KNOWN_AFTER_PAGES:
            return False
        return bool(targets) or len(path) >= MAX_NESTING or all(self._known(path + (key,)) for key in opened)

    def _outcome(self, targets: set[str], opened: list[str]) -> tuple:
        seen = set()
        for target in targets:
            parts = urlsplit(target)
            seen.add(target if self._could_be_crawled(target) else f'{parts.scheme}://{parts.netloc}')
        return tuple(sorted(seen)), tuple(sorted(opened))

    async def discover(
        self,
        page,
        url: str,
        guard: dict,
        inflight: set,
        reload: Callable[[], Awaitable[bool]],
    ) -> dict[str, str]:
        """Click the page's URL-less controls; return {discovered URL: control label}."""
        found: dict[str, str] = {}
        base = await page.evaluate('window.__wcClicks && window.__wcClicks.state()')
        if not base or not base['keys']:
            return found
        self.pages_clicked += 1
        shown = set(base['keys'])
        queue: list[tuple[str, ...]] = [(key,) for key in base['keys'] if not self._known((key,))]
        deadline = time.monotonic() + PAGE_BUDGET_SECONDS
        clicks = 0
        missed: list[str] = []
        dirty = False
        guard['read_only'] = True

        while queue:
            if clicks >= MAX_CLICKS_PER_PAGE or time.monotonic() > deadline:
                missed += [p[-1] for p in queue]
                break
            path = queue.pop(0)
            if dirty:
                shown = await self._restore(page, base, reload)
                guard['read_only'] = True
                if shown is None:
                    missed += [p[-1] for p in [path, *queue]]
                    break
                dirty = False

            # Re-open the menu (or similar) that showed this control, then click the control itself.
            label = None
            for opener in path[:-1]:
                guard['clicking'] = True
                try:
                    if await page.evaluate('k => window.__wcClicks.click(k)', opener) is None:
                        break
                    await self._settle(page, inflight)
                finally:
                    guard['clicking'] = False
            else:
                guard['navigations'].clear()
                await page.evaluate('window.__wcClicks.start()')
                guard['clicking'] = True
                try:
                    label = await page.evaluate('k => window.__wcClicks.click(k)', path[-1])
                    if label is not None:
                        await self._wait(page, guard, inflight, base['href'])
                finally:
                    guard['clicking'] = False
                    recorded = await page.evaluate('window.__wcClicks.stop()')
            clicks += 1
            self.clicks += 1
            if label is None:
                # The control is gone (a carousel moved, content re-ordered). Restore and go on.
                missed.append(path[-1])
                dirty = True
                continue

            state = await page.evaluate('window.__wcClicks.state()')
            targets = set(recorded) | set(guard['navigations'])
            if state['href'] != base['href']:
                targets.add(state['href'])
            targets = {t for t in targets if _is_new_target(t, base['href'])}
            for target in targets:
                found.setdefault(target, label)

            # Compared with the page just before this click, so leftovers of an earlier one are not its result.
            opened = [key for key in state['keys'] if key not in shown][:MAX_NESTED_PER_CONTROL]
            self._outcomes[path][self._outcome(targets, opened)].add(url)
            if not targets and len(path) < MAX_NESTING:
                queue[0:0] = [path + (key,) for key in opened if not self._known(path + (key,))]

            dirty = state['href'] != base['href'] or set(state['keys']) != shown

        if missed:
            self.pages_incomplete += 1
            self.warnings.add(INCOMPLETE_WARNING)
            log.info('Widget crawl click discovery: %d controls on %s were not checked: %s', len(missed), url, missed[:5])
        log.debug('Widget crawl click discovery on %s: %d clicks, %d URLs', url, clicks, len(found))
        return found

    async def _wait(self, page, guard: dict, inflight: set, base_href: str) -> None:
        """Wait until the click has led somewhere, or the requests it started have finished."""
        await self._quiet(page, inflight, lambda: bool(
            guard['navigations'] or page.url != base_href))

    async def _settle(self, page, inflight: set) -> None:
        await self._quiet(page, inflight, None)

    async def _quiet(self, page, inflight: set, arrived) -> None:
        # Requests that were already open (polling, streams, slow fonts) are not the click's work.
        before = set(inflight)
        start = quiet_since = time.monotonic()
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            if arrived and (arrived() or await page.evaluate('window.__wcClicks.recorded()')):
                await asyncio.sleep(0.2)
                return
            if inflight - before:
                quiet_since = now
            if now - start >= MIN_WAIT_SECONDS and now - quiet_since >= QUIET_SECONDS:
                return
            if now - start >= MAX_WAIT_SECONDS:
                return

    async def _restore(self, page, base: dict, reload: Callable[[], Awaitable[bool]]) -> Optional[set[str]]:
        """Bring the page back to the state it had before clicking. Returns the controls now shown, or None."""
        if page.url != base['href']:
            try:
                await page.go_back(wait_until='commit', timeout=RESTORE_SECONDS * 1000)
            except Exception as e:
                log.debug('Widget crawl click discovery: back navigation failed: %s', e)
            shown = await self._shown(page, base, RESTORE_SECONDS)
        else:
            shown = await self._shown(page, base, 0.0)
        if shown is not None and shown != set(base['keys']):
            # A menu, drawer or dialog is probably still open. Escape closes most of them; what stays
            # (a toast, a cookie banner) does not matter as long as every original control is there.
            try:
                await page.keyboard.press('Escape')
                await asyncio.sleep(0.4)
            except Exception:
                pass
            shown = await self._shown(page, base, 1.0)
        if shown is not None:
            return shown
        if not await reload():
            return None
        shown = await self._shown(page, base, RESTORE_SECONDS)
        if shown is None and page.url == base['href']:
            # After a reload, content that changes on every load (random order, rotating items) is accepted:
            # controls are found again by key, and a control that is gone is counted as not checked.
            state = await page.evaluate('window.__wcClicks && window.__wcClicks.state()')
            shown = set(state['keys']) if state else None
        return shown

    async def _shown(self, page, base: dict, seconds: float) -> Optional[set[str]]:
        """Wait until the page has its original address and controls; return all controls shown then."""
        deadline = time.monotonic() + seconds
        wanted = set(base['keys'])
        while True:
            try:
                state = await page.evaluate('window.__wcClicks && window.__wcClicks.state()')
                if state and state['href'] == base['href'] and wanted <= set(state['keys']):
                    return set(state['keys'])
            except Exception:
                pass
            if time.monotonic() > deadline:
                return None
            await asyncio.sleep(0.2)


def _is_new_target(target: str, page_href: str) -> bool:
    parts = urlsplit(target)
    if parts.scheme not in ('http', 'https'):
        return False
    # The same page with another fragment is not a new page.
    return parts._replace(fragment='').geturl() != urlsplit(page_href)._replace(fragment='').geturl()


def new_guard(page) -> dict:
    return {'clicking': False, 'read_only': False, 'navigations': [], 'frame': page.main_frame}


def blocks_request(guard: Optional[dict], request) -> bool:
    """Refuse data changes from the first click on; while a control is clicked, record and cancel top-level navigations."""
    if not guard:
        return False
    if guard['read_only'] and request.method not in ('GET', 'HEAD', 'OPTIONS'):
        return True
    if not guard['clicking']:
        return False
    try:
        top_level = request.is_navigation_request() and request.frame == guard['frame']
    except Exception:
        top_level = False
    if top_level:
        guard['navigations'].append(request.url)
        return True
    return False


async def refuse(route) -> None:
    """Refuse a request named by blocks_request and leave the browser on the page it shows."""
    if route.request.is_navigation_request():
        # An aborted navigation shows the browser's error page; "204 No Content" keeps the current one.
        await route.fulfill(status=204)
    else:
        await route.abort()
