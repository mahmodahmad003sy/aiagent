"""Durable staging and publication for widget-managed knowledge."""

import hashlib
import os
import time
import uuid

from fastapi import HTTPException
from sqlalchemy import delete, func, select, update

from open_webui.internal.db import get_async_db
from open_webui.models.chat_widget_crawl import ChatWidgetCrawlRun, ChatWidgetEvidence, crawl_attempt
from open_webui.models.chat_widgets import ChatWidget
from open_webui.models.files import File
from open_webui.models.knowledge import Knowledge, KnowledgeFile, Knowledges
from open_webui.utils.widget_crawl_urls import STALE_JOB_SECONDS
from open_webui.utils.widget_security.context import Actor
from open_webui.utils.widget_security.http import authorize, decide
from open_webui.utils.widget_security.pipeline import Attributes, Destination
from open_webui.utils.widget_security.policy import Operation, Outcome, PLATFORM_REVISION


SCANNER_VERSION = os.getenv('WIDGET_EVIDENCE_SCANNER_VERSION', 'stage08-v1')


def policy_revision(context):
    return f'{PLATFORM_REVISION}.{context.revision}'


def item_key(kind, url):
    return hashlib.sha256(f'{kind}\n{url}'.encode()).hexdigest()


def _widget_collection(collection, context):
    if collection is None or collection.user_id != context.owner_id:
        return False
    metadata = collection.meta or {}
    return (metadata.get('widget_id') == context.widget_id and metadata.get('managed_by') == 'chat_widget'
            and metadata.get('source') != 'external')


async def record_review(context, collection_id, key, kind, content_hash, status, reason, *, file_id=None, urls=()):
    now = int(time.time())
    review_id = uuid.uuid4().hex
    async with get_async_db() as db:
        db.add(ChatWidgetEvidence(
            id=review_id, widget_id=context.widget_id, collection_id=collection_id, item_key=key,
            kind=kind, content_hash=content_hash, policy_revision=policy_revision(context),
            scanner_version=SCANNER_VERSION, status=status, reason=reason, file_id=file_id,
            source_urls=list(urls), created_at=now, updated_at=now,
        ))
        await db.commit()
    return review_id


async def update_review(review_id, status, reason):
    async with get_async_db() as db:
        await db.execute(update(ChatWidgetEvidence).where(ChatWidgetEvidence.id == review_id)
                         .values(status=status, reason=reason, updated_at=int(time.time())))
        await db.commit()


async def _check_current(db, context, collection_id, *, lock, operation=None):
    authorize(context, operation or (Operation.INDEX if collection_id else Operation.READ_RESOURCE), context.widget_id,
              Destination.KNOWLEDGE if collection_id else Destination.WEBSITE)
    if collection_id:
        collection = await db.get(Knowledge, collection_id)
        if not _widget_collection(collection, context):
            raise HTTPException(403, 'Widget collection access changed')
    checks = [
        ChatWidget.id == context.widget_id, ChatWidget.user_id == context.owner_id,
        ChatWidget.security_policy_revision == context.revision,
    ]
    if collection_id:
        checks.append(ChatWidget.knowledge_id == collection_id)
    if lock:
        current = (await db.execute(update(ChatWidget).where(*checks).values(id=ChatWidget.id))).rowcount == 1
    else:
        current = (await db.scalar(select(ChatWidget.id).where(*checks))) is not None
    if not current:
        raise HTTPException(409, 'Widget policy or ownership changed')
    if context.actor is Actor.JOB:
        attempt = crawl_attempt.get()
        run_checks = [
            ChatWidgetCrawlRun.id == context.job_id, ChatWidgetCrawlRun.widget_id == context.widget_id,
            ChatWidgetCrawlRun.attempt_id == attempt, ChatWidgetCrawlRun.cancel_requested.is_(False),
            ChatWidgetCrawlRun.heartbeat_at >= int(time.time()) - STALE_JOB_SECONDS,
            (ChatWidgetCrawlRun.extend_status if collection_id else ChatWidgetCrawlRun.status) == 'running',
        ]
        if not attempt:
            raise HTTPException(409, 'Widget job lease is unavailable')
        if lock:
            active = (await db.execute(update(ChatWidgetCrawlRun).where(*run_checks)
                                      .values(heartbeat_at=int(time.time())))).rowcount == 1
        else:
            active = (await db.scalar(select(ChatWidgetCrawlRun.id).where(*run_checks))) is not None
        if not active:
            raise HTTPException(409, 'Widget job ended or was cancelled')


async def check_index_access(context, collection_id):
    async with get_async_db() as db:
        await _check_current(db, context, collection_id, lock=False)


async def check_index_version(context, collection_id, review_id, file_id, content_hash):
    async with get_async_db() as db:
        await _check_current(db, context, collection_id, lock=False)
        review = await db.get(ChatWidgetEvidence, review_id) if review_id else None
        if (not review or review.status != 'pending' or review.widget_id != context.widget_id
                or review.collection_id != collection_id or review.file_id != file_id
                or review.content_hash != content_hash or review.policy_revision != policy_revision(context)
                or review.scanner_version != SCANNER_VERSION):
            raise HTTPException(403, 'Widget evidence is outside the current indexing scope')


async def publish_discovery(context, items, progress):
    from open_webui.models.chat_widget_crawl import ChatWidgetCrawlItem

    async with get_async_db() as db:
        await _check_current(db, context, None, lock=True)
        authorize(context, Operation.STORE, context.job_id, Destination.KNOWLEDGE)
        now = int(time.time())
        db.add_all(ChatWidgetCrawlItem(id=uuid.uuid4().hex, run_id=context.job_id, widget_id=context.widget_id,
                                       created_at=now, **item) for item in items)
        await db.execute(update(ChatWidgetCrawlRun).where(ChatWidgetCrawlRun.id == context.job_id)
                         .values(status='completed', progress=progress, finished_at=now, cancel_requested=False))
        await db.commit()


def _active(scope, collection_id):
    return (
        ChatWidgetEvidence.widget_id == scope.widget_id, ChatWidgetEvidence.collection_id == collection_id,
        ChatWidgetEvidence.status == 'published', ChatWidgetEvidence.policy_revision == policy_revision(scope),
        ChatWidgetEvidence.scanner_version == SCANNER_VERSION,
    )


async def active_evidence(context):
    if not context.knowledge_id:
        return {}
    authorize(context, Operation.READ_RESOURCE, context.knowledge_id, Destination.KNOWLEDGE)
    async with get_async_db() as db:
        collection = await db.get(Knowledge, context.knowledge_id)
        if not _widget_collection(collection, context):
            return {}
        rows = (await db.execute(
            select(ChatWidgetEvidence.id, ChatWidgetEvidence.file_id, ChatWidgetEvidence.source_urls, ChatWidgetEvidence.item_key)
            .join(KnowledgeFile, (KnowledgeFile.file_id == ChatWidgetEvidence.file_id)
                  & (KnowledgeFile.knowledge_id == ChatWidgetEvidence.collection_id))
            .join(File, (File.id == ChatWidgetEvidence.file_id) & (File.user_id == context.owner_id))
            .join(ChatWidget, (ChatWidget.id == ChatWidgetEvidence.widget_id)
                  & (ChatWidget.knowledge_id == ChatWidgetEvidence.collection_id)
                  & (ChatWidget.security_policy_revision == context.revision)
                  & (ChatWidget.user_id == context.owner_id) & ChatWidget.enabled.is_(True))
            .where(*_active(context, context.knowledge_id))
        )).all()
    if context.policy.allowed_knowledge_items is not None:
        rows = [row for row in rows if decide(
            context, Operation.READ_RESOURCE, row.file_id, Destination.KNOWLEDGE,
            Attributes(knowledge_item_key=row.item_key),
        ).outcome is Outcome.ALLOW]
    return {row.file_id: (row.id, tuple(row.source_urls)) for row in rows}


def filter_widget_sources(sources, active):
    """Keep vector and cache results tied to an active, immutable file version."""
    filtered = []
    for source in sources:
        for document, metadata in zip(source.get('document') or [], source.get('metadata') or []):
            if not isinstance(metadata, dict) or not isinstance(document, str):
                continue
            approved = active.get(metadata.get('file_id'))
            if not approved or metadata.get('widget_review_id') != approved[0]:
                continue
            label = metadata.get('source_name') or metadata.get('name') or 'Source'
            references = [{'file_id': metadata['file_id'], 'widget_review_id': approved[0], 'name': label}]
            if approved[1]:
                references[0].update(source_url=approved[1][0], source_page=approved[1][-1])
            filtered.append({'source': {'name': label}, 'document': [document], 'metadata': references})
    return filtered


async def count_published_crawl(context):
    if not context.knowledge_id:
        return 0
    async with get_async_db() as db:
        return await db.scalar(select(func.count(ChatWidgetEvidence.id)).join(
            KnowledgeFile, (KnowledgeFile.file_id == ChatWidgetEvidence.file_id)
            & (KnowledgeFile.knowledge_id == ChatWidgetEvidence.collection_id),
        ).where(*_active(context, context.knowledge_id), ChatWidgetEvidence.kind != 'upload'))


async def current_review(context, collection_id, key, content_hash):
    async with get_async_db() as db:
        return await db.scalar(select(ChatWidgetEvidence.file_id).join(
            KnowledgeFile, (KnowledgeFile.file_id == ChatWidgetEvidence.file_id)
            & (KnowledgeFile.knowledge_id == ChatWidgetEvidence.collection_id),
        ).where(*_active(context, collection_id), ChatWidgetEvidence.item_key == key,
                ChatWidgetEvidence.content_hash == content_hash).limit(1))


async def publish_reviews(context, collection_id, file_ids, *, progress=None, item_statuses=None, replaces=None):
    """Make validated files visible in one transaction. Return files to clean up afterward."""
    async with get_async_db() as db:
        await _check_current(db, context, collection_id, lock=True)
        now = int(time.time())
        rows = (await db.scalars(select(ChatWidgetEvidence).where(
            ChatWidgetEvidence.widget_id == context.widget_id, ChatWidgetEvidence.collection_id == collection_id,
            ChatWidgetEvidence.file_id.in_(file_ids), ChatWidgetEvidence.policy_revision == policy_revision(context),
            ChatWidgetEvidence.scanner_version == SCANNER_VERSION,
            ChatWidgetEvidence.status.in_(('staged', 'published')),
        ))).all()
        if len(rows) != len(file_ids):
            raise HTTPException(409, 'Widget evidence approval changed')
        retired = []
        if progress is not None or replaces:
            previous_query = select(ChatWidgetEvidence).where(
                ChatWidgetEvidence.widget_id == context.widget_id, ChatWidgetEvidence.collection_id == collection_id,
                ChatWidgetEvidence.status == 'published', ChatWidgetEvidence.file_id.not_in(file_ids),
            )
            previous_query = previous_query.where(ChatWidgetEvidence.file_id == replaces) if replaces else (
                previous_query.where(ChatWidgetEvidence.kind != 'upload')
            )
            previous = (await db.scalars(previous_query)).all()
            if replaces and not previous:
                raise HTTPException(409, 'Widget upload changed before publication')
            for record in previous:
                record.status, record.reason, record.updated_at = 'revoked', 'sync_replaced', now
                retired.append(record.file_id)
            if retired:
                await db.execute(delete(KnowledgeFile).where(KnowledgeFile.knowledge_id == collection_id,
                                                           KnowledgeFile.file_id.in_(retired)))
        for record in rows:
            if record.status == 'staged':
                db.add(KnowledgeFile(id=uuid.uuid4().hex, knowledge_id=collection_id, file_id=record.file_id,
                                     user_id=context.owner_id, created_at=now, updated_at=now))
                record.status, record.updated_at = 'published', now
        if progress is not None:
            from open_webui.models.chat_widget_crawl import ChatWidgetCrawlItem

            for item_id, (status, error) in (item_statuses or {}).items():
                await db.execute(update(ChatWidgetCrawlItem).where(ChatWidgetCrawlItem.id == item_id,
                                                                 ChatWidgetCrawlItem.run_id == context.job_id)
                                 .values(extract_status=status, extract_error=error))
            progress['removed'] += len(retired)
            await db.execute(update(ChatWidgetCrawlRun).where(ChatWidgetCrawlRun.id == context.job_id)
                             .values(extend_status='completed', extend_progress=progress,
                                     extend_finished_at=now, cancel_requested=False))
        await db.commit()
    return retired


async def discard_staged(context, file_id):
    async with get_async_db() as db:
        await db.execute(update(ChatWidgetEvidence).where(
            ChatWidgetEvidence.widget_id == context.widget_id, ChatWidgetEvidence.file_id == file_id,
            ChatWidgetEvidence.status.in_(('staged', 'pending')),
        ).values(status='revoked', reason='publication_cancelled', updated_at=int(time.time())))
        await db.commit()


async def revoke_source(context, collection_id, *, keys=(), file_id=None):
    async with get_async_db() as db:
        await _check_current(db, context, collection_id, lock=True, operation=Operation.STORE)
        query = update(ChatWidgetEvidence).where(
            ChatWidgetEvidence.widget_id == context.widget_id, ChatWidgetEvidence.collection_id == collection_id,
            ChatWidgetEvidence.status == 'published',
        )
        query = query.where(ChatWidgetEvidence.file_id == file_id) if file_id else query.where(ChatWidgetEvidence.item_key.in_(keys))
        retired = list((await db.scalars(query.values(status='revoked', reason='withheld_or_removed',
                                                     updated_at=int(time.time())).returning(ChatWidgetEvidence.file_id))).all())
        if retired:
            await db.execute(delete(KnowledgeFile).where(KnowledgeFile.knowledge_id == collection_id,
                                                       KnowledgeFile.file_id.in_(retired)))
        await db.commit()
    return retired


async def deny_generic_widget_index(collection_id):
    collection = await Knowledges.get_knowledge_by_id(collection_id)
    if collection and (collection.meta or {}).get('managed_by') == 'chat_widget':
        raise HTTPException(403, 'Use the widget knowledge review to index this collection')
