"""Click discovery on a small single-page app served from memory, in a real browser.

Run where a browser is available (PLAYWRIGHT_WS_URL, or a local Chromium), e.g. inside the app container:
    PYTHONPATH=backend python -m unittest test.test_widget_crawl_clicks
"""
import asyncio
import os
import unittest

from open_webui.utils.widget_crawl_clicks import INIT_SCRIPT, ClickDiscovery, blocks_request, new_guard, refuse

SITE = 'https://site.test'

APP = """<!doctype html><html><head><title>App</title><style>.card{cursor:pointer}</style></head><body><div id=root></div>
<script>
const go = (path) => { history.pushState({}, '', path); render(); };
// Like Next.js: the router fetches the next page's data first, then changes the URL.
const later = (path) => setTimeout(() => go(path), 300);
// Like CSS-in-JS libraries, the card gets a new generated class name on every render.
function render() {
  const root = document.getElementById('root');
  root.innerHTML = `
    <h1>Page ${location.pathname}${location.search}</h1>
    <div class="card css-${Math.random().toString(36).slice(2, 8)}" id=card><h3>Project one</h3><p>Read more</p></div>
    <nav><button id=p2>2</button><button id=next aria-label="Go to next page"></button></nav>
    <button id=brochure>Brochure</button>
    <span role=button id=legacy>Old page</span>
    <button id=menu>Languages</button><ul id=menuitems></ul>
    <button id=hidden style="display:none">Hidden</button>
    <button id=off disabled>Disabled</button>
    <button id=post>Notify me</button>
    <form method=post action=/subscribe><input name=email><button>Subscribe</button></form>
    <a href="/anchor"><span class=card>Anchor card</span></a>
    <button id=noop>Nothing</button>
    <button id=share>Share</button>
    <button id=cart>Add to cart!</button>
    <button id=theme role=switch aria-checked=false>Dark mode</button>
    <form id=search></form><button id=find form=search>Find</button>`;
  card.onclick = () => go('/projects/one');
  p2.onclick = () => later('/list?p=2');
  next.onclick = () => later('/list?p=2');
  brochure.onclick = () => window.open('/files/brochure.pdf');
  legacy.onclick = () => { location.href = '/legacy.html'; };
  menu.onclick = () => { fetch('/api/menu-opened', {method: 'POST'}); menuitems.innerHTML = '<div tabindex=0></div><li role=menuitem id=de>Deutsch</li><div tabindex=0></div>'; de.onclick = () => go('/de' + location.pathname); };
  share.onclick = () => window.open('https://share.test/?u=' + encodeURIComponent(location.href));
  hidden.onclick = () => go('/hidden');
  off.onclick = () => go('/disabled');
  cart.onclick = () => fetch('/cart/add?id=1');
  theme.onclick = () => go('/dark');
  find.onclick = () => go('/search');
  post.onclick = () => fetch('/api/notify', {method: 'POST', body: 'x'});
}
window.addEventListener('popstate', render);
render();
</script></body></html>"""


async def _browser(playwright):
    ws = os.environ.get('PLAYWRIGHT_WS_URL')
    return await (playwright.chromium.connect(ws) if ws else playwright.chromium.launch(headless=True))


class ClickDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            from playwright.async_api import async_playwright
            self.playwright = await async_playwright().start()
            self.browser = await _browser(self.playwright)
        except Exception as e:
            self.skipTest(f'No browser available: {e}')
        self.sent: list[tuple[str, str]] = []

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def open(self, path: str):
        context = await self.browser.new_context(accept_downloads=False)
        await context.add_init_script(INIT_SCRIPT)
        page = await context.new_page()
        guard = new_guard(page)
        inflight: set = set()
        page.on('request', lambda r: inflight.add(r))
        page.on('requestfinished', lambda r: inflight.discard(r))
        page.on('requestfailed', lambda r: inflight.discard(r))

        async def serve(route):
            if blocks_request(guard, route.request):
                await refuse(route)
                return
            self.sent.append((route.request.method, route.request.url))
            await route.fulfill(status=200, content_type='text/html', body=APP)

        await page.route('**/*', serve)
        url = SITE + path

        self.reloads = 0

        async def reload():
            self.reloads += 1
            await page.goto(url)
            return True

        await page.goto(url)
        return page, guard, inflight, reload, url

    async def discover(self, clicks: ClickDiscovery, path: str = '/'):
        page, guard, inflight, reload, url = await self.open(path)
        try:
            return await clicks.discover(page, url, guard, inflight, reload)
        finally:
            await page.context.close()

    async def test_finds_pages_opened_without_links(self):
        clicks = ClickDiscovery()
        found = await self.discover(clicks)
        self.assertEqual(set(found), {
            f'{SITE}/projects/one',        # clickable card (cursor:pointer, no role, no onclick attribute)
            f'{SITE}/list?p=2',            # pagination that changes the URL only after a delay
            f'{SITE}/files/brochure.pdf',  # window.open
            f'{SITE}/legacy.html',         # location.href, cancelled and recorded
            f'{SITE}/de/',                 # item of a menu that exists only after the menu is opened
            f'{SITE}/hidden',              # control that is not visible
            'https://share.test/?u=https%3A%2F%2Fsite.test%2F',
        })
        self.assertEqual(found[f'{SITE}/projects/one'], 'Project one Read more')
        self.assertEqual(clicks.pages_incomplete, 0)
        # A cancelled navigation must not cost a reload: the browser stays on the page.
        self.assertEqual(self.reloads, 0)

    async def test_never_submits_data_or_leaves_the_page(self):
        await self.discover(ClickDiscovery())
        methods = {method for method, _ in self.sent}
        self.assertEqual(methods, {'GET'})
        self.assertNotIn(f'{SITE}/legacy.html', [url for _, url in self.sent])
        self.assertNotIn(f'{SITE}/disabled', [url for _, url in self.sent])

    async def test_actions_switches_and_submit_buttons_are_not_clicked(self):
        clicks = ClickDiscovery()
        found = await self.discover(clicks)
        self.assertNotIn(f'{SITE}/cart/add?id=1', [url for _, url in self.sent])
        names = {path[-1].split('|')[3] for path in clicks._outcomes}
        self.assertFalse(names & {'Add to cart!', 'Dark mode', 'Find', 'Subscribe'}, names)
        self.assertFalse({f'{SITE}/dark', f'{SITE}/search'} & set(found))

    async def test_nothing_is_sent_after_the_click_either(self):
        page, guard, inflight, reload, url = await self.open('/')
        # The page sends its own data while it loads; that is an ordinary visit.
        await page.evaluate("fetch('/api/visit', {method: 'POST'}).catch(() => 0)")
        await ClickDiscovery().discover(page, url, guard, inflight, reload)
        await page.evaluate("fetch('/api/late', {method: 'POST'}).catch(() => 0)")
        await page.context.close()
        self.assertEqual([url for method, url in self.sent if method == 'POST'], [f'{SITE}/api/visit'])

    async def test_controls_with_the_same_result_everywhere_are_skipped_later(self):
        clicks = ClickDiscovery(could_be_crawled=lambda url: url.startswith(SITE))
        for path in ('/a', '/b', '/c'):
            await self.discover(clicks, path)
        before = clicks.clicks
        found = await self.discover(clicks, '/d')
        # Only the menu and its item are clicked: the item leads to a different address on every page.
        # The share button differs too (it contains the page address), but the crawler never follows it.
        self.assertEqual(set(found), {f'{SITE}/de/d'})
        self.assertEqual(clicks.clicks - before, 2)

    async def test_an_open_menu_does_not_make_other_controls_look_like_openers(self):
        clicks = ClickDiscovery()
        await self.discover(clicks)
        openers = {path for path, outcomes in clicks._outcomes.items() for _, opened in outcomes if opened}
        self.assertEqual([path[-1].split('|')[3] for path in openers], ['Languages'])
        # The empty elements around the menu items only catch the Tab key and are never clicked.
        self.assertEqual([path[-1].split('|')[3] for path in clicks._outcomes if len(path) == 2], ['Deutsch'])


if __name__ == '__main__':
    unittest.main()
