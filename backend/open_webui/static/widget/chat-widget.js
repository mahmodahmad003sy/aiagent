(function () {
	'use strict';

	var script = document.currentScript;
	if (!script) {
		var scripts = document.querySelectorAll('script[data-widget-id][data-token]');
		script = scripts[scripts.length - 1];
	}
	if (!script) return;

	var markdownScriptUrl = new URL('markdown.js', script.src || window.location.href).href;
	var widgetId = script.getAttribute('data-widget-id') || '';
	var token = script.getAttribute('data-token') || '';
	var apiBase = (script.getAttribute('data-api-base') || window.location.origin).replace(/\/$/, '');
	var forceDebug = script.getAttribute('data-debug') === 'true';
	var mountId = 'owui-chat-widget-' + widgetId;

	if (!widgetId || !token || document.getElementById(mountId)) return;

	var FONT_STACKS = {
		system: 'Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
		arial: 'Arial,Helvetica,sans-serif',
		verdana: 'Verdana,Geneva,sans-serif',
		tahoma: 'Tahoma,Geneva,sans-serif',
		trebuchet: '"Trebuchet MS",Helvetica,sans-serif',
		georgia: 'Georgia,serif',
		times: '"Times New Roman",Times,serif',
		courier: '"Courier New",Courier,monospace'
	};
	var LAUNCHER_RADIUS = { circle: '999px', rounded: '16px', square: '6px' };

	var storageKey = 'owui_chat_widget_' + widgetId;
	var tabKey = 'owui_chat_widget_session_' + widgetId;
	// visitor_id is remembered per browser. session_id (the conversation, and with it any tool
	// login) is kept per tab in sessionStorage: moving to another page of the site continues the
	// chat, while a reload, a closed tab or "New chat" starts a new one.
	var state = loadState();
	var tabState = loadTabState();
	var sessionId = null;
	var sessionCapability = null;
	var tabLease = Promise.resolve(true);
	var releaseTabLease = null;
	var isResuming = false;
	var config = null;
	var configPromise = null;
	var isOpen = false;
	var isSending = false;
	var isReady = false;
	var unreadCount = 0;

	var root = document.createElement('div');
	root.id = mountId;
	root.className = 'owui-widget';
	root.classList.add('owui-loading');
	root.innerHTML =
		'<button class="owui-launcher" type="button" aria-label="Open chat" aria-expanded="false">' +
		'<svg class="owui-launcher-chat" viewBox="0 0 24 24" aria-hidden="true"><path d="M5.5 4A3.5 3.5 0 0 0 2 7.5v5A3.5 3.5 0 0 0 5.5 16H7v3.2a.8.8 0 0 0 1.3.62L13.08 16h5.42A3.5 3.5 0 0 0 22 12.5v-5A3.5 3.5 0 0 0 18.5 4h-13Zm0 2h13A1.5 1.5 0 0 1 20 7.5v5a1.5 1.5 0 0 1-1.5 1.5h-6.12L9 16.7V14H5.5A1.5 1.5 0 0 1 4 12.5v-5A1.5 1.5 0 0 1 5.5 6Z"/></svg>' +
		'<svg class="owui-launcher-close" viewBox="0 0 24 24" aria-hidden="true"><path d="m6.4 5 5.6 5.6L17.6 5 19 6.4 13.4 12l5.6 5.6-1.4 1.4-5.6-5.6L6.4 19 5 17.6l5.6-5.6L5 6.4 6.4 5Z"/></svg>' +
		'<span class="owui-badge" aria-hidden="true"></span>' +
		'</button>' +
		'<section class="owui-panel" aria-label="Chat widget" aria-live="polite" role="dialog">' +
		'<header class="owui-header"><div class="owui-brand"><div class="owui-avatar"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5.5 4A3.5 3.5 0 0 0 2 7.5v5A3.5 3.5 0 0 0 5.5 16H7v3.2a.8.8 0 0 0 1.3.62L13.08 16h5.42A3.5 3.5 0 0 0 22 12.5v-5A3.5 3.5 0 0 0 18.5 4h-13Z"/></svg></div><div class="owui-heading"><div class="owui-title">Chat</div><div class="owui-status"><span class="owui-status-dot"></span><span class="owui-subtitle">Connecting</span></div></div></div><div class="owui-actions"><button class="owui-new-chat" type="button" aria-label="New chat" title="New chat"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M11 5h2v6h6v2h-6v6h-2v-6H5v-2h6V5Z"/></svg></button><button class="owui-close" type="button" aria-label="Close chat"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6.4 5 5.6 5.6L17.6 5 19 6.4 13.4 12l5.6 5.6-1.4 1.4-5.6-5.6L6.4 19 5 17.6l5.6-5.6L5 6.4 6.4 5Z"/></svg></button></div></header>' +
		'<div class="owui-messages"></div>' +
		'<form class="owui-form"><textarea class="owui-input" rows="1" placeholder="Type a message" aria-label="Message"></textarea><button class="owui-expand-input" type="button" aria-label="Expand message box" title="Expand message box" aria-expanded="false"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5M3 3l6 6m12-6-6 6M3 21l6-6m12 6-6-6"/></svg></button><button class="owui-send" type="submit" aria-label="Send message"><svg class="owui-send-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3.4 20.4 21.2 12 3.4 3.6 3 10.2l10.4 1.8L3 13.8l.4 6.6Z"/></svg><span class="owui-send-spinner" aria-hidden="true"></span></button></form>' +
		'<p class="owui-ai-notice">AI-generated answers may contain mistakes. Please verify important information.</p>' +
		'</section>';

	document.documentElement.appendChild(root);
	injectStyles();

	var launcher = root.querySelector('.owui-launcher');
	var closeButton = root.querySelector('.owui-close');
	var newChatButton = root.querySelector('.owui-new-chat');
	var messages = root.querySelector('.owui-messages');
	var form = root.querySelector('.owui-form');
	var input = root.querySelector('.owui-input');
	var sendButton = root.querySelector('.owui-send');
	var expandInput = root.querySelector('.owui-expand-input');
	var inputExpanded = false;
	expandInput.addEventListener('click', function () {
		inputExpanded = !inputExpanded;
		expandInput.setAttribute('aria-expanded', String(inputExpanded));
		expandInput.setAttribute(
			'aria-label',
			inputExpanded ? 'Collapse message box' : 'Expand message box'
		);
		expandInput.title = inputExpanded ? 'Collapse message box' : 'Expand message box';
		resizeInput();
		input.focus();
	});
	var title = root.querySelector('.owui-title');
	var subtitle = root.querySelector('.owui-subtitle');
	var badge = root.querySelector('.owui-badge');

	launcher.addEventListener('click', function () {
		setOpen(!isOpen);
	});
	closeButton.addEventListener('click', function () {
		setOpen(false);
	});
	newChatButton.addEventListener('click', function () {
		if (isSending) return;
		startNewChat('new_chat');
		input.focus();
	});
	// Reload, tab close and moving to another page all fire pagehide, and the browser cannot tell
	// them apart. The server keeps the chat for a short grace period: the next page of the site
	// resumes it, a reload ends it at once, and if nothing comes back the tab was closed.
	window.addEventListener('pagehide', function () {
		if (sessionId) sendSessionEvent(sessionId, 'page_hide');
		if (releaseTabLease) releaseTabLease();
	});
	window.addEventListener('pageshow', function (event) {
		// Restored from the back/forward cache: cancel the pending end and keep the chat on screen.
		if (event.persisted && sessionId) {
			tabLease = claimTabLease(sessionId);
			tabLease.then(function (owned) {
				if (owned) resumeSession(false);
				else resetConversation('duplicate_tab');
			});
		}
	});
	document.addEventListener('keydown', function (event) {
		if (event.key === 'Escape' && isOpen) setOpen(false);
	});
	input.addEventListener('keydown', function (event) {
		if (event.key === 'Enter' && !event.shiftKey) {
			event.preventDefault();
			if (form.requestSubmit) {
				form.requestSubmit();
			} else {
				form.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
			}
		}
	});
	input.addEventListener('input', resizeInput);
	form.addEventListener('submit', function (event) {
		event.preventDefault();
		sendMessage();
	});

	setInputEnabled(false);
	updateLauncher();
	startup();

	function startup() {
		var stored = tabState.session_id || null;
		var configReady = loadConfig();
		if (stored && tabState.session_capability) {
			isResuming = true;
			tabLease = claimTabLease(stored);
			Promise.all([configReady, tabLease]).then(function (results) {
				if (!results[1]) {
					isResuming = false;
					resetConversation('duplicate_tab');
					setInputEnabled(isReady);
					return;
				}
				sessionId = stored;
				sessionCapability = tabState.session_capability;
				if (navigationType() === 'reload') {
					endSession('page_reload');
					isResuming = false;
					setInputEnabled(isReady);
					return;
				}
				if (tabState.open) setOpen(true, true);
				resumeSession(true);
			});
		} else if (stored) {
			saveTabState();
		}
	}

	function claimTabLease(id) {
		if (!navigator.locks || !navigator.locks.request) return Promise.resolve(false);
		return new Promise(function (resolve) {
			navigator.locks.request(tabKey + ':' + id, { ifAvailable: true }, function (lock) {
				if (!lock) return resolve(false);
				return new Promise(function (release) {
					releaseTabLease = release;
					resolve(true);
				});
			}).catch(function () { resolve(false); });
		});
	}

	function navigationType() {
		try {
			var entries =
				window.performance &&
				performance.getEntriesByType &&
				performance.getEntriesByType('navigation');
			if (entries && entries[0] && entries[0].type) return entries[0].type;
		} catch (error) {
			// Fall through to the legacy API.
		}
		try {
			if (window.performance && performance.navigation && performance.navigation.type === 1)
				return 'reload';
		} catch (error) {
			// Unknown: treat as a normal navigation.
		}
		return 'navigate';
	}

	function loadTabState() {
		try {
			return JSON.parse(window.sessionStorage.getItem(tabKey) || '{}') || {};
		} catch (error) {
			return {};
		}
	}

	function saveTabState() {
		try {
			window.sessionStorage.setItem(
				tabKey,
				JSON.stringify({ session_id: sessionId, session_capability: navigator.locks ? sessionCapability : null, open: isOpen })
			);
		} catch (error) {
			// Without sessionStorage the chat lasts for this page only.
		}
	}

	function loadState() {
		var next = { visitor_id: null };
		try {
			var parsed = JSON.parse(window.localStorage.getItem(storageKey) || '{}');
			next.visitor_id = parsed.visitor_id || null;
		} catch (error) {
			// Storage can be blocked by the host page.
		}
		if (!next.visitor_id) next.visitor_id = cryptoRandomId();
		// Older versions stored session_id here; rewriting the entry drops it.
		saveState(next);
		return next;
	}

	function saveState(value) {
		try {
			window.localStorage.setItem(
				storageKey,
				JSON.stringify({ visitor_id: (value || state).visitor_id })
			);
		} catch (error) {
			// Storage can be blocked by the host page. The widget still works for the active tab.
		}
	}

	function cryptoRandomId() {
		if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
		return 'visitor_' + Math.random().toString(36).slice(2) + Date.now().toString(36);
	}

	function debugEnabled() {
		if (forceDebug || (config && config.debug_logs)) return true;
		try {
			return window.localStorage.getItem('owui_widget_debug') === '1';
		} catch (error) {
			return false;
		}
	}

	function debugLog(event, fields) {
		if (!debugEnabled() || !window.console) return;
		var parts = ['[OWUI Widget] ' + event];
		Object.keys(fields || {}).forEach(function (key) {
			var value = fields[key];
			if (value !== undefined && value !== null && value !== '') parts.push(key + '=' + value);
		});
		console.info(parts.join(' '));
	}

	function shortId(id) {
		return id ? String(id).slice(0, 8) : '';
	}

	function setSession(id, info) {
		if (!id) return;
		if (id === sessionId) {
			if (info && info.session_capability) {
				sessionCapability = info.session_capability;
				saveTabState();
			}
			return;
		}
		var previous = sessionId;
		if (releaseTabLease) releaseTabLease();
		sessionId = id;
		sessionCapability = info && info.session_capability || null;
		// Browsers without Web Locks can use the current page but cannot restore a copied grant.
		tabLease = navigator.locks ? claimTabLease(id) : Promise.resolve(true);
		saveTabState();
		var previousEnd = info && info.previous_session_end;
		if (previous && previousEnd) {
			// The server refused to continue the old conversation (idle timeout, ...).
			debugLog('session.end', { session: shortId(previous), reason: previousEnd });
			if (previousEnd === 'idle_timeout') {
				addNotice('Your previous chat expired, so a new chat was started.');
			}
		}
		debugLog('session.start', { session: shortId(id), widget: shortId(widgetId) });
	}

	// Tells the server the conversation is over: it is closed for good and any tool login
	// (e.g. an MCP account login) made in it is dropped. Works during page unload.
	function endSession(reason) {
		if (!sessionId) return;
		var ending = sessionId;
		sendSessionEvent(ending, reason);
		if (releaseTabLease) releaseTabLease();
		sessionId = null;
		sessionCapability = null;
		saveTabState();
		debugLog('session.end', { session: shortId(ending), reason: reason });
	}

	// reason "page_hide" only starts the server's grace period; any other reason ends the chat.
	function sendSessionEvent(id, reason) {
		if (reason === 'page_hide') debugLog('session.hide', { session: shortId(id) });
		var url = apiBase + '/api/v1/widgets/public/session/end?token=' + encodeURIComponent(token);
		// text/plain keeps this a simple CORS request, so it needs no preflight.
		var body = JSON.stringify({
			widget_id: widgetId,
			session_id: id,
			session_capability: sessionCapability,
			visitor_id: state.visitor_id,
			reason: reason
		});
		var sent = false;
		try {
			if (navigator.sendBeacon) {
				sent = navigator.sendBeacon(url, new Blob([body], { type: 'text/plain' }));
			}
		} catch (error) {
			sent = false;
		}
		if (!sent) {
			try {
				fetch(url, {
					method: 'POST',
					keepalive: true,
					headers: { 'Content-Type': 'text/plain' },
					body: body
				}).catch(function () {});
			} catch (error) {
				// Nothing else to try; the server's idle timeout ends the conversation later.
			}
		}
	}

	function resetConversation(reason) {
		if (releaseTabLease) releaseTabLease();
		sessionId = null;
		sessionCapability = null;
		saveTabState();
		renderMessages([]);
		debugLog('chat.reset', { reason: reason });
	}

	function renderMessages(list) {
		messages.innerHTML = '';
		if (config && config.welcome_message) {
			addMessage('assistant', config.welcome_message, { quiet: true });
		}
		list.forEach(function (item) {
			var role = item.error ? 'error' : item.role === 'user' ? 'user' : 'assistant';
			var node = addMessage(role, item.content || '', { quiet: true, created_at: item.created_at });
			if (role === 'assistant')
				addFeedback(node, item.id, sessionId, item.feedback_vote, item.feedback);
		});
	}

	// Continues this tab's chat on a new page: cancels the server's pending end and shows the
	// conversation again (credentials already masked). The tool login stays in place.
	function resumeSession(render) {
		var resuming = sessionId;
		if (!resuming) return;
		isResuming = true;
		setInputEnabled(false);
		debugLog('session.resume', { session: shortId(resuming) });

		fetch(apiBase + '/api/v1/widgets/public/session/resume', {
			method: 'POST',
			headers: {
				Accept: 'application/json',
				'Content-Type': 'application/json',
				'X-Widget-Token': token
			},
			body: JSON.stringify({
				widget_id: widgetId,
				session_id: resuming,
				session_capability: sessionCapability,
				visitor_id: state.visitor_id
			})
		})
			.then(function (response) {
				if (!response.ok) throw new Error('Resume failed (' + response.status + ')');
				return response.json();
			})
			.then(function (data) {
				if (sessionId !== resuming) return;
				if (!data.active) {
					debugLog('session.end', {
						session: shortId(resuming),
						reason: data.previous_session_end || 'ended'
					});
					resetConversation('resume_inactive');
					if (data.previous_session_end === 'idle_timeout') {
						addNotice('Your previous chat expired, so a new chat was started.');
					}
					return;
				}
				var list = data.messages || [];
				setSession(resuming, data);
				if (render) renderMessages(list);
				debugLog('session.resumed', { session: shortId(resuming), messages: list.length });
			})
			.catch(function (error) {
				// Keep the session id: the next message lets the server decide whether it continues.
				debugLog('session.resume_error', {
					session: shortId(resuming),
					error: error && error.message
				});
			})
			.finally(function () {
				isResuming = false;
				setInputEnabled(isReady);
			});
	}

	function startNewChat(reason) {
		endSession(reason);
		resetConversation(reason);
	}

	function addNotice(text) {
		var node = document.createElement('div');
		node.className = 'owui-notice';
		node.textContent = text;
		var last = messages.lastElementChild;
		// Place it above the visitor's pending message so it reads in order.
		var anchor = last && last.previousElementSibling;
		if (anchor && anchor.classList.contains('owui-user')) {
			messages.insertBefore(node, anchor);
		} else {
			messages.appendChild(node);
		}
		scrollMessages();
	}

	function setOpen(next, restoring) {
		isOpen = next;
		root.classList.toggle('owui-open', isOpen);
		saveTabState();
		debugLog(isOpen ? 'panel.open' : 'panel.close', { session: shortId(sessionId) });
		if (isOpen) {
			unreadCount = 0;
			loadConfig();
			// Re-opening on a new page must not grab focus (it would pop up the phone keyboard).
			if (!restoring) {
				setTimeout(function () {
					input.focus();
				}, 80);
			}
		}
		updateLauncher();
	}

	function updateLauncher() {
		launcher.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
		launcher.setAttribute('aria-label', isOpen ? 'Close chat' : 'Open chat');
		if (!badge) return;
		if (isOpen || unreadCount < 1) {
			badge.textContent = '';
			badge.classList.remove('owui-badge-visible');
			return;
		}
		badge.textContent = unreadCount > 9 ? '9+' : String(unreadCount);
		badge.classList.add('owui-badge-visible');
	}

	function loadConfig() {
		if (config) return Promise.resolve(config);
		if (configPromise) return configPromise;

		isReady = false;
		setInputEnabled(false);
		setStatus('Connecting');
		root.classList.remove('owui-unavailable');

		configPromise = fetch(
			apiBase + '/api/v1/widgets/public/config?widget_id=' + encodeURIComponent(widgetId),
			{
				headers: {
					Accept: 'application/json',
					'X-Widget-Token': token
				}
			}
		)
			.then(function (response) {
				if (!response.ok) throw new Error('Unable to load widget');
				return response.json();
			})
			.then(function (data) {
				config = data;
				debugLog('config.loaded', {
					widget: shortId(widgetId),
					visitor: shortId(state.visitor_id)
				});
				title.textContent = data.name || 'Chat';
				applyTheme(data.theme);
				isReady = true;
				setStatus('Online');
				setInputEnabled(true);
				if (data.welcome_message && messages.children.length === 0) {
					addMessage('assistant', data.welcome_message, { quiet: true });
				}
				return data;
			})
			.catch(function (error) {
				debugLog('config.error', { error: error && error.message });
				isReady = false;
				root.classList.add('owui-unavailable');
				setStatus('Unavailable');
				setInputEnabled(false);
				if (messages.children.length === 0) {
					addMessage('error', 'This chat is unavailable right now.', { quiet: true });
				}
			})
			.finally(function () {
				configPromise = null;
				root.classList.remove('owui-loading');
			});

		return configPromise;
	}

	function sendMessage() {
		var text = input.value.trim();
		if (!text || isSending || isResuming) return;

		if (!isReady) {
			loadConfig();
			return;
		}

		input.value = '';
		resizeInput();
		var assistant = addMessage('assistant', '', { streaming: true, quiet: true });
		isSending = true;
		root.classList.add('owui-sending');
		setInputEnabled(false);
		setStatus('Typing');
		newChatButton.disabled = true;
		debugLog('message.send', { session: shortId(sessionId) || 'new', chars: text.length });

		fetch(apiBase + '/api/v1/widgets/public/chat', {
			method: 'POST',
			headers: {
				Accept: 'text/event-stream, application/json',
				'Content-Type': 'application/json',
				'X-Widget-Token': token
			},
			body: JSON.stringify({
				widget_id: widgetId,
				visitor_id: state.visitor_id,
				session_id: sessionId,
				session_capability: sessionCapability,
				request_id: cryptoRandomId(),
				message: text,
				stream: true
			})
		})
			.then(function (response) {
				if (response.status === 422) {
					setMessageText(assistant, 'Keep passwords and verification codes in the private sign-in form, if available.');
					return;
				}
				if (!response.ok) throw new Error('Message failed (' + response.status + ')');
				var userMessage = addMessage('user', text, { quiet: true });
				messages.insertBefore(userMessage, assistant);
				var contentType = response.headers.get('content-type') || '';
				if (contentType.indexOf('text/event-stream') !== -1 && response.body) {
					return readStream(response, assistant, userMessage);
				}
				return response.json().then(function (data) {
					if (data.session_id) setSession(data.session_id, data);
					setMessageText(assistant, data.content || '');
					setMessageTime(userMessage, data.created_at);
					setMessageTime(assistant, data.assistant_created_at);
					if (data.error) assistant.classList.add('owui-error');
					else addFeedback(assistant, data.assistant_message_id, data.session_id);
					debugLog('message.done', {
						session: shortId(sessionId),
						chars: (data.content || '').length
					});
					if (data.content && !isOpen) bumpUnread();
				});
			})
			.catch(function (error) {
				debugLog('message.error', { session: shortId(sessionId), error: error && error.message });
				assistant.classList.add('owui-error');
				setMessageText(assistant, 'Something went wrong. Please try again.');
				if (!isOpen) bumpUnread();
			})
			.finally(function () {
				assistant.classList.remove('owui-streaming');
				isSending = false;
				newChatButton.disabled = false;
				root.classList.remove('owui-sending');
				setInputEnabled(isReady);
				setStatus(isReady ? 'Online' : 'Unavailable');
				if (isOpen) input.focus();
			});
	}

    function showActionConfirmation(container, challenge, expectedSession, signal) {
        return new Promise(function (resolve) {
            if (!challenge || !/^[a-f0-9]{32}$/.test(challenge.id) || !container.isConnected) {
                resolve(null);
                return;
            }
            var prompt = document.createElement('div');
            prompt.setAttribute('role', 'group');
            prompt.setAttribute('aria-label', 'Confirm widget action');
            var summary = document.createElement('p');
            summary.textContent = challenge.effect + ' on ' + challenge.target + ' at ' + challenge.destination;
            prompt.appendChild(summary);
            container.appendChild(prompt);
            var timeout = setTimeout(function () { finish(null); }, 90000);
            function finish(result) {
                clearTimeout(timeout);
                prompt.remove();
                if (signal) signal.removeEventListener('abort', onAbort);
                resolve(result);
            }
            function onAbort() { finish(null); }
            if (signal) signal.addEventListener('abort', onAbort, { once: true });
            [true, false].forEach(function (approved) {
                var button = document.createElement('button');
                button.type = 'button';
                button.textContent = approved ? 'Confirm action' : 'Decline';
                button.onclick = function (event) {
                    if (!event.isTrusted || !prompt.isConnected || sessionId !== expectedSession) return;
                    prompt.querySelectorAll('button').forEach(function (control) { control.disabled = true; });
                    fetch(apiBase + '/api/v1/widgets/public/action/confirm', {
                        method: 'POST', headers: {'Content-Type': 'application/json', 'X-Widget-Token': token},
                        signal: signal,
                        body: JSON.stringify({widget_id: widgetId, session_id: sessionId, visitor_id: state.visitor_id,
                            session_capability: sessionCapability, approval_id: challenge.id, approved: approved})
                    }).then(function (response) {
                        finish(response.ok && approved ? challenge.id : null);
                    }).catch(function () { finish(null); });
                };
                prompt.appendChild(button);
            });
        });
    }

    function showPrivateApp(assistant, payload) {
        var container = document.createElement('div');
        container.className = 'owui-private-app';
        assistant.appendChild(container);
        setStatus(payload.bridge ? 'App ready' : 'Sign in to continue');
        if (!window.OpenWebUIWidgetMarkdown || !window.OpenWebUIWidgetMarkdown.mountApp) {
            container.textContent = 'The sign-in form could not load. Please reload the page and try again.';
            return function () { container.remove(); };
        }
        var appSession = sessionId;
        var controller = new AbortController();
        var dispose = window.OpenWebUIWidgetMarkdown.mountApp(container, payload, function (params) {
            return tabLease.then(function (owned) {
                if (!owned || !sessionCapability || sessionId !== appSession) throw new Error('Sign-in unavailable');
                var body = {widget_id: widgetId, session_id: sessionId, visitor_id: state.visitor_id,
                    session_capability: sessionCapability, request_id: params.request_id,
                    app_id: payload.id, name: params.name, arguments: params.arguments || {}};
                function submit(approvalId) {
                    if (approvalId) body.approval_id = approvalId;
                    return fetch(apiBase + (payload.bridge ? '/api/v1/widgets/public/bridge/call' : '/api/v1/widgets/public/app/call'), {
                        method: 'POST', headers: {'Content-Type': 'application/json', 'X-Widget-Token': token},
                        signal: controller.signal, body: JSON.stringify(body)
                    }).then(function (response) {
                        if (response.ok) return response.json();
                        if (!payload.bridge || response.status !== 409 || approvalId) throw new Error('App unavailable');
                        return response.json().then(function (data) {
                            return showActionConfirmation(container, data.detail && data.detail.widget_action_confirmation,
                                appSession, controller.signal);
                        }).then(function (approvedId) {
                            if (!approvedId) throw new Error('Action was not confirmed');
                            return submit(approvedId);
                        });
                    });
                }
                return submit(null);
            });
        });
        scrollMessages();
        return function () { controller.abort(); dispose(); container.remove(); };
    }

	function readStream(response, assistant, userMessage) {
		var reader = response.body.getReader();
		var decoder = new TextDecoder();
		var buffer = '';
		var fullText = '';
        var privateApps = {};

		function pump() {
			return reader.read().then(function (result) {
				if (result.done) {
					if (buffer.trim()) processEvent(buffer);
					return;
				}
				buffer += decoder.decode(result.value, { stream: true });
				var index;
				while ((index = buffer.indexOf('\n\n')) !== -1) {
					processEvent(buffer.slice(0, index));
					buffer = buffer.slice(index + 2);
				}
				return pump();
			});
		}

		function processEvent(eventText) {
			eventText.split('\n').forEach(function (line) {
				line = line.trim();
				if (line.indexOf('data:') !== 0) return;
				var payload = line.slice(5).trim();
				if (!payload || payload === '[DONE]') return;
				try {
					var data = JSON.parse(payload);
					if (data.widget && data.widget.session_id) {
						setSession(data.widget.session_id, data.widget);
						setMessageTime(userMessage, data.widget.created_at);
						return;
					}
                    if (data.widget_bridge_app) {
                        data.widget_bridge_app.bridge = true;
                        var disposeBridge = showPrivateApp(assistant, data.widget_bridge_app);
                        var observer = new MutationObserver(function () {
                            if (!assistant.isConnected) { disposeBridge(); observer.disconnect(); }
                        });
                        observer.observe(messages, {childList: true});
                        return;
                    }
                    if (data.widget_app) {
                        privateApps[data.widget_app.id] = showPrivateApp(assistant, data.widget_app);
                        return;
                    }
                    if (data.widget_action_confirmation) {
                        showActionConfirmation(assistant, data.widget_action_confirmation, sessionId);
                        scrollMessages();
                        return;
                    }
                    if (data.widget_app_closed) {
                        var closeApp = privateApps[data.widget_app_closed.id];
                        if (closeApp) { setTimeout(closeApp, 500); delete privateApps[data.widget_app_closed.id]; }
                        setStatus('Continuing your request');
                        return;
                    }
					if (data.widget_saved) {
						setMessageTime(assistant, data.widget_saved.created_at);
						if (!assistant.classList.contains('owui-error'))
							addFeedback(assistant, data.widget_saved.id, data.widget_saved.session_id);
						return;
					}
					if (data.widget_status) {
						debugLog('stream.tool', { session: shortId(sessionId), tool: data.widget_status.name });
						setStatus('Using tools');
						return;
					}
					if (data.widget_final) {
						fullText = data.widget_final.content || fullText;
						setMessageText(assistant, fullText);
						debugLog('stream.done', { session: shortId(sessionId), chars: fullText.length });
						return;
					}
					if (data.widget_error) {
						debugLog('stream.error', { session: shortId(sessionId) });
						assistant.classList.add('owui-error');
						fullText = data.widget_error.message || 'Something went wrong. Please try again.';
						setMessageText(assistant, fullText);
						return;
					}
					var delta = extractDelta(data);
					if (delta) {
						setStatus('Typing');
						fullText += delta;
						setMessageText(assistant, fullText);
					}
				} catch (error) {
					// Ignore non-JSON SSE comments or provider-specific keepalives.
				}
			});
		}

		return pump().finally(function () { Object.keys(privateApps).forEach(function (id) { privateApps[id](); }); }).then(function () {
			if (fullText && !isOpen) bumpUnread();
		});
	}

	function extractDelta(data) {
		var choice = data && data.choices && data.choices[0];
		if (!choice) return '';
		if (choice.delta && typeof choice.delta.content === 'string') return choice.delta.content;
		if (choice.message && typeof choice.message.content === 'string') return choice.message.content;
		if (typeof choice.text === 'string') return choice.text;
		return '';
	}

	function addMessage(role, text, options) {
		var opts = options || {};
		var node = document.createElement('div');
		node.className = 'owui-message owui-' + role;
		if (opts.streaming) node.classList.add('owui-streaming');

		var bubble = document.createElement('div');
		bubble.className = 'owui-bubble';
		node.appendChild(bubble);
		paintMessage(node, text || '');
		setMessageTime(node, opts.created_at || Date.now() / 1000);
		messages.appendChild(node);

		if (!opts.quiet && role !== 'user' && !isOpen) bumpUnread();
		scrollMessages();
		return node;
	}

	function setMessageTime(node, timestamp) {
		if (!timestamp) return;
		var time = node.querySelector('time');
		if (!time) {
			time = document.createElement('time');
			time.className = 'owui-time';
			node.appendChild(time);
		}
		var date = new Date(timestamp * 1000);
		time.dateTime = date.toISOString();
		time.title = date.toLocaleString();
		time.textContent = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
	}

	function addFeedback(node, messageId, conversationId, vote, feedback) {
		var theme = (config && config.theme) || {};
		if (theme.feedback_enabled === false || !messageId || node.querySelector('.owui-feedback'))
			return;
		feedback = feedback || {};
		var savedVote = vote || null;
		var savedDetails = feedback;
		var area = document.createElement('div');
		area.className =
			'owui-feedback' + (theme.feedback_style === 'labels' ? ' owui-feedback-labels' : '');
		area.innerHTML =
			'<div class="owui-votes" role="group" aria-label="Was this answer helpful?">' +
			'<button type="button" data-vote="1" aria-label="Helpful" title="Helpful"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 10v11H3V10h4Zm0 0 5-8a3 3 0 0 1 2 3l-1 5h6a2 2 0 0 1 2 2l-1 7a2 2 0 0 1-2 2H7"/></svg><span class="owui-vote-label">Helpful</span></button>' +
			'<button type="button" data-vote="-1" aria-label="Not helpful" title="Not helpful"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 10v11H3V10h4Zm0 0 5-8a3 3 0 0 1 2 3l-1 5h6a2 2 0 0 1 2 2l-1 7a2 2 0 0 1-2 2H7"/></svg><span class="owui-vote-label">Not helpful</span></button>' +
			'<button type="button" class="owui-details-toggle" hidden>Add details</button></div>' +
			'<div class="owui-feedback-details" hidden><div class="owui-score-field"><div>Score (optional)</div><div class="owui-stars" role="group" aria-label="Score (optional)">' +
			[1, 2, 3, 4, 5]
				.map(function (value) {
					return (
						'<button type="button" data-score="' +
						value +
						'" aria-label="' +
						value +
						(value === 1 ? ' star' : ' stars') +
						'" title="' +
						value +
						' out of 5"><svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d="m12 3 2.8 5.7 6.3.9-4.5 4.4 1.1 6.2L12 17.3l-5.7 2.9 1.1-6.2L2.9 9.6l6.3-.9Z"/></svg></button>'
					);
				})
				.join('') +
			'</div><span class="owui-score-hint">Choose a star; click it again to clear.</span></div>' +
			'<label>Comment (optional)<textarea maxlength="2000" rows="2" aria-label="Comment (optional)" placeholder="What worked, or what could be improved?"></textarea></label>' +
			'<small>Your feedback is shared with the chatbot owner. Avoid including private information.</small>' +
			'<button type="button" class="owui-feedback-save">Save details</button></div><div class="owui-feedback-status" role="status"></div>';
		node.appendChild(area);
		var buttons = area.querySelectorAll('[data-vote]');
		var details = area.querySelector('.owui-feedback-details');
		var toggle = area.querySelector('.owui-details-toggle');
		var score = feedback.score || null;
		var stars = area.querySelectorAll('[data-score]');
		function renderStars() {
			stars.forEach(function (star) {
				star.setAttribute('aria-pressed', String(Number(star.dataset.score) === score));
				star.classList.toggle('owui-star-filled', Number(star.dataset.score) <= score);
			});
		}
		stars.forEach(function (star) {
			star.addEventListener('click', function () {
				var value = Number(star.dataset.score);
				score = score === value ? null : value;
				renderStars();
			});
		});
		renderStars();
		var time = node.querySelector('time');
		if (time) area.querySelector('.owui-votes').prepend(time);
		var comment = area.querySelector('textarea');
		var status = area.querySelector('[role="status"]');
		comment.value = feedback.comment || '';
		area.querySelector('.owui-score-field').hidden = theme.feedback_score === false;
		comment.parentElement.hidden = theme.feedback_comment === false;
		function refresh() {
			buttons.forEach(function (button) {
				button.setAttribute('aria-pressed', String(Number(button.dataset.vote) === savedVote));
			});
			toggle.hidden =
				!savedVote || (theme.feedback_score === false && theme.feedback_comment === false);
		}
		function save(nextVote, withDetails) {
			var controls = area.querySelectorAll('button, select, textarea');
			controls.forEach(function (control) {
				control.disabled = true;
			});
			status.textContent = 'Saving...';
			var nextDetails = withDetails ? { score: score, comment: comment.value } : savedDetails;
			fetch(apiBase + '/api/v1/widgets/public/feedback', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json', 'X-Widget-Token': token },
				body: JSON.stringify({
					widget_id: widgetId,
					session_id: conversationId,
					session_capability: sessionCapability,
					visitor_id: state.visitor_id,
					message_id: messageId,
					vote: nextVote,
					score: nextDetails.score || null,
					comment: nextDetails.comment || null
				})
			})
				.then(function (response) {
					if (!response.ok) throw new Error('Feedback could not be saved');
					return response.json();
				})
				.then(function (data) {
					savedVote = data.vote;
					savedDetails = data;
					status.textContent = 'Saved';
					setTimeout(function () {
						if (status.textContent === 'Saved') status.textContent = '';
					}, 2200);
					if (withDetails) {
						details.hidden = true;
						toggle.setAttribute('aria-expanded', 'false');
					}
					refresh();
				})
				.catch(function () {
					status.textContent = 'Could not save feedback. Please try again.';
				})
				.finally(function () {
					controls.forEach(function (control) {
						control.disabled = false;
					});
				});
		}
		buttons.forEach(function (button) {
			button.addEventListener('click', function () {
				save(Number(button.dataset.vote), false);
			});
		});
		toggle.setAttribute('aria-expanded', 'false');
		toggle.addEventListener('click', function () {
			details.hidden = !details.hidden;
			toggle.setAttribute('aria-expanded', String(!details.hidden));
		});
		area.querySelector('.owui-feedback-save').addEventListener('click', function () {
			save(savedVote, true);
		});
		refresh();
	}

    function paintMessage(node, text) {
        var bubble = node.querySelector('.owui-bubble');
        bubble._widgetText = text || '';
        if (node.classList.contains('owui-assistant') && window.OpenWebUIWidgetMarkdown) {
            bubble.replaceChildren(window.OpenWebUIWidgetMarkdown.renderMarkdown(bubble._widgetText));
            bubble.classList.add('owui-markdown');
        } else bubble.textContent = bubble._widgetText;
    }

    function loadMarkdown() {
        if (window.OpenWebUIWidgetMarkdown) return;
        var library = document.createElement('script');
        library.src = markdownScriptUrl;
        library.async = true;
        if (script.nonce) library.nonce = script.nonce;
        library.onload = function () {
            root.querySelectorAll('.owui-assistant').forEach(function (node) {
                var bubble = node.querySelector('.owui-bubble');
                paintMessage(node, bubble._widgetText || '');
            });
        };
        // Keep plain text usable if the host's content policy blocks the library.
        document.head.appendChild(library);
    }
    loadMarkdown();

	function setMessageText(node, text) {
        paintMessage(node, text);
		scrollMessages();
	}

	function bumpUnread() {
		unreadCount += 1;
		updateLauncher();
	}

	function setInputEnabled(enabled) {
		enabled = enabled && !isResuming;
		input.disabled = !enabled;
		sendButton.disabled = !enabled || isSending;
		root.classList.toggle('owui-ready', enabled);
	}

	function setStatus(text) {
		subtitle.textContent =
			config && config.theme && config.theme.header_subtitle && text === 'Online'
				? config.theme.header_subtitle
				: text;
		root.setAttribute('data-status', text.toLowerCase());
	}

	function applyTheme(theme) {
		theme = theme || {};
		var vars = {
			'--owui-primary': theme.primary_color || '#111827',
			'--owui-on-primary': theme.primary_text_color || '#ffffff',
			'--owui-header-bg': theme.header_background_color || '#ffffff',
			'--owui-header-fg': theme.header_text_color || '#111827',
			'--owui-bg': theme.background_color || '#fafafa',
			'--owui-assistant-bg': theme.assistant_bubble_color || '#ffffff',
			'--owui-assistant-fg': theme.assistant_text_color || '#111827',
			'--owui-user-bg': theme.user_bubble_color || '#111827',
			'--owui-user-fg': theme.user_text_color || '#ffffff',
			'--owui-font': FONT_STACKS[theme.font_family] || FONT_STACKS.system,
			'--owui-font-size': (theme.font_size || 14) + 'px',
			'--owui-panel-radius': (theme.panel_radius != null ? theme.panel_radius : 12) + 'px',
			'--owui-bubble-radius': (theme.bubble_radius != null ? theme.bubble_radius : 12) + 'px',
			'--owui-launcher-radius': LAUNCHER_RADIUS[theme.launcher_shape] || LAUNCHER_RADIUS.circle,
			'--owui-launcher-size': (theme.launcher_size || 58) + 'px',
			'--owui-offset-x': (theme.offset_x != null ? theme.offset_x : 20) + 'px',
			'--owui-offset-y': (theme.offset_y != null ? theme.offset_y : 20) + 'px',
			'--owui-panel-width': (theme.panel_width || 390) + 'px',
			'--owui-panel-height': (theme.panel_height || 640) + 'px'
		};
		Object.keys(vars).forEach(function (key) {
			root.style.setProperty(key, vars[key]);
		});

		root.classList.toggle('owui-left', theme.position === 'left');
		root.classList.toggle('owui-hide-status', theme.show_status === false);
		input.placeholder = theme.input_placeholder || 'Type a message';
		if (theme.header_title) title.textContent = theme.header_title;

		if (theme.avatar_url) {
			setAvatarImage(root.querySelector('.owui-avatar'), theme.avatar_url, 'owui-avatar-img');
			if (theme.launcher_icon === 'avatar') {
				launcher.classList.add('owui-launcher-has-img');
				setAvatarImage(launcher, theme.avatar_url, 'owui-launcher-img');
			}
		}
	}

	function setAvatarImage(container, src, className) {
		var img = container.querySelector('img.' + className);
		if (!img) {
			img = document.createElement('img');
			img.className = className;
			img.alt = '';
			container.insertBefore(img, container.firstChild);
		}
		img.src = src;
	}

	function scrollMessages() {
		messages.scrollTop = messages.scrollHeight;
	}

	function resizeInput() {
		input.style.height = 'auto';
		var limit = inputExpanded
			? Math.max(112, Math.min(280, root.querySelector('.owui-panel').clientHeight * 0.45))
			: 112;
		input.style.maxHeight = limit + 'px';
		input.style.height =
			Math.min(Math.max(input.scrollHeight, inputExpanded ? limit : 42), limit) + 'px';
	}

	function injectStyles() {
		if (document.getElementById('owui-chat-widget-styles')) return;
		var style = document.createElement('style');
		style.id = 'owui-chat-widget-styles';
		style.textContent =
			'.owui-widget{position:fixed;right:var(--owui-offset-x,20px);bottom:var(--owui-offset-y,20px);z-index:2147483000;font-family:var(--owui-font);color:#111827;letter-spacing:0}' +
			'.owui-widget *{box-sizing:border-box}.owui-widget button,.owui-widget textarea{font:inherit;letter-spacing:0}' +
			'.owui-ai-notice{flex-shrink:0;margin:0;padding:0 12px 10px;background:#fff;color:#4b5563;font-size:11px;line-height:1.5;text-align:center;white-space:normal;overflow-wrap:anywhere}' +
			'.owui-loading{visibility:hidden}' +
			'.owui-launcher{position:relative;width:var(--owui-launcher-size,58px);height:var(--owui-launcher-size,58px);border:0;border-radius:var(--owui-launcher-radius,999px);background:var(--owui-primary,#111827);color:var(--owui-on-primary,#fff);overflow:hidden;box-shadow:0 16px 38px rgba(0,0,0,.22);display:flex;align-items:center;justify-content:center;cursor:pointer;transition:transform .16s ease,box-shadow .16s ease,background .16s ease}' +
			'.owui-launcher:hover{transform:translateY(-1px);box-shadow:0 18px 44px rgba(0,0,0,.28)}.owui-launcher:focus-visible{outline:3px solid rgba(37,99,235,.35);outline-offset:3px}.owui-launcher svg{width:27px;height:27px;fill:currentColor;transition:opacity .16s ease,transform .16s ease}' +
			'.owui-launcher-close{position:absolute;opacity:0;transform:scale(.82) rotate(-12deg)}.owui-open .owui-launcher-chat{opacity:0;transform:scale(.82) rotate(12deg)}.owui-open .owui-launcher-close{opacity:1;transform:scale(1) rotate(0)}' +
			'.owui-badge{position:absolute;right:-3px;top:-3px;min-width:19px;height:19px;padding:0 5px;border-radius:999px;background:#dc2626;color:#fff;border:2px solid #fff;font-size:11px;font-weight:700;line-height:15px;display:none;align-items:center;justify-content:center}.owui-badge-visible{display:flex}' +
			'.owui-panel{position:absolute;right:0;bottom:calc(var(--owui-launcher-size,58px) + 18px);width:min(var(--owui-panel-width,390px),calc(100vw - 32px));height:min(var(--owui-panel-height,640px),calc(100vh - 112px));background:#fff;border:1px solid rgba(17,24,39,.1);border-radius:var(--owui-panel-radius,12px);box-shadow:0 24px 70px rgba(0,0,0,.22);display:flex;flex-direction:column;overflow:hidden;opacity:0;pointer-events:none;transform:translateY(10px) scale(.98);transform-origin:bottom right;transition:opacity .16s ease,transform .16s ease}' +
			'.owui-open .owui-panel{opacity:1;pointer-events:auto;transform:translateY(0) scale(1)}' +
			'.owui-left{left:var(--owui-offset-x,20px);right:auto}.owui-left .owui-panel{left:0;right:auto;transform-origin:bottom left}.owui-hide-status .owui-status{display:none}' +
			'.owui-header{height:62px;flex:0 0 62px;display:flex;align-items:center;justify-content:space-between;padding:0 14px;border-bottom:1px solid #eef0f3;background:var(--owui-header-bg,#fff)}.owui-brand{min-width:0;display:flex;align-items:center;gap:10px}.owui-avatar{width:36px;height:36px;border-radius:10px;background:var(--owui-primary,#111827);color:var(--owui-on-primary,#fff);overflow:hidden;display:flex;align-items:center;justify-content:center;flex:0 0 auto}.owui-avatar svg{width:19px;height:19px;fill:currentColor}.owui-avatar-img{width:100%;height:100%;object-fit:cover;display:block}.owui-avatar-img~svg{display:none}.owui-heading{min-width:0}.owui-title{max-width:250px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:calc(var(--owui-font-size,14px) + 1px);font-weight:650;line-height:1.2;color:var(--owui-header-fg,#111827)}.owui-status{display:flex;align-items:center;gap:6px;margin-top:3px}.owui-status-dot{width:7px;height:7px;border-radius:999px;background:#9ca3af}.owui-ready .owui-status-dot{background:#16a34a}.owui-unavailable .owui-status-dot{background:#dc2626}.owui-sending .owui-status-dot{background:#2563eb;animation:owuiPulse 1s infinite}.owui-subtitle{font-size:12px;color:var(--owui-header-fg,#6b7280);opacity:.7;line-height:1.2}' +
			'.owui-close{width:34px;height:34px;flex:0 0 34px;border:0;border-radius:8px;background:transparent;color:var(--owui-header-fg,#4b5563);display:flex;align-items:center;justify-content:center;cursor:pointer}.owui-close:hover,.owui-new-chat:hover:not(:disabled){background:#f3f4f6}.owui-close:focus-visible{outline:3px solid rgba(37,99,235,.25);outline-offset:1px}.owui-close svg{width:19px;height:19px;fill:currentColor}' +
			'.owui-actions{display:flex;align-items:center;gap:2px;flex:0 0 auto}' +
			'.owui-new-chat{width:34px;height:34px;flex:0 0 34px;border:0;border-radius:8px;background:transparent;color:var(--owui-header-fg,#4b5563);display:flex;align-items:center;justify-content:center;cursor:pointer}' +
			'.owui-new-chat:disabled{opacity:.4;cursor:default}' +
			'.owui-new-chat:focus-visible{outline:3px solid rgba(37,99,235,.25);outline-offset:1px}' +
			'.owui-new-chat svg{width:20px;height:20px;fill:currentColor}' +
			'.owui-notice{align-self:center;max-width:90%;font-size:12px;line-height:1.4;color:#6b7280;text-align:center;padding:2px 8px}' +
			'.owui-message{flex-direction:column;align-items:flex-start}.owui-message.owui-user{align-items:flex-end}.owui-time{font-size:11px;color:#64748b;margin:3px 2px}.owui-feedback{max-width:90%;font-size:12px;color:#334155}.owui-votes{display:flex;flex-wrap:wrap;gap:5px}.owui-feedback button{font:inherit;cursor:pointer;border:1px solid #cbd5e1;border-radius:6px;background:#fff;color:#334155;padding:6px 8px;min-height:32px}.owui-feedback button[aria-pressed=true]{background:#e2e8f0;border-color:#475569}.owui-feedback button:disabled{opacity:.6;cursor:wait}.owui-feedback button:focus-visible{outline:2px solid #2563eb;outline-offset:2px}.owui-feedback [hidden]{display:none}.owui-feedback-details{margin-top:8px;padding:10px;background:#fff;border:1px solid #cbd5e1;border-radius:8px}.owui-feedback label{display:block;margin-bottom:8px}.owui-feedback select,.owui-feedback textarea{display:block;width:100%;box-sizing:border-box;margin-top:4px;padding:6px;border:1px solid #cbd5e1;border-radius:5px;background:#fff;color:#111827;font:inherit}.owui-feedback small{display:block;margin-bottom:8px}.owui-feedback-status{font-size:11px;margin-top:4px}.owui-streaming .owui-feedback{display:none}' +
			'.owui-feedback{max-width:82%;color:var(--owui-assistant-fg,#475569)}.owui-votes{gap:2px;align-items:center}.owui-feedback button{display:inline-flex;align-items:center;justify-content:center;gap:5px;min-width:30px;min-height:30px;padding:5px;border-color:transparent;border-radius:8px;background:transparent;color:inherit;transition:background .15s,color .15s,transform .15s}.owui-feedback button:hover:not(:disabled),.owui-feedback button:focus-visible{background:rgba(128,128,128,.12);transform:scale(1.08)}.owui-feedback button:active:not(:disabled){transform:scale(.96)}.owui-time{display:inline-block;transition:color .15s,transform .15s;transform-origin:left center}.owui-time:hover{color:var(--owui-assistant-fg,#334155);transform:scale(1.05)}@media(prefers-reduced-motion:reduce){.owui-feedback button,.owui-time{transition:none!important;transform:none!important}}.owui-feedback button[aria-pressed=true]{background:rgba(128,128,128,.16);border-color:transparent;color:var(--owui-primary,#111827)}.owui-feedback button svg{width:16px;height:16px;flex-shrink:0}.owui-feedback [data-vote="-1"] svg{transform:rotate(180deg)}.owui-vote-label{display:none}.owui-feedback-labels .owui-vote-label{display:inline}.owui-feedback .owui-details-toggle{font-size:11px;padding:4px 7px;opacity:.8}.owui-feedback-details{width:250px;max-width:100%;border-color:rgba(128,128,128,.2);box-shadow:0 4px 18px rgba(0,0,0,.04);border-radius:12px}.owui-feedback-status:empty{display:none}.owui-feedback-status{margin-top:2px;opacity:.7}.owui-feedback .owui-feedback-save{background:var(--owui-primary,#111827);color:var(--owui-on-primary,#fff);padding:5px 10px}.owui-feedback small{font-size:10px;line-height:1.4;color:#64748b}@media(pointer:coarse){.owui-feedback button{min-width:36px;min-height:36px}}' +
			'.owui-feedback .owui-time{flex-shrink:0;margin-right:6px}.owui-votes{flex-wrap:nowrap}.owui-feedback{max-width:100%}.owui-stars{display:flex;flex-wrap:nowrap;gap:2px;margin-top:4px}.owui-feedback .owui-stars button{color:#94a3b8;background:transparent;border:0;min-width:32px;min-height:32px}.owui-feedback .owui-stars svg{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:1.5}.owui-feedback .owui-stars .owui-star-filled{color:#d97706}.owui-feedback .owui-star-filled svg{fill:currentColor}.owui-score-hint{display:block;font-size:10px;color:#64748b;margin:3px 0 10px}.owui-expand-input{flex:0 0 28px;width:28px;height:42px;display:flex;align-items:center;justify-content:center;background:transparent;border:0;border-radius:8px;color:#64748b;cursor:pointer}.owui-expand-input:hover{background:#f1f5f9}.owui-expand-input:focus-visible{outline:2px solid #2563eb}.owui-input{overflow-y:auto}' +
			'.owui-messages{flex:1;overflow:auto;padding:14px;display:flex;flex-direction:column;gap:10px;background:var(--owui-bg,#fafafa);scrollbar-width:thin}.owui-message{display:flex;min-width:0}.owui-user{justify-content:flex-end}.owui-assistant,.owui-error{justify-content:flex-start}.owui-bubble{max-width:82%;white-space:pre-wrap;overflow-wrap:anywhere;border-radius:var(--owui-bubble-radius,12px);padding:9px 11px;font-size:var(--owui-font-size,14px);line-height:1.45;background:var(--owui-assistant-bg,#fff);border:1px solid #eceff3;color:var(--owui-assistant-fg,#111827);box-shadow:0 1px 2px rgba(17,24,39,.04)}.owui-user .owui-bubble{background:var(--owui-user-bg,#111827);color:var(--owui-user-fg,#fff);border-color:var(--owui-user-bg,#111827)}.owui-error .owui-bubble{background:#fff1f2;border-color:#fecdd3;color:#9f1239}' +
			'.owui-markdown{white-space:normal;min-width:0}.owui-markdown p{margin:0 0 .7em}.owui-markdown>:last-child{margin-bottom:0}.owui-markdown ul,.owui-markdown ol{margin:.5em 0;padding-left:1.5em}.owui-markdown ul{list-style:disc}.owui-markdown ol{list-style:decimal}.owui-markdown li{margin:.25em 0}.owui-markdown a[href]{color:var(--owui-primary,#2563eb);text-decoration:underline}.owui-markdown a:focus-visible{outline:2px solid currentColor}.owui-markdown pre{white-space:pre;overflow:auto;padding:10px;background:rgba(128,128,128,.1);border-radius:6px}.owui-markdown code{font-family:monospace}.owui-markdown blockquote{border-left:3px solid #94a3b8;margin:.5em 0;padding-left:10px}.owui-table-scroll{overflow-x:auto;max-width:100%;margin:.5em 0}.owui-markdown table{border-collapse:collapse;width:max-content;min-width:100%;font-size:.92em}.owui-markdown th,.owui-markdown td{border:1px solid #94a3b8;padding:6px 8px;text-align:left;vertical-align:top;min-width:90px;max-width:280px;overflow-wrap:normal;word-break:normal}.owui-markdown th:first-child,.owui-markdown td:first-child{min-width:3em}.owui-markdown th{font-weight:650;background:rgba(113,75,103,.09);position:sticky;top:0}.owui-markdown tbody tr:nth-child(even){background:rgba(128,128,128,.045)}.owui-markdown td{line-height:1.55}.owui-table-scroll{border:1px solid rgba(128,128,128,.25);border-radius:10px;max-height:420px}.owui-table-scroll:focus-visible{outline:2px solid var(--owui-primary,#714b67);outline-offset:2px}.owui-private-app{width:100%;min-width:0;margin:12px 0}.owui-markdown h1,.owui-markdown h2,.owui-markdown h3{font-size:1.1em;font-weight:600;margin:.7em 0}' +
			'.owui-streaming .owui-bubble:empty:after{content:"";display:inline-block;width:7px;height:7px;border-radius:999px;background:#9ca3af;animation:owuiPulse 1s infinite}.owui-form{display:flex;align-items:flex-end;gap:8px;padding:10px;border-top:1px solid #eef0f3;background:#fff}.owui-input{flex:1;min-width:0;min-height:42px;max-height:112px;resize:none;border:1px solid #d9dee7;border-radius:10px;padding:10px 11px;font-size:var(--owui-font-size,14px);line-height:1.35;outline:none;background:#fff;color:#111827}.owui-input:focus{border-color:var(--owui-primary,#111827);box-shadow:0 0 0 3px rgba(17,24,39,.08)}.owui-input:disabled{background:#f9fafb;color:#9ca3af;cursor:not-allowed}.owui-input::placeholder{color:#9ca3af}' +
			'.owui-send{position:relative;width:42px;height:42px;flex:0 0 42px;border:0;border-radius:10px;background:var(--owui-primary,#111827);color:var(--owui-on-primary,#fff);display:flex;align-items:center;justify-content:center;cursor:pointer}.owui-send:hover:not(:disabled){background:var(--owui-primary,#111827);filter:brightness(1.15)}.owui-send:focus-visible{outline:3px solid rgba(37,99,235,.25);outline-offset:1px}.owui-send:disabled{opacity:.55;cursor:not-allowed}.owui-send svg{width:19px;height:19px;fill:currentColor}.owui-send-spinner{position:absolute;width:18px;height:18px;border:2px solid rgba(255,255,255,.35);border-top-color:#fff;border-radius:999px;display:none;animation:owuiSpin .75s linear infinite}.owui-sending .owui-send-icon{opacity:0}.owui-sending .owui-send-spinner{display:block}.owui-launcher-img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;transition:opacity .16s ease}.owui-launcher-has-img .owui-launcher-chat{display:none}.owui-open .owui-launcher-img{opacity:0}' +
			'@keyframes owuiPulse{0%,100%{opacity:.35;transform:scale(.82)}50%{opacity:1;transform:scale(1)}}@keyframes owuiSpin{to{transform:rotate(360deg)}}' +
			'@media (max-width:480px){.owui-widget{right:12px;bottom:12px}.owui-left{left:12px;right:auto}.owui-panel{right:-4px;bottom:68px;width:calc(100vw - 24px);height:min(640px,calc(100vh - 92px));border-radius:10px}.owui-left .owui-panel{left:-4px;right:auto}.owui-launcher{width:54px;height:54px}.owui-title{max-width:calc(100vw - 150px)}}';
		document.head.appendChild(style);
	}
})();
