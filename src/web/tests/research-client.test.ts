import { expect, test, vi } from 'vitest';
import { buildUrl, createResearchClient, ENDPOINTS, endpointMethod } from '../src/api/research-client';

test('a successful HTML fallback cannot masquerade as a JSON API result', async () => {
  const fetchImpl = vi.fn(async () => new Response('<!doctype html>'));
  await expect(createResearchClient({ fetchImpl }).json('/api/sources'))
    .rejects.toMatchObject({ status: 200, detail: '响应不是 JSON (HTTP 200)' });
});

test('structured FastAPI errors keep the rejected field and reason', async () => {
  const fetchImpl = vi.fn(async () => Response.json({ detail: [
    { loc: ['body', 'source_policy'], msg: 'Invalid policy' },
  ] }, { status: 422 }));
  await expect(createResearchClient({ fetchImpl }).json('/api/sessions'))
    .rejects.toMatchObject({ status: 422, detail: 'body.source_policy · Invalid policy' });
});

test('artifact preview and download preserve the entire nested filename', () => {
  const name = '研究 #1/图&A+1%.png';
  const preview = new URL(buildUrl(ENDPOINTS.artifact(name)));
  expect(decodeURIComponent(preview.pathname)).toBe('/api/artifacts/' + name);
  expect(preview.hash).toBe('');
  expect(new URL(buildUrl(ENDPOINTS.artifactDownload, { name })).searchParams.get('name')).toBe(name);
  expect(endpointMethod('libraryPickFolder')).toBe('POST');
  expect(endpointMethod('libraryReindex')).toBe('POST');
});
