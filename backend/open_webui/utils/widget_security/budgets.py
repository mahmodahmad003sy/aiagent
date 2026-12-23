"""Shared widget admission and dispatch accounting."""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from open_webui.utils.widget_security.identity import scoped_visitor_id

log = logging.getLogger(__name__)
TURN_SECONDS = 360
TURN_TTL = 600
JOB_SECONDS = 900
LIMIT_MESSAGE = 'This widget has reached a work limit. Shorten your question or try again later.'


class BudgetExceeded(HTTPException):
    def __init__(self):
        super().__init__(429, LIMIT_MESSAGE, headers={'Retry-After': '60'})


def operator_limit(name, default):
    return max(1, int(os.environ.get(f'WIDGET_BUDGET_{name}', default)))


def tokenizer(model):
    # tiktoken can fetch remote files on first load. Use only encodings already in memory.
    try:
        from tiktoken.model import encoding_name_for_model
        from tiktoken.registry import ENCODINGS

        return ENCODINGS.get(encoding_name_for_model(model))
    except (ImportError, KeyError):
        return None


def count_tokens(value, model=''):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    size = len(value.encode('utf-8'))
    if size > 1_000_000:
        raise BudgetExceeded()
    encoding = tokenizer(model) if model else None
    if encoding is None:
        return size
    estimate = len(encoding.encode_ordinary(value))
    return estimate + (estimate + 9) // 10


def check_message(message, counter=None):
    if len(message.encode('utf-8')) > 16_384 or (counter or count_tokens)(message) > 1_000:
        raise BudgetExceeded()


@dataclass(frozen=True)
class Scope:
    owner: str
    widget: str
    visitor: str
    network: str
    session: str
    turn: str
    job: bool = False
    max_turns_per_minute: int | None = None


def scope_for(owner, widget, visitor, network, session, turn, *, job=False, max_turns_per_minute=None):
    owner_key = scoped_visitor_id(owner, 'budget-owner')
    return Scope(
        owner_key, scoped_visitor_id(widget, 'budget-widget'),
        scoped_visitor_id(visitor, owner_key + ':visitor'),
        scoped_visitor_id(network, owner_key + ':network'),
        scoped_visitor_id(session, owner_key + ':session'), turn, job, max_turns_per_minute,
    )


active_scope = ContextVar('widget_budget_scope', default=None)


class Ledger:
    def __init__(self, sessions=None, clock=time.time):
        self.sessions = sessions
        self.clock = clock

    @asynccontextmanager
    async def transaction(self, scope):
        from open_webui.internal.db import get_async_db_context
        from open_webui.models.chat_widgets import WidgetBudgetLedger

        now = int(self.clock())
        try:
            async with (self.sessions or get_async_db_context)() as db, db.begin():
                table = WidgetBudgetLedger.__table__
                insert = {'postgresql': pg_insert, 'sqlite': sqlite_insert}.get(db.get_bind().dialect.name)
                if insert is None:
                    raise HTTPException(503, 'Widget budget storage is unavailable')
                await db.execute(insert(table).values(owner_key=scope.owner, touched=now, state={})
                                 .on_conflict_do_nothing(index_elements=[table.c.owner_key]))
                # The write lock precedes the read on both supported database engines.
                locked = update(table).where(table.c.owner_key == scope.owner)
                await db.execute(locked.values(touched=now))
                state = (await db.execute(select(table.c.state).where(table.c.owner_key == scope.owner))).scalar_one()
                state = {key: data for key, data in state.items() if data[0] > now}
                yield state, now
                await db.execute(locked.values(state=state))
        except SQLAlchemyError as exc:
            log.warning('Widget budget storage operation failed (%s)', type(exc).__name__)
            raise HTTPException(503, 'Widget budget storage is unavailable') from None

    @staticmethod
    def add(state, key, expiry, amount, limit):
        used = state.get(key, (expiry, 0))[1]
        if used + amount > limit:
            raise BudgetExceeded()
        state[key] = [expiry, used + amount]

    @staticmethod
    def window(now, seconds):
        return (now // seconds + 1) * seconds

    async def admit(self, scope):
        async with self.transaction(scope) as (state, now):
            minute = self.window(now, 60)
            if scope.job:
                self.add(state, f'job-start:{scope.widget}:{minute}', minute, 1, 4)
                self.add(state, f'job-start:customer:{minute}', minute, 1, 12)
                prefix, limit, expiry = 'job-active:', 2, now + JOB_SECONDS + 30
            else:
                widget_limit = operator_limit('WIDGET_TURNS_PER_MINUTE', 60)
                if scope.max_turns_per_minute is not None:
                    widget_limit = min(widget_limit, scope.max_turns_per_minute)
                for key, limit in (
                    (f'visitor:{scope.visitor}', 10), (f'session:{scope.session}', 10),
                    (f'network:{scope.network}', operator_limit('NETWORK_TURNS_PER_MINUTE', 40)),
                    (f'widget:{scope.widget}', widget_limit),
                    ('customer', operator_limit('CUSTOMER_TURNS_PER_MINUTE', 120)),
                ):
                    self.add(state, f'turns:{key}:{minute}', minute, 1, limit)
                prefix, limit, expiry = f'active:{scope.visitor}:', 2, now + TURN_TTL
                active = [(key, value) for key, value in state.items() if key.startswith('active:')]
                if (len(active) >= operator_limit('CUSTOMER_ACTIVE_TURNS', 30)
                        or sum(value[1] == scope.widget for _, value in active)
                        >= operator_limit('WIDGET_ACTIVE_TURNS', 10)
                        or any(key.startswith(prefix) and value[2] == scope.session for key, value in active)
                        or sum(value[-1] == scope.network for _, value in active)
                        >= operator_limit('NETWORK_ACTIVE_TURNS', 12)):
                    raise BudgetExceeded()
            if sum(key.startswith(prefix) for key in state) >= limit or f'turn:{scope.turn}' in state:
                raise BudgetExceeded()
            state[prefix + scope.turn] = [expiry, scope.widget, scope.session, scope.network]
            state[f'turn:{scope.turn}'] = [expiry, [scope.widget, scope.session, scope.visitor, scope.network]]

    async def release(self, scope):
        try:
            async with self.transaction(scope) as (state, _):
                state.pop(self.lease_key(scope), None)
        except HTTPException:
            # A failed cleanup is recovered by the lease's expiration.
            log.warning('Widget budget lease could not be released')

    @staticmethod
    def lease_key(scope):
        prefix = 'job-active:' if scope.job else f'active:{scope.visitor}:'
        return prefix + scope.turn

    @staticmethod
    def turn(state, scope):
        entry = state.get(f'turn:{scope.turn}')
        if entry is None or entry[1][:2] != [scope.widget, scope.session]:
            raise BudgetExceeded()
        return entry

    async def attempt(self, scope, kind, amount=1):
        async with self.transaction(scope) as (state, now):
            expiry, _ = self.turn(state, scope)
            limits = ({'render': 15, 'extraction': 100, 'parser': 24_000_000}
                      if scope.job else {'tool': 5, 'local_embedding': 6})
            if kind != 'tool' and self.lease_key(scope) not in state:
                raise BudgetExceeded()
            self.add(state, f'{kind}:{scope.turn}', expiry, amount, limits[kind])
            if kind == 'render':
                day = self.window(now, 86_400)
                self.add(state, f'job-renders:customer:{day}', day, amount, 60)
            if kind in {'render', 'extraction', 'tool'}:
                day = self.window(now, 86_400)
                spend = 'job-spend' if scope.job else 'spend'
                price = operator_limit(f'{kind.upper()}_MICRODOLLARS_PER_ATTEMPT', 10_000)
                self.add(state, f'{spend}:{scope.widget}:{day}', day, amount * price,
                         operator_limit('WIDGET_DAILY_MICRODOLLARS', 20_000_000))
                self.add(state, f'{spend}:customer:{day}', day, amount * price,
                         operator_limit('CUSTOMER_DAILY_MICRODOLLARS', 50_000_000))

    async def reserve(self, scope, tokens, *, embedding=False):
        reservation = uuid4().hex
        async with self.transaction(scope) as (state, now):
            expiry, (_, _, visitor, network) = self.turn(state, scope)
            if self.lease_key(scope) not in state:
                raise BudgetExceeded()
            minute = self.window(now, 60)
            day = self.window(now, 86_400)
            if scope.job:
                if not embedding:
                    raise BudgetExceeded()
                self.add(state, f'embedding:{scope.turn}', expiry, 1, 250)
                meters = [
                    (f'job-tokens:{scope.turn}', expiry, 500_000),
                    (f'job-tokens:{scope.widget}:{day}', day, operator_limit('WIDGET_JOB_TOKENS_PER_DAY', 1_000_000)),
                    (f'job-tokens:customer:{day}', day, operator_limit('CUSTOMER_JOB_TOKENS_PER_DAY', 2_000_000)),
                ]
            else:
                self.add(state, f'calls:{scope.turn}', expiry, 1, 6)
                meters = [
                    (f'tokens:{scope.turn}', expiry, 20_000),
                    (f'visitor-tokens:{visitor}:{minute}', minute, 30_000),
                    (f'network-tokens:{network}:{minute}', minute, operator_limit('NETWORK_TOKENS_PER_MINUTE', 120_000)),
                    (f'session-tokens:{scope.session}:{minute}', minute, 30_000),
                    (f'widget-tokens:{scope.widget}:{minute}', minute, operator_limit('WIDGET_TOKENS_PER_MINUTE', 180_000)),
                    (f'customer-tokens:{minute}', minute, operator_limit('CUSTOMER_TOKENS_PER_MINUTE', 360_000)),
                ]
            # Reserve at the operator's upper-bound price for every token, in microdollars.
            weight = operator_limit('MAX_MICRODOLLARS_PER_TOKEN', 100)
            spend = 'job-spend' if scope.job else 'spend'
            charges = [(key, deadline, limit, 1) for key, deadline, limit in meters]
            charges.extend((
                (f'{spend}:{scope.widget}:{day}', day, operator_limit('WIDGET_DAILY_MICRODOLLARS', 20_000_000), weight),
                (f'{spend}:customer:{day}', day, operator_limit('CUSTOMER_DAILY_MICRODOLLARS', 50_000_000), weight),
            ))
            for key, deadline, limit, multiplier in charges:
                self.add(state, key, deadline, tokens * multiplier, limit)
            state[f'reservation:{reservation}'] = [expiry, tokens, [[key, multiplier] for key, _, _, multiplier in charges]]
        return reservation

    async def reconcile(self, scope, reservation, usage):
        if type(usage) is not int or usage < 0:
            return
        async with self.transaction(scope) as (state, _):
            entry = state.pop(f'reservation:{reservation}', None)
            if entry is None:
                return
            _, reserved, charges = entry
            for key, multiplier in charges:
                if key in state:
                    state[key][1] += (usage - reserved) * multiplier


async def purge_idle_ledgers():
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.chat_widgets import WidgetBudgetLedger

    while True:
        await asyncio.sleep(3600)
        try:
            async with get_async_db_context() as db, db.begin():
                await db.execute(delete(WidgetBudgetLedger).where(
                    WidgetBudgetLedger.touched < int(time.time()) - 86_400
                ))
        except SQLAlchemyError as exc:
            log.warning('Widget budget cleanup failed (%s)', type(exc).__name__)


ledger = Ledger()


async def tool_attempt(context=None):
    scope = active_scope.get()
    if context is not None:
        if not context.turn_id or not context.session_id:
            raise BudgetExceeded()
        scope = scope_for(context.owner_id, context.widget_id, '', '', context.session_id, context.turn_id)
    if scope is not None:
        await ledger.attempt(scope, 'tool')


def constrain_chat(payload, provider, *, counter=count_tokens, external_tokens=0, context_window=None,
                   reasoning=False, stream_usage=True):
    if payload.get('previous_response_id') or payload.get('conversation'):
        raise BudgetExceeded()
    if any(tool.get('type', 'function') != 'function' for tool in payload.get('tools') or []
           if isinstance(tool, dict)):
        raise BudgetExceeded()
    model = payload.get('model', '')
    options = payload.get('options') if provider == 'ollama' else payload
    if not isinstance(options, dict):
        options = {}
        payload['options'] = options
    if provider == 'ollama':
        cap_keys = ('num_predict',)
    elif provider == 'responses':
        cap_keys = ('max_output_tokens',)
    else:
        # Preserve whichever Chat Completions parameter this adapter already selected.
        default = 'max_completion_tokens' if reasoning else 'max_tokens'
        cap_keys = tuple(key for key in ('max_completion_tokens', 'max_tokens') if key in options) or (default,)
    cap = min([1_000] + [options[key] for key in cap_keys if type(options.get(key)) is int and options[key] > 0])
    for key in cap_keys:
        options[key] = cap
    if provider != 'ollama':
        if 'n' in payload:
            payload['n'] = 1
        if 'best_of' in payload:
            payload['best_of'] = 1
    if provider == 'openai' and payload.get('stream') and stream_usage:
        payload['stream_options'] = {**(payload.get('stream_options') or {}), 'include_usage': True}

    window = operator_limit('OLLAMA_CONTEXT_WINDOW' if provider == 'ollama' else 'PROVIDER_CONTEXT_WINDOW',
                            4096 if provider == 'ollama' else 8192)
    if type(context_window) is int and context_window > 0:
        window = min(window, context_window)
    if provider == 'ollama':
        configured = options.get('num_ctx')
        window = min(window, configured) if type(configured) is int and configured > 0 else window
        options['num_ctx'] = window

    messages = payload.get('messages', payload.get('input', []))
    if isinstance(messages, list):
        for item in messages:
            if not isinstance(item, dict):
                continue
            content = item.get('content')
            if item.get('images') or (isinstance(content, list) and any(
                isinstance(part, dict) and part.get('type') not in {'text', 'input_text', 'output_text'}
                for part in content
            )):
                raise BudgetExceeded()
        history = [item for item in messages if isinstance(item, dict) and item.get('role') in {'user', 'assistant'}]
        external = [item for item in messages if isinstance(item, dict)
                    and (item.get('role') == 'tool' or item.get('type') == 'function_call_output')]
        last_user = next((index for index in range(len(history) - 1, -1, -1)
                          if history[index].get('role') == 'user'), len(history))
        if (counter(history[:last_user], model) > 3_000 or counter(external, model) + external_tokens > 3_000):
            raise BudgetExceeded()
    input_tokens = counter(payload, model) + 32
    if input_tokens > 8_000 or input_tokens + cap > window:
        raise BudgetExceeded()
    return input_tokens + cap


async def reserve_chat(payload, provider, **limits):
    scope = active_scope.get()
    if scope is None:
        return None
    return scope, await ledger.reserve(scope, constrain_chat(payload, provider, **limits))


def check_external_context(request, text):
    if active_scope.get() is not None:
        tokens = count_tokens(text)
        if tokens > 3_000:
            raise BudgetExceeded()
        request.state.widget_rag_tokens = tokens


def reported_usage(data, *, embedding=False):
    if not isinstance(data, dict):
        return None
    if isinstance(data.get('response'), dict):
        data = data['response']
    usage = data.get('usage') or {}
    if isinstance(usage, dict):
        total = usage.get('total_tokens')
        if type(total) is int and total > 0:
            return total
        for first, second in (('input_tokens', 'output_tokens'), ('prompt_tokens', 'completion_tokens')):
            counts = usage.get(first), usage.get(second)
            if all(type(value) is int and value >= 0 for value in counts) and sum(counts) > 0:
                return sum(counts)
    counts = data.get('prompt_eval_count'), data.get('eval_count')
    if all(type(value) is int and value >= 0 for value in counts) and sum(counts) > 0:
        return sum(counts)
    if embedding:
        count = data.get('prompt_eval_count')
        if type(count) is int and count > 0:
            return count
    return None


async def settle(ticket, usage):
    if ticket is not None and usage is not None:
        try:
            await ledger.reconcile(*ticket, usage)
        except HTTPException:
            log.warning('Widget budget reservation kept at its original charge')


async def meter_stream(source, ticket):
    usage = None
    pending = b''
    skipping = False
    received = 0
    try:
        async for chunk in source:
            raw = chunk.encode() if isinstance(chunk, str) else bytes(chunk)
            received += len(raw)
            if received > 2_000_000:
                raise BudgetExceeded()
            parts = raw.split(b'\n')
            for index, part in enumerate(parts):
                if not skipping and len(pending) + len(part) <= 262_144:
                    pending += part
                else:
                    skipping = True
                if index != len(parts) - 1:
                    if not skipping:
                        usage = _line_usage(pending) or usage
                    pending = b''
                    skipping = False
            yield chunk
        if pending and not skipping:
            usage = _line_usage(pending) or usage
    finally:
        try:
            await source.aclose()
        finally:
            await settle(ticket, usage)


def _line_usage(line):
    try:
        return reported_usage(json.loads(line.removeprefix(b'data:').strip()))
    except (ValueError, UnicodeError):
        return None


async def meter_embedding(text, prefix, model='', *, local=False):
    scope = active_scope.get()
    if scope is None:
        return None
    texts = text if isinstance(text, list) else [text]
    tokens = count_tokens({'inputs': texts, 'prefix': prefix}, model)
    if tokens > (128_000 if scope.job else 8_000):
        raise BudgetExceeded()
    if local and not scope.job:
        await ledger.attempt(scope, 'local_embedding')
        return None
    if local and scope.job:
        await ledger.attempt(scope, 'parser', tokens)
        return None
    return scope, await ledger.reserve(scope, max(1, tokens), embedding=True)


class JobWork:
    def __init__(self):
        self.remaining = {'bytes': 64_000_000, 'parser': 24_000_000, 'fetch': 800, 'cpu_ns': 90_000_000_000}
        self.lock = Lock()

    def consume(self, kind, amount):
        with self.lock:
            self.remaining[kind] -= amount
            if self.remaining[kind] < 0:
                raise BudgetExceeded()


job_work = ContextVar('widget_job_work', default=None)
_JOB_THREAD_SLOTS = BoundedSemaphore(4)


def job_work_used(kind, amount):
    work = job_work.get()
    if work is not None:
        work.consume(kind, amount)


async def parse_in_job(parser, document, *args):
    if job_work.get() is None:
        return await asyncio.to_thread(parser, document, *args)
    size = len(document.encode('utf-8')) if isinstance(document, str) else len(document)
    job_work_used('parser', size)
    return await job_thread(parser, document, *args, timeout=15)


async def job_thread(function, *args, timeout):
    work = job_work.get()
    if work is None:
        return await asyncio.to_thread(function, *args)

    def run():
        if not _JOB_THREAD_SLOTS.acquire(blocking=False):
            raise BudgetExceeded()
        try:
            work.consume('cpu_ns', 0)
            started = time.thread_time_ns()
            try:
                return function(*args)
            finally:
                work.consume('cpu_ns', time.thread_time_ns() - started)
        finally:
            _JOB_THREAD_SLOTS.release()

    async with asyncio.timeout(timeout):
        return await asyncio.to_thread(run)


async def job_attempt(kind):
    scope = active_scope.get()
    if scope is not None and scope.job:
        await ledger.attempt(scope, kind)


@asynccontextmanager
async def job_budget(owner, widget, job_id):
    scope = scope_for(owner, widget, '', '', job_id, uuid4().hex, job=True)
    await ledger.admit(scope)
    token = active_scope.set(scope)
    work = job_work.set(JobWork())
    try:
        async with asyncio.timeout(JOB_SECONDS):
            yield
    finally:
        job_work.reset(work)
        active_scope.reset(token)
        await ledger.release(scope)
