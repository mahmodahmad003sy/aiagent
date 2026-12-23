<script lang="ts">
	import { getWidgetSecurity, updateChatWidget, type WidgetPolicy, type WidgetSecurity } from '$lib/apis/widgets';

	export let widgetId: string;

	let security: WidgetSecurity | null = null;
	let policy: WidgetPolicy = {};
	let topics = '';
	let jurisdictions = '';
	let busy = false;
	let message = '';
	const inputClass = 'w-full rounded-lg border px-3 py-2 text-sm dark:border-gray-700 dark:bg-gray-900';
	const noticeFields = [
		{ key: 'refusal_en', label: 'Refusal in English' },
		{ key: 'refusal_ar', label: 'Refusal in Arabic' },
		{ key: 'clarification_en', label: 'Clarification in English' },
		{ key: 'clarification_ar', label: 'Clarification in Arabic' }
	] as const;
	const list = (value: string) => [...new Set(value.split(/[\n,]/).map((part) => part.trim()).filter(Boolean))];
	type Selection = 'allowed_actions' | 'allowed_knowledge_items';

	async function load() {
		busy = true;
		message = '';
		try {
			security = await getWidgetSecurity(localStorage.token, widgetId);
			policy = { ...security.policy, scope_notices: { ...security.policy?.scope_notices } };
			topics = policy.allowed_topics?.join(', ') ?? '';
			jurisdictions = policy.allowed_jurisdictions?.join(', ') ?? '';
		} catch (error) {
			message = String(error);
		} finally {
			busy = false;
		}
	}

	async function save() {
		if (!security) return;
		busy = true;
		message = '';
		try {
			await updateChatWidget(localStorage.token, widgetId, {
				expected_policy_revision: security.revision,
				security_policy: {
					...policy,
					allowed_topics: topics.trim() ? list(topics) : policy.allowed_topics?.length === 0 ? [] : null,
					allowed_jurisdictions: jurisdictions.trim() ? list(jurisdictions) : policy.allowed_jurisdictions?.length === 0 ? [] : null,
					max_message_chars: policy.max_message_chars ?? null,
					max_turns_per_minute: policy.max_turns_per_minute ?? null
				}
			});
			await load();
			if (!message) message = 'Security policy saved.';
		} catch (error) {
			message = typeof error === 'string' ? error : 'Check the policy values and try again.';
		} finally {
			busy = false;
		}
	}

	function toggle(key: Selection, value: string, enabled: boolean) {
		const selected = new Set(policy[key] ?? []);
		if (enabled) selected.add(value);
		else selected.delete(value);
		policy = { ...policy, [key]: [...selected] };
	}
</script>

<section class="space-y-4 rounded-lg border border-gray-100 p-4 dark:border-gray-850">
	<div class="flex items-center justify-between gap-3">
		<h3 class="text-sm font-semibold">Security</h3>
		<button type="button" class="text-sm underline" on:click={load} disabled={busy}>
			{security ? 'Reload policy' : 'Load security policy'}
		</button>
	</div>
	<p class="text-xs text-gray-500">Platform controls are locked. Mandatory content checks, connector approvals and confirmation still apply.</p>
	{#if security}
		<form on:submit|preventDefault={save} class="space-y-4">
			<div class="grid gap-3 sm:grid-cols-2">
				<label class="text-sm">Allowed topics
					<input class={inputClass} bind:value={topics} placeholder="All topics" />
				</label>
				<label class="text-sm">Allowed jurisdictions
					<input class={inputClass} bind:value={jurisdictions} placeholder="All jurisdictions" />
				</label>
				<label class="text-sm">Message character limit
					<input class={inputClass} type="number" min="1" max={security.limits.message_chars}
						placeholder={String(security.limits.message_chars)} bind:value={policy.max_message_chars} />
				</label>
				<label class="text-sm">Turns per minute
					<input class={inputClass} type="number" min="1" max={security.limits.turns_per_minute}
						placeholder={String(security.limits.turns_per_minute)} bind:value={policy.max_turns_per_minute} />
				</label>
			</div>
			<p class="text-xs text-gray-500">Separate topic IDs and jurisdiction codes with commas. Website origins are managed in the widget settings.</p>
			{#each [{key: 'allowed_actions', label: 'Actions', options: security.actions},
				{key: 'allowed_knowledge_items', label: 'Knowledge resources', options: security.sources}] as group}
				{@const key = group.key as Selection}
				<fieldset class="space-y-1 text-sm">
					<legend class="font-medium">{group.label}</legend>
					<label class="flex items-center gap-2">
						<input type="checkbox" checked={policy[key] != null}
							on:change={(event) => policy = { ...policy, [key]: event.currentTarget.checked ? [] : null }} />
						Restrict to the selected {group.label.toLowerCase()}
					</label>
					{#if policy[key] != null}
						{#each group.options as option (option.key)}
							<label class="flex items-center gap-2">
								<input type="checkbox" checked={policy[key]?.includes(option.key)}
									on:change={(event) => toggle(key, option.key, event.currentTarget.checked)} />
								{option.label}
							</label>
						{:else}
							<p class="text-xs text-gray-500">No reviewed options are available.</p>
						{/each}
					{/if}
				</fieldset>
			{/each}
			<div class="grid gap-3 sm:grid-cols-2">
				{#each noticeFields as field}
					<label class="text-sm">{field.label}
						<input class={inputClass} maxlength="200" dir="auto"
							value={policy.scope_notices?.[field.key] ?? ''}
							on:input={(event) => policy = { ...policy, scope_notices: {
								...policy.scope_notices, [field.key]: event.currentTarget.value || null
							} }} />
					</label>
				{/each}
			</div>
			<div class="text-xs text-gray-500">
				{security.usage.turns} of {security.limits.effective_turns_per_minute} turns in this minute
				· ${(security.usage.charged_microdollars_today / 1_000_000).toFixed(4)} charged to today's budget
				· Revision {security.revision}
			</div>
			{#if security.history.length}
				<details class="text-xs text-gray-500">
					<summary>Recent policy changes</summary>
					<ul class="mt-1 space-y-1">
						{#each security.history as entry (entry.revision)}
							<li>Revision {entry.revision} · {new Date(entry.changed_at * 1000).toLocaleString()}
								· {entry.changed_fields.map((field) => field.replaceAll('_', ' ')).join(', ') || 'Policy saved'}</li>
						{/each}
					</ul>
				</details>
			{/if}
			<button class="rounded-lg bg-gray-900 px-3 py-2 text-sm text-white disabled:opacity-50 dark:bg-white dark:text-black"
				disabled={busy} type="submit">Save security policy</button>
		</form>
	{/if}
	{#if message}<p role="status" class="text-sm">{message}</p>{/if}
</section>
