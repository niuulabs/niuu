import { readFileSync } from 'node:fs';
import { test, expect, type Page, type WebSocketRoute } from '@playwright/test';

// A session with an open decision question stays usable: the question can be reached and
// answered, the conversation keeps scrolling inside its own pane, and the composer stays on
// screen. At a phone's width and at a desktop's. Everything is intercepted; nothing reaches a
// real host.
const origin = 'http://forge-question.invalid';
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
  chat_endpoint: 'ws://forge-question.invalid/s/demo/session',
  created_at: iso(-900),
  last_active: iso(-5),
  short_description: 'Planning the next release',
};
// A long conversation, so there is something to scroll.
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

// A decision put to the person: a question with several described choices, as an agent's
// structured ask arrives on the session socket.
const decision = {
  type: 'ask_user_question',
  request_id: 'q-decision',
  questions: [
    {
      header: 'Decision',
      question: 'Which way should the release go? It needs a choice before work continues.',
      options: [
        {
          label: 'Ship today (Recommended)',
          description: 'Everything on the list is done and tested; the risk is low.',
        },
        {
          label: 'Wait a day',
          description: 'Gives the last review time to finish; nothing else changes.',
        },
        {
          label: 'Split it in two',
          description: 'Ship the finished half now and the rest next week.',
        },
        {
          label: 'Stop for now',
          description: 'Leave the release until the open questions are answered.',
        },
      ],
    },
  ],
};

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

async function openWithQuestion(page: Page) {
  await intercept(page);
  let socket: WebSocketRoute | undefined;
  await page.routeWebSocket('ws://forge-question.invalid/**', (ws) => {
    if (!new URL(ws.url()).pathname.endsWith('/session')) return;
    socket = ws;
  });
  await page.goto(`/volundr/sessions/${session.id}`);
  await page.locator('#tab-chat').click();
  await expect.poll(() => Boolean(socket)).toBe(true);
  socket!.send(JSON.stringify({ type: 'capabilities', interrupt: true, steer: true }));
  socket!.send(JSON.stringify(decision));
}

for (const viewport of [
  { name: 'phone', width: 390, height: 844 },
  { name: 'desktop', width: 1440, height: 900 },
]) {
  test(`an open decision keeps the session usable (${viewport.name})`, async ({ page }, info) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await openWithQuestion(page);
    const band = page.getByRole('region', { name: 'The agent needs your input' });
    await expect(band).toContainText('Which way should the release go?');
    await page.waitForTimeout(500);
    await page.screenshot({ path: info.outputPath(`open-question-${viewport.name}.png`) });

    // The page itself never scrolls: the conversation scrolls inside its pane.
    const pageScroll = await page.evaluate(() => ({
      scrollHeight: document.scrollingElement!.scrollHeight,
      innerHeight: window.innerHeight,
    }));
    expect(pageScroll.scrollHeight).toBeLessThanOrEqual(pageScroll.innerHeight + 1);

    // The composer stays on screen, and the conversation keeps a visible share of it.
    const composer = page.getByRole('textbox', { name: 'Message' });
    await expect(composer).toBeInViewport();
    const messages = await page.locator('.niuu-chat-messages-container').boundingBox();
    expect(messages?.height ?? 0).toBeGreaterThan(viewport.height * 0.2);

    // The question is on screen and can be answered: scrolled to its last choice, what it is
    // and its Submit stay in view.
    const bandBox = await band.boundingBox();
    expect(bandBox!.y).toBeGreaterThanOrEqual(0);
    await band.getByRole('button', { name: /^Stop for now/ }).scrollIntoViewIfNeeded();
    await expect(band.getByText('The agent needs your input')).toBeInViewport();
    await band.getByRole('button', { name: /^Ship today/ }).click();
    await expect(band.getByRole('button', { name: 'Submit' })).toBeInViewport();
  });
}
