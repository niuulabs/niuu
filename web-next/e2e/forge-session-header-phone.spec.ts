import { readFileSync } from 'node:fs';
import { test, expect, type Page } from '@playwright/test';

// On a phone the session's header is one slim bar (back, the session, its views, its actions),
// so the conversation gets most of the screen. Everything is intercepted; nothing reaches a real
// host.
const origin = 'http://forge-header.invalid';
const now = Date.now();
const iso = (seconds: number) => new Date(now + seconds * 1000).toISOString();
const viewer = {
  userId: 'u1',
  email: 'dev@example.com',
  tenantId: 't1',
  roles: ['user'],
  displayName: 'Dev',
  status: 'active',
};
const session = {
  id: 'demo',
  name: 'demo-session',
  status: 'running',
  activity_state: 'awaiting_user',
  activity_state_since: iso(-120),
  turn_started_at: iso(-300),
  model: 'claude-fable-5-1',
  instance_id: 'local',
  instance_name: 'Local',
  source: { type: 'git', repo: 'https://github.com/example/demo.git', branch: 'main' },
  chat_endpoint: 'ws://forge-header.invalid/s/demo/session',
  created_at: iso(-900),
  last_active: iso(-5),
  short_description: 'Planning the next release',
};
// A conversation long enough to fill the screen.
const history = Array.from({ length: 12 }, (_, i) => [
  {
    id: `u${i}`,
    role: 'user',
    content: `Step ${i + 1}: what is next?`,
    created_at: iso(-800 + i * 60),
  },
  {
    id: `a${i}`,
    role: 'assistant',
    content: `Step ${i + 1} is done. `.repeat(12),
    created_at: iso(-790 + i * 60),
  },
]).flat();

async function intercept(page: Page) {
  await page.route(/\/config(?:\.live)?\.json$/, async (route) => {
    const config = JSON.parse(
      readFileSync(new URL('../apps/niuu/public/config.json', import.meta.url), 'utf8'),
    );
    config.services.forge = { mode: 'http', baseUrl: `${origin}/api/v1/forge` };
    config.services.volundr = { mode: 'http', baseUrl: `${origin}/api/v1/volundr` };
    config.services.niuu = { mode: 'http', baseUrl: `${origin}/api/v1/niuu` };
    config.services.setup = { mode: 'http', baseUrl: `${origin}/api/v1/setup` };
    await route.fulfill({ json: config });
  });
  await page.route(`${origin}/**`, (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/setup')
      return route.fulfill({ json: { enabled: false, completed: true } });
    if (path.endsWith('/instances'))
      return route.fulfill({
        json: [{ id: 'local', name: 'Local', kind: 'volundr', enabled: true, baseUrl: origin }],
      });
    if (path.endsWith('/conversation') || path.endsWith('/api/conversation/history')) {
      // A page of at most `limit` turns, the newest, as a host pages its history.
      const limit = Number(new URL(request.url()).searchParams.get('limit')) || history.length;
      return route.fulfill({ json: { turns: history.slice(-limit), projection_revision: 'r1' } });
    }
    if (path.includes('/features/modules'))
      return route.fulfill({
        json: [{ key: 'chat', scope: 'session', enabled: true, label: 'Chat', order: 0 }],
      });
    if (path.endsWith(`/sessions/${session.id}`)) return route.fulfill({ json: session });
    if (path.endsWith('/sessions'))
      return route.fulfill({
        json: new URL(request.url()).searchParams.get('status') === 'archived' ? [] : [session],
      });
    if (path.endsWith('/identity/me')) return route.fulfill({ json: viewer });
    if (path.includes('/stats')) return route.fulfill({ json: {} });
    return route.fulfill({ json: [] });
  });
}

async function openSession(page: Page) {
  await intercept(page);
  await page.routeWebSocket('ws://forge-header.invalid/**', (ws) => {
    if (new URL(ws.url()).pathname.endsWith('/session'))
      ws.send(JSON.stringify({ type: 'capabilities', interrupt: true, steer: true }));
  });
  await page.goto(`/volundr/sessions/${session.id}`);
  await page.locator('#tab-chat').click();
  await expect(page.getByRole('textbox', { name: 'Message' })).toBeVisible();
}

test('on a phone the conversation keeps most of the height (390x844)', async ({ page }, info) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openSession(page);
  await page.waitForTimeout(300);
  await page.screenshot({ path: info.outputPath('session-header-phone.png') });

  // The conversation keeps at least 55% of the screen, and the composer stays on it.
  const messages = await page.locator('.niuu-chat-messages-container').boundingBox();
  expect(messages!.height / 844).toBeGreaterThanOrEqual(0.55);
  await expect(page.getByRole('textbox', { name: 'Message' })).toBeInViewport();

  // One slim bar: back, the session, its views and More, all on one line.
  const header = page.locator('.niuu-live-session__header');
  expect((await header.boundingBox())!.height).toBeLessThanOrEqual(48);
  const back = page.getByRole('button', { name: 'Back to Sessions' });
  const views = page.getByRole('tablist', { name: 'Session tabs' });
  const more = page.getByRole('button', { name: 'More actions' });
  const rows = await Promise.all([back, views, more].map(async (el) => (await el.boundingBox())!));
  for (const box of rows) {
    expect(box.y).toBeGreaterThanOrEqual((await header.boundingBox())!.y);
    expect(box.y + box.height).toBeLessThanOrEqual(
      (await header.boundingBox())!.y + (await header.boundingBox())!.height,
    );
    expect(box.x + box.width).toBeLessThanOrEqual(390);
  }
  await expect(views.getByRole('tab', { name: 'Chat' })).toHaveAttribute('aria-selected', 'true');
  // The plugin's own tabs and the list's back row give way to it.
  await expect(page.getByTestId('volundr-tab-sessions')).toBeHidden();
  await expect(page.getByRole('button', { name: '‹ Sessions' })).toBeHidden();

  // The toolbar's controls, and stopping the session, are in More.
  await more.click();
  await expect(
    page.locator('.forge-more-menu').getByRole('button', { name: 'Show the terminal' }),
  ).toBeVisible();
  await expect(
    page.locator('.forge-more-menu').getByRole('button', { name: 'Stop session' }),
  ).toBeVisible();
  await page.keyboard.press('Escape');

  // Back leads to the session list.
  await back.click();
  await expect(page).toHaveURL(/\/volundr\/sessions$/);
  await expect(page.getByText('demo-session').first()).toBeVisible();
});

test('a desktop keeps the full header', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openSession(page);
  await expect(page.getByTestId('volundr-tab-sessions')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Back to Sessions' })).toBeHidden();
  await expect(page.getByRole('button', { name: 'Stop session' })).toBeVisible();
  await expect(page.getByRole('tab', { name: 'Chat' })).toContainText('Chat');
});
