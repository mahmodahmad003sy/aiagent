"""Owner and administrator API for widget website crawling and Extend Knowledge."""

from __future__ import annotations

import asyncio
from pathlib import PurePath
from types import SimpleNamespace
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, status
from open_webui.models.files import Files
from open_webui.models.knowledge import Knowledges
from open_webui.models.users import Users
from open_webui.constants import ERROR_MESSAGES
from open_webui.internal.db import get_async_session
from open_webui.models.chat_widget_crawl import (
    ACTIVE_STATUSES,
    ChatWidgetCrawlConfigModel,
    ChatWidgetCrawlConfigs,
    ChatWidgetCrawlItemResponse,
    ChatWidgetCrawlItems,
    ChatWidgetCrawlRunModel,
    ChatWidgetCrawlRuns,
    ChatWidgetCrawlSettings,
    crawl_attempt,
)
from open_webui.models.chat_widgets import ChatWidgetModel, ChatWidgets
from open_webui.retrieval.web.utils import validate_url
from open_webui.utils.auth import get_verified_user
from open_webui.utils.widget_crawl_jobs import job_start_lock, request_cancel, start_job
from open_webui.utils.widget_crawler import run_crawl
from open_webui.utils.widget_crawl_vip import api_key
from open_webui.utils.widget_knowledge_sync import run_extend, ensure_widget_knowledge, add_document_to_knowledge, remove_knowledge_file
from open_webui.utils.widget_crawl_urls import FILE_TYPE_TO_CONTENT_TYPE
from open_webui.utils.widget_security.context import Actor, build_context
from open_webui.utils.widget_security.http import WidgetRoute, authorize, bind_context
from open_webui.utils.widget_security.pipeline import Destination
from open_webui.utils.widget_security.policy import Operation
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

router = APIRouter(route_class=WidgetRoute)


@router.get('/{widget_id}/knowledge/reviews')
async def get_widget_reviews(widget_id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)):
    from open_webui.utils.widget_security.owner_controls import held_reviews

    widget = await _get_owned_widget(widget_id, user, db)
    return await held_reviews(widget.id)


@router.delete('/{widget_id}/knowledge/reviews/{review_id}')
async def dismiss_widget_review(widget_id: str, review_id: str,
                                user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)):
    from open_webui.utils.widget_security.owner_controls import dismiss_review

    widget = await _get_owned_widget(widget_id, user, db)
    await dismiss_review(widget.id, review_id)
    return {'success': True}

JOB_ALREADY_RUNNING = 'A crawl or Extend Knowledge job is already running for this widget'
LOCAL_UPLOAD_LIMIT = 20 * 1024 * 1024


@router.get('/{widget_id}/knowledge/uploads')
async def list_widget_uploads(widget_id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)):
    widget = await _get_owned_widget(widget_id, user, db)
    if not widget.knowledge_id:
        return []
    return [
        {'id': file.id, 'name': file.filename, 'created_at': file.created_at}
        for file in await Knowledges.get_files_by_id(widget.knowledge_id)
        if ((file.meta or {}).get('data') or {}).get('widget_crawl_kind') == 'upload'
        and ((file.meta or {}).get('data') or {}).get('widget_id') == widget.id
    ]


@router.post('/{widget_id}/knowledge/uploads')
async def upload_widget_knowledge(request: Request, widget_id: str, file: UploadFile = File(...),
                                  user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)):
    widget = await _get_owned_widget(widget_id, user, db)
    name = (file.filename or '').replace('\\', '/').rsplit('/', 1)[-1]
    extension = PurePath(name).suffix.lower().lstrip('.')
    try:
        context = bind_context(request, widget, Actor.OWNER, user=user)
        authorize(context, Operation.INDEX, widget.id, Destination.KNOWLEDGE)
        if extension not in FILE_TYPE_TO_CONTENT_TYPE:
            raise HTTPException(400, detail='Supported files: PDF, DOCX, XLSX, CSV, TXT, PPTX')
        data = await file.read(LOCAL_UPLOAD_LIMIT + 1)
        if not data:
            raise HTTPException(400, detail='The file is empty')
        if len(data) > LOCAL_UPLOAD_LIMIT:
            raise HTTPException(413, detail='Maximum upload size is 20 MB per file')
    finally:
        await file.close()
    owner = await Users.get_user_by_id(widget.user_id, db=db)
    if not owner:
        raise HTTPException(404, detail=ERROR_MESSAGES.NOT_FOUND)
    from open_webui.utils.widget_security.budgets import job_budget, job_work_used
    from open_webui.utils.widget_security.connections import effect_context

    effect_token = effect_context.set(context)
    try:
        async with job_budget(widget.user_id, widget.id, 'upload'):
            job_work_used('bytes', len(data))
            async with job_start_lock:
                if await ChatWidgetCrawlRuns.get_active_run(widget.id, db=db):
                    raise HTTPException(409, detail=JOB_ALREADY_RUNNING)
                # Another upload may have created the knowledge base.
                current = await ChatWidgets.get_widget_by_id(widget.id)
                knowledge_id = await ensure_widget_knowledge(current, owner)
            file_id, outcome, error = await add_document_to_knowledge(
                request, owner, knowledge_id, widget.id,
                SimpleNamespace(url='', kind='upload'), name, FILE_TYPE_TO_CONTENT_TYPE[extension], data,
            )
            if outcome == 'embedded':
                from open_webui.utils.widget_evidence import discard_staged, publish_reviews

                try:
                    await publish_reviews(context, knowledge_id, {file_id})
                except BaseException:
                    await discard_staged(context, file_id)
                    await remove_knowledge_file(knowledge_id, file_id)
                    raise
    except TimeoutError:
        raise HTTPException(429, 'Widget indexing reached its time limit') from None
    finally:
        effect_context.reset(effect_token)
    if outcome != 'embedded':
        raise HTTPException(400, detail=error or 'The file could not be processed')
    # Local uploads are deliberately outside the crawl-sync manifest, so re-crawls preserve them.
    return {'id': file_id, 'name': name}


@router.delete('/{widget_id}/knowledge/uploads/{file_id}')
async def delete_widget_upload(widget_id: str, file_id: str, user=Depends(get_verified_user),
                               db: AsyncSession = Depends(get_async_session)):
    widget = await _get_owned_widget(widget_id, user, db)
    file = await Files.get_file_by_id(file_id)
    metadata = ((file.meta or {}).get('data') or {}) if file else {}
    if (not widget.knowledge_id or not file or metadata.get('widget_id') != widget.id
            or metadata.get('widget_crawl_kind') != 'upload'
            or not await Knowledges.has_file(widget.knowledge_id, file_id)):
        raise HTTPException(404, detail=ERROR_MESSAGES.NOT_FOUND)
    from open_webui.utils.widget_evidence import revoke_source

    await revoke_source(build_context(widget, Actor.OWNER, user=user), widget.knowledge_id, file_id=file_id)
    await remove_knowledge_file(widget.knowledge_id, file_id)
    return {'success': True}


@router.post('/{widget_id}/knowledge/uploads/{file_id}/rescan')
async def rescan_widget_upload(request: Request, widget_id: str, file_id: str,
                               user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)):
    from open_webui.utils.widget_evidence import discard_staged, publish_reviews, revoke_source
    from open_webui.utils.widget_security.budgets import job_budget
    from open_webui.utils.widget_security.connections import effect_context

    widget = await _get_owned_widget(widget_id, user, db)
    owner = await Users.get_user_by_id(widget.user_id, db=db)
    file = await Files.get_file_by_id(file_id)
    metadata = ((file.meta or {}).get('data') or {}) if file else {}
    if (not owner or not widget.knowledge_id or not file or file.path or file.user_id != widget.user_id
            or metadata.get('widget_id') != widget.id or metadata.get('widget_crawl_kind') != 'upload'
            or not await Knowledges.has_file(widget.knowledge_id, file_id)):
        raise HTTPException(404, detail=ERROR_MESSAGES.NOT_FOUND)
    content = (file.data or {}).get('content')
    if not isinstance(content, str):
        raise HTTPException(409, 'Upload the original document again')
    context = bind_context(request, widget, Actor.OWNER, user=user)
    token = effect_context.set(context)
    try:
        async with job_budget(widget.user_id, widget.id, 'upload'):
            replacement, outcome, error = await add_document_to_knowledge(
                request, owner, widget.knowledge_id, widget.id, SimpleNamespace(url='', kind='upload'),
                file.filename, (file.meta or {}).get('content_type', 'text/plain'),
                content.encode('utf-8'), stored_text=content,
            )
            if outcome in {'no_text', 'quarantined'}:
                await revoke_source(context, widget.knowledge_id, file_id=file_id)
                await remove_knowledge_file(widget.knowledge_id, file_id)
            if outcome != 'embedded':
                raise HTTPException(422, error or 'Widget evidence was withheld')
            try:
                retired = await publish_reviews(context, widget.knowledge_id, {replacement}, replaces=file_id)
            except BaseException:
                await discard_staged(context, replacement)
                await remove_knowledge_file(widget.knowledge_id, replacement)
                raise
            for old_id in retired:
                await remove_knowledge_file(widget.knowledge_id, old_id)
    finally:
        effect_context.reset(token)
    return {'id': replacement, 'name': file.filename}


class CrawlSummary(BaseModel):
    pages: int
    files: int
    resources: int
    errors: int
    selected_pages: int
    selectable_pages: int
    selected_files: int
    selectable_files: int


class CrawlStateResponse(BaseModel):
    config: Optional[ChatWidgetCrawlConfigModel] = None
    current_run: Optional[ChatWidgetCrawlRunModel] = None
    results_run: Optional[ChatWidgetCrawlRunModel] = None
    summary: Optional[CrawlSummary] = None
    knowledge_id: Optional[str] = None
    knowledge_item_count: int = 0


class CrawlSelectionForm(BaseModel):
    model_config = ConfigDict(extra='forbid')

    selected: bool
    item_ids: Optional[list[str]] = Field(default=None, max_length=5000)
    kind: Optional[Literal['page', 'file']] = None

    @model_validator(mode='after')
    def check_target(self):
        if self.item_ids is None and self.kind is None:
            raise ValueError('Provide item_ids or kind')
        return self


async def _get_owned_widget(widget_id: str, user, db: AsyncSession) -> ChatWidgetModel:
    widget = await ChatWidgets.get_widget_for_user(widget_id, user, db=db)
    if not widget:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    return widget


async def _get_owned_run(widget: ChatWidgetModel, run_id: str, db: AsyncSession) -> ChatWidgetCrawlRunModel:
    run = await ChatWidgetCrawlRuns.get_run_by_id_and_widget_id(run_id, widget.id, db=db)
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    return run


async def _ensure_latest_completed_run(widget: ChatWidgetModel, run: ChatWidgetCrawlRunModel, db: AsyncSession) -> None:
    latest_completed = await ChatWidgetCrawlRuns.get_latest_completed_run(widget.id, db=db)
    if run.status != 'completed' or not latest_completed or latest_completed.id != run.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Only the latest completed crawl can be changed or added to knowledge',
        )


async def _ensure_url_allowed(url: str) -> None:
    try:
        await asyncio.to_thread(validate_url, url)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='The website URL is invalid or not allowed')


def _authorize_website(context, resource_id):
    authorize(context, Operation.READ_RESOURCE, resource_id, Destination.WEBSITE)
    authorize(context, Operation.CONNECT, resource_id, Destination.WEBSITE)


async def _run_authorized_job(widget_id, run_id, user_id, trace_id, runner, cancel_event, *, extend=False):
    run = await ChatWidgetCrawlRuns.get_run_by_id_and_widget_id(run_id, widget_id)
    if run is None:
        return
    widget = await ChatWidgets.get_widget_by_id(widget_id)
    user = await Users.get_user_by_id(user_id)
    context = build_context(widget, Actor.JOB, user=user, job=run, trace_id=trace_id) if widget else None
    try:
        if extend:
            authorize(context, Operation.INDEX, run.id, Destination.KNOWLEDGE)
        _authorize_website(context, run.id)
    except HTTPException:
        finish = ChatWidgetCrawlRuns.finish_extend if extend else ChatWidgetCrawlRuns.finish_run
        await finish(run.id, 'failed', {}, error='Widget policy denied the operation')
        return
    from open_webui.utils.widget_security.budgets import job_budget
    from open_webui.utils.widget_security.connections import effect_context
    if not run.attempt_id or run.attempt_id != crawl_attempt.get():
        return

    effect_token = effect_context.set(context)
    try:
        async with job_budget(widget.user_id, widget_id, run_id):
            await runner(cancel_event)
    except (TimeoutError, HTTPException):
        finish = ChatWidgetCrawlRuns.finish_extend if extend else ChatWidgetCrawlRuns.finish_run
        await finish(run.id, 'failed', {}, error='Widget job reached its work limit or budget storage was unavailable')
    finally:
        effect_context.reset(effect_token)


def _is_active(run: ChatWidgetCrawlRunModel) -> bool:
    return run.status in ACTIVE_STATUSES or run.extend_status in ACTIVE_STATUSES


@router.get('/{widget_id}/crawl/state', response_model=CrawlStateResponse)
async def get_crawl_state(
    widget_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    from open_webui.utils.widget_evidence import count_published_crawl

    widget = await _get_owned_widget(widget_id, user, db)
    await ChatWidgetCrawlRuns.expire_stale_runs(widget.id, db=db)

    config = await ChatWidgetCrawlConfigs.get_by_widget_id(widget.id, db=db)
    current_run = await ChatWidgetCrawlRuns.get_latest_run(widget.id, db=db)
    results_run = await ChatWidgetCrawlRuns.get_latest_completed_run(widget.id, db=db)
    summary = CrawlSummary(**await ChatWidgetCrawlItems.get_summary(results_run.id, db=db)) if results_run else None

    return CrawlStateResponse(
        config=config,
        current_run=current_run,
        results_run=results_run,
        summary=summary,
        knowledge_id=widget.knowledge_id,
        knowledge_item_count=await count_published_crawl(build_context(widget, Actor.OWNER, user=user)),
    )


@router.put('/{widget_id}/crawl/config', response_model=ChatWidgetCrawlConfigModel)
async def save_crawl_config(
    request: Request,
    widget_id: str,
    form_data: ChatWidgetCrawlSettings,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    widget = await _get_owned_widget(widget_id, user, db)
    _authorize_website(bind_context(request, widget, Actor.OWNER, user=user), widget.id)
    await _ensure_url_allowed(form_data.start_url)
    for url in form_data.extra_urls:
        await _ensure_url_allowed(url)
    return await ChatWidgetCrawlConfigs.upsert(widget.id, form_data, db=db)


@router.post('/{widget_id}/crawl/runs', response_model=ChatWidgetCrawlRunModel)
async def start_crawl(
    request: Request,
    widget_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    widget = await _get_owned_widget(widget_id, user, db)
    context = bind_context(request, widget, Actor.OWNER, user=user)
    _authorize_website(context, widget.id)
    config = await ChatWidgetCrawlConfigs.get_by_widget_id(widget.id, db=db)
    if not config:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Save the crawl settings first')
    if config.settings.crawl_provider == 'vip' and not api_key():
        raise HTTPException(400, detail='VIP crawling requires SCRAPER_API_KEY configured on the server.')
    await _ensure_url_allowed(config.settings.start_url)
    for url in config.settings.extra_urls:
        await _ensure_url_allowed(url)

    async with job_start_lock:
        await ChatWidgetCrawlRuns.expire_stale_runs(widget.id, db=db)
        if await ChatWidgetCrawlRuns.get_active_run(widget.id, db=db):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=JOB_ALREADY_RUNNING)

        try:
            run = await ChatWidgetCrawlRuns.create_run(widget.id, user.id, config.settings, db=db)
        except IntegrityError:
            await db.rollback()
            raise HTTPException(409, JOB_ALREADY_RUNNING) from None
        run_id = run.id
        start_job(widget.id, run_id, 'crawl', lambda cancel_event: _run_authorized_job(
            widget.id, run_id, user.id, context.trace_id, lambda event: run_crawl(run_id, event), cancel_event,
        ), attempt_id=run.attempt_id)

    return run


@router.get('/{widget_id}/crawl/runs/{run_id}/items', response_model=list[ChatWidgetCrawlItemResponse])
async def get_crawl_items(
    widget_id: str,
    run_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    widget = await _get_owned_widget(widget_id, user, db)
    run = await _get_owned_run(widget, run_id, db)
    return await ChatWidgetCrawlItems.get_item_responses_by_run_id(run.id, db=db)


@router.post('/{widget_id}/crawl/runs/{run_id}/selection', response_model=CrawlSummary)
async def set_crawl_selection(
    widget_id: str,
    run_id: str,
    form_data: CrawlSelectionForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    widget = await _get_owned_widget(widget_id, user, db)
    run = await _get_owned_run(widget, run_id, db)
    await _ensure_latest_completed_run(widget, run, db)
    if run.extend_status in ACTIVE_STATUSES:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Wait until Extend Knowledge finishes')

    changed = await ChatWidgetCrawlItems.set_selected(
        run.id, form_data.selected, item_ids=form_data.item_ids, kind=form_data.kind, db=db
    )
    if changed is None:
        raise HTTPException(409, 'Wait until Extend Knowledge finishes')
    return CrawlSummary(**await ChatWidgetCrawlItems.get_summary(run.id, db=db))


@router.post('/{widget_id}/crawl/runs/{run_id}/cancel', response_model=ChatWidgetCrawlRunModel)
async def cancel_crawl_job(
    widget_id: str,
    run_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    widget = await _get_owned_widget(widget_id, user, db)
    run = await _get_owned_run(widget, run_id, db)
    if not _is_active(run):
        return run

    await ChatWidgetCrawlRuns.request_cancel(run.id, db=db)
    request_cancel(widget.id)
    return await ChatWidgetCrawlRuns.get_run_by_id(run.id, db=db)


@router.post('/{widget_id}/crawl/runs/{run_id}/extend', response_model=ChatWidgetCrawlRunModel)
async def extend_widget_knowledge(
    request: Request,
    widget_id: str,
    run_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    widget = await _get_owned_widget(widget_id, user, db)
    run = await _get_owned_run(widget, run_id, db)
    await _ensure_latest_completed_run(widget, run, db)
    context = bind_context(request, widget, Actor.OWNER, user=user)
    authorize(context, Operation.INDEX, run.id, Destination.KNOWLEDGE)
    _authorize_website(context, run.id)

    config = await ChatWidgetCrawlConfigs.get_by_widget_id(widget.id, db=db)
    if not config or config.settings.model_dump() != run.settings.model_dump():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Crawl settings changed. Re-crawl before extending knowledge.',
        )

    async with job_start_lock:
        await ChatWidgetCrawlRuns.expire_stale_runs(widget.id, db=db)
        if await ChatWidgetCrawlRuns.get_active_run(widget.id, db=db):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=JOB_ALREADY_RUNNING)

        try:
            started = await ChatWidgetCrawlRuns.start_extend(run.id, db=db)
        except IntegrityError:
            await db.rollback()
            raise HTTPException(409, JOB_ALREADY_RUNNING) from None
        if started is None:
            raise HTTPException(409, JOB_ALREADY_RUNNING)
        run_id_value = run.id
        start_job(
            widget.id,
            run_id_value,
            'extend',
            lambda cancel_event: _run_authorized_job(
                widget.id, run_id_value, user.id, context.trace_id,
                lambda event: run_extend(request, run_id_value, event), cancel_event, extend=True,
            ),
            attempt_id=started.attempt_id,
        )

    return started
