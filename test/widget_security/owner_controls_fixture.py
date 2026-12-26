"""Stage 09 owner controls against the disposable SQLite chat database."""

import asyncio
from types import SimpleNamespace


async def check_stage09(check, owner, other, request, create_widget, evidence_widget):
    from fastapi import HTTPException
    from pydantic import ValidationError
    from open_webui.models.chat_widgets import ChatWidgets, ChatWidgetUpdateForm
    from open_webui.routers import widget_crawl, widgets
    from open_webui.utils.widget_evidence import active_evidence, record_review
    from open_webui.utils.widget_security import budgets
    from open_webui.utils.widget_security.context import Actor, build_context

    widget = await create_widget(owner, 'stage 09 legacy', enabled=False)
    other = SimpleNamespace(id=other.id, role='user')
    context = build_context(widget, Actor.OWNER, user=owner)
    await record_review(context, 'test-collection', 'test-key', 'upload', 'a' * 64, 'held', 'content_quarantined')
    for policy in ({'max_message_chars': 20_001}, {'moderation_enabled': False},
                   {'scope_notices': {'unavailable_en': 'Replace mandatory failure'}}):
        with check.assertRaises(ValidationError):
            ChatWidgetUpdateForm(security_policy=policy, expected_policy_revision=0)
    with check.assertRaises(ValidationError):
        ChatWidgetUpdateForm(security_policy={})
    for handler in (widget_crawl.get_widget_reviews, widgets.get_widget_security):
        with check.assertRaises(HTTPException) as failure:
            await handler(widget.id, user=other, db=None)
        check.assertEqual(failure.exception.status_code, 404)
    review = (await widget_crawl.get_widget_reviews(widget.id, user=owner, db=None))['items'][0]
    check.assertEqual(set(review), {'id', 'kind', 'reason', 'updated_at'})
    with check.assertRaises(HTTPException):
        await widget_crawl.dismiss_widget_review(widget.id, review['id'], user=other, db=None)

    # Both requests use revision zero. The database, rather than a process lock,
    # decides which request can publish the next revision.
    async def save(limit):
        return await widgets.update_widget_by_id(
            request(), widget.id,
            ChatWidgetUpdateForm(expected_policy_revision=0, security_policy={'max_message_chars': limit}),
            user=owner, db=None,
        )

    outcomes = await asyncio.gather(save(100), save(200), return_exceptions=True)
    accepted = [item for item in outcomes if not isinstance(item, Exception)]
    conflicts = [item for item in outcomes if isinstance(item, HTTPException)]
    check.assertEqual(len(accepted), 1, outcomes)
    check.assertEqual([item.status_code for item in conflicts], [409])
    summary = await widgets.get_widget_security(widget.id, user=owner, db=None)
    check.assertEqual(summary['revision'], 1)
    check.assertEqual(summary['policy'].max_message_chars, accepted[0].security_policy.max_message_chars)
    check.assertEqual(summary['history'][0]['changed_fields'], ['max_message_chars'])
    check.assertGreater(accepted[0].session_epoch, widget.session_epoch)
    check.assertFalse(accepted[0].enabled)
    check.assertFalse(accepted[0].mcp_enabled or accepted[0].mcp_apps_enabled)
    check.assertEqual(accepted[0].theme, widget.theme)
    check.assertEqual(accepted[0].token, widget.token)
    restored = await ChatWidgets.update_widget_by_id_and_user_id(
        widget.id, owner.id, ChatWidgetUpdateForm(expected_policy_revision=1, security_policy=None),
    )
    check.assertIsNone(restored.security_policy)
    check.assertEqual(restored.security_policy_revision, 2)
    scope = budgets.scope_for(owner.id, widget.id, 'one', 'network', 'session', 'fixture09-one',
                              max_turns_per_minute=1)
    await budgets.ledger.admit(scope)
    try:
        with check.assertRaises(budgets.BudgetExceeded):
            await budgets.ledger.admit(budgets.scope_for(
                owner.id, widget.id, 'two', 'network', 'different-session', 'fixture09-two',
                max_turns_per_minute=1,
            ))
        check.assertEqual((await widgets.get_widget_security(widget.id, user=owner, db=None))['usage']['turns'], 1)
    finally:
        await budgets.ledger.release(scope)
    await widget_crawl.dismiss_widget_review(widget.id, review['id'], user=owner, db=None)
    check.assertEqual((await widget_crawl.get_widget_reviews(widget.id, user=owner, db=None))['count'], 0)

    evidence_widget = await ChatWidgets.get_widget_by_id(evidence_widget.id)
    session = SimpleNamespace(id='fixture09-active', visitor_id='fixture09-visitor', widget_id=evidence_widget.id)
    prior = build_context(evidence_widget, Actor.VISITOR, session=session)
    check.assertTrue(await active_evidence(prior))
    changed = await ChatWidgets.update_widget_by_id_and_user_id(
        evidence_widget.id, owner.id,
        ChatWidgetUpdateForm(expected_policy_revision=evidence_widget.security_policy_revision,
                             security_policy={'allowed_knowledge_items': []}),
    )
    check.assertEqual(await active_evidence(prior), {})
    check.assertEqual(await active_evidence(build_context(changed, Actor.VISITOR, session=session)), {})
    print('Stage 09 owner controls and concurrent revision checks passed')
