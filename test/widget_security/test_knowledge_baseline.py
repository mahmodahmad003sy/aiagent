"""Observe discovery, publication and removal using a loopback site and memory-only stores."""

import ast
import asyncio
import sys
import unittest
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer


BACKEND = Path(__file__).resolve().parents[2] / 'backend' / 'open_webui'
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

    async def test_auto_renders_local_shell(self):
        self.run.settings.start_url += 'render'
        await self.ns['run_crawl'](self.run.id, asyncio.Event())
        self.assertEqual(len(self.items), 1)
        self.assertEqual(self.items[0].content_text, RENDERED)
        self.assertEqual(self.requests.count(('GET', '/render')), 2)
        self.assertEqual(self.runs.finish_run.await_args.args[2]['rendered'], 1)

    async def test_discover_then_extend_then_exclude(self):
        # Discovery may write review text and probe file metadata. It has no upload or index adapter.
        await self.ns['run_crawl'](self.run.id, asyncio.Event())
        self.assertEqual(self.runs.finish_run.await_args.args[:2], (self.run.id, 'completed'))
        self.assertEqual(self.requests, [('GET', '/'), ('HEAD', '/catalog.txt')])
        page, file = self.items
        self.assertIn(PAGE, page.content_text)
        self.assertTrue(file.selected)
        self.assertIsNone(file.content_text)

        docs = {}
        vector_items = {}
        manifest = {}
        embeddings = AsyncMock(side_effect=lambda texts, **kwargs: [[1.0] for _ in texts])
        owner = Item(id='fixture-owner')
        collection = 'fixture-knowledge'
        widget = Item(id=self.run.widget_id, knowledge_id=collection)

        def insert(collection_name, items):
            self.assertEqual(collection_name, collection)
            for item in items:
                vector_items[item['metadata']['file_id']] = item['text']

        async def delete(collection_name, filter):
            self.assertEqual(collection_name, collection)
            vector_items.pop(filter['file_id'])

        def upsert(widget_id, kind, url, file_id, content_hash):
            self.assertEqual(widget_id, widget.id)
            key = (kind, url)
            manifest[key] = Item(id=key, kind=kind, url=url, file_id=file_id, content_hash=content_hash)

        # Keep the loader and storage adapter in memory. Pass its extracted text through the
        # branch's actual embedding dispatcher and vector writer with a deterministic embedding.
        ns = self.ns
        def search(collection_name, vectors, limit):
            self.assertEqual((collection_name, vectors), (collection, [[1.0]]))
            matching_ids = list(vector_items)[:limit]
            return Item(ids=[matching_ids], metadatas=[[{'file_id': fid} for fid in matching_ids]],
                        documents=[[vector_items[fid] for fid in matching_ids]])

        vector_db = SimpleNamespace(has_collection=lambda **kw: bool(vector_items), insert=insert, search=search)
        ns.update(Request=object, Document=Item, UserModel=Item, uuid=uuid, sanitize_text_for_db=str,
                  get_vector_db_client=lambda: vector_db,
                  get_embedding_function=lambda *args, **kw: embeddings, RAG_EMBEDDING_TIMEOUT=10,
                  RAG_EMBEDDING_CONTENT_PREFIX='fixture')
        load_source('routers/retrieval.py', ns, 'save_docs_to_vector_db')
        load_source('retrieval/utils.py', ns, 'query_doc')

        def retrieve():
            return ns['query_doc'](collection, [1.0], k=4, user=owner).documents[0]
        config = {'rag.embedding_engine': 'openai', 'rag.embedding_model': 'fixture',
                  'rag.openai.api_base_url': '', 'rag.openai.api_key': '', 'rag.embedding_batch_size': 1,
                  'rag.enable_async_embedding': False, 'rag.embedding_concurrent_requests': 1}
        request = Item(app=Item(state=Item(ef=None, main_loop=asyncio.get_running_loop())))
        next_id = 0

        async def upload(request, file, metadata, process, process_in_background, user):
            nonlocal next_id
            self.assertEqual((user, metadata['widget_id'], metadata['knowledge_id']), (owner, widget.id, collection))
            self.assertTrue(process)
            self.assertFalse(process_in_background)
            text = (await file.read()).decode()
            next_id += 1
            file_id = f'fixture-file-{next_id}'
            docs[file_id] = Item(id=file_id, data={'content': text}, filename=file.filename)
            await asyncio.to_thread(ns['save_docs_to_vector_db'], request, [Item(metadata={}, page_content=text)],
                                    collection, config, metadata={'file_id': file_id}, split=False, add=True, user=user)
            return {'id': file_id}

        @asynccontextmanager
        async def db():
            yield None

        ns.update(get_async_db=db, Files=SimpleNamespace(get_file_by_id=AsyncMock(side_effect=docs.get)),
                  ASYNC_VECTOR_DB_CLIENT=SimpleNamespace(delete=delete),
                  Knowledges=SimpleNamespace(get_knowledge_by_id=AsyncMock(return_value=Item(id=collection)),
                                             has_file=AsyncMock(side_effect=lambda kb, fid: kb == collection and fid in docs),
                                             remove_file_from_knowledge_by_id=AsyncMock()),
                  ChatWidgetKnowledgeItems=SimpleNamespace(
                      get_items_by_widget_id=AsyncMock(side_effect=lambda wid: list(manifest.values())),
                      delete_item=AsyncMock(side_effect=manifest.pop), upsert_item=AsyncMock(side_effect=upsert)))
        imports = {'open_webui.routers.files': SimpleNamespace(upload_file_handler=upload),
                   'open_webui.routers.knowledge': SimpleNamespace(
                       delete_file_resource=AsyncMock(side_effect=lambda file, db: docs.pop(file.id)))}
        with patch.dict(sys.modules, imports):
            def sync():
                return ns['KnowledgeSync'](request, self.run, widget, owner, asyncio.Event()).run_sync()

            await sync()
            self.assertEqual(self.requests.count(('GET', '/catalog.txt')), 1)
            self.assertEqual(len(vector_items), 3)  # Page, file text, file metadata.
            self.assertEqual(embeddings.await_count, 3)
            published = retrieve()
            self.assertTrue(any(FILE in text for text in published))
            self.assertTrue(any(PAGE in text for text in published))
            file.selected = False
            await sync()
            self.assertEqual(self.requests.count(('GET', '/catalog.txt')), 1)
            self.assertEqual(len(vector_items), 2)
            published = retrieve()
            self.assertFalse(any(FILE in text for text in published))
            self.assertTrue(any('excluded by owner' in text for text in published))
            await sync()
            self.assertEqual(embeddings.await_count, 4)


if __name__ == '__main__':
    unittest.main()
