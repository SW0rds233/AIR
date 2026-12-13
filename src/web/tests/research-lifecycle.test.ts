import { expect, test, vi } from 'vitest';
import { createIntakeController, type IntakeDeps } from '../src/features/intake/controller';
import { createSessionController, type SessionDeps } from '../src/session-controller';
import { dispatch, getState } from '../src/state/research-store';
import { renderPublicationQuality } from '../src/views/publication-quality';
import { renderResearchOverview } from '../src/views/research-overview';

function noopDeps() {
  return new Proxy({}, { get: () => vi.fn() });
}

test('history deletion targets the open selection and a late reply preserves the next session', async () => {
  document.body.innerHTML = '<select id="hist"><option>A</option><option>B</option></select>';
  const select = document.querySelector('select')!;
  const alert = vi.spyOn(window, 'alert').mockImplementation(() => {});
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
  let finish!: (body: object) => void;
  const json = vi.fn().mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
    .mockResolvedValue({ conversations: [] });
  const closeStream = vi.fn();
  const ctrl = createSessionController({ api: { json }, closeStream, refreshContexts: vi.fn() } as unknown as SessionDeps);
  try {
    dispatch({ type: 'selection/patch', patch: { sessionId: 'A' } });
    select.value = 'B';
    ctrl.deleteSession();
    expect(json).not.toHaveBeenCalled();
    expect(confirm).not.toHaveBeenCalled();
    select.value = 'A';
    ctrl.deleteSession();
    expect(json).toHaveBeenCalledWith('/api/sessions/A', { method: 'DELETE' });
    dispatch({ type: 'selection/patch', patch: { sessionId: 'B' } });
    finish({ removed: [] });
    await Promise.resolve();
    expect(getState().selection.sessionId).toBe('B');
    expect(closeStream).not.toHaveBeenCalled();
  } finally {
    alert.mockRestore();
    confirm.mockRestore();
    dispatch({ type: 'selection/reset' });
  }
});

test.each([['0', 0], ['', null]])('intake sends explicit review limits %s without overriding server defaults', (input, expected) => {
  document.body.innerHTML = `<input id="maxrev" value="${input}"><input id="reviewthreshold" value="${input}">
    <input id="projid" value="p"><input id="probid" value="q">`;
  const raw = vi.fn((_url: unknown, _options: { body?: unknown }) => new Promise<Response>(() => {}));
  const deps = { ...noopDeps(), api: { raw }, ensureDraftProjectId: () => 'p',
    setMode: vi.fn(), setStatus: vi.fn(), clearReply: vi.fn(), addMsg: vi.fn(),
    switchTab: vi.fn(), refreshHistorySelect: vi.fn(), refreshWorkbench: vi.fn() } as unknown as IntakeDeps;
  const intake = createIntakeController(deps);
  intake.start('研究通信如何影响渔业。');
  intake.startWithResume('研究通信如何影响渔业。');
  for (const [, options] of raw.mock.calls) {
    if (expected === null) expect(options.body).not.toHaveProperty('review_threshold');
    else expect(options.body).toHaveProperty('review_threshold', 0);
  }
  const body = raw.mock.calls[0]?.[1]?.body as Record<string, unknown>;
  expect(body.max_review_revisions).toBe(expected);
  for (const key of ['max_revisions', 'skip_retrieval', 'max_actions', 'max_tool_calls', 'keywords', 'subtopics']) {
    expect(body).not.toHaveProperty(key);
  }
});

test('review defaults only set placeholders and an older server still works', async () => {
  const json = vi.fn().mockResolvedValueOnce({review_threshold: 72, max_review_revisions: 0})
    .mockRejectedValueOnce(new Error('404'));
  const setPlaceholder = vi.fn();
  const intake = createIntakeController({ api: { json }, setPlaceholder } as unknown as IntakeDeps);
  await intake.loadReviewDefaults();
  expect(json).toHaveBeenCalledWith('/api/team/defaults');
  expect(setPlaceholder).toHaveBeenCalledWith('reviewthreshold', '72');
  expect(setPlaceholder).toHaveBeenCalledWith('maxrev', '0');
  await intake.loadReviewDefaults();
  expect(setPlaceholder).toHaveBeenCalledTimes(2);
});

test('ending a partial run does not announce completed research and preserves its reason', () => {
  const messages: string[] = [];
  const deps = { addMsg: (text: string) => messages.push(text), setStatus: vi.fn(), setMode: vi.fn(),
    switchTab: vi.fn(), refreshWorkbench: vi.fn(), refreshArtifacts: vi.fn(), refreshContexts: vi.fn(),
    refreshHistorySelect: vi.fn(), closeStream: vi.fn() } as unknown as SessionDeps;
  createSessionController(deps).onDone({ delivery_level: '研究备忘录（未审阅）', gate_passed: false,
    delivery_accepted: false, stop_reason: '任务墙钟预算耗尽' });
  expect(messages.join('\n')).toContain('本轮运行结束');
  expect(messages.join('\n')).toContain('任务墙钟预算耗尽');
  expect(messages.join('\n')).not.toContain('研究完成');
});

test.each([['not_started', '尚未送审'], ['incomplete', '审阅未完成']])('review state %s has explicit copy', (state, label) => {
  const html = renderPublicationQuality({ publication_quality: { review: {
    state: state as 'not_started' | 'incomplete', semantic_reviewed: false, score: null,
  } } });
  expect(html).toContain(label);
  expect(html).not.toContain('评分 0');
});

test('saved chapters are visible before a complete manuscript exists', () => {
  const html = renderPublicationQuality({ publication_quality: { writing: {
    state: 'incomplete', completed: 4, total: 7, metadata_completed: false, checkpoint_available: true,
  } } });
  expect(html).toContain('已保存章节 4 / 7');
  expect(html).toContain('从已保存章节继续写作');
  expect(html).not.toContain('已通过交付检查');
});

test('local mechanism support never appears as support for a whole claim', () => {
  const html = renderPublicationQuality({ evidence: [{support: 'supports', support_scope: 'mechanism_link'}] });
  expect(html).toContain('0<span> 条支持 · 1 条部分支持');
  expect(html).toContain('仅针对机制环节或参数');
});

test('unknown model usage is displayed as budget occupancy, not exact consumption', () => {
  const html = renderResearchOverview({budget: {kind: 'team', usage_uncertain: true,
    tokens_used: 500, max_tokens: 1000, usage_note: '部分模型请求未返回用量。'}},
    {data: () => null, openClaimId: () => ''});
  expect(html).toContain('预算占用 token（含未知上界）');
  expect(html).toContain('部分模型请求未返回用量');
  expect(html).not.toContain('已用 token / 上限');
});
