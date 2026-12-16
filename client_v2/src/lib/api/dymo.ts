import { getJson, postJson } from './http';

export interface DymoConfig {
	enabled: boolean;
	preset: string;
	preset_description: string;
	width_mm: number;
	height_mm: number;
	media: string;
	allowed_media: string[];
	batch_limit: number;
	qr_base_url: string;
	queue_status: string;
}

export interface DymoPrintResult {
	request_token: string;
	kind: 'spool' | 'filament';
	ordered_ids: number[];
	status: 'accepted' | 'failed' | 'uncertain';
	count: number;
	ipp_job_id: string | null;
	queue_status: string;
	preset: string;
	media: string;
	created_at: string;
	error: string | null;
}

export function newDymoRequestToken(): string {
	if (typeof globalThis.crypto?.randomUUID === 'function') return globalThis.crypto.randomUUID();
	if (typeof globalThis.crypto?.getRandomValues !== 'function') {
		throw new Error('This browser cannot create a safe DYMO request token.');
	}
	const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
	bytes[6] = (bytes[6] & 0x0f) | 0x40;
	bytes[8] = (bytes[8] & 0x3f) | 0x80;
	const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('');
	return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function getDymoConfig(): Promise<DymoConfig> {
	return getJson<DymoConfig>('/dymo/config');
}

export function sendDymoBatch(
	kind: 'spool' | 'filament',
	ids: number[],
	requestToken: string,
	reprintOf: string | null = null,
	includeTemperatures = false
): Promise<DymoPrintResult> {
	return postJson<DymoPrintResult>('/dymo/print', {
		kind,
		ids,
		request_token: requestToken,
		reprint_of: reprintOf,
		...(includeTemperatures ? { include_temperatures: true } : {})
	});
}
