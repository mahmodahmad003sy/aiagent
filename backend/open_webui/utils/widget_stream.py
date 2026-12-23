"""In-process bridge from the chat pipeline event emitter to public widget responses."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Optional
from urllib.parse import urlsplit, quote

from open_webui.utils.widget_security.delivery import (
    MAX_ANSWER_BYTES, WIDGET_ERROR_MESSAGE, approved_answer, safe_http_url, text_is_approved,
)

_turns: dict[str, 'WidgetTurn'] = {}


class WidgetEventQueue(asyncio.Queue):
    def __init__(self):
        super().__init__(maxsize=32)
        self.bytes_pending = 0

    def put_nowait(self, item):
        size = len(json.dumps(item, ensure_ascii=False).encode('utf-8', 'replace'))
        if self.bytes_pending + size > 3 * 1024 * 1024:
            raise asyncio.QueueFull
        super().put_nowait((item, size))
        self.bytes_pending += size

    def get_nowait(self):
        item, size = super().get_nowait()
        self.bytes_pending -= size
        return item


class WidgetTurn:
    def __init__(self, message_id: str):
        self.message_id = message_id
        self.queue = WidgetEventQueue()
        self.text_parts: list[str] = []
        self.text_bytes = 0
        self.final_text: Optional[str] = None
        self.content = ''
        self.approved_source_urls: list[str] = []
        self.evidence_ids: set[str] = set()
        self.error: Optional[str] = None
        self.usage: Optional[dict] = None
        self.sources: dict[str, str] = {}
        self.session_id: str | None = None
        self.task: asyncio.Task | None = None
        self.revoked = False

    def clear_events(self):
        while not self.queue.empty():
            self.queue.get_nowait()

    def fail(self, message=WIDGET_ERROR_MESSAGE):
        self.error = message
        self.text_parts.clear()
        self.final_text = None
        self.approved_source_urls = []
        self.clear_events()

    async def prepare(self, context, *, previous_scope=None):
        text = self.final_text if self.final_text is not None else ''.join(self.text_parts)
        self.final_text = None
        self.text_parts.clear()
        if not text and not self.error:
            self.fail()
        if self.error:
            self.content = self.error
            return
        links = []
        for url, title in self.sources.items():
            if url in text:
                continue
            label = re.sub(r'[\[\]\\\r\n<>]', ' ', title).strip()[:160] or 'Source'
            links.append(f'- [{label}](<{url}>)')
        candidate = text + ('\n\n**Source links**\n' + '\n'.join(links) if links else '')
        self.content = await approved_answer(context, candidate, self.sources, previous_scope=previous_scope)
        if self.content == candidate:
            self.approved_source_urls = list(self.sources)

    def release(self):
        if self.queue.qsize() > self.queue.maxsize - 3 or self.queue.bytes_pending > 2 * 1024 * 1024:
            self.clear_events()
        if self.error:
            self.queue.put_nowait({'widget_error': {'message': self.error}})
        else:
            self.queue.put_nowait({'choices': [{'delta': {'content': self.content}}]})
            self.queue.put_nowait({'widget_final': {'content': self.content}})

    def append_delta(self, text):
        if not isinstance(text, str) or self.error:
            return
        self.text_bytes += len(text.encode('utf-8', 'replace'))
        if self.text_bytes > MAX_ANSWER_BYTES or len(self.text_parts) >= 8192:
            self.fail()
        elif text:
            self.text_parts.append(text)

    def add_source(self, data: dict) -> None:
        source = data.get('source') or {}
        if not isinstance(source, dict):
            source = {}
        records = [source] + [m for m in (data.get('metadata') or []) if isinstance(m, dict)]
        for record in records:
            nested = record.get('data') if isinstance(record.get('data'), dict) else {}
            url = record.get('source_url') or nested.get('source_url') or record.get('url') or record.get('source')
            if not safe_http_url(url) or not text_is_approved(url) or len(self.sources) >= 8:
                continue
            try:
                parts = urlsplit(url)
                if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password:
                    continue
            except ValueError:
                continue
            title = record.get('source_name') or nested.get('source_name') or record.get('name') or source.get('name') or parts.hostname
            canonical = quote(url, safe=":/?#[]@!$&'()*+,;=%~_-.")
            self.sources[canonical] = title if isinstance(title, str) and text_is_approved(title) else parts.hostname

    def handle_event(self, event: dict) -> None:
        if self.revoked or self.error:
            return
        event_type = event.get('type')
        data = event.get('data') or {}
        if not isinstance(data, dict):
            return

        if event_type == 'response:completion':
            data_type = data.get('type')
            if data_type == 'response.output_text.delta' and isinstance(data.get('delta'), str):
                self.append_delta(data['delta'])
            elif data_type == 'response.output_item.added':
                item = data.get('item') or {}
                if isinstance(item, dict) and item.get('type') == 'function_call' and not self.queue.full():
                    self.queue.put_nowait({'widget_status': {'state': 'tool'}})
            return

        if event_type == 'chat:message:error' or (event_type == 'chat:completion' and data.get('error')):
            from open_webui.utils.widget_security.budgets import LIMIT_MESSAGE

            error = data.get('error')
            detail = error.get('content') if isinstance(error, dict) else error
            self.fail(LIMIT_MESSAGE if detail == LIMIT_MESSAGE else WIDGET_ERROR_MESSAGE)
            return

        if event_type == 'chat:completion':
            if isinstance(usage := data.get('usage'), dict):
                self.usage = {key: usage[key] for key in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                              if type(usage.get(key)) is int and usage[key] >= 0}
            if data.get('done'):
                self.capture_output(data.get('output'))

    def capture_output(self, output):
        if not isinstance(output, list):
            return
        parts = []
        size = 0
        for item in output:
            if not isinstance(item, dict) or item.get('type') != 'message' or item.get('role', 'assistant') != 'assistant':
                continue
            for part in item.get('content') or []:
                if isinstance(part, dict) and part.get('type') in {None, 'text', 'output_text'}:
                    text = part.get('text')
                    if not isinstance(text, str):
                        continue
                    size += len(text.encode('utf-8', 'replace'))
                    if size > MAX_ANSWER_BYTES or len(parts) >= 8192:
                        self.fail()
                        return
                    parts.append(text)
        if parts:
            self.final_text = ''.join(parts)


def register_widget_turn(message_id: str) -> WidgetTurn:
    turn = WidgetTurn(message_id)
    _turns[message_id] = turn
    return turn


def unregister_widget_turn(message_id: str) -> None:
    _turns.pop(message_id, None)


def get_widget_turn(message_id):
    return _turns.get(message_id)


def cancel_session_turns(session_id: str):
    for turn in list(_turns.values()):
        if turn.session_id != session_id:
            continue
        turn.revoked = True
        turn.allow_apps = False
        turn.fail()
        if turn.task and turn.task is not asyncio.current_task():
            turn.task.cancel()


def publish_widget_event(message_id: Optional[str], event: dict) -> None:
    if not message_id:
        return
    turn = _turns.get(message_id)
    if turn is None:
        return
    try:
        turn.handle_event(event)
    except Exception:
        pass
