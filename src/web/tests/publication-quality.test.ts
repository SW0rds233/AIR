import { describe, expect, test } from 'vitest';
import { renderPublicationQuality } from '../src/views/publication-quality';
import { renderResearchOverview } from '../src/views/research-overview';

function view(input: Parameters<typeof renderPublicationQuality>[0]) {
  const host = document.createElement('div');
  host.innerHTML = renderPublicationQuality(input);
  return host;
}

describe('publication quality is anchored to the current manuscript', () => {
  test('partial findings show their exact quote while final scoring is pending', () => {
    const node = view({ publication_quality: { review: { state: 'incomplete',
      coverage: { completed: 2, total: 18, errors: ['摘要遗漏<窗口三>'], by_kind: {content: {completed: 1, total: 9},
        material: {completed: 1, total: 9}} }, partial_findings: [{ severity: 'major',
        summary: '引用对象有误', quoted_text: '<样本原句>' }] } } });
    expect(node.textContent).toContain('引用对象有误');
    expect(node.textContent).toContain('<样本原句>');
    expect(node.textContent).toContain('2 / 18');
    expect(node.textContent).toContain('正文 1/9、材料 1/9');
    expect(node.textContent).toContain('16 批待核准');
    expect(node.textContent).toContain('摘要遗漏<窗口三>');
    expect(node.querySelector('.ready')).toBeNull();
  });
  test('missing checks remain unknown, not passed or scored zero', () => {
    const node = view({});
    expect(node.textContent).toContain('交付状态待评估');
    expect(node.textContent).toContain('尚未检查');
    expect(node.textContent).not.toContain('评分 0');
    expect(node.querySelector('.ready')).toBeNull();
  });

  test('a passing historical score does not certify the current manuscript', () => {
    const node = view({ publication_quality: {
      manuscript: { version: 5 }, delivery: { accepted: true },
      review: { score: 89, threshold: 80, current: false, semantic_reviewed: true },
    } });
    expect(node.textContent).toContain('当前稿待复审');
    expect(node.textContent).toContain('历史稿评分 89');
    expect(node.querySelector('.ready')).toBeNull();
  });

  test('incomplete semantic coverage blocks a ready badge', () => {
    const node = view({ publication_quality: {
      delivery: { accepted: true }, review: { current: true, semantic_reviewed: true,
        coverage: { completed: 1, total: 3 } },
    } });
    expect(node.textContent).toContain('审阅未覆盖全文');
    expect(node.textContent).toContain('已审批次 1 / 3');
    expect(node.querySelector('.ready')).toBeNull();
  });

  test('does not display an unreviewed score as quality measurement', () => {
    const node = view({ publication_quality: { review: { current: true, semantic_reviewed: false, score: 0 } } });
    expect(node.textContent).toContain('待语义审阅');
    expect(node.textContent).not.toContain('评分 0');
  });

  test('shows section scores only for the matching completed batch count', () => {
    const review = { state: 'incomplete' as const, coverage: { completed: 32, total: 62 },
      provisional_scores: { completed: 32, total: 62, category_scores: { science: 65, citation: 45 } } };
    expect(view({ publication_quality: { review } }).textContent).toContain('已核准 32/62 批的分项最低分　科学性 65 · 引用 45');
    review.coverage.completed = 34;
    expect(view({ publication_quality: { review } }).textContent).not.toContain('科学性 65');
  });

  test('no historical review stays unreviewed, not waiting for re-review', () => {
    const node = view({ publication_quality: { manuscript: { version: null },
      review: { current: false, semantic_reviewed: false, score: null, reviewed_version: null } } });
    expect(node.textContent).not.toContain('当前稿待复审');
    expect(node.textContent).toContain('稿件版本未记录');
  });

  test('a provisional denominator never claims full review coverage', () => {
    const node = view({ publication_quality: { delivery: { accepted: true },
      review: { current: true, semantic_reviewed: true, score: 99,
        coverage: { completed: 1, total: 1, status: 'incomplete', followup_plan_pending: true } } } });
    expect(node.textContent).toContain('后续跨章节审阅待规划');
    expect(node.textContent).toContain('审阅未覆盖全文');
    expect(node.textContent).not.toContain('评分 99');
    expect(node.querySelector('.ready')).toBeNull();
  });

  test('a section containing only limitations is not mapped as a substantive answer', () => {
    const node = view({ publication_quality: { question_coverage: { mapped: 0, total: 1,
      items: [{ question: '技术条件？', status: 'limitations_only', section_ids: ['limitations'] }] } } });
    expect(node.querySelector('.quality-questions .tag')?.textContent).toBe('仅局限说明');
  });

  test.each(['scope_changed', 'scope_untracked'])('question scope %s requires rechecking existing section links', (status) => {
    const node = view({ publication_quality: { question_coverage: { mapped: 0, total: 1,
      items: [{ question: '技术条件？', status, section_ids: ['method'] }] } } });
    expect(node.querySelector('.quality-questions .tag')?.textContent).toBe('待复核');
    expect(node.querySelector('.quality-questions .t-in_progress')).toBeNull();
  });

  test('undeclared question coverage is unchecked rather than an empty completion ratio', () => {
    const node = view({ publication_quality: { question_coverage: { status: 'not_declared', mapped: 0, total: 0 } } });
    expect(node.querySelector('.quality-metrics strong')?.textContent).toBe('尚未检查');
    expect(node.textContent).not.toContain('0 / 0');
  });

  test('only current supporting evidence is counted as support', () => {
    const node = view({ evidence: [
      { support: 'supports' }, { support: 'supports', stale: true },
      { support: 'partially_supports' }, { support: 'background' },
      { support: 'relevant' }, { support: 'insufficient' }, { support: 'context' },
    ] });
    expect(node.textContent).toContain('1 条支持 · 1 条部分支持');
    expect(node.textContent).toContain('另有 3 条相关或背景材料；共 7 条记录');
  });

  test('question mapping is structural and external text is escaped', () => {
    const node = view({ publication_quality: {
      question_coverage: { mapped: 1, total: 3,
        items: [{ question: '<img src=x onerror=alert(1)>', section_ids: ['discussion'] }] },
      delivery: { accepted: false, blocking: [{ message: '<script>bad()</script>' }] },
    } });
    expect(node.textContent).toContain('1 / 3');
    expect(node.textContent).toContain('结构关联不代表已论证充分');
    expect(node.textContent).not.toContain('已回答');
    expect(node.querySelector('img, script')).toBeNull();
  });

  test('passes only on an explicit delivery decision and reviewed current manuscript', () => {
    const node = view({ publication_quality: { delivery: { accepted: true, blocking: [] },
      review: { current: true, semantic_reviewed: true, coverage: { completed: 3, total: 3 } } } });
    expect(node.querySelector('.ready')).not.toBeNull();
    expect(node.textContent).toContain('已通过交付检查');
  });

  test('overview keeps evidence and adjustment anchors available with empty evidence', () => {
    const host = document.createElement('div');
    host.innerHTML = renderResearchOverview({ project_id: 'test', spec: { problem_statement: 'test' },
      model_selection: { models: [{ id: 'm1', name: 'model' }] } }, { data: () => null, openClaimId: () => '' });
    expect(host.querySelector('#wb-evidence')).not.toBeNull();
    expect(host.querySelector('#wb-feedback input[aria-label]')).not.toBeNull();
    expect(host.querySelector('[data-disclosure="research-method"]')?.hasAttribute('open')).toBe(false);
    expect(host.querySelector('table.wb')?.parentElement?.className).toBe('wb-wrap');
  });
});
