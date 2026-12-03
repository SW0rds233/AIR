import { afterEach, expect, test, vi } from 'vitest';
import { createSessionStream } from '../src/events/session-stream';
import type { ResearchClient } from '../src/api/research-client';

class Socket {
  static last: Socket;
  onerror?: () => void;
  onmessage?: (event: {data: string; lastEventId: string}) => void;
  constructor(readonly url: string) { Socket.last = this; }
  close() {}
}

function setup() {
  vi.stubGlobal('EventSource', Socket);
  let active = 'old';
  let settle!: (state: Record<string, unknown>) => void;
  const json = vi.fn(() => new Promise(resolve => { settle = resolve; }));
  const handleEvent = vi.fn(), onGap = vi.fn();
  const stream = createSessionStream({
    api: {json} as unknown as ResearchClient, currentThreadId: () => active,
    handleEvent, onGap, onCompensate: vi.fn(), onOfflineStatus: vi.fn(),
    getCursor: () => 4, recordCursor: vi.fn(),
  });
  stream.connect(active);
  return { stream, handleEvent, onGap, settle: (status: Record<string, unknown>) => settle(status),
    switchSession: () => { active = 'new'; stream.connect(active); } };
}
afterEach(() => vi.unstubAllGlobals());

test('gap notice survives inherited EventSource lastEventId and retained frames are processed', () => {
  const ui = setup();
  const send = (type: string, lastEventId: string) =>
    Socket.last.onmessage?.({data: JSON.stringify({type}), lastEventId});
  send('event_log_truncated', '4');
  send('done', '10');
  expect(ui.onGap).toHaveBeenCalled();
  expect(ui.handleEvent).toHaveBeenCalledWith(expect.objectContaining({type: 'done'}));
});

test.each(['done', 'partial', 'interrupted'])('a disconnected %s run delivers its actual summary', async status => {
  const ui = setup();
  Socket.last.onerror?.();
  ui.settle({status, final_state: {delivery_accepted: false, stop_reason: '检索受限'}});
  await Promise.resolve();
  expect(ui.handleEvent).toHaveBeenCalledWith(expect.objectContaining({
    type: 'done', state: {delivery_accepted: false, stop_reason: '检索受限'},
  }));
  expect(ui.stream.isOpen()).toBe(false);
});

test('late state response from an old session cannot finish the current one', async () => {
  const ui = setup();
  Socket.last.onerror?.();
  ui.switchSession();
  ui.settle({status: 'done'});
  await Promise.resolve();
  expect(ui.handleEvent).not.toHaveBeenCalled();
  expect(ui.stream.isOpen()).toBe(true);
  ui.stream.close();
});
