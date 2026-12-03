/** 会话操作单一入口。 */

import { byId, setProp, setText, val } from './dom';
import {
  conversationEntries,
  historyDetailTitle,
  historyListHtml,
  historyOption,
  type HistoryLogEntry,
} from './views/project-navigation';
import { artifactNameFromPath, basename } from './views/artifacts';
import { isResumable, statusLabel } from './views/conversation';
import {
  ENDPOINTS,
  client as defaultApi,
  type ResearchClient,
} from './api/research-client';
import { dispatch, getState } from './state/research-store';

export interface SessionDeps {
  // 连接 (SSE) 启停: 重连策略归 events/ 层
  connectStream(threadId: string): void;
  closeStream(): void;

  // 页面出口
  addMsg(text: string, cls: string): void;
  setMode(mode: string): void;
  setStatus(text: string, cls: string): void;
  switchTab(name: string): void;
  refreshWorkbench(): void;
  refreshArtifacts(): void;
  refreshContexts(): void;
  refreshHistorySelect(): void;
  selectSourceSet?(sourceSetId: string): Promise<boolean>;
  loadArtifact(name: string): void;

  // 团队状态整体重置 (会话级)
  resetTeam(): void;
  prepareDraft?(): void;

  /** HTTP 出口: URL/错误/取消/重试都在 `api/` 层, 控制器不自己拼。 */
  api?: ResearchClient;
}

export interface SessionController {
  newSession(): void;
  onHistoryChange(): void;
  refreshHistorySelect(): void;
  switchToConversation(sid: string): void;
  resumeSession(sid: string): void;
  resumeConversation(sid: string): void;
  stopSession(): void;
  finishRun(): void;
  onDone(state: any): void;
  onStopped(): void;
  deleteSession(): void;
  closeHistory(): void;
  historyBack(): void;
  showHistoryList(): void;
  viewConversation(sid: string): void;
}

/** 只允许安全字符的会话 id 才能进属性选择器; 其它按"找不到"处理。 */
function selectorValue(value: string): string {
  return /^[A-Za-z0-9_.:-]+$/.test(value) ? value : '';
}

/** 当前线程/会话身份 (**只读 selector**, 不在这里另存一份)。 */
function threadId(): string {
  return getState().selection.threadId || '';
}

function sessionId(): string {
  return getState().selection.sessionId || '';
}

export function createSessionController(deps: SessionDeps): SessionController {
  const api = deps.api ?? defaultApi();
  let navigation = 0;

  // 新建 / 切换
  function newSession() {
    navigation++;
    // F1-2: 新会话必须清空旧项目/问题与工作台绑定, 否则新研究会沿用上一个问题。
    // 唯一状态的"清空身份"是一个 store action; 它同时推进加载代号, 于是在途的
    // 工作台请求 (旧会话的迟到回包) 自动作废。
    dispatch({ type: 'selection/reset' });
    deps.closeStream();
    // 团队状态同样是**会话级**: 新会话必须整体重置, 否则会显示上一个 run 的任务
    deps.resetTeam();
    const staleTeam = byId('team-section');
    if (staleTeam) staleTeam.remove();
    const log = byId('log');
    if (log) log.innerHTML = '';
    const projid = byId<HTMLInputElement>('projid');
    if (projid) projid.value = '';
    const probid = byId<HTMLInputElement>('probid');
    if (probid) probid.value = 'problem';
    const feedback = byId<HTMLInputElement>('wbfeedback');
    if (feedback) feedback.value = '';
    const snapid = byId<HTMLInputElement>('wbsnapid');
    if (snapid) snapid.value = '';
    setText('runhint', '');
    const workbench = byId('workbench');
    if (workbench) {
      workbench.innerHTML = '<div class="empty">新的研究从一个清晰的问题开始。' +
        '描述问题并启动后，这里将展示论文质量、待补证据与下一步。' +
        '<br>继续已有项目，可选择顶部历史会话，或在高级选项中加载项目。</div>';
    }
    deps.setMode('idle');
    deps.setStatus('就绪', '');
    deps.addMsg('欢迎使用 AIR 智能体研究系统。', 'msg-agent');
    deps.addMsg('在下方输入研究主题或用一句话描述研究内容，回车启动。' +
      '系统自行判断研究类型与交付形态；项目、资料与附件入口始终可用。' +
      '顶部「会话」下拉框可切换历史会话继续工作。', 'msg-agent');
    deps.prepareDraft?.();
  }

  function onHistoryChange() {
    const sid = val('hist');
    if (!sid) { newSession(); return; }
    switchToConversation(sid);
  }

  function switchToConversation(sid: any, forceResume = false) {
    const visit = ++navigation;
    // F1-1: 切换历史会话时**整体**加载该会话的上下文 (项目/问题/引擎标识),
    // 不能只恢复线程 —— 否则从上一个会话切过来时项目与问题字段会沿用旧值。
    // 统一入口: 不再有"模式"需要恢复或回放 (模式选择器已删除)。
    api.json(ENDPOINTS.conversation(String(sid))).then((rec: any) => {
      if (navigation !== visit) return;
      deps.closeStream();
      const req = rec.request || {};
      dispatch({
        type: 'selection/open',
        selection: {
          sessionId: String(sid || ''),
          // 服务端记录的引擎标识只用于显示
          mode: String(req.mode || ''),
          projectId: req.project_id || '',
          problemId: req.problem_id || '',
          runId: req.run_id || rec.run_id || '',
          threadId: '',
        },
      });
      // 历史会话带的是**真实**项目 id (不是草稿): 允许工作台查询它。
      // 字段必须在工作台查询之前写上, 否则 `workbenchTargetPid()` 会按草稿/空身份拒绝查询。
      fieldValue('projid', req.project_id || '');
      fieldValue('probid', req.problem_id || 'problem');
      dispatch({type: 'ui/interrupt', interruptId: ''});
      const library = String(rec.bound_source_set_id || req.source_set_id || '');
      void deps.selectSourceSet?.(library);
      renderHistoryToLog(rec);
      deps.switchTab('workbench');
      if (req.project_id) deps.refreshWorkbench();
      const canResume = isResumable(rec.status, rec.resumable);
      if (canResume && (forceResume || rec.active === true)) {
        resumeSession(sid);
      } else {
        dispatch({ type: 'selection/patch', patch: { threadId: '' } });
        deps.setMode('idle');
        deps.setStatus(rec.summary?.delivery_accepted ? '交付通过' : statusLabel(rec.status), rec.status || 'done');
      }
    }).catch(() => { if (navigation === visit) deps.addMsg('加载历史会话失败', 'msg-error'); });
  }

  function fieldValue(id: string, value: string) {
    const el = byId<HTMLInputElement | HTMLSelectElement>(id);
    if (el) el.value = value;
  }

  /** 历史会话回放到 `#log` (入口行 + 消息/暂停点卡片)。 */
  function renderHistoryToLog(rec: any) {
    const log = byId('log');
    if (!log) return;
    log.innerHTML = '';
    deps.addMsg('[历史会话] ' + (rec.topic || rec.session_id || ''), 'msg-agent');
    const html = conversationEntries(rec, rec.active === true && rec.status === 'waiting')
      .map((entry: HistoryLogEntry) => entry.html).join('');
    if (html) log.insertAdjacentHTML('beforeend', html);
    log.scrollTop = log.scrollHeight;
  }

  function resumeSession(sid: any) {
    if (!sid) return;
    if (String(sid) !== sessionId()) { switchToConversation(sid, true); return; }
    const visit = navigation;
    api.json(ENDPOINTS.sessionResume(String(sid)), {method: 'POST'})
      .then((d: any) => {
        if (visit !== navigation || String(sid) !== sessionId()) return;
        if (d.thread_id) {
          if (d.event_stream_reset || d.status === 'waiting') {
            dispatch({type: 'transport/resetCursor', sessionId: String(d.thread_id)});
          }
          dispatch({ type: 'selection/patch', patch: { threadId: String(d.thread_id) } });
          deps.setMode('running');
          deps.setStatus('恢复会话…', 'running');
          deps.connectStream(d.thread_id);
        } else {
          deps.addMsg('恢复失败: ' + JSON.stringify(d), 'msg-error');
        }
      }).catch((e: any) => {
        if (visit === navigation && String(sid) === sessionId()) deps.addMsg('恢复失败: ' + e, 'msg-error');
      });
  }

  function resumeConversation(sid: any) {
    closeHistory();
    switchToConversation(sid, true);
  }

  // 历史下拉框 / 回看抽屉
  function refreshHistorySelect() {
    api.json(ENDPOINTS.conversations, {params: {_: Date.now()}})
      .then((d: any) => {
        const sel = byId<HTMLSelectElement>('hist');
        if (!sel) return;
        const prev = sessionId();
        sel.innerHTML = '<option value="">当前新会话</option>';
        (d.conversations || []).forEach((c: any) => {
          const view = historyOption(c);
          const opt = document.createElement('option');
          opt.value = view.value;
          opt.textContent = view.label;
          sel.appendChild(opt);
        });
        sel.value = prev;
      }).catch(() => {});
  }

  function closeHistory() {
    setProp('history-overlay', 'display', 'none');
  }

  function historyBack() {
    showHistoryList();
  }

  function showHistoryList() {
    setText('history-title', '历史会话');
    setProp('btn-history-back', 'display', 'none');
    setProp('history-list', 'display', 'block');
    setProp('history-detail', 'display', 'none');
    const detail = byId('history-detail');
    if (detail) detail.innerHTML = '';
    api.json(ENDPOINTS.conversations, {params: {_: Date.now()}}).then((d: any) => {
      renderHistoryList(d.conversations || []);
    }).catch(() => {
      const el = byId('history-list');
      if (el) el.innerHTML = '<div class="empty">加载失败</div>';
    });
  }

  function renderHistoryList(items: any[]) {
    const el = byId('history-list');
    if (!el) return;
    el.innerHTML = historyListHtml(items);
    if (!items.length) return;
    items.forEach((c: any) => {
      const sid = String(c.session_id || '');
      const item = el.querySelector<HTMLElement>(
        '.history-item[data-sid="' + selectorValue(sid) + '"]');
      if (!item) return;
      item.onclick = () => viewConversation(sid);
      const btn = item.querySelector<HTMLElement>('.hist-resume');
      if (btn) {
        btn.onclick = (event: Event) => { event.stopPropagation(); resumeConversation(sid); };
      }
    });
  }

  function viewConversation(sid: any) {
    api.json(ENDPOINTS.conversation(String(sid))).then((rec: any) => {
      renderHistory(rec);
    }).catch(() => {
      const el = byId('history-list');
      if (el) el.innerHTML = '<div class="empty">加载失败</div>';
    });
  }

  function renderHistory(rec: any) {
    setText('history-title', historyDetailTitle(rec));
    setProp('btn-history-back', 'display', 'inline-block');
    setProp('history-list', 'display', 'none');
    const detail = byId('history-detail');
    if (!detail) return;
    detail.style.display = 'block';
    detail.innerHTML = '';
    const html = conversationEntries(rec, false).map((entry: HistoryLogEntry) => entry.html).join('');
    if (html) detail.insertAdjacentHTML('beforeend', html);
    detail.scrollTop = detail.scrollHeight;
  }

  // 结束 / 停止 / 删除
  function onDone(state: any) {
    const accepted = state?.delivery_accepted === true || state?.delivery?.accepted === true;
    const outcome = state?.summary?.status;
    const incomplete = ['partial', 'interrupted'].includes(outcome);
    const label = incomplete ? statusLabel(outcome) : '本轮运行结束';
    deps.setStatus(state?.error ? '运行出错' : accepted ? '交付通过' : label, state?.error ? 'error' : incomplete ? outcome : 'done');
    if (state?.resumable) deps.addMsg('本轮进度已保存，可从历史会话选择“继续”。', 'msg-agent');
    if (state && state.error) {
      deps.addMsg('错误: ' + state.error, 'msg-error');
    } else if (state) {
      // 判据是"有没有交付元数据", 不是"用户选了哪种模式" (模式选择器已删除):
      // 交付等级/交付包存在就报交付结论, 否则退回运行摘要。
      const hasDelivery = Boolean(state.delivery_level || state.package_dir
        || state.snapshot_id || state.gate_passed !== undefined);
      if (hasDelivery) {
        const lines = [accepted ? '本轮运行结束，交付检查通过' : '本轮运行结束，产出仍需完善'];
        if (state.delivery_level) lines.push('交付级别: ' + state.delivery_level);
        if (state.gate_passed !== null && state.gate_passed !== undefined) {
          lines.push('交付门槛: ' + (state.gate_passed ? '通过' : '未通过'));
        }
        if (state.snapshot_id) lines.push('快照: ' + state.snapshot_id);
        if (state.package_dir) lines.push('交付包: ' + state.package_dir);
        if (state.stop_reason) lines.push('停止原因: ' + state.stop_reason);
        deps.addMsg(lines.join('\n'), 'msg-done');
        if (state.project_id) {
          dispatch({ type: 'selection/patch', patch: { projectId: String(state.project_id) } });
        }
        deps.switchTab('workbench');
        deps.refreshWorkbench();
      } else {
        const parts = ['本轮运行结束'];
        if (state.literature_notes_path) parts.push('文献综述总结: ' + basename(state.literature_notes_path));
        if (state.figure_count) parts.push('已生成图表: ' + state.figure_count + ' 张');
        if (state.review_score && state.review_score !== 'N/A') {
          parts.push('历史审阅记录: ' + state.review_score + '（以当前稿审阅状态为准）');
        }
        if (state.draft_path) parts.push('初稿: ' + basename(state.draft_path));
        if (state.paper_tex_path) parts.push('LaTeX: ' + basename(state.paper_tex_path));
        if (state.stop_reason) parts.push('停止原因: ' + state.stop_reason);
        deps.addMsg(parts.join('\n'), 'msg-done');
        if (state.literature_notes_path) { deps.loadArtifact(artifactNameFromPath(state.literature_notes_path)); }
        else if (state.draft_path) { deps.loadArtifact(artifactNameFromPath(state.draft_path)); }
      }
    } else {
      deps.addMsg('本轮运行结束', 'msg-done');
    }
    finishRun();
    deps.refreshArtifacts();
  }

  function onStopped() {
    deps.setStatus('已停止', 'done');
    deps.addMsg('已停止（会话状态已保存到检查点）。', 'msg-agent');
    finishRun();
  }

  function finishRun() {
    deps.setMode('idle');
    // 结束的只是**本次运行**的线程; 项目与问题仍是当前研究上下文, 工作台继续指向它
    dispatch({ type: 'selection/patch', patch: { threadId: '' } });
    deps.closeStream();
    deps.refreshContexts();
    deps.refreshHistorySelect();
    deps.refreshWorkbench();
  }

  function stopSession() {
    const tid = threadId();
    if (!tid) return;
    api.json(ENDPOINTS.sessionStop(tid), {method: 'POST'}).then(() => {
      if (tid === threadId()) deps.addMsg('已请求停止（等待当前节点完成）…', 'msg-agent');
    }).catch(error => { if (tid === threadId()) deps.addMsg('停止失败：' + error, 'msg-error'); });
  }

  function deleteSession() {
    const sel = byId<HTMLSelectElement>('hist');
    const sid = sessionId();
    if (!sid || sel?.value !== sid) {
      alert('请先打开要删除的历史会话，等会话加载完成后再删除。');
      return;
    }
    const visit = navigation;
    const label = sel.selectedOptions[0]?.textContent || sid;
    if (!confirm('确认删除「' + label + '」？\n\n该会话的对话记录、检查点和专属运行文件将被清理。此操作无法撤销。')) return;
    api.json(ENDPOINTS.sessionDelete(sid), {method: 'DELETE'})
      .then((d: any) => {
        if (visit === navigation && sessionId() === sid) {
          newSession();
          sel.value = '';
          const details = [...(d.removed || []), ...(d.kept_shared || [])].join('、');
          deps.addMsg(details ? '会话已删除。' + details : '会话已删除', 'msg-agent');
        }
        refreshHistorySelect();
        deps.refreshContexts();
      }).catch((error: any) => {
        if (visit === navigation && sessionId() === sid) deps.addMsg('删除失败: ' + error, 'msg-error');
      });
  }

  return {
    newSession,
    onHistoryChange,
    refreshHistorySelect,
    switchToConversation,
    resumeSession,
    resumeConversation,
    stopSession,
    finishRun,
    onDone,
    onStopped,
    deleteSession,
    closeHistory,
    historyBack,
    showHistoryList,
    viewConversation,
  };
}
