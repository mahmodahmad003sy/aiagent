"""Exercise the shipped widget across documents with a loopback-only fake API."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


ASSETS = Path(__file__).resolve().parents[2] / 'backend/open_webui/static/widget'


class SessionNavigationTest(unittest.TestCase):
    def test_navigation_replays_history_and_reload_starts_fresh(self):
        requests = []
        reloaded = threading.Event()
        hidden = threading.Event()

        class FixtureSite(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body, mime='application/json'):
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urlsplit(self.path).path
                if path in ('/first', '/next'):
                    self.reply(b'<body><script src="/widget.js" data-widget-id="fixture" '
                               b'data-token="fixture-token"></script></body>', 'text/html')
                elif path in ('/widget.js', '/markdown.js'):
                    asset = 'chat-widget.js' if path == '/widget.js' else 'markdown.js'
                    self.reply((ASSETS / asset).read_bytes(), 'text/javascript')
                elif path == '/api/v1/widgets/public/config':
                    self.reply(b'{"name":"Fixture","theme":{}}')
                else:
                    self.send_error(404)

            def do_POST(self):
                path = urlsplit(self.path).path
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((path, body))
                if path.endswith('/chat'):
                    self.reply(b'{"session_id":"fixture-tab","session_capability":"fixture-capability","content":"First answer"}')
                elif path.endswith('/session/resume'):
                    self.reply(b'{"active":true,"messages":[{"role":"assistant","content":"Fixture replay"}]}')
                elif path.endswith('/session/end'):
                    self.send_response(204)
                    self.end_headers()
                    if body['reason'] == 'page_reload':
                        reloaded.set()
                    if body['reason'] == 'page_hide':
                        hidden.set()
                else:
                    self.send_error(404)

        with ThreadingHTTPServer(('127.0.0.1', 0), FixtureSite) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            origin = f'http://127.0.0.1:{server.server_port}'
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(channel='msedge', args=[
                        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                    ])
                    page = browser.new_page()
                    page.goto(origin + '/first')
                    page.locator('.owui-launcher').click()
                    page.context.set_offline(True)
                    page.locator('.owui-input').fill('Offline fixture question')
                    page.locator('.owui-send').click()
                    page.get_by_text('Something went wrong. Please try again.', exact=True).wait_for()
                    page.context.set_offline(False)
                    page.locator('.owui-input').fill('Fixture question')
                    page.locator('.owui-send').click()
                    page.get_by_text('First answer', exact=True).wait_for()
                    page.wait_for_function("navigator.locks.query().then(locks => locks.held.some(lock => lock.name.endsWith(':fixture-tab')))")
                    with page.expect_popup() as popup_info:
                        page.evaluate("window.open('/next', 'widget-fixture-duplicate')")
                    duplicate = popup_info.value
                    duplicate.wait_for_function("JSON.parse(sessionStorage.getItem('owui_chat_widget_session_fixture')).session_id === null")
                    duplicate.close()
                    page.goto(origin + '/next')
                    page.get_by_text('Fixture replay', exact=True).wait_for()
                    self.assertTrue(hidden.wait(5), 'Missing page-hide beacon')
                    page.reload()
                    page.locator('.owui-launcher').wait_for()
                    self.assertTrue(reloaded.wait(5), 'Missing reload beacon')
                    self.assertIsNone(page.evaluate(
                        "JSON.parse(sessionStorage.getItem('owui_chat_widget_session_fixture')).session_id"))
                    browser.close()
            finally:
                server.shutdown()
                worker.join()
        chats = [body for path, body in requests if path.endswith('/chat')]
        resumes = [body for path, body in requests if path.endswith('/session/resume')]
        self.assertEqual(len(chats), 1)
        self.assertEqual(resumes, [{'widget_id': 'fixture', 'session_id': 'fixture-tab',
                                    'session_capability': 'fixture-capability',
                                    'visitor_id': chats[0]['visitor_id']}])
        for path, body in requests:
            if path.endswith('/session/end'):
                self.assertEqual((body['visitor_id'], body['session_id']), (chats[0]['visitor_id'], 'fixture-tab'))
