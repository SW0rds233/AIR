import { expect, test } from 'vitest';
import { workbenchErrorHtml, workbenchPendingHtml } from '../src/views/research-overview';

test('pending 骨架显示"等待首个检查点"而不是报错', () => {
  const html = workbenchPendingHtml({
    pending: true,
    run_id: '请研究中国星网_20261202_084620_a7fc',
    note: '运行已启动，首个检查点尚未落盘',
  });
  expect(html).toContain('首个检查点尚未落盘');
  expect(html).toContain('请研究中国星网_20261202_084620_a7fc');
  expect(html).toContain('自动刷新');
  expect(html).not.toContain('读取工作台失败');
});

test('pending 骨架在没有 note / run_id 时给出默认说明', () => {
  const html = workbenchPendingHtml({ pending: true });
  expect(html).toContain('运行已启动，首个检查点尚未落盘');
  expect(html).not.toContain('undefined');
});

test('404 不再补一句会误导的固定文案, 改为如实回显服务端 detail', () => {
  const html = workbenchErrorHtml(404, { detail: { message: '所选问题没有这次运行的状态记录' } });
  expect(html).toContain('404');
  expect(html).toContain('所选问题没有这次运行的状态记录');
  expect(html).not.toContain('没有这个研究问题');
});

test('409 仍给出可选研究问题按钮', () => {
  const html = workbenchErrorHtml(409, {
    detail: { message: '项目含 2 个研究问题', problems: [{ problem_id: 'p1' }, { problem_id: 'p2' }] },
  });
  expect(html).toContain('data-action="selectProblem"');
  expect(html).toContain('p1');
});
