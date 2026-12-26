"""Build context exclusively from records resolved by authenticated adapters."""

from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from uuid import uuid4

from open_webui.utils.widget_security.policy import PolicyOverride


class Actor(StrEnum):
    VISITOR = 'visitor'
    OWNER = 'owner'
    JOB = 'job'


@dataclass(frozen=True, slots=True)
class WidgetContext:
    actor: Actor
    actor_id: str | None
    widget_id: str
    owner_id: str
    model_id: str
    knowledge_id: str | None
    policy: PolicyOverride
    revision: int
    trace_id: str
    session_id: str | None = None
    job_id: str | None = None
    turn_id: str | None = None


def build_context(widget, actor: Actor, *, user=None, session=None, job=None, turn_id=None, trace_id=None):
    if actor is Actor.VISITOR:
        if session is not None and session.widget_id != widget.id:
            return None
        actor_id = session.visitor_id if session else None
    elif actor in (Actor.OWNER, Actor.JOB):
        if (user is None or user.role not in {'user', 'admin'}
                or (user.id != widget.user_id and user.role != 'admin')):
            return None
        if actor is Actor.JOB and (job is None or job.widget_id != widget.id):
            return None
        actor_id = user.id
    else:
        return None

    return WidgetContext(
        actor=actor, actor_id=actor_id, widget_id=widget.id, owner_id=widget.user_id,
        model_id=widget.model_id, knowledge_id=widget.knowledge_id,
        policy=PolicyOverride.model_validate(widget.security_policy or {}),
        revision=widget.security_policy_revision, trace_id=trace_id or uuid4().hex,
        session_id=session.id if session else None, job_id=job.id if job else None, turn_id=turn_id,
    )


# Propagates into the background tasks created by a widget request. Context is attached
# to request.state separately for shared handlers that need an authorization record.
widget_trace: ContextVar[str | None] = ContextVar('widget_trace', default=None)
