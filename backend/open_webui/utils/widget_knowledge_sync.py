"""Extend Knowledge job: syncs the selected crawl results into the widget's knowledge base."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import HTTPException, Request
from open_webui.internal.db import get_async_db
from open_webui.models.chat_widget_crawl import (
    ChatWidgetCrawlItemModel,
    ChatWidgetCrawlItems,
    ChatWidgetCrawlRunModel,
    ChatWidgetCrawlRuns,
)
from open_webui.models.chat_widgets import ChatWidget, ChatWidgetModel, ChatWidgets
from open_webui.models.files import FileForm, Files
from open_webui.models.knowledge import Knowledge, Knowledges
from open_webui.models.users import Users
from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT
from open_webui.utils.widget_crawl_fetch import CrawlFetcher
from open_webui.utils.widget_crawl_urls import (
    FILE_TYPE_TO_CONTENT_TYPE,
    MIN_PAGE_TEXT_CHARS,
    CrawlCancelled,
    page_document_filename,
    render_resource_text,
    slugify,
    url_file_name,
)
from sqlalchemy import update

log = logging.getLogger(__name__)

NO_TEXT_MESSAGE = 'No extractable text found'


class SyncItemSkipped(Exception):
    def __init__(self, outcome: str, message: str):
        super().__init__(message)
        self.outcome = outcome
        self.message = message


async def remove_knowledge_file(knowledge_id: str, file_id: str) -> None:
    """Remove one file from the widget knowledge base, its vectors and the file itself."""
    from open_webui.routers.knowledge import delete_file_resource

    await Knowledges.remove_file_from_knowledge_by_id(knowledge_id=knowledge_id, file_id=file_id)
    try:
        await ASYNC_VECTOR_DB_CLIENT.delete(collection_name=knowledge_id, filter={'file_id': file_id})
    except Exception as e:
        log.debug('Vector delete failed for file %s: %s', file_id, e)

    file = await Files.get_file_by_id(file_id)
    if file:
        async with get_async_db() as db:
            await delete_file_resource(file, db)


async def ensure_widget_knowledge(widget: ChatWidgetModel, owner) -> str:
    async with get_async_db() as db:
        await db.execute(update(ChatWidget).where(ChatWidget.id == widget.id, ChatWidget.user_id == owner.id)
                         .values(id=ChatWidget.id))
        current = await db.get(ChatWidget, widget.id)
        if not current or current.user_id != owner.id:
            raise HTTPException(403, 'Widget ownership changed')
        if current.knowledge_id:
            knowledge = await db.get(Knowledge, current.knowledge_id)
            if knowledge:
                if knowledge.user_id == owner.id and (knowledge.meta or {}).get('widget_id') == widget.id:
                    return knowledge.id
                raise HTTPException(403, 'Widget collection access changed')
        now = int(time.time())
        knowledge = Knowledge(
            id=uuid.uuid4().hex, user_id=owner.id, created_at=now, updated_at=now,
            name=f'Widget: {widget.name} (website)'[:100],
            description=(
                f'Managed automatically by chat widget "{widget.name}" ({widget.id}). '
                'Crawl sources are synchronized by Extend Knowledge. Local uploads are preserved.'
            ),
            meta={'managed_by': 'chat_widget', 'widget_id': widget.id},
        )
        db.add(knowledge)
        current.knowledge_id = knowledge.id
        knowledge_id = knowledge.id
        await db.commit()
        return knowledge_id


async def delete_widget_knowledge(widget_id: str, knowledge_id: str) -> None:
    """Delete the widget-managed knowledge base and the files the widget created. Used when a widget is deleted."""
    from open_webui.routers.knowledge import delete_file_resource

    knowledge = await Knowledges.get_knowledge_by_id(knowledge_id)
    if not knowledge or (knowledge.meta or {}).get('widget_id') != widget_id:
        return

    for file in await Knowledges.get_files_by_id(knowledge_id):
        if ((file.meta or {}).get('data') or {}).get('widget_id') != widget_id:
            continue
        async with get_async_db() as db:
            await delete_file_resource(file, db)

    try:
        await ASYNC_VECTOR_DB_CLIENT.delete_collection(collection_name=knowledge_id)
    except Exception as e:
        log.debug('Vector collection delete failed for %s: %s', knowledge_id, e)

    await Knowledges.delete_knowledge_by_id(knowledge_id)


async def add_document_to_knowledge(
    request: Request,
    owner,
    knowledge_id: str,
    widget_id: str,
    item: ChatWidgetCrawlItemModel,
    filename: str,
    content_type: str,
    data: bytes,
    *,
    stored_text: str | None = None,
) -> tuple[Optional[str], str, Optional[str]]:
    """Extract once and stage a version. Publication is a separate transaction."""
    from fastapi.concurrency import run_in_threadpool
    from open_webui.models.config import Config
    from open_webui.routers.retrieval import Document, RETRIEVAL_CONFIG_KEYS, save_docs_to_vector_db
    from open_webui.utils.misc import sanitize_text_for_db
    from open_webui.utils.widget_evidence import check_index_access, item_key, record_review, update_review
    from open_webui.utils.widget_security.budgets import job_work_used
    from open_webui.utils.widget_security.classification import EVIDENCE_UNAVAILABLE, EVIDENCE_WITHHELD, evidence_decision
    from open_webui.utils.widget_security.connections import effect_context
    from open_webui.utils.widget_security.delivery import safe_http_url
    from open_webui.utils.widget_security.pipeline import Destination, Reason
    from open_webui.utils.widget_security.policy import Operation, Outcome

    context = effect_context.get()
    if not context or context.widget_id != widget_id or context.owner_id != owner.id:
        raise HTTPException(403, 'Widget indexing was denied')
    await check_index_access(context, knowledge_id)
    key = item_key(item.kind, item.url or filename)
    digest = document_hash(data, item, filename, content_type)
    details = document_metadata(item, filename)
    file_type = Path(filename).suffix.lower().lstrip('.')
    job_work_used('parser', len(data))
    try:
        content = sanitize_text_for_db(await extract_widget_document(data, file_type) if stored_text is None else stored_text)
    except (ValueError, TimeoutError):
        await record_review(context, knowledge_id, key, item.kind, digest, 'held', 'extraction_rejected')
        return None, 'quarantined', 'Widget document could not be safely extracted'
    if not content:
        await record_review(context, knowledge_id, key, item.kind, digest, 'held', 'no_text')
        return None, 'no_text', NO_TEXT_MESSAGE

    decision = await evidence_decision(context, Operation.STORE, Destination.KNOWLEDGE, key, content,
                                       json.dumps(details, ensure_ascii=False))
    if decision.outcome is not Outcome.ALLOW:
        unavailable = decision.reason is Reason.CONTENT_CHECK_UNAVAILABLE
        await record_review(context, knowledge_id, key, item.kind, digest, 'held', decision.reason.value)
        return None, 'failed' if unavailable else 'quarantined', EVIDENCE_UNAVAILABLE if unavailable else EVIDENCE_WITHHELD

    await check_index_access(context, knowledge_id)
    file_id = uuid.uuid4().hex
    urls = [quote(url, safe=":/?#[]@!$&'()*+,;=%~_-.") for url in (details.get('source_url'), details.get('source_page'))
            if safe_http_url(url)]
    review_id = await record_review(context, knowledge_id, key, item.kind, digest, 'pending', 'awaiting_index',
                                    file_id=file_id, urls=urls)
    try:
        metadata = {key: value for key, value in details.items() if value is not None}
        metadata.update(file_id=file_id, hash=digest, widget_review_id=review_id)
        config = await Config.get_many(*RETRIEVAL_CONFIG_KEYS.values())
        if config['rag.bypass_embedding_and_retrieval']:
            raise HTTPException(503, EVIDENCE_UNAVAILABLE)
        await run_in_threadpool(save_docs_to_vector_db, request, [Document(page_content=content, metadata=metadata)],
                                knowledge_id, config, add=True, user=owner)
        file = await Files.insert_new_file(owner.id, FileForm(
            id=file_id, filename=filename, path='', hash=digest, data={'content': content, 'status': 'completed'},
            meta={'name': filename, 'content_type': content_type,
                  'data': {**details, 'widget_id': widget_id, 'widget_crawl_kind': item.kind}},
        ))
        if file is None:
            raise RuntimeError('Widget staging write failed')
        await update_review(review_id, 'staged', 'checks_passed')
    except BaseException as error:
        quarantined = isinstance(error, HTTPException) and error.status_code == 422
        await update_review(review_id, 'held', 'content_quarantined' if quarantined else 'index_unavailable')
        await remove_knowledge_file(knowledge_id, file_id)
        if not isinstance(error, Exception):
            raise
        if quarantined:
            return None, 'quarantined', EVIDENCE_WITHHELD
        return None, 'failed', EVIDENCE_UNAVAILABLE
    return file_id, 'embedded', None


def document_metadata(item, filename):
    return {
        'name': filename, 'source_url': item.url,
        'source_page': getattr(item, 'found_on', None),
        'source_page_title': getattr(item, 'found_on_title', None),
        'source_name': getattr(item, 'name', None) or getattr(item, 'title', None) or filename,
        'link_text': getattr(item, 'link_text', None),
        'source_context': getattr(item, 'context', None),
    }


def document_hash(data, item, filename, content_type):
    metadata = json.dumps(document_metadata(item, filename), sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(content_type.encode() + b'\0' + metadata + b'\0' + data).hexdigest()


async def extract_widget_document(data, kind):
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-I', str(Path(__file__).with_name('widget_evidence_parser.py')), kind,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(data), timeout=15)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if process.returncode:
        raise ValueError('Widget extraction failed')
    return output.decode('utf-8')


class KnowledgeSync:
    def __init__(
        self,
        request: Request,
        run: ChatWidgetCrawlRunModel,
        widget: ChatWidgetModel,
        owner,
        cancel_event: asyncio.Event,
    ):
        self.request = request
        self.run = run
        self.widget = widget
        self.owner = owner
        self.cancel_event = cancel_event
        self.max_file_bytes = run.settings.max_file_size_mb * 1024 * 1024
        self.max_total_bytes = run.settings.max_total_size_mb * 1024 * 1024
        self.bytes_downloaded = 0
        self.progress = {
            'total': 0,
            'done': 0,
            'embedded': 0,
            'unchanged': 0,
            'removed': 0,
            'no_text': 0,
            'failed': 0,
            'quarantined': 0,
            'skipped_limit': 0,
        }

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise CrawlCancelled()

    async def save_progress(self) -> None:
        if await ChatWidgetCrawlRuns.update_extend_progress(self.run.id, self.progress):
            self.cancel_event.set()
        self.check_cancel()

    async def run_sync(self) -> None:
        from open_webui.utils.widget_evidence import discard_staged, publish_reviews
        from open_webui.utils.widget_security.connections import effect_context

        context = effect_context.get()
        knowledge_id = await ensure_widget_knowledge(self.widget, self.owner)

        desired: dict[tuple[str, str], ChatWidgetCrawlItemModel] = {}
        metadata_keys = set()
        for item in await ChatWidgetCrawlItems.get_items_by_run_id(self.run.id):
            if item.status == 'held':
                continue
            if (
                (item.kind == 'page' and item.status == 'ok' and item.selected)
                or (item.kind == 'file' and item.status == 'supported' and item.selected)
                or item.kind == 'resource'
            ):
                desired[(item.kind, item.url)] = item
            if item.kind == 'file' or (item.kind == 'error' and item.file_type):
                key = ('resource', item.url)
                desired[key] = item.model_copy(update={'kind': 'resource'})
                metadata_keys.add(key)

        self.progress['total'] = len(desired)
        await self.save_progress()
        file_outcomes = {}
        selected_files = set()
        staged_files = set()
        statuses = {}
        try:
            async with CrawlFetcher(self.run.settings.request_timeout) as fetcher:
                # Check all full documents before indexing their optional metadata records.
                for key, item in sorted(desired.items(), key=lambda entry: entry[0] in metadata_keys):
                    self.check_cancel()
                    if key in metadata_keys:
                        full_outcome = file_outcomes.get(item.url)
                        if full_outcome in {'quarantined', 'failed', 'skipped_limit'}:
                            self.progress['skipped_limit'] += 1
                            self.progress['done'] += 1
                            continue
                        indexed = full_outcome in {'embedded', 'unchanged'}
                        state = ('indexed separately' if indexed else
                                 'excluded by owner' if not item.selected else 'full content was not indexed')
                        item = item.model_copy(update={'content_text': f'Metadata only. {state}.'})
                    file_id, outcome, error = await self.sync_item(fetcher, knowledge_id, item)
                    if file_id:
                        selected_files.add(file_id)
                        if outcome == 'embedded':
                            staged_files.add(file_id)
                    if key[0] == 'file':
                        file_outcomes[item.url] = outcome
                    if key not in metadata_keys or not item.selected:
                        shown = 'metadata_only' if key in metadata_keys and file_id else outcome
                        statuses[item.id] = (shown, error)
                    self.progress[outcome] += 1
                    self.progress['done'] += 1
                    await self.save_progress()
            self.check_cancel()
            if self.progress['failed']:
                raise HTTPException(503, 'Widget evidence processing failed before publication')
            retired = await publish_reviews(context, knowledge_id, selected_files, progress=self.progress,
                                            item_statuses=statuses)
        except BaseException:
            for file_id in staged_files:
                await discard_staged(context, file_id)
                await remove_knowledge_file(knowledge_id, file_id)
            raise
        for file_id in retired:
            await remove_knowledge_file(knowledge_id, file_id)

    async def sync_item(
        self,
        fetcher: CrawlFetcher,
        knowledge_id: str,
        item: ChatWidgetCrawlItemModel,
    ) -> tuple[str | None, str, str | None]:
        from open_webui.utils.widget_evidence import current_review, item_key, revoke_source
        from open_webui.utils.widget_security.connections import effect_context

        context = effect_context.get()
        key = item_key(item.kind, item.url)
        try:
            filename, content_type, data = await self.build_document(fetcher, item)
        except SyncItemSkipped as skipped:
            return None, skipped.outcome, skipped.message

        existing = await current_review(context, knowledge_id, key, document_hash(data, item, filename, content_type))
        if existing:
            return existing, 'unchanged', None

        file_id, outcome, error = await add_document_to_knowledge(
            self.request, self.owner, knowledge_id, self.widget.id, item, filename, content_type, data
        )
        if outcome == 'quarantined':
            for retired in await revoke_source(context, knowledge_id, keys=(key, item_key('resource', item.url))):
                await remove_knowledge_file(knowledge_id, retired)
        return file_id, outcome, error

    async def build_document(self, fetcher: CrawlFetcher, item: ChatWidgetCrawlItemModel) -> tuple[str, str, bytes]:
        if item.kind == 'page':
            text = (item.content_text or '').strip()
            if len(text) < MIN_PAGE_TEXT_CHARS:
                render_error = (self.run.progress or {}).get('render_error')
                message = f'{NO_TEXT_MESSAGE}. {render_error}' if render_error else NO_TEXT_MESSAGE
                raise SyncItemSkipped('no_text', message[:1000])
            title = item.title or item.url
            document = f'Title: {title}\nURL: {item.url}\n\n{text}'
            return page_document_filename(title, item.url), 'text/plain', document.encode('utf-8')

        if item.kind == 'resource':
            name = item.name or url_file_name(item.url)
            document = render_resource_text(
                name=name,
                type_label=item.file_type or 'Other',
                url=item.url,
                found_on=item.found_on,
                found_on_title=item.found_on_title,
                link_text=item.link_text,
                context=item.context,
                size=item.size,
                content_note=item.content_text,
            )
            document += f'\nCrawl status: {item.status}\nHTTP status: {item.http_status}\nDiscovery depth: {item.depth}'
            return f'resource-{slugify(name)}.txt', 'text/plain', document.encode('utf-8')

        if self.bytes_downloaded >= self.max_total_bytes:
            raise SyncItemSkipped('skipped_limit', 'Maximum total download size reached')

        result = await fetcher.fetch(item.url, max_bytes=min(self.max_file_bytes, self.max_total_bytes - self.bytes_downloaded))
        self.bytes_downloaded += len(result.body)
        if result.status == 'too_large':
            raise SyncItemSkipped('failed', 'File is larger than the maximum file size')
        if result.status != 'ok':
            detail = f'Download failed: {result.status}'
            if result.http_status:
                detail = f'{detail} (HTTP {result.http_status})'
            raise SyncItemSkipped('failed', detail)

        file_type = item.file_type or 'txt'
        base_content_type = result.content_type.split(';')[0].strip().lower()
        if not base_content_type or base_content_type in ('application/octet-stream', 'binary/octet-stream'):
            base_content_type = FILE_TYPE_TO_CONTENT_TYPE[file_type]
        stem = os.path.splitext(item.name or url_file_name(item.url))[0]
        return f'{slugify(stem)}.{file_type}', base_content_type, result.body


async def run_extend(request: Request, run_id: str, cancel_event: asyncio.Event) -> None:
    run = await ChatWidgetCrawlRuns.get_run_by_id(run_id)
    if not run:
        return

    sync: Optional[KnowledgeSync] = None
    try:
        widget = await ChatWidgets.get_widget_by_id(run.widget_id)
        owner = await Users.get_user_by_id(widget.user_id) if widget else None
        if not widget or not owner:
            raise RuntimeError('Widget or widget owner not found')

        sync = KnowledgeSync(request, run, widget, owner, cancel_event)
        await sync.run_sync()
    except CrawlCancelled:
        await ChatWidgetCrawlRuns.finish_extend(run.id, 'cancelled', sync.progress if sync else {})
    except HTTPException as error:
        await ChatWidgetCrawlRuns.finish_extend(
            run.id, 'cancelled' if error.status_code == 409 else 'failed', sync.progress if sync else {},
            error='Widget evidence publication was withheld',
        )
    except Exception as e:
        log.exception('Widget extend knowledge %s failed', run.id)
        await ChatWidgetCrawlRuns.finish_extend(
            run.id, 'failed', sync.progress if sync else {}, error=(str(e) or 'Extend Knowledge failed')[:1000]
        )
