/** Frozen UI sample only; no model calls or research actions are executed. */
import '../../src/styles/base.css';
import '../../src/styles/workbench.css';
import '../../src/styles/team.css';
import { renderResearchOverview } from '../../src/views/research-overview';

const data = {
  project_id: 'preview-xingwang-fisheries',
  spec: { problem_statement: '中国星网如何支持渔业转型？——作用机制、业态变化与技术条件' },
  publication_quality: {
    manuscript: { version: 5 },
    delivery: { level: 'working_draft', accepted: false,
      blocking: ['当前稿完成了修订，仍需重新审阅其论证与证据。', '技术要求尚未与正文完整关联。'] },
    review: { current: false, score: 82, threshold: 80, semantic_reviewed: true,
      reviewed_version: 4, coverage: { completed: 2, total: 3 } },
    question_coverage: { mapped: 2, total: 3, items: [
      { question: '星网能够为渔业提供哪些支持？', section_ids: ['机制分析'], detail: '正文讨论通信可达性与渔船协同。' },
      { question: '渔业业态可能发生什么变化？', section_ids: ['业态变化'], detail: '需检验成本假设与适用边界。' },
      { question: '关键技术要求与解决办法是什么？', section_ids: [], detail: '尚未找到对应章节。' },
    ] },
  },
  claims: [{ id: 'claim-1', statement: '连接可达性的改善可能降低船岸协同的信息成本。', status: 'proposed', support_kind: 'mechanism', coverage: 'conditional' }],
  obligations: [{ id: 'ob-1', statement: '明确覆盖、资费与船载终端成本的联合约束。', status: 'open' }],
  evidence: [
    { id: 'e-1', title: '研究样例 · 海上通信资料', support: 'background', locator: '第 2 节', support_reason: '仅提供技术背景，尚未建立对具体结论的支持。' },
    { id: 'e-2', title: '研究样例 · 供应链协调分析', support: 'supports', locator: '第 3 节', support_reason: '用于示例支持关系展示，非真实文献。' },
  ],
  objects: { claims_supported: 0, claims_open: 1, evidence: 2 },
  budget: { actions_used: 6, max_actions: 40, done: false },
  events: [{ seq: 6, detail: '修订正文后，等待当前版本复审。' }],
};

document.getElementById('workbench')!.innerHTML = renderResearchOverview(data, { data: () => null, openClaimId: () => '' });
document.getElementById('workbench')!.style.display = 'block';
document.getElementById('preview')!.style.display = 'none';
document.querySelectorAll<HTMLElement>('[data-tab]').forEach(tab => {
  const selected = tab.dataset.tab === 'workbench';
  tab.classList.toggle('active', selected);
  tab.setAttribute('aria-selected', String(selected));
});
document.getElementById('log')!.innerHTML = '<div class="msg msg-agent"><div class="message-content"><strong>界面检查 · 静态样例</strong><p>此页面仅用于检查布局和阅读顺序，未启动研究。所示评分、证据及稿件状态均为测试数据。</p></div></div>';
