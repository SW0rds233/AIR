/** Paper readiness is a backend decision, never a percentage inferred from activity. */
import type { PublicationQuality } from '../contracts/publication-quality';
import { contributionStage, renderContributions } from './contributions';

function esc(value: unknown): string {
  return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

function blockerText(value: unknown): string {
  if (typeof value === 'string') return value;
  if (!value || typeof value !== 'object') return '';
  const item = value as Record<string, unknown>;
  return String(item.message || item.detail || item.reason || item.description || item.code || '');
}

export function renderPublicationQuality(data: {
  publication_quality?: PublicationQuality;
  evidence?: Array<{ support?: string; stale?: boolean; support_scope?: string }>;
}): string {
  const quality = data.publication_quality || {};
  const review = quality.review || {};
  const delivery = quality.delivery || {};
  const questions = quality.question_coverage || {};
  const manuscript = quality.manuscript || {};
  const writing = quality.writing || {};
  const stage = contributionStage(quality.contribution_assessment);
  const beforePaper = stage && (!stage.canDraft || writing.state === 'not_started' || manuscript.document_kind === 'research_memo');
  const blockers = (delivery.blocking || []).map(blockerText).filter(Boolean);
  const stale = review.current === false && (count(review.score) || review.reviewed_version != null);
  const unreviewed = review.semantic_reviewed !== true;
  const reviewComplete = review.coverage?.status !== 'incomplete' && review.coverage?.followup_plan_pending !== true
    && (!review.coverage || !count(review.coverage.total)
      || (count(review.coverage.completed) && review.coverage.completed >= review.coverage.total));
  const accepted = delivery.accepted === true && !beforePaper && review.current === true && !unreviewed && reviewComplete && !blockers.length;
  const assessed = typeof delivery.accepted === 'boolean';
  const status = beforePaper ? (manuscript.document_kind === 'research_memo' ? '部分成果，保留为研究备忘录' : '研究成果与成稿条件')
    : writing.state === 'incomplete' ? '写作未完成，保留已有进度'
    : accepted ? '已通过交付检查' : stale ? '当前稿待复审'
    : assessed ? '尚未达到交付要求' : '交付状态待评估';
  const tone = accepted ? 'ready' : stale || assessed ? 'attention' : 'pending';
  const evidence = data.evidence || [];
  const supports = evidence.filter(item => item.support === 'supports' && item.stale !== true
    && (!item.support_scope || item.support_scope === 'claim')).length;
  const scoped = evidence.filter(item => ['mechanism_link', 'parameter_assumption'].includes(item.support_scope || '')
    && ['supports', 'partially_supports'].includes(item.support || '') && item.stale !== true).length;
  const partial = evidence.filter(item => item.stale !== true && (item.support === 'partially_supports'
    || (item.support === 'supports' && ['mechanism_link', 'parameter_assumption'].includes(item.support_scope || '')))).length;
  const related = evidence.filter(item => ['background', 'context', 'relevant', 'related'].includes(item.support || '')).length;
  const mapped = count(questions.mapped) ? questions.mapped : questions.answered;
  const hasQuestionCount = count(mapped) && count(questions.total) && questions.total > 0;
  const questionLabel = questions.status === 'not_declared' ? '尚未检查'
    : hasQuestionCount ? `${mapped} / ${questions.total}` : questions.total === 0 ? '尚未声明' : '尚未检查';
  const reviewLabel = review.state === 'incomplete' ? '审阅未完成'
    : stale ? '当前稿未复审' : review.state === 'not_started' ? '尚未送审' : unreviewed ? '待语义审阅'
    : !reviewComplete ? '审阅未覆盖全文' : review.current === true ? '已审阅当前稿' : '版本匹配待确认';
  const score = reviewComplete && review.state !== 'incomplete' && count(review.score) ? review.score : null;
  const scoreText = stale && score !== null ? `历史稿评分 ${score}${count(review.threshold) ? ` / 门槛 ${review.threshold}` : ''}`
    : !unreviewed && score !== null ? `评分 ${score}${count(review.threshold) ? ` / 门槛 ${review.threshold}` : ''}`
    : '完成语义审阅后显示评分';
  const coverage = review.coverage;
  const provisional = review.provisional_scores;
  const criteria: Record<string, string> = { science: '科学性', fidelity: '论述准确性', citation: '引用',
    readability: '可读性', completeness: '完整性', figure: '图表' };
  const partialGrades = review.state === 'incomplete' && coverage && provisional?.completed
    && provisional.completed === coverage.completed && provisional.total === coverage.total
    ? Object.entries(provisional.category_scores || {})
      .filter(([key, value]) => typeof criteria[key] === 'string' && count(value) && value <= 100)
      .map(([key, value]) => `${criteria[key]} ${value}`).join(' · ') : '';
  const kinds: Record<string, string> = { content: '正文', material: '材料', references: '书目',
    history: '历史意见', global: '跨章节' };
  const kindCounts = Object.entries(coverage?.by_kind || {})
    .filter(([, row]) => count(row.completed) && count(row.total))
    .map(([kind, row]) => `${kinds[kind] || kind} ${row.completed}/${row.total}`).join('、');
  const reviewProgress = coverage && count(coverage.completed) && count(coverage.total)
    ? `${stale ? '历史稿' : ''}已审批次 ${coverage.completed} / ${coverage.total}${coverage.followup_plan_pending ? '；后续跨章节审阅待规划' : ''}` : '全文审阅覆盖尚未确认';
  const next = beforePaper ? stage.next
    : writing.state === 'incomplete' && writing.checkpoint_available
    ? '从已保存章节继续写作，完成后再送审。'
    : stale ? '以当前稿重新审阅，确认修改后的论证与证据。'
    : blockers.length ? blockers[0] : review.state === 'incomplete' ? '恢复未完成的审阅批次，再确认交付状态。'
    : unreviewed ? '完成当前稿的语义审阅，再确认交付状态。'
    : hasQuestionCount && mapped! < questions.total! ? '补齐尚未关联正文的研究问题，并核对论证是否回答问题。'
    : accepted ? '打开「论文与追溯」，检查最终正文、引用与可用产物。'
    : '核对全文审阅覆盖与交付检查结果。';
  const items = questions.items || [];
  const findings = review.state === 'incomplete' ? review.partial_findings || [] : [];
  const reviewErrors = review.state === 'incomplete' ? coverage?.errors || [] : [];
  const partialCoverage = review.state === 'incomplete' && count(coverage?.completed) && count(coverage?.total)
    ? `独立审阅已核准 ${coverage.completed}/${coverage.total} 批${kindCounts ? `（${kindCounts}）` : ''}。当前计划尚有 ${Math.max(0, coverage.total - coverage.completed)} 批待核准。${coverage.followup_plan_pending ? '其后还需规划跨章节复核。' : ''}${findings.length ? `已登记局部意见 ${findings.length} 条。` : ''}全文评分待定。` : '';
  return `<section class="publication-quality ${tone}" aria-labelledby="publication-quality-title">
    <div class="quality-heading"><div><span class="quality-eyebrow">论文交付检查</span>
      <h2 id="publication-quality-title">${status}</h2></div>
      <span class="quality-version">${manuscript.document_kind === 'research_memo' ? '研究备忘录 · ' : ''}${manuscript.version != null ? `当前稿 ${esc(manuscript.version)}` : '稿件版本未记录'}</span></div>
    ${!beforePaper && writing.state === 'incomplete' ? `<p class="quality-explainer">${count(writing.completed) && count(writing.total)
      ? `已保存章节 ${writing.completed} / ${writing.total}；${writing.metadata_completed ? '正文仍待完成' : '完整成稿仍待完成'}`
      : '尚未形成完整稿件'}。${writing.checkpoint_available ? '已有检查点可供续写。' : ''}</p>` : ''}
    ${renderContributions(quality.contribution_assessment)}
    ${!beforePaper ? `<p class="quality-explainer">${partialCoverage ? esc(partialCoverage) : accepted ? '交付检查已通过，学术结论仍以正文论证、证据和适用边界为准。' : '任务完成、文献数量和历史评分，均不能单独证明论文已经可交付。'}</p>` : ''}
    <div class="quality-metrics">
      <div><span class="quality-label">研究问题 · 已关联正文</span><strong>${questionLabel}</strong><small>结构关联不代表已论证充分</small></div>
      <div><span class="quality-label">当前稿审阅</span><strong class="quality-word">${reviewLabel}</strong><small>${esc(scoreText)}<br>${esc(reviewProgress)}</small></div>
      <div><span class="quality-label">证据关系</span><strong>${supports}<span> 条支持 · ${partial} 条部分支持</span></strong><small>${scoped ? `其中 ${scoped} 条仅针对机制环节或参数；` : ''}另有 ${related} 条相关或背景材料；共 ${evidence.length} 条记录</small></div>
    </div>
    ${partialGrades && provisional ? `<p class="quality-footnote">已核准 ${provisional.completed}/${provisional.total} 批的分项最低分　${esc(partialGrades)}</p>` : ''}
    <div class="quality-next"><span class="quality-label">${accepted ? '交付前确认' : '下一步'}</span><p>${esc(next)}</p>
      <a href="#wb-feedback">${accepted ? '提出补充要求' : '调整研究要求'}</a></div>
    ${blockers.length ? `<details class="quality-blockers" data-disclosure="delivery-blockers"><summary>交付阻碍 <span>${blockers.length} 项</span></summary><ul>${blockers.map(item => `<li>${esc(item)}</li>`).join('')}</ul></details>` : ''}
    ${reviewErrors.length ? `<details class="quality-blockers" data-disclosure="review-batch-errors"><summary>批次校验记录</summary><ul>${reviewErrors.map(error => `<li>${esc(error)}</li>`).join('')}</ul></details>` : ''}
    ${findings.length ? `<details class="quality-blockers" data-disclosure="partial-review-findings"><summary>已核准批次及规则检查的意见 <span>${findings.length} 项</span></summary><ul>${findings.map(finding =>
      `<li>${esc(finding.summary)}${finding.quoted_text ? `<blockquote>${esc(finding.quoted_text)}</blockquote>` : ''}</li>`).join('')}</ul><p>全文审阅仍待完成。</p></details>` : ''}
    ${items.length ? `<details class="quality-questions" data-disclosure="question-coverage"><summary>逐项查看研究问题 <span>${items.length} 项</span></summary><ol>${items.map(item => {
      const mappedItem = item.status === 'mapped' || (!item.status && !!item.section_ids?.length);
      const label = ['scope_changed', 'scope_untracked'].includes(item.status || '') ? '待复核'
        : item.status === 'limitations_only' ? '仅局限说明' : mappedItem ? '已关联正文' : '未关联正文';
      return `<li><div><strong>${esc(item.question || item.question_id || '研究问题')}</strong><span class="tag ${mappedItem ? 't-in_progress' : 't-neutral'}">${label}</span></div><p>${esc(item.detail || '')}</p>${item.section_ids?.length ? `<small>关联章节：${item.section_ids.map(esc).join('、')}</small>` : ''}</li>`;
    }).join('')}</ol><p class="quality-footnote">此处仅展示问题与章节的对应关系，论证质量由审阅另行判断。</p></details>` : ''}
    <nav class="quality-nav" aria-label="研究工作台导航"><a href="#wb-claims">结论与论证</a><a href="#wb-evidence">证据定位</a><a href="#wb-feedback">研究调整</a></nav>
  </section><div data-team-anchor></div>`;
}
