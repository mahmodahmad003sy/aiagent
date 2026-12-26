// MCP App host with opaque iframe origins and server-authorized RPC.
// Both types of app use the host RPC channel for network effects.
export function mountApp(container, payload, callTool) {
	const frame = document.createElement('iframe');
	frame.title = payload.bridge ? 'MCP App' : 'Private Odoo sign-in';
	frame.setAttribute('sandbox', 'allow-scripts allow-forms');
	frame.referrerPolicy = 'no-referrer';
	frame.style.cssText =
		'display:block;width:100%;height:440px;border:0;border-radius:14px;background:transparent';
	const policy =
		"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; frame-src 'none'; form-action 'none'; base-uri 'none'; object-src 'none'";
	// Policy must precede any app-controlled content, including scripts in <head>.
	frame.srcdoc =
		'<!doctype html><meta http-equiv="Content-Security-Policy" content="' +
		policy +
		'">' +
		payload.html;
	let disposed = false;
	let initialized = false;
	let loaded = false;
	const requests = new Set();
	const expires = Date.now() + 300_000;
	frame.addEventListener('load', () => {
		if (loaded) frame.remove();
		loaded = true;
	});
	function send(message) {
		if (!disposed) frame.contentWindow.postMessage({ jsonrpc: '2.0', ...message }, '*');
	}
	async function receive(event) {
		if (disposed || !frame.isConnected || Date.now() >= expires ||
			event.source !== frame.contentWindow || event.origin !== 'null') return;
		const message = event.data;
		if (!message || message.jsonrpc !== '2.0' || typeof message.method !== 'string') return;
		const reply = (result) => send({ id: message.id, result });
		if (message.method === 'ui/initialize') {
			initialized = true;
			reply({
				protocolVersion: '2026-01-26',
				hostInfo: { name: 'OpenWebUI widget', version: '1.0.0' },
				hostCapabilities: { serverTools: {}, ...(payload.bridge ? { serverResources: {} } : {}) },
				hostContext: {
					theme: matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
					displayMode: 'inline'
				}
			});
		} else if (initialized && message.method === 'ui/notifications/initialized') {
			send({
				method: 'ui/notifications/tool-input',
				params: payload.toolInput || { arguments: {} }
			});
			if (payload.bridge)
				send({ method: 'ui/notifications/tool-result', params: payload.toolResult || {} });
		} else if (initialized && message.method === 'ui/notifications/size-changed') {
			const height = message.params && message.params.height;
			if (Number.isFinite(height)) frame.style.height = Math.min(650, Math.max(200, height)) + 'px';
		} else if (
			initialized &&
			(message.method === 'tools/call' ||
				(payload.bridge && ['resources/read', 'resources/list'].includes(message.method)))
		) {
			const requestId = `${typeof message.id}:${message.id}`;
			const params = message.params;
			if (!['string', 'number'].includes(typeof message.id) || requestId.length > 128 ||
				requests.has(requestId) || requests.size >= 128 || !params ||
				typeof params !== 'object' || Array.isArray(params) ||
				['approval_id', 'approved', 'session_capability', 'app_id', 'request_id'].some((key) => key in params))
				return;
			if (message.method === 'tools/call' && (typeof params.name !== 'string' ||
				params.name.length > 128 || (params.arguments !== undefined &&
					(!params.arguments || typeof params.arguments !== 'object' || Array.isArray(params.arguments)))))
				return;
			requests.add(requestId);
			try {
				const result = await callTool(
					payload.bridge
						? { name: message.method, arguments: params, request_id: requestId }
						: { name: params.name, arguments: params.arguments || {}, request_id: requestId }
				);
				if (payload.bridge && result.error) send({ id: message.id, error: result.error });
				else reply(payload.bridge ? result.result : result);
			} catch {
				reply({
					isError: true,
					content: [{ type: 'text', text: 'The form could not connect. Please try again.' }]
				});
			}
		} else if (message.method === 'ping') reply({});
		else if (message.id !== undefined)
			send({ id: message.id, error: { code: -32601, message: 'This action is not available.' } });
	}
	window.addEventListener('message', receive);
	container.appendChild(frame);
	if (payload.bridge)
		return () => {
			disposed = true;
			window.removeEventListener('message', receive);
			frame.remove();
		};
	const cancel = document.createElement('button');
	cancel.type = 'button';
	cancel.textContent = 'Cancel sign-in';
	cancel.style.cssText =
		'display:block;margin:8px auto;padding:8px 14px;border:1px solid #cdd3dd;border-radius:8px;background:transparent;color:inherit;cursor:pointer';
	cancel.onclick = async () => {
		cancel.disabled = true;
		try {
			await callTool({ name: '__cancel__', arguments: {} });
		} catch {
			cancel.disabled = false;
			cancel.textContent = 'Try cancelling again';
		}
	};
	container.appendChild(cancel);
	return () => {
		disposed = true;
		window.removeEventListener('message', receive);
		frame.remove();
		cancel.remove();
	};
}
