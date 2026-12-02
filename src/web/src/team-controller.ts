/**
 * 团队工作台接入层。
 *
 * 定位: 把**已有的**理论工作台 (`app.ts` 的 `renderWorkbench`) 与新的团队视图拼在
 * 一起, 而不把两套状态再复制一份。做法:
 *
 * - 页面只有**一份**状态: `state/research-store.ts` 的
 *   `selection`/`entities`/`transport`/`ui` —— 本模块**不再持有**模块级 store;
 * - 初始数据来自团队投影接口, 后续增量来自会话事件流；视图不推断科学结论;
 * - 身份 (project/problem/session/run) 由 `selection` 决定: 挂载时按显式身份做
 *   一次**整体切换** (`switchSelection`), 身份没变就不切 —— 不再从旧全局状态
 *   (`window.AIR.research`) 单向同步 (G19: `syncSelectionFromLegacy` 已删除);
 * - 每次加载都带加载代号, 迟到响应直接丢弃。
 *
 * 团队视图挂在 `#workbench` 的论文质量摘要之后；尚无研究投影时挂在容器开头。
 * 派工详情按需展开，审阅阻碍仍直接展示；视图如实说明旧流程的兼容状态。
 */

import { applyEvent, type EventEffect, type TeamEvent } from './events/session-events';
import { ENDPOINTS } from './api/research-client';
import {
  dispatch,
  getState,
  switchSelection,
  type ResearchStore,
  type TeamRoleRow,
} from './state/research-store';
import { renderTeamBoard } from './views/team-board';

// 端点集中在 api/ 层: 这里只做语义命名, 不重复写 URL。
export const TEAM_API = {
  roles: ENDPOINTS.teamRoles,
  projection: (projectId: string, runId: string) =>
    ENDPOINTS.teamProjection(projectId, runId),
} as const;

/** 唯一状态的只读入口 (迁移期入口 `window.AIRTeam.store()` 也用它)。 */
export function getStore(): ResearchStore {
  return getState();
}

export function dispatchAction(action: Parameters<typeof dispatch>[0]): ResearchStore {
  return dispatch(action);
}

// 数据加载 (带加载代号; 迟到响应丢弃)
export interface LoadDeps {
  fetchJson?: (url: string) => Promise<any>;
  onNotice?: (text: string) => void;
}

async function defaultFetchJson(url: string): Promise<any> {
  // 统一走 HTTP 客户端: URL/错误/取消/重试语义只在一处。
  // 延迟取单例, 这样用例替换 `fetchImpl` 之后仍然生效。
  const { client } = await import('./api/research-client');

  return client().json(url);
}

const ROLE_KEYS: Array<keyof TeamRoleRow> = [
  'agent', 'label', 'objective', 'deliverables', 'available', 'unavailable',
  'mayRequestDowngrade',
];

function toRoleRow(raw: any): TeamRoleRow {
  const row: any = {};
  for (const key of ROLE_KEYS) row[key] = raw?.[key];
  return {
    agent: String(row.agent ?? ''),
    label: String(row.label ?? row.agent ?? ''),
    objective: String(row.objective ?? ''),
    deliverables: Array.isArray(row.deliverables) ? row.deliverables : [],
    available: Array.isArray(row.available) ? row.available : [],
    unavailable: Array.isArray(row.unavailable) ? row.unavailable : [],
    mayRequestDowngrade: Boolean(raw?.may_request_downgrade ?? row.mayRequestDowngrade),
  };
}

/** 读取团队角色与真实可用能力 (只读)。 */
export async function loadRoles(deps: LoadDeps = {}): Promise<TeamRoleRow[]> {
  const fetchJson = deps.fetchJson ?? defaultFetchJson;
  const data = await fetchJson(TEAM_API.roles);
  const roles = (data?.roles ?? []).map(toRoleRow);
  // "已读过"由状态本身记录: 空列表也是有效结果, 不能靠 roles.length 推断
  dispatch({ type: 'entities/roles', roles });
  return roles;
}

export function rolesAreLoaded(): boolean {
  return getState().entities.rolesLoaded;
}

/**
 * 读取某 run 的任务投影并合并进状态。
 *
 * 只读：查看任务不会启动或恢复运行。
 * 返回 `false` 表示迟到的响应被丢弃 (身份已经切走)。
 */
export async function loadRunProjection(
  projectId: string, runId: string, deps: LoadDeps = {},
): Promise<boolean> {
  const token = getState().ui.loadToken;
  const fetchJson = deps.fetchJson ?? defaultFetchJson;
  let data: any;
  try {
    data = await fetchJson(TEAM_API.projection(projectId, runId));
  } catch (error) {
    if (token !== getState().ui.loadToken) return false;
    deps.onNotice?.(`读取团队状态失败: ${String(error)}`);
    return false;
  }
  // 加载期间身份被切走 -> 丢弃这份迟到结果
  const state = getState();
  if (token !== state.ui.loadToken
      || state.selection.projectId !== projectId
      || state.selection.runId !== runId) {
    return false;
  }
  const tasks = (data?.tasks ?? []).map((raw: any) => ({
    taskId: String(raw.task_id ?? raw.taskId ?? ''),
    agent: String(raw.agent ?? ''),
    objective: String(raw.objective ?? ''),
    subquestion: String(raw.subquestion ?? ''),
    expectedGain: String(raw.expected_gain ?? raw.expectedGain ?? ''),
    status: String(raw.status ?? 'unknown'),
    outcome: String(raw.outcome ?? ''),
    summary: String(raw.summary ?? ''),
    failureReason: String(raw.failure_reason ?? raw.failureReason ?? ''),
    dependsOn: Array.isArray(raw.depends_on) ? raw.depends_on
      : (Array.isArray(raw.dependsOn) ? raw.dependsOn : []),
    attempt: Number(raw.attempt ?? 1),
    needsHuman: Boolean(raw.needs_human ?? raw.needsHuman ?? false),
    planVersion: Number(raw.plan_version ?? raw.planVersion ?? 1),
  })).filter((task: any) => task.taskId);
  dispatch({ type: 'entities/tasks', runId, tasks });
  dispatch({
    type: 'entities/objectCounts', runId,
    counts: (data?.objects && typeof data.objects === 'object') ? data.objects : {},
  });
  for (const raw of data?.decisions ?? []) {
    dispatch({
      type: 'entities/decision', runId,
      decision: {
        round: Number(raw?.round ?? 0),
        decision: String(raw?.decision ?? ''),
        reason: String(raw?.reason ?? ''),
        note: String(raw?.note ?? ''),
        taskIds: Array.isArray(raw?.tasks) ? raw.tasks : [],
      },
    });
  }
  return true;
}

// 渲染
/** 需要重新渲染的面板 (供 controller 调用; 未传时渲染全部)。 */
export function renderTeamSection(targets?: string[]): string {
  if (targets && targets.length && !targets.includes('team')
      && !targets.includes('timeline') && !targets.includes('review')) {
    return '';
  }
  return renderTeamBoard(getState());
}

/** 业务事件到达后立即重绘团队卡片；不额外请求整份投影。 */
export function refreshTeamSection(): void {
  const section = document.getElementById('team-section');
  if (section) {
    const open = section.querySelector<HTMLDetailsElement>('details[data-disclosure="team-details"]')?.open;
    section.innerHTML = renderTeamSection();
    const details = section.querySelector<HTMLDetailsElement>('details[data-disclosure="team-details"]');
    if (details) details.open = !!open;
  }
}

/** 事件接入: 把后端事件交给状态层 (纯函数, 不改 DOM), 结果装入唯一 store。 */
export function applyTeamEvent(event: TeamEvent): EventEffect {
  const effect = applyEvent(getState(), event);
  dispatch({ type: 'state/replace', state: effect.store });
  return effect;
}

/** 会话级整体重置 (新会话/删除会话): 团队投影与连接状态一起清空。 */
export function resetTeamStore(): void {
  dispatch({ type: 'entities/clear' });
  dispatch({ type: 'transport/reset' });
}

// 页面接入
export interface TeamMountDeps {
  /** 用户可见提示 (读取失败不阻断旧工作台)。 */
  notify(text: string, cls?: string): void;
  /** 更新连接/加载状态 (状态条)。 */
  status?(state: 'loading' | 'ready' | 'failed'): void;
}

export interface TeamMount {
  /** 加载团队角色与该 run 的投影，挂在论文质量摘要之后。 */
  mount(projectId: string, runId: string): Promise<void>;
  /** 只看团队角色与真实能力 (页面打开即可用, 不查不存在的投影)。 */
  rolesOnly(): Promise<void>;
}

/**
 * 团队区块挂载。
 *
 * 论文状态先于团队编排；旧流程如实标注为兼容层，不伪装成团队任务。
 */
export function createTeamMount(deps: TeamMountDeps): TeamMount {
  async function ensureRoles() {
    if (rolesAreLoaded()) return;
    try {
      await loadRoles();
    } catch (error) {
      // 读取团队能力失败不阻断旧工作台: 如实提示即可
      deps.notify('读取团队能力失败: ' + String(error), 'msg-error');
    }
  }

  function insertSection(host: HTMLElement) {
    const section = document.createElement('div');
    section.id = 'team-section';
    section.className = 'team-section';
    section.innerHTML = renderTeamSection();
    // Paper readiness leads; full orchestration remains available immediately below it.
    const existing = document.getElementById('team-section');
    const wasOpen = existing?.querySelector<HTMLDetailsElement>('details[data-disclosure="team-details"]')?.open;
    if (existing && existing.parentNode === host) existing.remove();
    const anchor = host.querySelector('[data-team-anchor]');
    if (anchor) anchor.after(section);
    else host.insertBefore(section, host.firstChild);
    const details = section.querySelector<HTMLDetailsElement>('details[data-disclosure="team-details"]');
    if (details) details.open = !!wasOpen || anchor?.getAttribute('data-team-expanded') === 'true';
  }

  async function rolesOnly() {
    const host = document.getElementById('workbench');
    if (!host) return;
    deps.status?.('loading');
    await ensureRoles();
    insertSection(host);
    deps.status?.('ready');
  }

  async function mount(projectId: string, runId: string) {
    const host = document.getElementById('workbench');
    if (!host) return;
    if (!projectId && !runId) {
      // 还没有运行: 只显示团队角色与真实能力, 不去查不存在的投影
      await rolesOnly();
      return;
    }
    deps.status?.('loading');
    const loadToken = getState().ui.loadToken;
    await ensureRoles();
    if (getState().ui.loadToken !== loadToken) return;
    const target = String(runId || getState().selection.runId || '');
    // 身份进唯一 store: 只有真的换了身份才整体切换, 否则一次普通刷新会
    // 把用户正展开的对象详情关掉。这里**不再**从 `window.AIR.research` 兼容同步。
    switchSelection({
      projectId,
      problemId: getState().selection.problemId,
      runId: target,
    });
    if (projectId && target) {
      try {
        if (!await loadRunProjection(projectId, target, {onNotice: (message) => deps.notify(message, 'msg-error')})) return;
      } catch (error) {
        deps.notify('读取团队任务失败: ' + String(error), 'msg-error');
      }
    }
    insertSection(host);
    deps.status?.('ready');
  }

  return { mount, rolesOnly };
}
