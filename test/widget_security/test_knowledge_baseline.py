"""Observe discovery, publication and removal using a loopback site and memory-only stores."""

import ast
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer


BACKEND = Path(__file__).resolve().parents[2] / 'backend' / 'open_webui'
sys.path.insert(0, str(BACKEND.parent))
PAGE = 'FIXTURE_PAGE The synthetic workshop opens on Tuesday.'
FILE = 'FIXTURE_FILE The synthetic catalog contains one item.'
RENDERED = 'FIXTURE_RENDER The synthetic application has finished loading.'


def load_source(path, bindings, function=None):
    """Load real functions without initializing the configured application or its database."""
    path = BACKEND / path
    tree = ast.parse(path.read_text(encoding='utf-8'))
    if function:
        tree.body = [node for node in tree.body if getattr(node, 'name', None) == function]
        assert len(tree.body) == 1, function
    else:
        tree.body = [node for node in tree.body if not (
            isinstance(node, ast.ImportFrom) and (node.module or '').startswith('open_webui')
        )]
    exec(compile(tree, str(path), 'exec'), bindings)


class Item(SimpleNamespace):
    def model_copy(self, update):
        return Item(**(vars(self) | update))


class KnowledgeBaseline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []

        async def respond(request):
            self.requests.append((request.method, request.path))
            if request.path == '/':
                return web.Response(text=f'<main>{PAGE}<a href="/catalog.txt">Catalog</a></main>',
                                    content_type='text/html')
            if request.path == '/catalog.txt':
                return web.Response(text=FILE)
            if request.path == '/render':
                return web.Response(text=f'<main id="root"></main><script>document.querySelector("main").textContent="{RENDERED}"</script>',
                                    content_type='text/html')
            raise web.HTTPNotFound()

        site = web.Application()
        site.router.add_route('*', '/{path:.*}', respond)
        server = TestServer(site, host='127.0.0.1')
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.url = str(server.make_url('/'))

        def validate_fixture_url(url):
            if urlsplit(url).netloc != urlsplit(self.url).netloc or urlsplit(url).scheme != 'http':
                raise ValueError('Only the fixture site is allowed')

        self.run = Item(id='fixture-run', widget_id='fixture-widget', progress={}, settings=Item(
            start_url=self.url, extra_urls=[], max_file_size_mb=1, max_total_size_mb=10,
            request_timeout=20, request_delay_ms=0, max_retries=0, follow_sitemap=False,
            respect_robots=False, max_depth=1, max_pages=5, max_concurrency=1, discover_files=True,
            crawl_provider='standard', allowed_file_types=['txt'], render_js='auto',
            same_domain_only=True, include_paths=[], exclude_paths=[],
        ))
        self.items = []

        async def insert_items(run_id, widget_id, rows):
            self.assertEqual((run_id, widget_id), (self.run.id, self.run.widget_id))
            self.items.extend(Item(id=f'item-{i}', **row) for i, row in enumerate(rows))

        self.runs = SimpleNamespace(
            get_run_by_id=AsyncMock(return_value=self.run), update_progress=AsyncMock(return_value=False),
            get_latest_completed_run=AsyncMock(return_value=None), mark_running=AsyncMock(),
            finish_run=AsyncMock(), delete_old_runs=AsyncMock(), update_extend_progress=AsyncMock(return_value=False),
        )
        self.items_db = SimpleNamespace(insert_items=insert_items, clear_extract_status=AsyncMock(),
                                        get_items_by_run_id=AsyncMock(return_value=self.items), set_extract_status=AsyncMock())
        self.ns = ns = {'__name__': __name__, 'ChatWidgetCrawlRuns': self.runs, 'ChatWidgetCrawlItems': self.items_db}
        for module in ('urls', 'discovery', 'next_data', 'fetch', 'render'):
            load_source(f'utils/widget_crawl_{module}.py', ns)
        load_source('utils/widget_crawler.py', ns)
        load_source('utils/widget_knowledge_sync.py', ns)
        ns.update(validate_url=validate_fixture_url, widget_http_session=lambda: aiohttp.ClientSession(trust_env=False),
                  AIOHTTP_CLIENT_SESSION_SSL=True, _playwright_ws_url=AsyncMock(return_value=''),
                  _forwardable_request_headers=lambda headers: {}, _fulfillable_response_headers=dict)

    async def crawl(self):
        async def publish(context, rows, progress):
            await self.items_db.insert_items(self.run.id, self.run.widget_id, rows)
            await self.runs.finish_run(self.run.id, 'completed', progress)

        with patch.dict(sys.modules, {'open_webui.utils.widget_evidence': SimpleNamespace(publish_discovery=publish)}):
            await self.ns['run_crawl'](self.run.id, asyncio.Event())

    async def test_auto_renders_local_shell(self):
        self.run.settings.start_url += 'render'
        await self.crawl()
        self.assertEqual(len(self.items), 1)
        self.assertEqual(self.items[0].content_text, RENDERED)
        self.assertEqual(self.requests.count(('GET', '/render')), 2)
        self.assertEqual(self.runs.finish_run.await_args.args[2]['rendered'], 1)

    async def test_discovery_only_previews_and_probes(self):
        await self.crawl()
        self.assertEqual(self.runs.finish_run.await_args.args[:2], (self.run.id, 'completed'))
        self.assertEqual(self.requests, [('GET', '/'), ('HEAD', '/catalog.txt')])
        page, file = self.items
        self.assertIn(PAGE, page.content_text)
        self.assertTrue(file.selected)
        self.assertIsNone(file.content_text)


if __name__ == '__main__':
    unittest.main()
