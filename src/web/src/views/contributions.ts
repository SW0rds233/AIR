import type { ContributionAssessment } from '../contracts/publication-quality';
import { supportKindLabel, wbEsc as esc } from './research-workbench';

/** A result can support a draft without authorizing final delivery. */
export function contributionStage(report?: ContributionAssessment | null) {
  if (typeof report?.ready !== 'boolean') return null; // historical run, no assessment
  if (!report.ready || !report.results?.length) {
    return { canDraft: false, title: '暂不成稿，核心成果待核验', next: '先补齐关键依据或推导，核验后再审查核心论证。' };
  }
  switch (report.argument_review?.decision) {
    case 'passed': return report.can_draft === true
      ? { canDraft: true, title: '核心论证通过，可撰写全文', next: '根据核验结果撰写全文，再进行独立审阅。' }
      : { canDraft: false, title: '当前成果需复核', next: '核对当前命题版本及其依据，重新审查核心论证。' };
    case 'revise': return { canDraft: false, title: '核心论证待修订', next: '按审查意见修订论证，复核通过后再撰写全文。' };
    case 'unavailable': return { canDraft: false, title: '核心论证审查未完成', next: '恢复核心论证审查，再决定是否成稿。' };
    default: return { canDraft: false, title: '成果已核验，核心论证待审查', next: '先核对论证的前提、推导和适用条件。' };
  }
}

/** Use the assessment from this snapshot, never the latest state of the project. */
export function renderContributions(report?: ContributionAssessment | null): string {
  const stage = contributionStage(report);
  if (!report || !stage) return '';
  const results = Array.isArray(report.results) ? report.results : [];
  const gaps = Array.isArray(report.gaps) ? report.gaps : [];
  const reason = report.argument_review?.reason;
  const steps = stage.canDraft && Array.isArray(report.argument_review?.argument)
    ? report.argument_review.argument : [];
  const rows = results.map(item => {
    const label = item.status === 'refuted' ? '已反驳' : '已核验';
    const step = steps.find(row => row.claim_id === item.claim_id && row.claim_version === item.claim_version);
    const basis = supportKindLabel(item.support_kind);
    const details = [
      item.claim_version ? `第 ${item.claim_version} 版` : '',
      basis !== item.support_kind && basis !== '-' ? basis : '',
      item.verification_ids?.length ? `${item.verification_ids.length} 条验证记录` : '',
      item.evidence_ids?.length ? `${item.evidence_ids.length} 条证据` : '',
    ].filter(Boolean).join(' · ');
    return `<li><div><strong>${label}</strong><small>${esc(details)}</small></div>
      <p>${esc(item.statement)}</p>
      ${item.premises?.length ? `<p>前提　${esc(item.premises.join('、'))}</p>` : ''}
      ${item.scope ? `<p>适用范围　${esc(item.scope)}</p>` : ''}
      ${step ? `<p><strong>研究贡献</strong>　${esc(step.contribution)}</p>
        <p>推导　${esc(step.derivation)}</p>
        <p>成立条件　${esc(step.boundary)}</p>
        <p>反例检查　${esc(step.challenge)}</p>` : ''}</li>`;
  });
  for (const gap of gaps) {
    rows.push(`<li><div><strong>待核验</strong>${esc(gap.statement)}</div>
      ${(gap.reasons || []).map(message => `<p>${esc(message)}</p>`).join('')}</li>`);
  }
  return `<details class="quality-questions" data-disclosure="contributions">
    <summary>${stage.title}<span>已核验 ${results.length} 项 · 研究缺口 ${gaps.length} 项</span></summary>
    ${reason ? `<p>论证审查意见　${esc(reason)}</p>` : ''}
    ${rows.length ? `<ol>${rows.join('')}</ol>` : '<p>尚未登记可供核验的核心命题。</p>'}
  </details>`;
}
