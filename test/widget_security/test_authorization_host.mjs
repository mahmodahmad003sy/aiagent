import assert from 'node:assert/strict';
import test from 'node:test';
import { mountApp } from '../../scripts/widget-apps.js';

test('S05-04 accepts RPC only from the bound opaque frame', async () => {
	const listeners = new Set();
	const posted = [];
	const container = () => ({ appendChild(child) { child.isConnected = true; } });
	const elements = [];
	globalThis.document = {
		createElement() {
			const element = {
				style: {},
				setAttribute() {},
				addEventListener() {},
				remove() { this.isConnected = false; },
				contentWindow: { postMessage: (body) => posted.push(body) }
			};
			elements.push(element);
			return element;
		}
	};
	globalThis.window = {
		addEventListener: (type, listener) => listeners.add(listener),
		removeEventListener: (type, listener) => listeners.delete(listener)
	};
	globalThis.matchMedia = () => ({ matches: false });
	const calls = [];
	const mount = (id) => mountApp(container(), {
		bridge: true, id, html: '<p>Fixture</p>', csp: { connectDomains: ['https://other.example.invalid'] }
	}, async (action) => {
		calls.push([id, action]);
		return { result: {} };
	});
	const closeA = mount('frame-a');
	const closeB = mount('frame-b');
	try {
		const [a, b] = elements;
		const send = (source, origin, id, method, params) =>
			Promise.all(Array.from(listeners, (listener) =>
				listener({ source, origin, data: { jsonrpc: '2.0', id, method, params } })));
		assert.match(a.srcdoc, /connect-src 'none'/);
		assert.doesNotMatch(a.srcdoc, /other\.example/);
		await send(a.contentWindow, 'null', 1, 'ui/initialize');
		await send(b.contentWindow, 'null', 2, 'ui/initialize');
		await send(a.contentWindow, 'null', 3, 'tools/call', { name: 'lookup', app_id: 'frame-b' });
		await send(b.contentWindow, 'https://other.example.invalid', 4, 'tools/call', { name: 'lookup' });
		await send({}, 'null', 5, 'tools/call', { name: 'lookup' });
		await send(a.contentWindow, 'null', 6, 'tools/call', { name: 'lookup', approved: true });
		assert.deepEqual(calls, []);
		await send(b.contentWindow, 'null', 7, 'tools/call', { name: 'lookup', arguments: {} });
		await send(b.contentWindow, 'null', 7, 'tools/call', { name: 'lookup', arguments: {} });
		assert.deepEqual(calls, [['frame-b', {
			name: 'tools/call', arguments: { name: 'lookup', arguments: {} }, request_id: 'number:7'
		}]]);
	} finally {
		closeA();
		closeB();
	}
});
