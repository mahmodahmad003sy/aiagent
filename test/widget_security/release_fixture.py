"""Stage 10 checks using the isolated chat fixture and a disposable form worker."""

import asyncio
import math
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


async def form_worker(session_id):
    from open_webui.utils.mcp import widget_apps

    uri = 'ui://fixture/sign-in'
    client = SimpleNamespace(
        app_tools={'login': {'resourceUri': uri, 'visibility': ['app']}},
        widget_context=None,
        widget_access_active=AsyncMock(return_value=True),
        read_resource=AsyncMock(return_value={'contents': [
            {'mimeType': 'text/html;profile=mcp-app', 'text': '<p>Fixture sign-in</p>'}
        ]}),
        session=SimpleNamespace(call_tool=AsyncMock(side_effect=AssertionError('Unexpected dispatch'))),
    )
    turn = SimpleNamespace(queue=asyncio.Queue(), allow_apps=True)
    task = asyncio.create_task(widget_apps.authenticate(client, turn, session_id, uri))
    try:
        event = await asyncio.wait_for(turn.queue.get(), 10)
        print(event['widget_app']['id'], flush=True)
        await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def check_release(check, app, owner, request, create_widget, post, resume, model_calls):
    from fastapi import HTTPException
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.exc import OperationalError

    from open_webui.models.chat_widgets import ChatWidgetUpdateForm
    from open_webui.routers import widgets
    from open_webui.utils.widget_security import actions, budgets
    from open_webui.utils.widget_security.context import Actor, build_context

    target = await create_widget(owner, 'stage 10 release', security_policy={'max_message_chars': 200})
    peer = await create_widget(owner, 'stage 10 independent')
    visitor = 'stage10-release'
    opened = await post(target, 'Release readiness', visitor)
    payload = {
        'widget_id': target.id, 'session_id': opened.session_id, 'visitor_id': visitor,
        'session_capability': opened.session_capability,
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test.invalid') as http:
        worker = await asyncio.create_subprocess_exec(
            sys.executable, str(Path(__file__).resolve()), opened.session_id,
            stdout=asyncio.subprocess.PIPE, env=os.environ.copy(),
        )
        try:
            form_id = (await asyncio.wait_for(worker.stdout.readline(), 15)).decode().strip()
            check.assertTrue(form_id)
        finally:
            if worker.returncode is None:
                worker.kill()
            await asyncio.wait_for(worker.wait(), 10)

        calls = len(model_calls)
        closed_form = {**payload, 'app_id': form_id, 'name': 'login',
                       'arguments': {'password': 'synthetic'}, 'request_id': 'stage10-old-form'}
        app_response = await http.post('/api/v1/widgets/public/app/call', params={'token': target.token},
                                       json=closed_form)
        check.assertEqual(app_response.status_code, 409)
        foreign = await http.post('/api/v1/widgets/public/app/call', params={'token': target.token},
                                  json={**closed_form, 'visitor_id': 'other-stage10-visitor'})
        check.assertEqual(foreign.status_code, 403)
        check.assertEqual(len(model_calls), calls)
        print('S10-01 isolated form worker terminated, replacement rejects old and foreign form submissions')

        unavailable = OperationalError(None, None, Exception('synthetic quota store failure'))
        with patch.object(budgets.ledger, 'transaction', side_effect=unavailable):
            rejected = await http.post('/api/v1/widgets/public/chat', params={'token': target.token},
                                       json={**payload, 'message': 'Quota outage'})
            check.assertEqual(rejected.status_code, 500)
            check.assertNotIn('synthetic quota store failure', rejected.text)
            check.assertEqual(len(model_calls), calls)
            ended = await http.post('/api/v1/widgets/public/session/end', params={'token': target.token},
                                    json={**payload, 'reason': 'new_chat'})
            check.assertEqual(ended.status_code, 204)
            check.assertFalse((await resume(target, opened.session_id, visitor, opened.session_capability)).active)
        print('S10-02 billable calls 0 during ledger failure; session-end 204')

    async def probe(index):
        started = time.perf_counter()
        response = await post(peer, 'Release metric probe', f'stage10-probe-{index}', stream=True)
        first_final = None
        async for part in response.body_iterator:
            if '"widget_final"' in part and first_final is None:
                first_final = time.perf_counter() - started
        check.assertIsNotNone(first_final)
        return first_final * 1000, (time.perf_counter() - started) * 1000

    calls = len(model_calls)
    timings = [await probe(index) for index in range(10)]
    calls_used = len(model_calls) - calls
    check.assertEqual(calls_used, len(timings))
    first, end = zip(*timings)
    p95 = sorted(end)[math.ceil(len(end) * 0.95) - 1]
    print(f'S10-03 synthetic plain stream n={len(end)} first approved ms '
          f'min={min(first):.0f} max={max(first):.0f} p95 end ms={p95:.0f} model calls={calls_used}')

    first_session, second_session = await asyncio.gather(
        post(peer, 'First simultaneous conversation', 'stage10-concurrent-1'),
        post(peer, 'Second simultaneous conversation', 'stage10-concurrent-2'),
    )
    check.assertNotEqual(first_session.session_id, second_session.session_id)
    cross = await resume(peer, first_session.session_id, 'stage10-concurrent-2', first_session.session_capability)
    check.assertFalse(cross.active)

    # Keep the new additive schema and roll policy contents forward to a fresh revision.
    async def update(current, **fields):
        return await widgets.update_widget_by_id(
            request(), current.id, ChatWidgetUpdateForm(**fields), user=owner, db=None,
        )

    candidate = await update(target, expected_policy_revision=target.security_policy_revision,
                             security_policy={'max_message_chars': 125})
    stale = await post(candidate, 'Candidate revision turn', visitor)
    session = await widgets.ChatWidgetSessions.get_session_by_id(stale.session_id)
    approval = await actions.create_approval(
        build_context(candidate, Actor.VISITOR, session=session), 'stage10-candidate-binding',
        SimpleNamespace(label='Synthetic action', target_field='target'), {'target': 'fixture'}, 'fixture.invalid',
    )
    paused = await update(candidate, enabled=False)
    with check.assertRaises(HTTPException):
        await post(paused, 'Paused', visitor)
    check.assertEqual((await post(peer, 'Peer remains available', 'stage10-peer')).content, 'Fixture answer plain')
    restored = await update(paused, expected_policy_revision=paused.security_policy_revision,
                            security_policy=target.security_policy.model_dump(exclude_none=True))
    check.assertFalse(restored.enabled)
    check.assertGreater(restored.security_policy_revision, candidate.security_policy_revision)
    reopened = await update(restored, enabled=True)
    check.assertFalse((await resume(reopened, stale.session_id, visitor, stale.session_capability)).active)
    check.assertGreater(reopened.session_epoch, candidate.session_epoch)
    calls = len(model_calls)
    with check.assertRaises(HTTPException) as limited:
        await post(reopened, 'a' * 201, visitor)
    check.assertEqual(limited.exception.status_code, 413)
    check.assertEqual(len(model_calls), calls)
    fresh = await post(reopened, 'Safe rollback check', visitor)
    check.assertEqual(fresh.content, 'Fixture answer plain')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test.invalid') as http:
        for conversation, expected in ((stale, 403), (fresh, 409)):
            reply = await http.post('/api/v1/widgets/public/action/confirm', params={'token': reopened.token}, json={
                'widget_id': reopened.id, 'session_id': conversation.session_id, 'visitor_id': visitor,
                'session_capability': conversation.session_capability, 'approval_id': approval['id'], 'approved': True,
            })
            check.assertEqual(reply.status_code, expected)
    print('S10-04 local pause, fresh rollback policy revision, revocation and reopen guards passed')


async def check_held_after_rollback(check, owner, request, evidence_widget):
    from sqlalchemy import select

    from open_webui.internal.db import get_async_db
    from open_webui.models.chat_widget_crawl import ChatWidgetEvidence
    from open_webui.models.chat_widgets import ChatWidgetUpdateForm, ChatWidgets
    from open_webui.routers import widgets
    from open_webui.utils.widget_evidence import active_evidence, filter_widget_sources
    from open_webui.utils.widget_security.context import Actor, build_context

    current = await ChatWidgets.get_widget_by_id(evidence_widget.id)
    held_rows = select(ChatWidgetEvidence.id, ChatWidgetEvidence.status).where(
        ChatWidgetEvidence.widget_id == current.id,
        ChatWidgetEvidence.status.in_(('held', 'quarantined')),
    )
    async with get_async_db() as db:
        reviews = (await db.execute(held_rows)).all()
    check.assertTrue(reviews)
    paused = await widgets.update_widget_by_id(request(), current.id, ChatWidgetUpdateForm(
        enabled=False, expected_policy_revision=current.security_policy_revision, security_policy=None,
    ), user=owner, db=None)
    check.assertFalse(paused.enabled)
    reopened = await widgets.update_widget_by_id(
        request(), paused.id, ChatWidgetUpdateForm(enabled=True), user=owner, db=None,
    )
    visitor = SimpleNamespace(id='stage10-evidence-session', visitor_id='stage10-evidence', widget_id=reopened.id)
    active = await active_evidence(build_context(reopened, Actor.VISITOR, session=visitor))
    cached = [{'document': ['Synthetic stale cache'], 'metadata': [
        {'file_id': 'synthetic-stale-file', 'widget_review_id': review_id},
    ]} for review_id, _ in reviews]
    check.assertEqual(filter_widget_sources(cached, active), [])
    async with get_async_db() as db:
        check.assertCountEqual((await db.execute(held_rows)).all(), reviews)
    print(f'S10-04 held/quarantined reviews preserved={len(reviews)}; cached results released=0')


async def check_two_job_workers(check, widget):
    from open_webui.models.chat_widget_crawl import ChatWidgetCrawlRuns

    run = await ChatWidgetCrawlRuns.get_latest_completed_run(widget.id)
    check.assertIsNotNone(run)
    workers = []
    try:
        for _ in range(2):
            workers.append(await asyncio.create_subprocess_exec(
                sys.executable, '-u', str(Path(__file__).resolve()), '--claim', run.id,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            ))
        for worker in workers:
            while True:
                marker = await asyncio.wait_for(worker.stdout.readline(), 45)
                check.assertTrue(marker, 'Crawl worker exited before the claim')
                if marker.strip() == b'ready':
                    break
        results = await asyncio.wait_for(
            asyncio.gather(*(worker.communicate(b'start\n') for worker in workers)), 25,
        )
        check.assertEqual([worker.returncode for worker in workers], [0, 0])
        check.assertCountEqual([output.strip() for output, _ in results], [b'claimed', b'busy'])
        check.assertEqual((await ChatWidgetCrawlRuns.get_run_by_id(run.id)).extend_status, 'running')
    finally:
        for worker in workers:
            if worker.returncode is None:
                worker.kill()
            await worker.wait()
        await ChatWidgetCrawlRuns.request_cancel(run.id)
        await ChatWidgetCrawlRuns.finish_extend(run.id, 'cancelled', {})
    print('Stage 10 two SQLite worker processes: one Extend claim and one busy result')


async def claim_worker(run_id):
    from open_webui.internal.db import async_engine
    from open_webui.models.chat_widget_crawl import ChatWidgetCrawlRuns

    print('ready', flush=True)
    try:
        if sys.stdin.readline().strip() != 'start':
            raise RuntimeError('Missing test start signal')
        print('claimed' if await ChatWidgetCrawlRuns.start_extend(run_id) else 'busy')
    finally:
        await async_engine.dispose()


if __name__ == '__main__':
    if sys.argv[1] == '--claim':
        with patch('dotenv.find_dotenv', return_value=''), patch('dotenv.load_dotenv', return_value=False):
            asyncio.run(claim_worker(sys.argv[2]))
    else:
        asyncio.run(form_worker(sys.argv[1]))
