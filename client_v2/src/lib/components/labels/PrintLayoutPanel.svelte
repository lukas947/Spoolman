<script lang="ts">
	import QRCode from 'qrcode';
	import { untrack } from 'svelte';
	import Button from '$components/Button.svelte';
	import Pagination from '$components/Pagination.svelte';
	import NumberInput from '../NumberInput.svelte';
	import LabelCanvas from './LabelCanvas.svelte';
	import { labelKind, type LabelKind, type LabelDesign } from '$lib/labels/types';
	import type { LabelBinding } from '$lib/labels/template';
	import { PAPER_NAMES, layoutMargin, paperSize, sheetGrid } from '$lib/labels/paper';
	import { printLabels, exportLabels, ZIP_THRESHOLD } from '$lib/labels/print';
	import { EXPORT_FORMATS, resolveExportFormat } from '$lib/labels/export';
	import { spoolSource } from '$lib/api/spoolSource';
	import { searchAll } from '$lib/api/search';
	import { isAbortError } from '$lib/api/http';
	import {
		getDymoConfig,
		newDymoRequestToken,
		sendDymoBatch,
		type DymoConfig,
		type DymoPrintResult
	} from '$lib/api/dymo';
	import { inventory } from '$lib/stores/inventory.svelte';
	import { settings } from '$lib/stores/settings.svelte';
	import { toasts } from '$lib/stores/toasts.svelte';
	import type { Spool, Filament } from '$lib/types';
	import * as m from '$lib/paraglide/messages';

	interface Props {
		design: LabelDesign;
		preselected?: number[];
	}
	let { design = $bindable(), preselected = [] }: Props = $props();

	// Whether we're picking spools or filaments to print. Spool labels bind to a
	// spool (+ its filament/vendor); filament labels bind directly to a filament.
	const kind = $derived(labelKind(design));

	// The print layout lives on the design itself, so edits here dirty the design
	// and are saved (and recalled) with it — different labels want different sheets.
	const layout = $derived(design.layout);

	let selected = $state<Set<number>>(new Set(untrack(() => preselected)));
	let search = $state('');
	// Default to newest-first so items you just added sit at the top of the list,
	// the common case when printing labels for a fresh batch.
	let sort = $state<'newest' | 'id'>('newest');
	let loading = $state(true);
	let searching = $state(false);
	let printing = $state(false);
	let saving = $state(false);
	let dymoConfig = $state<DymoConfig | null>(null);
	let dymoConfigError = $state('');
	let dymoSending = $state(false);
	let dymoToken = $state<string | null>(null);
	let dymoReprintOf = $state<string | null>(null);
	let dymoResult = $state<DymoPrintResult | null>(null);
	let dymoError = $state('');

	$effect(() => {
		void getDymoConfig()
			.then((value) => (dymoConfig = value))
			.catch((error: unknown) => {
				dymoConfigError = error instanceof Error ? error.message : String(error);
			});
	});

	// The full inventory can be thousands of spools or filaments, so loading it all
	// up front was an extremely heavy query. Instead the list shows one page at a time and
	// search pulls in anything else on demand. Pages rather than infinite scroll so
	// "All" stays honest: it adds the page you are looking at.
	const PAGE = 100;
	// "Recent" must still cover every spool added in the last 24h, past the first
	// page too, so it has its own newest-first loader. MAX_RECENT caps it so a huge
	// same-day import can't recreate the original heavy load.
	const MAX_RECENT = 1000;
	// Color-similarity threshold for the search (a query like "#ff0000" or "red"
	// also runs a color match); matches the value used by the library picker.
	const COLOR_THRESHOLD = 20;

	// IDs of the current page, of the recently added spools, and of the current
	// search result (null when not searching). All index into the reactive inventory
	// cache, so the list stays live as spools are edited or removed.
	let pageIds = $state<number[]>([]);
	let pageFIds = $state<string[]>([]);
	let resultFIds = $state<string[] | null>(null);
	let recentIds = $state<number[]>([]);
	let resultIds = $state<number[] | null>(null);
	let pageNo = $state(1);
	let pageSize = $state(PAGE);
	let total = $state(0);
	let listEl = $state<HTMLElement>();

	// Spools registered within this window count as "recently added" for the
	// one-click quick-select.
	const RECENT_WINDOW_MS = 24 * 60 * 60 * 1000;
	function isRecent(s: Spool): boolean {
		if (!s.registered) return false;
		const t = new Date(s.registered).getTime();
		return !Number.isNaN(t) && Date.now() - t <= RECENT_WINDOW_MS;
	}
	// Sort key that is stable even when `registered` is missing: fall back to the
	// spool id, which is monotonic with registration order.
	function recencyKey(s: Spool): number {
		const t = s.registered ? new Date(s.registered).getTime() : NaN;
		return Number.isNaN(t) ? s.id : t;
	}

	// The list pages in its displayed order, so the next page of "newest" holds
	// older spools and the next page of "#" higher ids.
	const dir = $derived(sort === 'newest' ? 'desc' : 'asc');

	$effect(() => {
		void kind;
		untrack(() => (pageNo = 1));
	});

	$effect(() => {
		const ctrl = new AbortController();
		void loadPage(kind, dir, (pageNo - 1) * pageSize, pageSize, ctrl.signal);
		return () => ctrl.abort();
	});
	async function loadPage(
		kind: LabelKind,
		dir: 'asc' | 'desc',
		offset: number,
		limit: number,
		signal: AbortSignal
	) {
		loading = true;
		try {
			const query = { sort: [{ field: 'id', dir }], limit, offset, signal };
			const page =
				kind === 'filament'
					? await spoolSource.listFilamentPage(query)
					: await spoolSource.listSpools({ ...query, filters: {}, lowThreshold: settings.lowThreshold });
			if (signal.aborted) return;
			if (kind === 'filament') pageFIds = (page.items as Filament[]).map((f) => f.id);
			else pageIds = (page.items as Spool[]).map((s) => s.id);
			total = page.total;
			listEl?.scrollTo(0, 0);
		} catch (e) {
			// Abandoning the tab mid-load is exactly when cancelling matters most.
			if (isAbortError(e, signal)) return;
			console.error(`Failed to load ${kind}s for printing`, e);
		} finally {
			if (!signal.aborted) loading = false;
		}
	}

	$effect(() => {
		if (kind !== 'spool') return;
		const ctrl = new AbortController();
		void loadRecent(ctrl.signal);
		return () => ctrl.abort();
	});
	async function loadRecent(signal: AbortSignal) {
		try {
			const ids: number[] = [];
			let offset = 0;
			// Page newest-first while the last spool of the batch is still within the
			// 24h window. Sorted by id, which is monotonic with registration, so once a
			// batch reaches past the window everything below it is older too.
			for (;;) {
				const page = await spoolSource.listSpools({
					filters: {},
					sort: [{ field: 'id', dir: 'desc' }],
					limit: PAGE,
					offset,
					lowThreshold: settings.lowThreshold,
					signal
				});
				ids.push(...page.items.filter(isRecent).map((s) => s.id));
				offset += page.items.length;
				const last = page.items.at(-1);
				if (page.items.length < PAGE || offset >= MAX_RECENT || !last || !isRecent(last)) break;
			}
			// A live insert shifts the offsets, so batches can overlap.
			recentIds = [...new Set(ids)];
		} catch (e) {
			if (isAbortError(e, signal)) return;
			console.error('Failed to load recent spools for printing', e);
		}
	}

	// Search hits the backend rather than filtering the preloaded slice, so entities
	// outside the latest batch stay findable. Debounced, and superseded queries are
	// aborted on cleanup.
	$effect(() => {
		const searchKind = kind;
		const q = (searchKind === 'filament' ? fSearch : search).trim();
		if (!q) {
			resultIds = null;
			resultFIds = null;
			searching = false;
			return;
		}
		searching = true;
		const ctrl = new AbortController();
		const timer = setTimeout(() => void runSearch(searchKind, q, ctrl.signal), 250);
		return () => {
			clearTimeout(timer);
			ctrl.abort();
		};
	});
	async function runSearch(kind: LabelKind, q: string, signal: AbortSignal) {
		try {
			const { spools, filaments } = await searchAll(q, COLOR_THRESHOLD, signal);
			if (signal.aborted) return;
			if (kind === 'filament') {
				resultFIds = filaments.map((m) => m.entity.id);
				return;
			}
			// eslint-disable-next-line svelte/prefer-svelte-reactivity -- transient local, not reactive state
			const ids = new Set<number>(spools.map((m) => m.entity.id));
			// The /search spool pass only matches spool-native fields, so also pull
			// the spools of any matched filament — that's how a filament- or
			// vendor-name query (e.g. "bambu petg") turns up printable spools.
			const filamentIds = filaments.map((m) => m.entity.id);
			if (filamentIds.length) {
				const page = await spoolSource.listSpools({
					filters: { filament: filamentIds },
					sort: [{ field: 'id', dir: 'desc' }],
					limit: 200,
					offset: 0,
					lowThreshold: settings.lowThreshold,
					signal
				});
				for (const s of page.items) ids.add(s.id);
			}
			if (!signal.aborted) resultIds = [...ids];
		} catch (e) {
			if (isAbortError(e, signal)) return;
			console.error(`${kind} search failed`, e);
		} finally {
			if (!signal.aborted) searching = false;
		}
	}

	function spoolLabel(s: Spool): string {
		const f = inventory.filamentById(s.filamentId);
		const v = f ? inventory.vendorById(f.vendorId) : undefined;
		const name = f ? `${v ? v.name + ' ' : ''}${f.name}` : m['labels.unknownFilament']();
		return `#${s.id} · ${name}${s.location ? ' · ' + s.location : ''}`;
	}

	// The active id set — search results when searching, otherwise the current page —
	// resolved through the reactive cache (so edits/deletes reflect) and sorted.
	const activeIds = $derived(resultIds ?? pageIds);
	const visibleSpools = $derived(
		activeIds
			.map((id) => inventory.spoolById(id))
			.filter((s): s is Spool => !!s && !s.archived)
			.sort((a, b) => (sort === 'newest' ? recencyKey(b) - recencyKey(a) : a.id - b.id))
	);

	// Spools added in the last 24h (within the results, when searching) — drive the
	// "Recent" quick-select label and whether it's actionable.
	const recentSpools = $derived(
		resultIds
			? visibleSpools.filter(isRecent)
			: recentIds
					.map((id) => inventory.spoolById(id))
					.filter((s): s is Spool => !!s && !s.archived && isRecent(s))
	);
	const recentCount = $derived(recentSpools.length);

	function toggle(id: number) {
		// eslint-disable-next-line svelte/prefer-svelte-reactivity -- transient local; `selected` updates via reassignment below
		const next = new Set(selected);
		if (next.has(id)) next.delete(id);
		else next.add(id);
		selected = next;
	}
	// Quick-selects add to the selection rather than replace it, so picks carry
	// across pages.
	function selectAll() {
		selected = new Set([...selected, ...visibleSpools.map((s) => s.id)]);
	}
	function selectRecent() {
		selected = new Set([...selected, ...recentSpools.map((s) => s.id)]);
	}
	function setSort(s: 'newest' | 'id') {
		sort = s;
		pageNo = 1;
	}
	function clearAll() {
		selected = new Set();
	}

	function bindingFor(s: Spool): LabelBinding {
		const filament = inventory.filamentById(s.filamentId);
		const vendor = filament ? inventory.vendorById(filament.vendorId) : undefined;
		return { spool: s, filament, vendor };
	}

	// --- Filament selection (filament labels) ------------------------------------
	let selectedF = $state<Set<string>>(new Set());
	let fSearch = $state('');

	function filamentLabel(f: Filament): string {
		const v = inventory.vendorById(f.vendorId);
		const name = `${v ? v.name + ' ' : ''}${f.name}`;
		return `#${f.id} · ${name}${f.material ? ' · ' + f.material : ''}`;
	}

	const visibleFilaments = $derived(
		(resultFIds ?? pageFIds)
			.map((id) => inventory.filamentById(id))
			.filter((f): f is Filament => !!f)
			.sort((a, b) => (sort === 'newest' ? Number(b.id) - Number(a.id) : Number(a.id) - Number(b.id)))
	);

	function toggleF(id: string) {
		// eslint-disable-next-line svelte/prefer-svelte-reactivity -- transient local; `selectedF` updates via reassignment below
		const next = new Set(selectedF);
		if (next.has(id)) next.delete(id);
		else next.add(id);
		selectedF = next;
	}
	function selectAllF() {
		selectedF = new Set([...selectedF, ...visibleFilaments.map((f) => f.id)]);
	}
	function clearAllF() {
		selectedF = new Set();
	}

	// The active binding set drives the preview and the print/save actions; it
	// switches source with the label kind.
	const bindings = $derived<LabelBinding[]>(
		kind === 'filament'
			? [...selectedF]
					.map((id) => inventory.filamentById(id))
					.filter((f): f is Filament => !!f)
					.map((f) => ({ filament: f, vendor: inventory.vendorById(f.vendorId) }))
			: [...selected]
					.map((id) => inventory.spoolById(id))
					.filter((s): s is Spool => !!s)
					.map(bindingFor)
	);

	// Preview caption: the id of the first selected subject, labelled by kind.
	const previewId = $derived(kind === 'filament' ? bindings[0]?.filament?.id : bindings[0]?.spool?.id);
	const dymoIds = $derived(
		bindings
			.map((binding) => Number(kind === 'filament' ? binding.filament?.id : binding.spool?.id))
			.filter((id) => Number.isInteger(id) && id > 0)
	);
	let includeTemperatures = $state(false);
	const swatch = $derived(kind === 'filament' && dymoConfig?.preset === 'custom-40x30');
	const swatchQr = $derived.by(() => {
		if (!swatch || !dymoConfig?.qr_base_url || !previewId) return null;
		const url = `${dymoConfig.qr_base_url}/filament/show/${previewId}`;
		const { modules } = QRCode.create(url, { errorCorrectionLevel: 'H' });
		let path = '';
		for (let y = 0; y < modules.size; y++) {
			for (let x = 0; x < modules.size; x++) {
				if (modules.get(y, x)) path += `M${x + 4} ${y + 4}h1v1h-1z`;
			}
		}
		return { url, path, size: modules.size + 8 };
	});
	const dymoSignature = $derived(`${kind}:${dymoIds.join(',')}`);
	let previousDymoSignature = $state('');
	$effect(() => {
		if (dymoSignature === previousDymoSignature) return;
		previousDymoSignature = dymoSignature;
		dymoToken = null;
		dymoReprintOf = null;
		dymoResult = null;
		dymoError = '';
	});

	function dymoExtra(raw: string | undefined): unknown {
		try {
			return raw === undefined ? undefined : JSON.parse(raw);
		} catch {
			return undefined;
		}
	}

	const dymoPreview = $derived.by(() => {
		const binding = bindings[0];
		const filament = binding?.filament;
		const spool = kind === 'spool' ? binding?.spool : undefined;
		const vendor = filament ? inventory.vendorById(filament.vendorId) : undefined;
		const details: string[] = [];
		const purchaseDate = dymoExtra(spool?.extra.purchase_date);
		if (typeof purchaseDate === 'string' && purchaseDate.trim()) {
			details.push(`Purchased ${purchaseDate.trim()}`);
		} else if (spool?.firstUsed) {
			details.push(`First used ${spool.firstUsed.slice(0, 10)}`);
		} else if (spool?.registered) {
			details.push(`Added ${spool.registered.slice(0, 10)}`);
		}
		const factor = dymoExtra(filament?.extra.translucency_factor);
		if (typeof factor === 'number') {
			details.push(`Translucency ${factor}`);
		} else if (dymoExtra(filament?.extra.translucent) === true) {
			details.push('Translucent');
		} else if (details.length === 0 && filament?.diameter) {
			details.push(`${filament.diameter} mm`);
		}
		const typeValue = dymoExtra(filament?.extra.material_type);
		const type = typeof typeValue === 'string' ? typeValue : '';
		const color = filament?.name ?? '';
		const colorName = type && color.startsWith(`${type} `) ? color.slice(type.length + 1) : color;
		const palette = dymoExtra(filament?.extra.source_palette);
		const rgb = filament?.colors.join(', ') || (typeof palette === 'string' ? palette : '');
		return {
			id: kind === 'filament' ? `FILAMENT #${filament?.id ?? ''}` : `#${binding?.spool?.id ?? ''}`,
			title: [vendor?.name, filament?.name].filter(Boolean).join(' · '),
			material: filament?.material ?? '',
			metadata: details.join(' · '),
			swatchDetails: [
				colorName && rgb,
				includeTemperatures && filament?.nozzleTemp && `Nozzle ${filament.nozzleTemp} °C`,
				includeTemperatures && filament?.bedTemp && `Bed ${filament.bedTemp} °C`,
				`#${filament?.id}`
			].filter(Boolean),
			swatchColor: colorName || rgb || 'Unknown color',
			customLines: [
				vendor?.name || 'Unknown brand',
				[filament?.material, type].filter(Boolean).join(' · ') || 'Unknown material',
				(type && color.startsWith(`${type} `) ? color.slice(type.length + 1) : color) || 'Unknown color',
				`RGB ${rgb || '—'}`,
				`TD ${typeof factor === 'number' ? factor : '—'}`,
				`Purchased ${typeof purchaseDate === 'string' ? purchaseDate.trim() || '—' : '—'}`
			]
		};
	});

	const grid = $derived(sheetGrid(layout, design.label));

	// Preview width: PREVIEW_W at most, less if the column is narrower than that.
	const PREVIEW_W = 260;
	let previewW = $state(0);
	const previewFitW = $derived(previewW > 0 ? Math.min(PREVIEW_W, previewW) : PREVIEW_W);

	async function doPrint() {
		if (bindings.length === 0) return;
		printing = true;
		try {
			await printLabels({ design, bindings, layout, baseUrl: settings.baseUrl });
		} catch (e) {
			console.error('Print failed', e);
		} finally {
			printing = false;
		}
	}

	async function doDymo(reprint: boolean) {
		if (dymoIds.length === 0 || !dymoConfig?.enabled) return;
		if (dymoIds.length > dymoConfig.batch_limit) {
			dymoError = m['labels.dymoLimit']({ limit: dymoConfig.batch_limit });
			return;
		}
		// Keep the token across a network failure so retrying cannot produce a
		// second physical job. Reprint is deliberately the only path to a new token.
		if (reprint) {
			dymoReprintOf = dymoToken;
			dymoToken = newDymoRequestToken();
		} else if (!dymoToken) {
			dymoToken = newDymoRequestToken();
			dymoReprintOf = null;
		}
		dymoSending = true;
		dymoError = '';
		try {
			dymoResult = await sendDymoBatch(
				kind,
				dymoIds,
				dymoToken,
				dymoReprintOf,
				swatch && includeTemperatures
			);
			dymoReprintOf = null;
			if (dymoResult.status === 'accepted') {
				toasts.success(m['labels.dymoAccepted']({ count: dymoResult.count }));
			} else if (dymoResult.status === 'uncertain') {
				toasts.info(m['labels.dymoUncertain']());
			} else {
				toasts.error(m['labels.dymoFailed']());
			}
		} catch (error) {
			// A transport failure can happen after CUPS accepted the job. Keep
			// this token/reprint link, hide the stale prior result, and let the
			// next click reconcile the exact same request without resubmitting.
			dymoResult = null;
			dymoError = error instanceof Error ? error.message : String(error);
			toasts.error(m['labels.dymoFailed']());
		} finally {
			dymoSending = false;
		}
	}

	// The format the file export writes, resolved leniently so a design saved by a
	// newer client naming an unknown format still renders a valid picker state.
	const exportFormat = $derived(resolveExportFormat(layout.exportFormat));

	async function doExport() {
		if (bindings.length === 0) return;
		saving = true;
		try {
			await exportLabels({ design, bindings, layout, baseUrl: settings.baseUrl });
		} catch (e) {
			console.error('Label export failed', e);
		} finally {
			saving = false;
		}
	}

	function setMargin(k: 't' | 'b' | 'l' | 'r', v: number) {
		// Negative margins anchor the grid off the paper: the labels get clipped and
		// the safe-zone inset (safe - margin) balloons past the label itself.
		layout.margin = { ...layout.margin, [k]: Math.max(0, v) };
	}
	function setSafe(k: 't' | 'b' | 'l' | 'r', v: number) {
		layout.safe = { ...layout.safe, [k]: Math.max(0, v) };
	}

	// Solve the fit equation for the label width: pick a width that makes `columns`
	// labels plus their gaps exactly span the usable page width. Height is left to
	// the design (the button only touches width, per its label).
	function fitLabelWidth() {
		const page = paperSize(layout);
		const margin = layoutMargin(layout);
		const usableW = page.w - margin.l - margin.r;
		const cols = Math.max(1, Math.round(layout.columns));
		const w = (usableW - (cols - 1) * layout.spacing.h) / cols;
		if (w > 0) design.label = { ...design.label, w: Math.round(w * 10) / 10 };
	}
</script>

{#snippet sortControls()}
	<div class="seg sort" title={kind === 'spool' ? m['labels.sortHint']() : undefined}>
		<button class:active={sort === 'newest'} onclick={() => setSort('newest')}
			>{m['labels.sortNewest']()}</button
		>
		<button class:active={sort === 'id'} onclick={() => setSort('id')}>{m['labels.sortId']()}</button>
	</div>
{/snippet}

<div class="print-panel">
	<div class="col spools">
		{#if kind === 'filament'}
			<div class="col-head">
				<span>{m['filament.filament']()}</span>
				<div class="mini-actions">
					<button onclick={selectAllF} disabled={loading || searching}>{m['labels.selectAllShort']()}</button>
					<button onclick={clearAllF}>{m['labels.selectNoneShort']()}</button>
				</div>
			</div>
			<div class="search-row">
				<input class="search" placeholder={m['labels.searchFilaments']()} bind:value={fSearch} />
				{@render sortControls()}
			</div>
			<div class="spool-list" bind:this={listEl}>
				{#if loading || (searching && visibleFilaments.length === 0)}
					<div class="muted">{m.loading()}…</div>
				{:else if visibleFilaments.length === 0}
					<div class="muted">{m['labels.noFilaments']()}</div>
				{:else}
					{#each visibleFilaments as f (f.id)}
						<label class="spool-item">
							<input type="checkbox" checked={selectedF.has(f.id)} onchange={() => toggleF(f.id)} />
							<span class="lbl">{filamentLabel(f)}</span>
							{#if f.registeredLabel}<span class="reg">{f.registeredLabel}</span>{/if}
						</label>
					{/each}
				{/if}
			</div>
			<div class="count">{m['labels.filamentsSelected']({ count: selectedF.size })}</div>
		{:else}
			<div class="col-head">
				<span>{m['spool.spool']()}</span>
				<div class="mini-actions">
					<button onclick={selectAll} disabled={loading || searching}>{m['labels.selectAllShort']()}</button>
					<button onclick={selectRecent} disabled={recentCount === 0} title={m['labels.selectRecentHint']()}
						>{m['labels.selectRecentShort']({ count: recentCount })}</button
					>
					<button onclick={clearAll}>{m['labels.selectNoneShort']()}</button>
				</div>
			</div>
			<div class="search-row">
				<input class="search" placeholder={m['labels.searchSpools']()} bind:value={search} />
				{@render sortControls()}
			</div>
			<div class="spool-list" bind:this={listEl}>
				{#if loading || (searching && visibleSpools.length === 0)}
					<div class="muted">{m.loading()}…</div>
				{:else if visibleSpools.length === 0}
					<div class="muted">{m['labels.noSpools']()}</div>
				{:else}
					{#each visibleSpools as s (s.id)}
						<label class="spool-item" class:recent={isRecent(s)}>
							<input type="checkbox" checked={selected.has(s.id)} onchange={() => toggle(s.id)} />
							<span class="lbl">{spoolLabel(s)}</span>
							{#if s.registeredLabel}<span class="reg">{s.registeredLabel}</span>{/if}
						</label>
					{/each}
				{/if}
			</div>
			<div class="count">{m['printing.spoolSelect.selectedTotal']({ count: selected.size })}</div>
		{/if}
		{#if !(kind === 'filament' ? resultFIds : resultIds) && total > pageSize}
			<Pagination
				page={pageNo}
				{pageSize}
				{total}
				unit={kind === 'filament' ? m['library.catalog.unitFilaments']() : m['library.unitSpools']()}
				onpage={(p) => (pageNo = p)}
				onpagesize={(s) => {
					pageSize = s;
					pageNo = 1;
				}}
			/>
		{/if}
	</div>

	<div class="col layout">
		<div class="col-head"><span>{m['labels.layout']()}</span></div>

		<div class="seg">
			<button class:active={layout.mode === 'sheet'} onclick={() => (layout.mode = 'sheet')}
				>{m['labels.modeSheet']()}</button
			>
			<button class:active={layout.mode === 'label'} onclick={() => (layout.mode = 'label')}
				>{m['labels.modeLabel']()}</button
			>
			<button class:active={layout.mode === 'image'} onclick={() => (layout.mode = 'image')}
				>{m['labels.modeImage']()}</button
			>
		</div>

		<!-- DPI applies to every mode: printing rasterizes the labels too, so a
		     mismatch with the printer's native density blurs small labels either way. -->
		<label class="fld"
			>{m['labels.dpi']()}<NumberInput
				dense
				min={72}
				max={1200}
				unit="dpi"
				value={layout.dpi}
				onchange={(v) => (layout.dpi = v)}
			/></label
		>
		<p class="help">{m['labels.dpiHint']()}</p>

		{#if layout.mode === 'sheet'}
			<p class="help">{m['printing.generic.description']()}</p>
			<label class="fld"
				>{m['printing.generic.paperSize']()}
				<select bind:value={layout.paper}>
					{#each PAPER_NAMES as p (p)}<option value={p}
							>{p === 'custom' ? m['printing.generic.customSize']() : p}</option
						>{/each}
				</select>
			</label>
			{#if layout.paper === 'custom'}
				<div class="row2">
					<label class="fld"
						>{m['labels.widthMm']()}<NumberInput
							dense
							unit="mm"
							value={layout.custom.w}
							onchange={(v) => (layout.custom = { ...layout.custom, w: v })}
						/></label
					>
					<label class="fld"
						>{m['labels.heightMm']()}<NumberInput
							dense
							unit="mm"
							value={layout.custom.h}
							onchange={(v) => (layout.custom = { ...layout.custom, h: v })}
						/></label
					>
				</div>
			{/if}

			<div class="row2">
				<div class="fld">
					{m['labels.labelSize']()}
					<div class="ro">{design.label.w} × {design.label.h} mm</div>
					<button type="button" class="linkbtn" onclick={fitLabelWidth} title={m['labels.fitWidthHint']()}
						>{m['labels.fitWidth']()}</button
					>
				</div>
				<label class="fld"
					>{m['printing.generic.columns']()}<NumberInput
						dense
						min={1}
						value={layout.columns}
						onchange={(v) => (layout.columns = Math.max(1, Math.round(v)))}
					/></label
				>
			</div>
			<div class="row2">
				<label class="fld"
					>{m['printing.generic.horizontalSpacing']()}<NumberInput
						dense
						unit="mm"
						value={layout.spacing.h}
						onchange={(v) => (layout.spacing = { ...layout.spacing, h: v })}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.verticalSpacing']()}<NumberInput
						dense
						unit="mm"
						value={layout.spacing.v}
						onchange={(v) => (layout.spacing = { ...layout.spacing, v: v })}
					/></label
				>
			</div>

			<p class="help">{m['printing.generic.helpMargin']()}</p>
			<div class="row4">
				<label class="fld"
					>{m['printing.generic.marginTop']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.margin.t}
						onchange={(v) => setMargin('t', v)}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.marginBottom']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.margin.b}
						onchange={(v) => setMargin('b', v)}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.marginLeft']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.margin.l}
						onchange={(v) => setMargin('l', v)}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.marginRight']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.margin.r}
						onchange={(v) => setMargin('r', v)}
					/></label
				>
			</div>

			<p class="help">{m['printing.generic.helpPrinterMargin']()}</p>
			<div class="row4">
				<label class="fld"
					>{m['printing.generic.printerMarginTop']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.safe.t}
						onchange={(v) => setSafe('t', v)}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.printerMarginBottom']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.safe.b}
						onchange={(v) => setSafe('b', v)}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.printerMarginLeft']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.safe.l}
						onchange={(v) => setSafe('l', v)}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.printerMarginRight']()}<NumberInput
						dense
						min={0}
						unit="mm"
						value={layout.safe.r}
						onchange={(v) => setSafe('r', v)}
					/></label
				>
			</div>
			<div class="row2">
				<label class="fld"
					>{m['printing.generic.skipItems']()}<NumberInput
						dense
						min={0}
						value={layout.skip}
						onchange={(v) => (layout.skip = v)}
					/></label
				>
				<label class="fld"
					>{m['printing.generic.itemCopies']()}<NumberInput
						dense
						min={1}
						value={layout.copies}
						onchange={(v) => (layout.copies = Math.max(1, v))}
					/></label
				>
			</div>
			<p class="help">{m['labels.skipHint']()}</p>
			<label class="chk"
				><input
					type="checkbox"
					checked={layout.border === 'border'}
					onchange={(e) => (layout.border = e.currentTarget.checked ? 'border' : 'none')}
				/>
				{m['labels.cutGuides']()}</label
			>
			<div class="grid-info">
				{m['labels.gridInfo']({ cols: grid.cols, rows: grid.rows, perPage: grid.perPage })}
			</div>
			{#if !grid.fits}
				<div class="warn">{m['printing.generic.gridTooWide']()}</div>
			{/if}
		{:else if layout.mode === 'label'}
			<div class="row2">
				<label class="fld"
					>{m['labels.copies']()}<NumberInput
						dense
						min={1}
						value={layout.copies}
						onchange={(v) => (layout.copies = Math.max(1, v))}
					/></label
				>
			</div>
			<div class="grid-info">
				{m['labels.onePerLabel']({ w: design.label.w, h: design.label.h })}
			</div>
		{:else}
			<!-- File export has no page geometry to configure: the file *is* the label.
			     Copies are omitted too, since the files would be byte-identical. -->
			<label class="fld"
				>{m['labels.exportFormat']()}
				<select bind:value={layout.exportFormat}>
					{#each EXPORT_FORMATS as f (f.id)}
						<option value={f.id}>{f.label()}</option>
					{/each}
				</select></label
			>
			<p class="help">{exportFormat.description({ w: design.label.w, h: design.label.h })}</p>
			<div class="grid-info">{m['labels.imageZipNote']({ threshold: ZIP_THRESHOLD })}</div>
		{/if}
	</div>

	<div class="col preview">
		<div class="col-head"><span>{m['labels.preview']()}</span></div>
		{#if bindings.length > 0}
			<div class="preview-wrap">
				<!-- Full-width measuring box, as in the designer: the preview is capped at
				     PREVIEW_W but shrinks with the column on a narrow screen rather than
				     spilling out of it. -->
				<div class="preview-fit" bind:clientWidth={previewW}>
					<LabelCanvas
						{design}
						binding={bindings[0]}
						baseUrl={settings.baseUrl}
						pxPerMm={Math.min(6, previewFitW / design.label.w)}
					/>
				</div>
			</div>
			<div class="muted small">
				{kind === 'filament'
					? m['labels.showingFilament']({ id: previewId ?? '' })
					: m['labels.showingSpool']({ id: previewId ?? '' })}
			</div>
		{:else}
			<div class="muted">
				{kind === 'filament' ? m['labels.selectAtLeastOneFilament']() : m['labels.selectAtLeastOne']()}
			</div>
		{/if}
		<div class="print-btn">
			{#if layout.mode === 'image'}
				<Button onclick={doExport} disabled={bindings.length === 0 || saving}>
					{saving
						? m['labels.preparing']()
						: m['labels.saveAsFormat']({ format: exportFormat.extension.toUpperCase() })}
				</Button>
			{:else}
				<Button onclick={doPrint} disabled={bindings.length === 0 || printing}>
					{printing
						? m['labels.preparing']()
						: m['labels.printN']({ count: bindings.length * Math.max(1, layout.copies) })}
				</Button>
			{/if}
		</div>
	</div>

	<div class="dymo-panel">
		<div class="col-head"><span>{m['labels.dymoTitle']()}</span></div>
		{#if dymoConfig}
			<div class="dymo-meta">
				{dymoConfig.preset_description} · {dymoConfig.width_mm} × {dymoConfig.height_mm} mm ·
				{dymoConfig.media}
			</div>
			<div class="dymo-meta">{m['labels.dymoQueue']()}: {dymoConfig.queue_status}</div>
			{#if bindings.length > 0}
				{#if swatch}
					<label>
						<input
							type="checkbox"
							bind:checked={includeTemperatures}
							disabled={dymoSending || (!!dymoToken && !dymoResult)}
						/>
						Include saved nozzle and bed temperatures
					</label>
					<div class="dymo-swatch">
						<strong>{dymoPreview.customLines[0]}</strong>
						<strong>{dymoPreview.swatchColor}</strong>
						<div class="dymo-copy">
							<b>{dymoPreview.customLines[1]}</b>
							{#each dymoPreview.swatchDetails as detail, index (index)}
								<span>{detail}</span>
							{/each}
						</div>
						{#if swatchQr}
							<svg role="img" aria-label={swatchQr.url} viewBox={`0 0 ${swatchQr.size} ${swatchQr.size}`}>
								<path d={swatchQr.path} fill="black" />
							</svg>
						{/if}
					</div>
				{:else if dymoConfig.preset === 'custom-40x30'}
					<div class="dymo-preview dymo-custom">
						<div class="dymo-copy">
							{#each dymoPreview.customLines as line, index (index)}
								{#if index === 0}<strong>{line}</strong>{:else}<span>{line}</span>{/if}
							{/each}
						</div>
					</div>
				{:else}
					<div
						class="dymo-preview"
						style:aspect-ratio={`${dymoConfig.width_mm} / ${dymoConfig.height_mm}`}
						style:padding-left={`${((dymoConfig.preset === 'dymo-99010' ? 8 : 2.2) / dymoConfig.width_mm) * 100}%`}
						style:padding-right={`${(2.2 / dymoConfig.width_mm) * 100}%`}
					>
						<div class="dymo-copy">
							<strong>{dymoPreview.id}</strong>
							<span>{dymoPreview.title}</span>
							<small>{dymoPreview.material}</small>
							<small>{dymoPreview.metadata}</small>
						</div>
						<div class="dymo-qr" aria-hidden="true">QR</div>
					</div>
				{/if}
				<div class="dymo-order">
					<strong>{m['labels.dymoOrder']({ count: dymoIds.length })}</strong>
					<ol>
						{#each dymoIds as id (id)}<li>#{id}</li>{/each}
					</ol>
				</div>
			{/if}
			{#if dymoResult}
				<div class:warn={dymoResult.status !== 'accepted'} class="dymo-result" role="status">
					{dymoResult.status} · {dymoResult.count} · {dymoResult.ipp_job_id ?? 'no IPP job id'}
					{#if dymoResult.error}<br />{dymoResult.error}{/if}
				</div>
			{/if}
			{#if dymoError}<div class="warn" role="alert">{dymoError}</div>{/if}
			<div class="dymo-actions">
				{#if dymoResult}
					<Button
						variant="outline"
						onclick={() => doDymo(true)}
						disabled={!dymoConfig.enabled || dymoSending || dymoIds.length === 0}
					>
						{dymoSending ? m['labels.sendingDymo']() : m['labels.reprintDymo']()}
					</Button>
				{:else}
					<Button
						onclick={() => doDymo(false)}
						disabled={!dymoConfig.enabled || dymoSending || dymoIds.length === 0}
					>
						{dymoSending ? m['labels.sendingDymo']() : m['labels.sendDymo']()}
					</Button>
				{/if}
			</div>
			{#if !dymoConfig.enabled}<div class="muted">{m['labels.dymoUnavailable']()}</div>{/if}
		{:else if dymoConfigError}
			<div class="warn">{dymoConfigError}</div>
		{:else}
			<div class="muted">{m.loading()}…</div>
		{/if}
	</div>
</div>

<style>
	.print-panel {
		display: grid;
		grid-template-columns: 1fr 1fr 1fr;
		gap: 20px;
	}
	.dymo-panel {
		grid-column: 1 / -1;
		border: 1px solid var(--border);
		border-radius: 9px;
		padding: 14px;
		background: var(--surface);
	}
	.dymo-meta {
		font-size: 11.5px;
		color: var(--text-dim);
		margin: 4px 0;
	}
	.dymo-preview {
		width: min(100%, 520px);
		margin: 12px 0;
		border: 1px solid #bbb;
		background: white;
		color: #111;
		display: flex;
		padding: 2.5%;
		box-sizing: border-box;
		gap: 2%;
	}
	.dymo-swatch {
		display: grid;
		width: min(100%, 260px);
		aspect-ratio: 4 / 3;
		grid-template-columns: 12.5% 42.5% 40% 5%;
		grid-template-rows: 9% 15% 13% 53% 10%;
		background: white;
		color: black;
		font-size: 13px;
		overflow: hidden;
	}
	.dymo-swatch strong {
		grid-column: 2 / 4;
		font-size: 17px;
	}
	.dymo-swatch strong:first-child {
		grid-row: 2;
	}
	.dymo-swatch strong:nth-child(2) {
		grid-row: 3;
	}
	.dymo-swatch strong,
	.dymo-swatch b {
		overflow: hidden;
		white-space: nowrap;
		text-overflow: ellipsis;
	}
	.dymo-swatch .dymo-copy {
		grid-area: 4 / 2;
	}
	.dymo-swatch svg {
		grid-area: 4 / 3;
		width: 100%;
	}
	.dymo-custom {
		width: min(100%, 240px);
		aspect-ratio: 4 / 3;
		padding: 12px 12px 12px 20px;
	}
	.dymo-custom strong {
		font-size: 1.15rem;
	}
	.dymo-copy {
		min-width: 0;
		flex: 1;
		display: flex;
		flex-direction: column;
		justify-content: space-between;
		overflow: hidden;
	}
	.dymo-copy strong {
		font-size: clamp(18px, 4vw, 34px);
		line-height: 1;
	}
	.dymo-copy span,
	.dymo-copy small {
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.dymo-qr {
		aspect-ratio: 1;
		height: 100%;
		align-self: center;
		max-width: 40%;
		border: 6px solid white;
		outline: 1px dashed #777;
		display: grid;
		place-items: center;
		font-weight: 700;
		background: repeating-conic-gradient(#111 0 25%, #fff 0 50%) 0 / 8px 8px;
		color: white;
		text-shadow: 0 1px 2px black;
	}
	.dymo-order {
		font-size: 12px;
		margin: 10px 0;
	}
	.dymo-order ol {
		display: flex;
		gap: 6px 20px;
		flex-wrap: wrap;
		margin: 6px 0;
		padding-left: 24px;
		max-height: 100px;
		overflow: auto;
	}
	.dymo-result {
		font-size: 12px;
		padding: 8px;
		margin: 8px 0;
		border-radius: 6px;
		background: var(--accent-wash);
	}
	.dymo-actions {
		display: flex;
		gap: 8px;
		margin-top: 10px;
	}
	/* Spool list keeps a full column; layout + preview share the second one… */
	@media (max-width: 860px) {
		.print-panel {
			grid-template-columns: 1fr 1fr;
		}
		.col.preview {
			grid-column: 1 / -1;
		}
	}
	/* …then everything stacks on phones. */
	@media (max-width: 560px) {
		.print-panel {
			grid-template-columns: 1fr;
		}
	}
	.col {
		display: flex;
		flex-direction: column;
		gap: 10px;
		min-width: 0;
	}
	.col-head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		font-weight: 600;
		font-size: 12px;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: var(--text-dim);
	}
	.mini-actions {
		display: flex;
		gap: 2px;
	}
	.mini-actions button {
		background: none;
		border: none;
		color: var(--accent-soft);
		font-size: 12px;
		cursor: pointer;
		padding: 2px 4px;
	}
	.mini-actions button:disabled {
		color: var(--text-dim);
		cursor: default;
		opacity: 0.6;
	}
	.search-row {
		display: flex;
		gap: 8px;
	}
	.search-row .search {
		flex: 1;
		min-width: 0;
	}
	.seg.sort {
		flex: none;
	}
	.seg.sort button {
		padding: 6px 9px;
		font-size: 11.5px;
	}
	.search,
	.fld select {
		width: 100%;
		border: 1px solid var(--border-strong);
		background: none;
		border-radius: 6px;
		padding: 7px 9px;
		color: var(--text);
		font-size: 12.5px;
		font-family: inherit;
	}
	input:focus,
	select:focus {
		outline: none;
		border-color: var(--accent);
	}
	.spool-list {
		border: 1px solid var(--border);
		border-radius: 8px;
		max-height: 340px;
		overflow-y: auto;
		padding: 4px;
	}
	/* The shared pager is styled as a list-footer bar; here it sits under a bordered
	   box in a narrow column, so drop the bar chrome. */
	.spools :global(.pager) {
		padding: 0;
		border-top: none;
		background: none;
	}
	.spool-item {
		display: flex;
		align-items: center;
		gap: 8px;
		padding: 5px 6px;
		border-radius: 5px;
		font-size: 12px;
		color: var(--text-2);
		cursor: pointer;
	}
	.spool-item:hover {
		background: var(--accent-wash-soft);
	}
	.spool-item .lbl {
		flex: 1;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.spool-item .reg {
		flex: none;
		font-size: 11px;
		color: var(--text-dim);
		white-space: nowrap;
	}
	/* Highlight the registration date of spools added in the last 24h so a fresh
	   batch is easy to spot when scanning the list. */
	.spool-item.recent .reg {
		color: var(--accent-soft);
		font-weight: 600;
	}
	.count,
	.grid-info {
		font-size: 11.5px;
		color: var(--text-dim);
	}
	.fld {
		display: flex;
		flex-direction: column;
		gap: 4px;
		font-size: 11px;
		color: var(--text-dim);
	}
	/* Read-only display styled like a disabled NumberInput — the label size is
	   owned by the design, not editable here. */
	.ro {
		border: 1px solid var(--border);
		border-radius: 6px;
		padding: 7px 9px;
		color: var(--text-2);
		font-size: 12.5px;
		background: var(--surface-2);
	}
	.linkbtn {
		align-self: flex-start;
		background: none;
		border: none;
		padding: 2px 0;
		color: var(--accent-soft);
		font-size: 11px;
		font-family: inherit;
		cursor: pointer;
	}
	.help {
		margin: 2px 0 0;
		font-size: 11px;
		line-height: 1.35;
		color: var(--text-dim);
	}
	.warn {
		font-size: 11.5px;
		line-height: 1.35;
		color: var(--danger, #e5484d);
	}
	.row2 {
		display: grid;
		grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
		gap: 8px;
	}
	.row4 {
		display: grid;
		/* 2×2 so each margin field has room for a 3-digit value plus the mm unit
		   and steppers. */
		grid-template-columns: repeat(2, minmax(0, 1fr));
		gap: 6px 8px;
	}
	.seg {
		display: flex;
		border: 1px solid var(--border-strong);
		border-radius: 7px;
		overflow: hidden;
	}
	.seg button {
		flex: 1;
		background: none;
		border: none;
		color: var(--text-dim);
		padding: 7px;
		font-size: 12px;
		cursor: pointer;
	}
	.seg button.active {
		background: var(--accent-wash);
		color: var(--accent-soft);
		font-weight: 600;
	}
	.chk {
		display: flex;
		align-items: center;
		gap: 7px;
		font-size: 12.5px;
		color: var(--text-2);
		cursor: pointer;
	}
	.preview-wrap {
		display: flex;
		justify-content: center;
		padding: 12px;
		background: var(--surface-2);
		border-radius: 8px;
	}
	.preview-fit {
		display: flex;
		justify-content: center;
		width: 100%;
		min-width: 0;
	}
	.muted {
		color: var(--text-dim);
		font-size: 12.5px;
	}
	.small {
		font-size: 11px;
	}
	.print-btn {
		display: flex;
		align-items: center;
		flex-wrap: wrap;
		gap: 8px;
		margin-top: auto;
		padding-top: 8px;
	}
</style>
