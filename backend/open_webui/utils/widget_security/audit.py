"""Minimal audit records and sanitization of widget request logs."""

import hmac
import json
import logging
import secrets
from datetime import datetime, timezone

from open_webui.utils.widget_security.context import WidgetContext, widget_trace
from open_webui.utils.widget_security.pipeline import Decision
from open_webui.utils.widget_security.policy import Operation


log = logging.getLogger(__name__)
_scope_key = secrets.token_bytes(32)


def record_decision(context: WidgetContext | None, operation: Operation | str, decision: Decision,
                    latency_ms: float, usage: dict | None = None):
    try:
        operation_name = Operation(operation).value
    except (ValueError, TypeError):
        operation_name = 'unknown'

    scope = None
    if context:
        key = f'{context.owner_id}\0{context.widget_id}'.encode()
        scope = hmac.digest(_scope_key, key, 'sha256').hex()[:32]
    usage = usage if isinstance(usage, dict) else {}
    event = {
        'time': datetime.now(timezone.utc).isoformat(),
        'trace_id': decision.trace_id,
        'scope': scope,
        'operation': operation_name,
        'reason': decision.reason.value,
        'decision': decision.outcome.value,
        'policy_revision': decision.policy_revision,
        'latency_ms': round(latency_ms, 3),
        'usage': {key: usage[key] for key in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                  if type(usage.get(key)) is int and usage[key] >= 0},
    }
    if decision.observed_classifier is not None:
        event['observed_classifier'] = decision.observed_classifier.value
    log.info('%s', json.dumps(event, separators=(',', ':')))


class WidgetLogFilter(logging.Filter):
    def filter(self, record):
        trace = widget_trace.get()
        if trace is None or record.name in {log.name, 'uvicorn.access'}:
            return True
        if record.levelno < logging.WARNING:
            return False
        record.msg = 'Widget request diagnostic (trace_id=%s)'
        record.args = (trace,)
        record.exc_info = record.exc_text = record.stack_info = None
        return True


class WidgetAccessLogFilter(logging.Filter):
    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path = args[2].partition('?')[0]
            if '/api/v1/widgets/' in path or path.endswith('/api/v1/widgets') or '/preview/' in path:
                record.args = (*args[:2], path, *args[3:])
        return True


def install_log_filters(secret_key: str):
    global _scope_key
    log.setLevel(logging.INFO)
    if secret_key:
        _scope_key = hmac.digest(secret_key.encode(), b'open-webui/widget-audit-scope', 'sha256')
    factory = logging.getLogRecordFactory()
    if not getattr(factory, '_widget_protected', False):
        redaction = WidgetLogFilter()

        def protected_record(*args, **kwargs):
            record = factory(*args, **kwargs)
            if not redaction.filter(record):
                record.msg, record.args = 'Widget request diagnostic suppressed', ()
                record.exc_info = record.exc_text = record.stack_info = None
            return record

        protected_record._widget_protected = True
        logging.setLogRecordFactory(protected_record)
    for handler in logging.getLogger().handlers:
        if not any(isinstance(item, WidgetLogFilter) for item in handler.filters):
            handler.addFilter(WidgetLogFilter())
    logger = logging.getLogger('uvicorn.access')
    if not any(isinstance(item, WidgetAccessLogFilter) for item in logger.filters):
        logger.addFilter(WidgetAccessLogFilter())
