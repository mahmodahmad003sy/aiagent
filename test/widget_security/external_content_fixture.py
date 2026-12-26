"""Stage 08 boundary checks inside the disposable chat integration process."""

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


async def check_stage08(check, app, owner, request, create_widget):
    from fastapi import HTTPException, UploadFile
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from open_webui.internal.db import get_async_db
    from open_webui.models.chat_widget_crawl import (
        ChatWidgetCrawlItems, ChatWidgetCrawlRuns, ChatWidgetCrawlSettings, ChatWidgetEvidence, crawl_attempt,
    )
    from open_webui.models.chat_widgets import (
        ChatWidgetMessageForm, ChatWidgetMessages, ChatWidgetSessionForm, ChatWidgetSessions, ChatWidgets,
    )
    from open_webui.routers import retrieval, widget_crawl, widgets
    from open_webui.utils import middleware, widget_crawler, widget_evidence, widget_knowledge_sync
    from open_webui.utils.widget_security import classification
    from open_webui.utils.widget_security.connections import effect_context
    from open_webui.utils.widget_security.context import Actor, build_context
    from open_webui.utils.widget_security.delivery import BLOCKED_REPLY
    from open_webui.utils.widget_security.pipeline import Attributes, Destination, Resource, evaluate
    from open_webui.utils.widget_security.policy import Operation, Outcome

    widget = await create_widget(owner, 'stage 08 evidence')
    url = 'https://docs.example.invalid/'
    settings = ChatWidgetCrawlSettings(start_url=url)
    held = 'HELD_SYNTHETIC_SEGMENT'
    page_text = 'Synthetic approved workshop hours and booking guidance.'
    file_text = 'Synthetic approved catalog with a public product listing.'
    file_body = file_text.encode()
    embeddings = []
    checked_text = []
    vectors = {}
    cancel_on_embed = None

    async def inject(text):
        checked_text.append(text)
        return held in text

    async def embed(texts, **_):
        nonlocal cancel_on_embed
        embeddings.append(tuple(texts))
        if cancel_on_embed:
            check.assertIsNone(await ChatWidgetCrawlItems.set_selected(cancel_on_embed, False, kind='page'))
            await ChatWidgetCrawlRuns.request_cancel(cancel_on_embed)
            cancel_on_embed = None
        return [[1.0] for _ in texts]

    def insert(collection_name, items):
        vectors.setdefault(collection_name, []).extend(items)

    # Deliberately leave stale vectors in the store even when cleanup reports failure.
    async def cleanup_failed(**_):
        raise RuntimeError('Synthetic vector cleanup failure')

    async def crawl(crawler):
        crawler.items = {
            'page': {'kind': 'page', 'url': url, 'title': 'Workshop', 'status': 'ok', 'content_text': page_text},
            'file': {'kind': 'file', 'url': url + 'catalog.txt', 'name': 'Catalog', 'status': 'supported',
                     'file_type': 'txt', 'found_on': url},
        }

    class Fetcher:
        def __init__(self, _timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def fetch(self, target, *, max_bytes):
            check.assertEqual(target, url + 'catalog.txt')
            check.assertLessEqual(len(file_body), max_bytes)
            return SimpleNamespace(status='ok', body=file_body, content_type='text/plain')

    async def run_job(run, function):
        current = await ChatWidgets.get_widget_by_id(widget.id)
        context = build_context(current, Actor.JOB, user=owner, job=run)
        effect = effect_context.set(context)
        attempt = crawl_attempt.set(run.attempt_id)
        try:
            await function(asyncio.Event())
        finally:
            crawl_attempt.reset(attempt)
            effect_context.reset(effect)

    async def extend(run):
        pending = await ChatWidgetCrawlRuns.start_extend(run.id)
        await run_job(pending, lambda event: widget_knowledge_sync.run_extend(request(), run.id, event))
        return await ChatWidgetCrawlRuns.get_run_by_id(run.id)

    def upload(text, target=widget):
        return widget_crawl.upload_widget_knowledge(
            request(), target.id, UploadFile(filename='fixture.txt', file=io.BytesIO(text.encode())),
            user=owner, db=None,
        )

    async def visitor_context(target):
        fresh = await ChatWidgets.get_widget_by_id(target.id)
        return build_context(fresh, Actor.VISITOR, session=SimpleNamespace(
            id='stage08-session', widget_id=target.id, visitor_id='stage08-visitor',
        ))

    def sources(collection):
        return [{
            'document': [chunk['text'] for chunk in vectors[collection]],
            'metadata': [chunk['metadata'] for chunk in vectors[collection]],
        }]

    vector_client = SimpleNamespace(has_collection=lambda **kw: False, insert=insert)
    detectors = classification.Detectors(AsyncMock(return_value='clear'), inject,
                                        sensitive_data=AsyncMock(return_value=False))
    with (patch.object(classification, 'detectors', detectors),
          patch.object(app.state, 'ef', None, create=True),
          patch.object(app.state, 'main_loop', asyncio.get_running_loop(), create=True),
          patch.object(retrieval, 'get_embedding_function', return_value=embed) as factory,
          patch.object(retrieval, 'get_vector_db_client', return_value=vector_client),
          patch.object(widget_crawler.WidgetCrawler, 'crawl', crawl),
          patch.object(widget_knowledge_sync, 'CrawlFetcher', Fetcher),
          patch.object(widget_knowledge_sync, 'ASYNC_VECTOR_DB_CLIENT', SimpleNamespace(delete=cleanup_failed))):
        run = await ChatWidgetCrawlRuns.create_run(widget.id, owner.id, settings)
        await run_job(run, lambda event: widget_crawler.run_crawl(run.id, event))
        check.assertEqual((await ChatWidgetCrawlRuns.get_run_by_id(run.id)).status, 'completed')
        check.assertEqual(embeddings, [])
        factory.assert_not_called()
        check.assertIsNone((await ChatWidgets.get_widget_by_id(widget.id)).knowledge_id)

        extended = await extend(run)
        check.assertEqual(extended.extend_status, 'completed', extended.extend_progress)
        context = await visitor_context(widget)
        collection = context.knowledge_id
        active = await widget_evidence.active_evidence(context)
        check.assertEqual(len(active), 3, extended.extend_progress)  # Page, file and resource description.
        check.assertTrue(any(page_text in text for batch in embeddings for text in batch))
        check.assertTrue(any(file_text in text for batch in embeddings for text in batch))
        previous_calls = len(embeddings)
        await extend(run)
        check.assertEqual(len(embeddings), previous_calls)

        with check.assertRaises(HTTPException):
            await upload(held)
        check.assertEqual(len(embeddings), previous_calls)  # Upload held before its first embedding.

        file_body = held.encode()
        check.assertEqual((await extend(run)).extend_status, 'completed')
        check.assertEqual(len(embeddings), previous_calls)  # Changed crawl file and its metadata held.
        active = await widget_evidence.active_evidence(context)
        filtered = widget_evidence.filter_widget_sources(sources(collection), active)
        check.assertIn(page_text, str(filtered))
        check.assertNotIn(file_text, str(filtered))
        check.assertIn(file_text, str(sources(collection)))  # The vector service still returns revoked content.

        upload_result = await upload('Synthetic upload first approved for a repeat scan.')
        before_rescan = len(embeddings)
        with patch.object(classification, 'detectors', classification.Detectors(
            AsyncMock(return_value='clear'), AsyncMock(return_value=True), sensitive_data=AsyncMock(return_value=False),
        )):
            with check.assertRaises(HTTPException):
                await widget_crawl.rescan_widget_upload(request(), widget.id, upload_result['id'], user=owner, db=None)
        check.assertEqual(len(embeddings), before_rescan)
        check.assertNotIn(upload_result['id'], await widget_evidence.active_evidence(context))
        check.assertTrue(any(held in text for text in checked_text))
        async with get_async_db() as db:
            holds = (await db.scalars(select(ChatWidgetEvidence).where(
                ChatWidgetEvidence.widget_id == widget.id, ChatWidgetEvidence.status == 'held',
            ))).all()
            check.assertEqual(len(holds), 3)
            for record in holds:
                check.assertIsNone(record.file_id)
                check.assertEqual(len(record.content_hash), 64)
                check.assertEqual(record.policy_revision, widget_evidence.policy_revision(context))
                check.assertEqual(record.scanner_version, widget_evidence.SCANNER_VERSION)

        other = await create_widget(owner, 'stage 08 other widget')
        await upload('Synthetic catalog from another widget belonging to the owner.', other)
        other_context = await visitor_context(other)
        check.assertNotEqual(other_context.knowledge_id, collection)
        check.assertTrue(await widget_evidence.active_evidence(other_context))
        check.assertEqual(widget_evidence.filter_widget_sources(
            sources(collection), await widget_evidence.active_evidence(other_context),
        ), [])
        foreign = Resource(collection, widget.id, owner.id)
        check.assertEqual(evaluate(other_context, Operation.READ_RESOURCE, foreign, Destination.KNOWLEDGE).outcome,
                          Outcome.DENY)

        tool_request = request()
        tool_request.state.widget_security_context = context
        result, files, embeds = await middleware.process_tool_result(
            tool_request, 'fixture-tool', '{"text":"' + held + '","apiKey":"PRIVATE_FIXTURE_ONLY"}', 'local',
        )
        check.assertNotIn(held, result)
        check.assertNotIn('PRIVATE_FIXTURE_ONLY', result)
        check.assertEqual((files, embeds), ([], []))
        check.assertEqual(evaluate(context, Operation.EXECUTE, Resource('fixture-tool', widget.id, owner.id),
                                    Destination.TOOL, Attributes(action_approved=False)).outcome, Outcome.DENY)

        claimant_results = await asyncio.gather(
            ChatWidgetCrawlRuns.create_run(widget.id, owner.id, settings),
            ChatWidgetCrawlRuns.start_extend(run.id),
            return_exceptions=True,
        )
        admitted = [result for result in claimant_results if not isinstance(result, Exception) and result]
        check.assertEqual(len(admitted), 1)
        check.assertTrue(any(isinstance(result, IntegrityError) for result in claimant_results))
        await ChatWidgetCrawlRuns.request_cancel(admitted[0].id)
        if admitted[0].id == run.id:
            await run_job(admitted[0], lambda event: widget_knowledge_sync.run_extend(request(), run.id, event))
        else:
            await run_job(admitted[0], lambda event: widget_crawler.run_crawl(admitted[0].id, event))
        check.assertEqual((await ChatWidgetCrawlRuns.get_latest_completed_run(widget.id)).id, run.id)
        before = await widget_evidence.active_evidence(context)
        check.assertTrue(before)
        file_body = b'Synthetic catalog replacement to cancel during the embedding call.'
        cancel_on_embed = run.id
        check.assertEqual((await extend(run)).extend_status, 'cancelled')
        check.assertEqual(await widget_evidence.active_evidence(context), before)

        page_review = next(chunk['metadata']['widget_review_id'] for chunk in vectors[collection]
                           if page_text in chunk['text'])
        session = await ChatWidgetSessions.insert_new_session(
            widget.id, ChatWidgetSessionForm(visitor_id='stage08-replay', session_epoch=widget.session_epoch),
        )
        await ChatWidgetMessages.insert_new_message(session.id, widget.id, ChatWidgetMessageForm(
            role='assistant', content=f'Workshop [source]({url})', approved_source_urls=[url],
            approved_evidence_ids=[page_review],
        ))
        current_widget = await ChatWidgets.get_widget_by_id(widget.id)
        check.assertIn(url, (await widgets._approved_session_history(current_widget, session))[0].content)
        check.assertEqual(await ChatWidgetCrawlItems.set_selected(run.id, False, kind='page'), 1)
        # A fresh sync revokes the excluded page even when a stale vector can still return it.
        await extend(run)
        check.assertIn(page_text, str(sources(collection)))
        check.assertNotIn(page_text, str(widget_evidence.filter_widget_sources(
            sources(collection), await widget_evidence.active_evidence(context),
        )))
        check.assertEqual((await widgets._approved_session_history(current_widget, session))[0].content, BLOCKED_REPLY)
    print('Stage 08 S08-01 through S08-06 passed with a synthetic embedding dispatcher')
    return widget
