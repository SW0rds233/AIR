import { expect, test, vi } from 'vitest';
import { createIntakeController, type IntakeDeps } from '../src/features/intake/controller';

test('question switch ignores a delayed attachment listing from the previous question', async () => {
  document.body.innerHTML = '<input id="projid" value="p"><input id="probid" value="first">';
  let finish!: (v: unknown) => void;
  const old = new Promise(resolve => { finish = resolve; });
  const json = vi.fn((path: string) => {
    const id = new URL(path, 'http://localhost').searchParams.get('problem_id');
    return id === 'first' ? old : Promise.resolve({ attachments: [
      { attachment_id: 'new-id', kind: 'problem', filename: 'new.txt', size: 10 },
    ] });
  });
  const ctl = createIntakeController({ api: { json }, addMsg: vi.fn() } as unknown as IntakeDeps);
  const delayed = ctl.refreshAttachments();
  (document.querySelector('#probid') as HTMLInputElement).value = 'second';
  await ctl.refreshAttachments();
  finish({ attachments: [{ attachment_id: 'old-id', kind: 'problem', filename: 'old.txt', size: 3 }] });
  await delayed;
  expect(ctl.pendingAttachmentIds()).toEqual(['new-id']);
});
