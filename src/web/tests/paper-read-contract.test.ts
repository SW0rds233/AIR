// @vitest-environment jsdom
import { expect, test } from 'vitest';
import { renderFigureGallery } from '../src/views/paper/figure-gallery';
import { renderPaperTraceability } from '../src/views/paper/traceability';
import { loadRoles } from '../src/team-controller';

test('figure previews point to binary files with their full names', () => {
  const image = 'p/figures/鱼 & A+#%.png';
  const pdf = 'p/figures/鱼 & B.pdf';
  document.body.innerHTML = renderFigureGallery([{name: image}, {name: pdf}]);
  const imageUrl = new URL(document.querySelector('img')!.src);
  expect(imageUrl.pathname).toBe('/api/artifacts/download');
  expect(imageUrl.searchParams.get('name')).toBe(image);
  expect(new URL(document.querySelector('a')!.href).searchParams.get('name')).toBe(pdf);
});

test('publication and delivery gates expose their own verdict', () => {
  document.body.innerHTML = renderPaperTraceability({
    publication_gate_passed: false, delivery_gate_passed: true,
  });
  expect(document.body.textContent).toContain('出版门槛: 未通过');
  expect(document.body.textContent).toContain('交付门槛: 通过');
});

test('team downgrade permissions survive the API naming convention', async () => {
  const roles = await loadRoles({fetchJson: async () => ({roles: [
    {agent: 'review', may_request_downgrade: true},
  ]})});
  expect(roles[0].mayRequestDowngrade).toBe(true);
});
