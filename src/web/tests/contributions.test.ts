import { expect, test } from 'vitest';
import type { ContributionAssessment } from '../src/contracts/publication-quality';
import { refreshTargets } from '../src/events/session-events';
import { ROLE_LABEL } from '../src/state/research-store';
import { artifactNote } from '../src/views/artifacts';
import { renderPaperTraceability } from '../src/views/paper/traceability';
import { renderPublicationQuality } from '../src/views/publication-quality';

const verified: ContributionAssessment = {
  ready: true, can_draft: false, results: [{ claim_id: 'hidden-claim', claim_version: 2, status: 'refuted',
    statement: '所有样本均达标', premises: ['冷链告警'], scope: '航行中', support_kind: 'constraint_solve',
    verification_ids: ['hidden-assessment'] }], gaps: [],
};
const step = { claim_id: 'hidden-claim', claim_version: 2, basis_ids: ['hidden-assessment'],
  contribution: '存在超时事件', derivation: '比较告警与处置时间', boundary: '同一航段', challenge: '检查记录是否补传' };

test('a live result still needs argument review and full paper review', () => {
  expect(ROLE_LABEL.argument).toBe('核心论证');
  expect(refreshTargets('contribution_assessed')).toContain('overview');
  const html = renderPublicationQuality({ publication_quality: {
    contribution_assessment: verified, writing: { state: 'not_started' },
  } });
  expect(html).toContain('核心论证待审查');
  expect(html).toContain('已反驳');
  expect(html).toContain('约束求解');
  expect(html).toContain('1 条验证记录');
  expect(html).not.toContain('hidden-');
  expect(html).not.toContain('已通过交付检查');
  const draft = renderPublicationQuality({ publication_quality: {
    contribution_assessment: { ...verified, can_draft: true, argument_review: { decision: 'passed', argument: [step] } },
    writing: { state: 'not_started' },
  } });
  expect(draft).toContain('可撰写全文');
  expect(draft).toContain(step.challenge);
  expect(draft).toContain(step.contribution);
  expect(draft).not.toContain('已通过交付检查');
});

test('a memo directs the reader to research gaps, not to resume a paper', () => {
  const report = { ready: false, can_draft: false, results: [], gaps: [{ statement: '新增备份链路',
    reasons: ['缺少<告警>数据'] }] };
  const html = renderPublicationQuality({ publication_quality: {
    contribution_assessment: report, manuscript: { document_kind: 'research_memo' },
    writing: { state: 'incomplete', checkpoint_available: true },
  } });
  expect(html).toContain('暂不成稿');
  expect(html).toContain('新增备份链路');
  expect(html).toContain('缺少&lt;告警&gt;数据');
  expect(html).not.toContain('继续写作');
  expect(renderPaperTraceability({ contribution_assessment: report, delivery_accepted: false }))
    .toContain('缺少&lt;告警&gt;数据');
  expect(artifactNote({ name: 'manuscript.pdf', delivery_accepted: false })).toContain('未通过交付');
});

test('frozen results distinguish argument revision and unavailable reviews without inventing legacy decisions', () => {
  for (const decision of ['revise', 'unavailable'] as const) {
    const html = renderPaperTraceability({ contribution_assessment: { ...verified,
      argument_review: { decision, reason: '待核对 <script> 要求', argument: [step] } } });
    expect(html).toContain(decision === 'revise' ? '核心论证待修订' : '核心论证审查未完成');
    expect(html).toContain('&lt;script&gt;');
    expect(html).not.toContain(step.contribution);
    expect(html).not.toContain('可撰写全文');
  }
  expect(renderPaperTraceability({})).not.toContain('核心论证');
  const stale = renderPaperTraceability({ contribution_assessment: { ...verified,
    argument_review: { decision: 'passed', argument: [step] } } });
  expect(stale).not.toContain(step.contribution);
  expect(stale).not.toContain('可撰写全文');
  expect(artifactNote({ name: 'old.pdf', delivery_level: '归档稿' })).toBe(' · 归档稿');
});
