import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('./config', () => ({ API_BASE: 'http://spoolman.test/api/v1' }));

import { newDymoRequestToken, sendDymoBatch } from './dymo';

afterEach(() => vi.unstubAllGlobals());

describe('DYMO API', () => {
	it('creates an RFC 4122 token without randomUUID for LAN Safari', () => {
		vi.stubGlobal('crypto', {
			getRandomValues: (bytes: Uint8Array) => {
				bytes.set(Array.from({ length: 16 }, (_value, index) => index));
				return bytes;
			}
		});
		expect(newDymoRequestToken()).toBe('00010203-0405-4607-8809-0a0b0c0d0e0f');
	});

	it('preserves selected order and sends the idempotency token', async () => {
		const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
			new Response(
				JSON.stringify({
					request_token: 'same-token',
					kind: 'spool',
					ordered_ids: [8, 3, 5],
					status: 'accepted',
					count: 3,
					ipp_job_id: 'queue-42',
					queue_status: 'idle',
					preset: 'dymo-99010',
					media: 'w79h252.2',
					created_at: '2026-12-13T00:00:00Z',
					error: null
				}),
				{ status: 200, headers: { 'content-type': 'application/json' } }
			)
		);
		vi.stubGlobal('fetch', fetchMock);

		await sendDymoBatch('spool', [8, 3, 5], 'same-token');
		const request = fetchMock.mock.calls[0][1] as RequestInit;
		expect(JSON.parse(String(request.body))).toEqual({
			kind: 'spool',
			ids: [8, 3, 5],
			request_token: 'same-token',
			reprint_of: null
		});
	});

	it('links an explicit reprint to the prior job for queue reconciliation', async () => {
		const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
			new Response(
				JSON.stringify({
					request_token: 'new-token',
					kind: 'filament',
					ordered_ids: [2],
					status: 'accepted',
					count: 1,
					ipp_job_id: 'queue-43',
					queue_status: 'idle',
					preset: 'dymo-99010',
					media: 'w79h252.2',
					created_at: '2026-12-13T00:00:00Z',
					error: null
				}),
				{ status: 200, headers: { 'content-type': 'application/json' } }
			)
		);
		vi.stubGlobal('fetch', fetchMock);

		await sendDymoBatch('filament', [2], 'new-token', 'old-token', true);
		const request = fetchMock.mock.calls[0][1] as RequestInit;
		expect(JSON.parse(String(request.body)).include_temperatures).toBe(true);
		expect(JSON.parse(String(request.body)).reprint_of).toBe('old-token');
	});
});
