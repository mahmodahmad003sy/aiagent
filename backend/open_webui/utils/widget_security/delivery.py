"""Content approval at the widget's persistence and disclosure boundaries."""

import html
from html.parser import HTMLParser
import re
from time import perf_counter
import unicodedata
from urllib.parse import urlsplit

import markdown

from open_webui.utils.widget_security.credentials import contains_likely_secret, requests_chat_credentials
from open_webui.utils.widget_security.classification import assess_prose, visitor_notice
from open_webui.utils.widget_security.http import authorize, decide
from open_webui.utils.widget_security.pipeline import Attributes, Destination
from open_webui.utils.widget_security.policy import ContentFinding, Operation, Outcome

WIDGET_ERROR_MESSAGE = 'The assistant could not respond. Please try again.'
BLOCKED_REPLY = 'The assistant could not share this response. Please ask another question.'
MAX_ANSWER_BYTES = 64 * 1024
_RAW_TAG = re.compile(r'<\s*(?!https?://)(?:[!?]|/?[a-z][a-z0-9:-]*(?=[\s/>]))', re.I)
_BARE_URL = re.compile(r"(?:https?://|www\.)[^\s<>\[\]\"']+", re.I)


def safe_http_url(url):
    if not isinstance(url, str) or len(url) > 2048 or any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 or char in '\\<>"' for char in url
    ):
        return False
    try:
        parts = urlsplit(url)
        return bool(parts.scheme in {'http', 'https'} and parts.hostname and parts.username is None
                    and parts.password is None and (parts.port is None or parts.port > 0))
    except ValueError:
        return False


def text_is_approved(text, *, assistant=False, private_tools=False):
    """Local check. Adapters keep private form values outside this path."""
    if not isinstance(text, str) or len(text) > MAX_ANSWER_BYTES:
        return False
    normalized = unicodedata.normalize('NFKC', html.unescape(text))
    return (len(text.encode('utf-8', 'replace')) <= MAX_ANSWER_BYTES
            and not contains_likely_secret(normalized, private_tools=private_tools)
            and (not assistant or not requests_chat_credentials(normalized)))


class _AnswerLinks(HTMLParser):
    def __init__(self, urls):
        super().__init__()
        self.urls = urls
        self.valid = True

    def handle_starttag(self, tag, attrs):
        if tag in {'img', 'script', 'iframe', 'object', 'embed', 'form', 'svg', 'video', 'audio'}:
            self.valid = False
        for key, value in attrs:
            if key == 'href' and (not safe_http_url(value) or value not in self.urls):
                self.valid = False


def answer_is_approved(text, urls=()):
    if not text_is_approved(text, assistant=True) or _RAW_TAG.search(html.unescape(text)):
        return False
    urls = frozenset(url for url in urls if safe_http_url(url))
    if any(match.group().rstrip('.,;:!?)') not in urls and match.group() not in urls
           for match in _BARE_URL.finditer(html.unescape(text))):
        return False
    links = _AnswerLinks(urls)
    try:
        links.feed(markdown.markdown(text, extensions=['tables', 'fenced_code']))
        links.close()
    except (RecursionError, ValueError):
        return False
    return links.valid


def approve_input(context, text, *, private_tools=False):
    authorize(context, Operation.ACCEPT_MESSAGE, context.widget_id, Destination.WIDGET,
              Attributes(message_chars=len(text), content_approved=text_is_approved(text, private_tools=private_tools)
                         and not _RAW_TAG.search(html.unescape(text))))
    return text


async def approved_answer(context, text, urls=(), *, previous_scope=None):
    started = perf_counter()
    approved = answer_is_approved(text, urls)
    finding = None
    if approved and context is not None:
        finding = (await assess_prose(context, text, previous=previous_scope, visitor=False)).finding
    for operation, destination in ((Operation.STORE, Destination.WIDGET), (Operation.RELEASE, Destination.VISITOR)):
        decision = decide(context, operation, context.widget_id if context else '', destination,
                          Attributes(content_approved=approved, content_finding=finding),
                          started=started if operation is Operation.STORE else None)
        if decision.outcome is not Outcome.ALLOW:
            if finding is ContentFinding.UNAVAILABLE:
                return visitor_notice(finding, text)
            return BLOCKED_REPLY
    return text


def restored_text(value, role, urls=(), *, private_tools=False):
    if not isinstance(value, str):
        if isinstance(value, list):
            parts = [part if isinstance(part, str) else part.get('text', part.get('content', ''))
                     for part in value if isinstance(part, str) or (
                         isinstance(part, dict) and part.get('type') in (None, 'text', 'input_text', 'output_text'))]
            value = ''.join(part for part in parts if isinstance(part, str))
        else:
            return BLOCKED_REPLY
    if role == 'assistant':
        return value if answer_is_approved(value, urls) else BLOCKED_REPLY
    return value if text_is_approved(value, private_tools=private_tools) and not _RAW_TAG.search(html.unescape(value)) else BLOCKED_REPLY


def app_data_is_approved(value, *, model_bound=False):
    """Check structured data without treating reviewed app markup as chat prose."""
    stack = [value]
    chars = 0
    nodes = 0
    while stack:
        item = stack.pop()
        nodes += 1
        if nodes > 4096:
            return False
        if isinstance(item, str):
            chars += len(item)
            if chars > MAX_ANSWER_BYTES or not text_is_approved(item):
                return False
        elif isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    return False
                normalized = re.sub(r'[^a-z0-9]', '', key.lower()) if model_bound else key.lower().replace('_', '')
                if child not in (None, '') and normalized in {
                    'rpctoken', 'password', 'passcode', 'accesstoken', 'apikey', 'sessioncapability',
                }:
                    return False
                if model_bound and child not in (None, '') and normalized in {
                    'authorization', 'cookie', 'setcookie', 'refreshtoken', 'token', 'secret',
                    'credential', 'credentials', 'privatekey', 'sessionid', 'assertion', 'widgetactiongrants',
                }:
                    return False
                stack.extend((key, child))
        elif isinstance(item, list):
            stack.extend(item)
    return True


def approve_app_data(context, value):
    authorize(context, Operation.RELEASE, context.widget_id, Destination.VISITOR,
              Attributes(content_approved=app_data_is_approved(value)))


def is_widget_chat(data):
    chat = data.get('chat') or {}
    return bool((data.get('meta') or {}).get('widget_session_id')
                or (chat.get('meta') or {}).get('widget_session_id'))


def restored_title(value):
    return value if text_is_approved(value, private_tools=True) and not _RAW_TAG.search(html.unescape(value)) else 'Widget chat'


def project_owner_message(message):
    metadata = message.get('meta')
    metadata = metadata if isinstance(metadata, dict) else {}
    urls = metadata.get('widget_approved_source_urls')
    urls = urls if isinstance(urls, list) else ()
    fields = {key: message[key] for key in ('id', 'parentId', 'childrenIds', 'role', 'timestamp',
                                            'user_id', 'done', 'model', 'models', 'modelIdx') if key in message}
    if error := message.get('error'):
        from open_webui.utils.widget_security.budgets import LIMIT_MESSAGE

        detail = LIMIT_MESSAGE if isinstance(error, dict) and error.get('content') == LIMIT_MESSAGE else WIDGET_ERROR_MESSAGE
        fields.update(content=detail, error={'content': detail})
    else:
        fields['content'] = restored_text(message.get('content', ''), message.get('role'), urls, private_tools=True)
    return fields


def project_owner_turn(turn):
    return {'currentId': turn['currentId'], 'messages': {
        mid: project_owner_message(message) for mid, message in turn['messages'].items()
        if message.get('role') in {'user', 'assistant'}
    }}


def project_owner_chat(data):
    """Keep legacy structured output and errors out of the owner's read view."""
    if not is_widget_chat(data):
        return data
    from open_webui.utils.widget_secrets import collect_secrets, redact

    chat = data['chat']
    if secrets := collect_secrets(chat):
        data, _ = redact(data, secrets)
        chat = data['chat']
    title = restored_title(data.get('title', chat.get('title', 'Widget chat')))
    data['title'] = chat['title'] = title

    history = chat.get('history') or {}
    history['messages'] = {
        key: project_owner_message(message) for key, message in (history.get('messages') or {}).items()
        if isinstance(message, dict) and message.get('role') in {'user', 'assistant'}
    }
    chat['history'] = history
    chat['messages'] = [project_owner_message(message) for message in chat.get('messages') or []
                        if isinstance(message, dict) and message.get('role') in {'user', 'assistant'}]
    return data
