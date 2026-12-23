"""Stage 04 acceptance tests with a separate SQLite ledger and fake providers."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from open_webui.utils.widget_security import budgets


class BudgetAcceptance(unittest.TestCase):
    def test_isolated_ledger(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as scratch:
            data = Path(scratch)
            env = dict(os.environ, DATA_DIR=scratch,
                       DATABASE_URL='sqlite:///' + (data / 'fixture.db').as_posix(),
                       ENABLE_DB_MIGRATIONS='false', WEBUI_SECRET_KEY='synthetic-stage-four-key',
                       PYTHONPATH=str(root / 'backend'))
            subprocess.run([sys.executable, __file__, '--fixture'], env=env, cwd=scratch, check=True, timeout=60)


class LedgerCases(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from open_webui.models.chat_widgets import WidgetBudgetLedger

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        path = (Path(self.directory.name) / 'ledger.sqlite').as_posix()
        first = create_async_engine('sqlite+aiosqlite:///' + path)
        second = create_async_engine('sqlite+aiosqlite:///' + path)
        self.addAsyncCleanup(first.dispose)
        self.addAsyncCleanup(second.dispose)
        async with first.begin() as conn:
            await conn.run_sync(WidgetBudgetLedger.__table__.create)
        self.now = 1_800_000_001
        self.ledger = budgets.Ledger(async_sessionmaker(first), clock=lambda: self.now)
        self.worker = budgets.Ledger(async_sessionmaker(second), clock=lambda: self.now)
        self.scope = self.new_scope(session='original-session')
        ledger_patch = patch.object(budgets, 'ledger', self.ledger)
        ledger_patch.start()
        self.addCleanup(ledger_patch.stop)

    def new_scope(self, *, session=None, job=False):
        return budgets.scope_for('owner', 'widget', 'visitor', 'network', session or uuid4().hex,
                                 uuid4().hex, job=job)

    async def test_s04_01_message_boundary(self):
        budgets.check_message('word ' * 1_000, lambda value: len(value.split()))
        with self.assertRaises(budgets.BudgetExceeded):
            budgets.check_message('word ' * 1_001, lambda value: len(value.split()))

    async def test_s04_02_full_provider_payload(self):
        payload = {'model': 'fixture', 'messages': [
            {'role': 'system', 'content': 'Fixture instructions'},
            {'role': 'user', 'content': 'Short question'},
        ], 'tools': [{'description': 'fixture'}], 'max_tokens': 3_000}
        budgets.constrain_chat(payload, 'openai')
        self.assertEqual(payload['max_tokens'], 1_000)
        self.assertEqual([msg['content'] for msg in payload['messages']], ['Fixture instructions', 'Short question'])
        payload['tools'][0]['description'] = 'x' * 8_000
        with self.assertRaises(budgets.BudgetExceeded):
            budgets.constrain_chat(payload, 'openai')
        payload['tools'] = []
        payload['messages'].append({'role': 'tool', 'content': 'x' * 3_001})
        with self.assertRaises(budgets.BudgetExceeded):
            budgets.constrain_chat(payload, 'openai')
        payload['messages'].pop()
        with patch.dict(os.environ, {'WIDGET_BUDGET_PROVIDER_CONTEXT_WINDOW': '10000'}):
            def counter(value, model):
                return size - 32 if isinstance(value, dict) else 0

            size = 8_000
            self.assertEqual(9_000, budgets.constrain_chat(payload, 'openai', counter=counter))
            size = 8_001
            with self.assertRaises(budgets.BudgetExceeded):
                budgets.constrain_chat(payload, 'openai', counter=counter)
        ollama = {'model': 'fixture', 'options': {'num_predict': -1, 'num_ctx': 1024}}
        with self.assertRaises(budgets.BudgetExceeded):
            budgets.constrain_chat(ollama, 'ollama')
        self.assertEqual(ollama['options'], {'num_predict': 1_000, 'num_ctx': 1_024})

    async def test_s04_03_whole_turn_bound(self):
        await self.ledger.admit(self.scope)
        first = await self.ledger.reserve(self.scope, 8_000)
        await self.ledger.reconcile(self.scope, first, 6_000)
        second = await self.ledger.reserve(self.scope, 6_000)
        await self.ledger.reconcile(self.scope, second, 6_000)
        with self.assertRaises(budgets.BudgetExceeded):
            await self.ledger.reserve(self.scope, 7_500 + 1_000)
        await self.ledger.reserve(self.scope, 7_000 + 1_000)

    async def test_s04_04_parallel_idempotent_reservations(self):
        await self.ledger.admit(self.scope)
        await self.ledger.reserve(self.scope, 9_000)
        await self.ledger.reserve(self.scope, 2_000)
        results = await asyncio.gather(
            self.ledger.reserve(self.scope, 9_000), self.worker.reserve(self.scope, 9_000), return_exceptions=True)
        accepted = [item for item in results if isinstance(item, str)]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(sum(isinstance(item, budgets.BudgetExceeded) for item in results), 1)
        await asyncio.gather(self.ledger.reconcile(self.scope, accepted[0], 5_000),
                             self.worker.reconcile(self.scope, accepted[0], 5_000))
        with self.assertRaises(budgets.BudgetExceeded):
            await self.ledger.reserve(self.scope, 4_001)
        await self.worker.reserve(self.scope, 4_000)

    async def test_s04_05_new_session_and_expired_leases(self):
        with patch.dict(os.environ, {'WIDGET_BUDGET_WIDGET_TURNS_PER_MINUTE': '1'}):
            await self.ledger.admit(self.scope)
            await self.ledger.release(self.scope)
            with self.assertRaises(budgets.BudgetExceeded):
                await self.worker.admit(self.new_scope())
            self.now += 60
            await self.worker.admit(self.new_scope())
        await self.ledger.admit(self.new_scope())
        with self.assertRaises(budgets.BudgetExceeded):
            await self.worker.admit(self.new_scope())
        self.now += budgets.TURN_TTL
        await self.worker.admit(self.new_scope())
        with self.assertRaises(budgets.BudgetExceeded):
            await self.ledger.reserve(self.scope, 1)

    async def test_s04_06_resumed_connector_does_not_get_another_attempt(self):
        await self.ledger.admit(self.scope)
        for _ in range(5):
            await self.ledger.attempt(self.scope, 'tool')
        await self.ledger.release(self.scope)
        context = SimpleNamespace(owner_id='owner', widget_id='widget', session_id='wrong', turn_id=self.scope.turn)
        with self.assertRaises(budgets.BudgetExceeded):
            await budgets.tool_attempt(context)
        context.session_id = 'original-session'
        with self.assertRaises(budgets.BudgetExceeded):
            await budgets.tool_attempt(context)
        scope_token = budgets.active_scope.set(self.scope)
        try:
            with self.assertRaises(budgets.BudgetExceeded):
                await budgets.tool_attempt()
        finally:
            budgets.active_scope.reset(scope_token)

    async def test_fake_provider_usage_timeout_disconnect_and_job_isolation(self):
        await self.ledger.admit(self.scope)
        token = budgets.active_scope.set(self.scope)
        try:
            good = await budgets.reserve_chat({'model': 'fixture'}, 'openai')
            timed_out = await budgets.reserve_chat({'model': 'fixture'}, 'openai')
            disconnected = await budgets.reserve_chat({'model': 'fixture'}, 'openai')

            async def provider(*, timeout=False):
                yield b'data: {"choices":[],' if not timeout else b'data: {"choices":[]}\n\n'
                if timeout:
                    raise TimeoutError
                yield b'"usage":{"total_tokens":37}}\n\ndata: [DONE]\n\n'

            self.assertEqual(len([chunk async for chunk in budgets.meter_stream(provider(), good)]), 2)
            with self.assertRaises(TimeoutError):
                _ = [chunk async for chunk in budgets.meter_stream(provider(timeout=True), timed_out)]
            stream = budgets.meter_stream(provider(), disconnected)
            await anext(stream)
            await stream.aclose()
            async with self.ledger.transaction(self.scope) as (state, _):
                self.assertNotIn(f'reservation:{good[1]}', state)
                expected = 37
                for ticket in (timed_out, disconnected):
                    expected += state[f'reservation:{ticket[1]}'][1]
                self.assertEqual(state[f'tokens:{self.scope.turn}'][1], expected)
            job = self.new_scope(job=True)
            await self.worker.admit(job)
            await self.worker.reserve(job, 120_000, embedding=True)
            await self.ledger.reserve(self.scope, 10_000)
        finally:
            budgets.active_scope.reset(token)

    async def test_job_parser_charges_cpu_and_refuses_more_work(self):
        work = budgets.JobWork()
        work.remaining['cpu_ns'] = 1
        token = budgets.job_work.set(work)
        try:
            with patch.object(budgets.time, 'thread_time_ns', side_effect=[100, 102]):
                with self.assertRaises(budgets.BudgetExceeded):
                    await budgets.job_thread(lambda: 'result', timeout=1)
            with self.assertRaises(budgets.BudgetExceeded):
                await budgets.job_thread(self.fail, 'parser should not start', timeout=1)
        finally:
            budgets.job_work.reset(token)


# The regular discovery run launches the cases in a fresh process. This keeps its DB
# environment independent of the other widget tests and the application database.
if __name__ == '__main__' and sys.argv[1:] == ['--fixture']:
    unittest.main(argv=[sys.argv[0], 'LedgerCases'])
else:
    del LedgerCases
