"""Bind widget decisions to HTTP and shared chat handlers."""

from time import perf_counter
from uuid import uuid4

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from open_webui.utils.widget_security.audit import record_decision
from open_webui.utils.widget_security.context import Actor, WidgetContext, build_context, widget_trace
from open_webui.utils.widget_security.pipeline import (
    Attributes, Decision, Destination, Reason, Resource, evaluate,
)
from open_webui.utils.widget_security.policy import Operation, Outcome, PLATFORM_REVISION


def decide(context: WidgetContext | None, operation: Operation, resource_id: str,
           destination: Destination, attributes: Attributes = Attributes(), *, started: float | None = None):
    start = perf_counter() if started is None else started
    resource = Resource(resource_id, context.widget_id, context.owner_id) if context else None
    decision = evaluate(context, operation, resource, destination, attributes)
    record_decision(context, operation, decision, (perf_counter() - start) * 1000)
    return decision


def authorize(context: WidgetContext | None, operation: Operation, resource_id: str,
              destination: Destination, attributes: Attributes = Attributes()):
    decision = decide(context, operation, resource_id, destination, attributes)
    if decision.outcome is Outcome.LIMIT:
        raise HTTPException(413, 'Widget request exceeds its policy limit')
    if decision.reason is Reason.CONTENT_NOT_APPROVED and operation is Operation.ACCEPT_MESSAGE:
        from open_webui.utils.widget_security.identity import PRIVATE_SIGN_IN_REQUIRED

        raise HTTPException(422, PRIVATE_SIGN_IN_REQUIRED)
    if decision.outcome is not Outcome.ALLOW:
        raise HTTPException(403, 'Widget policy denied the operation')
    return decision


def bind_context(request, widget, actor: Actor, **kwargs):
    prior = getattr(request.state, 'widget_security_context', None)
    trace = prior.trace_id if isinstance(prior, WidgetContext) else widget_trace.get()
    context = build_context(widget, actor, trace_id=trace, **kwargs)
    request.state.widget_security_context = context
    return context


def completion_context(request):
    context = getattr(request.state, 'widget_security_context', None)
    scope = getattr(request, 'scope', {})
    path = getattr(scope.get('route'), 'path', scope.get('path'))
    if isinstance(context, WidgetContext):
        return context
    if (context is not None or getattr(request.state, 'widget_session_id', None)
            or path == '/api/v1/widgets/public/chat'):
        authorize(None, Operation.SEND_MODEL, '', Destination.PROVIDER)


def authorize_completion(request, user, model_id, *, initial=False):
    context = completion_context(request)
    if context is None:
        return
    if (context.actor is not Actor.VISITOR or context.owner_id != user.id
            or context.session_id != getattr(request.state, 'widget_session_id', None)
            or (initial and context.model_id != model_id)):
        model_id = ''
    authorize(context, Operation.SEND_MODEL, model_id, Destination.PROVIDER)


def authorize_tool(request, tool, name):
    context = completion_context(request)
    if context is not None:
        authorize(context, Operation.EXECUTE, tool.get('tool_id') or name, Destination.TOOL,
                  Attributes(action_approved=tool.get('widget_dispatch_authorized') is True))


_ROUTE_OPERATIONS = {
    'create_public_widget_chat_message': Operation.ACCEPT_MESSAGE,
    'widget_app_call': Operation.EXECUTE,
    'widget_bridge_call': Operation.EXECUTE,
    'end_public_widget_session': Operation.END_SESSION,
    'resume_public_widget_session': Operation.RELEASE,
    'start_crawl': Operation.READ_RESOURCE,
    'extend_widget_knowledge': Operation.INDEX,
    'upload_widget_knowledge': Operation.INDEX,
}


def record_effect(context, operation, started, *, reason=Reason.ALLOWED, usage=None):
    trace = context.trace_id if context else widget_trace.get() or uuid4().hex
    revision = f'{PLATFORM_REVISION}.{context.revision}' if context else None
    outcome = Outcome.ALLOW if reason is Reason.ALLOWED else Outcome.DENY
    decision = Decision(outcome, reason, trace, revision)
    record_decision(context, operation, decision, (perf_counter() - started) * 1000, usage)


class WidgetRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        operation = _ROUTE_OPERATIONS.get(self.endpoint.__name__)

        async def route(request):
            token = widget_trace.set(uuid4().hex)
            start = perf_counter()
            try:
                return await handler(request)
            except RequestValidationError:
                if operation:
                    record_effect(None, operation, start, reason=Reason.REQUEST_REJECTED)
                raise HTTPException(422, 'Invalid widget request') from None
            except HTTPException as error:
                if operation:
                    context = getattr(request.state, 'widget_security_context', None)
                    reason = Reason.EFFECT_FAILED if error.status_code >= 500 else Reason.REQUEST_REJECTED
                    record_effect(context, operation, start, reason=reason)
                raise
            except Exception:
                if operation:
                    context = getattr(request.state, 'widget_security_context', None)
                    record_effect(context, operation, start, reason=Reason.EFFECT_FAILED)
                raise HTTPException(500, 'The widget request could not be completed') from None
            finally:
                widget_trace.reset(token)

        return route
