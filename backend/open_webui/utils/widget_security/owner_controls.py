"""Owner-only projections of existing widget grants, usage and review metadata."""

import time

from fastapi import HTTPException
from sqlalchemy import func, select, update

from open_webui.internal.db import get_async_db
from open_webui.models.chat_widget_crawl import ChatWidgetEvidence
from open_webui.models.chat_widgets import WidgetBudgetLedger, WidgetPolicyChange
from open_webui.models.files import File
from open_webui.models.knowledge import KnowledgeFile
from open_webui.utils.widget_security.actions import action_selection_key, registry
from open_webui.utils.widget_security.budgets import Ledger, operator_limit, scope_for
from open_webui.utils.widget_security.policy import PLATFORM_MESSAGE_LIMIT, PLATFORM_TURN_RATE


def validate_owner_policy(policy):
    if (policy and policy.max_turns_per_minute is not None
            and policy.max_turns_per_minute > operator_limit('WIDGET_TURNS_PER_MINUTE', PLATFORM_TURN_RATE)):
        raise HTTPException(422, 'The turn limit cannot exceed the operator limit')


async def security_summary(widget):
    connectors = {f'server:mcp:{server}' for server in widget.mcp_tool_ids} if widget.mcp_enabled else set()
    if widget.mcp_apps_enabled:
        connectors.update(widget.mcp_app_tool_ids)
    actions = [{'key': action_selection_key(server_id, name), 'label': action.label}
               for server_id, server in registry().items() if server_id in connectors
               for name, action in server.actions.items()]
    now = int(time.time())
    minute = Ledger.window(now, 60)
    day = Ledger.window(now, 86_400)
    scope = scope_for(widget.user_id, widget.id, '', '', '', '')
    async with get_async_db() as db:
        state = await db.scalar(select(WidgetBudgetLedger.state).where(WidgetBudgetLedger.owner_key == scope.owner)) or {}
        sources = (await db.execute(select(ChatWidgetEvidence.item_key, File.filename)
            .join(File, (File.id == ChatWidgetEvidence.file_id) & (File.user_id == widget.user_id))
            .join(KnowledgeFile, (KnowledgeFile.file_id == File.id)
                  & (KnowledgeFile.knowledge_id == ChatWidgetEvidence.collection_id))
            .where(ChatWidgetEvidence.widget_id == widget.id, ChatWidgetEvidence.collection_id == widget.knowledge_id,
                   ChatWidgetEvidence.status == 'published').distinct().limit(256))).all()
        history = (await db.execute(select(WidgetPolicyChange.revision, WidgetPolicyChange.changed_at,
                                           WidgetPolicyChange.changed_fields)
            .where(WidgetPolicyChange.widget_id == widget.id)
            .order_by(WidgetPolicyChange.revision.desc()).limit(10))).all()
    cap = min(PLATFORM_TURN_RATE, operator_limit('WIDGET_TURNS_PER_MINUTE', PLATFORM_TURN_RATE))
    owner_cap = widget.security_policy.max_turns_per_minute if widget.security_policy else None
    spent = sum(state.get(f'{prefix}:{scope.widget}:{day}', (day, 0))[1] for prefix in ('spend', 'job-spend'))
    return {
        'policy': widget.security_policy, 'revision': widget.security_policy_revision,
        'limits': {'message_chars': PLATFORM_MESSAGE_LIMIT, 'turns_per_minute': cap,
                   'effective_turns_per_minute': min(cap, owner_cap) if owner_cap is not None else cap},
        'usage': {'turns': state.get(f'turns:widget:{scope.widget}:{minute}', (minute, 0))[1],
                  'minute_ends_at': minute, 'charged_microdollars_today': spent},
        'actions': actions, 'sources': [{'key': key, 'label': name} for key, name in sources],
        'history': [dict(row._mapping) for row in history],
    }


async def held_reviews(widget_id):
    reason_labels = {
        'extraction_rejected': 'Extraction withheld', 'no_text': 'No extractable text',
        'content_classification': 'Content withheld', 'content_quarantined': 'Content withheld',
        'content_check_unavailable': 'Checks unavailable', 'index_unavailable': 'Indexing unavailable',
    }
    async with get_async_db() as db:
        held = select(ChatWidgetEvidence).filter_by(widget_id=widget_id, status='held')
        count = await db.scalar(select(func.count()).select_from(held.subquery()))
        rows = (await db.scalars(held.order_by(ChatWidgetEvidence.updated_at.desc()).limit(50))).all()
    return {'count': count, 'items': [{'id': row.id, 'kind': row.kind, 'updated_at': row.updated_at,
                                       'reason': reason_labels.get(row.reason, 'Review required')} for row in rows]}


async def dismiss_review(widget_id, review_id):
    async with get_async_db() as db:
        result = await db.execute(update(ChatWidgetEvidence).where(
            ChatWidgetEvidence.widget_id == widget_id, ChatWidgetEvidence.id == review_id,
            ChatWidgetEvidence.status == 'held',
        ).values(status='dismissed', updated_at=int(time.time())))
        await db.commit()
        if result.rowcount != 1:
            raise HTTPException(404, 'Held review is unavailable')
