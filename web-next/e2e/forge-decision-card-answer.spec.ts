import { readFileSync } from 'node:fs';
import { test, expect, type Page } from '@playwright/test';

// A decision the agent asked in a Forge notification is answered on its card: its choices with
// the recommended one marked, Submit, and the answer goes to the session as a message under the
// question's own request id. Once the session resolves it, the card is read-only. At a phone's
// width and at a desktop's. Everything is intercepted; nothing reaches a real host.
const origin = 'http://forge-decision.invalid';
const now = Date.now();
const iso = (seconds: number) => new Date(now + seconds * 1000).toISOString();
const questionId = '0b9c6c2e-8c0e-4a39-9d8e-3f2f4f0d8a11';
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
  chat_endpoint: 'ws://forge-decision.invalid/s/demo/session',
  created_at: iso(-900),
  last_active: iso(-5),
  short_description: 'Planning the next release',
};

const title = 'Which way should the release go?';
const decision = {
  notification_id: questionId,
  kind: 'decision',
  severity: 'info',
  title,
  body: 'Everything on the list is done; one review is still open.',
  question: true,
  ask: {
    items: [
      {
        id: 'release',
        kind: 'question',
        text: title,
        options: [
          {
            label: 'Ship today',
            description: 'Everything on the list is done and tested; the risk is low.',
            recommended: true,
          },
          { label: 'Wait a day', description: 'Gives the last review time to finish.' },
          { label: 'Split it in two', description: 'Ship the finished half now.' },
        ],
        default: { option: 'Wait a day', after: 'PT4H' },
      },
    ],
  },
};

function notificationTurn(id: string, input: Record<string, unknown>, seconds: number) {
  return {
    id,
    role: 'assistant',
    content: input.title,
    parts: [{ type: 'tool_use', id, name: 'forge_notification', input }],
    metadata: { kind: 'notification', notification: input },
    created_at: iso(seconds),
  };
}

const earlier = Array.from({ length: 6 }, (_, i) => [
  {
    id: `u${i}`,
    role: 'user',
    content: `Step ${i + 1}: what is next?`,
    created_at: iso(-800 + i * 60),
  },
  {
    id: `a${i}`,
    role: 'assistant',
    content: `Step ${i + 1} is done. `.repeat(10),
    created_at: iso(-790 + i * 60),
  },
]).flat();

const resolution = notificationTurn(
  't-resolved',
  {
    notification_id: '7d0f1c52-3b7e-4f0e-9a39-2c4b8e1d6a20',
    kind: 'info',
    severity: 'info',
    title: 'Shipping today, as you chose',
    about_question: { id: `question:local:${questionId}`, action: 'resolved' },
  },
  -20,
);

interface Sent {
  content: string;
  request_id?: string;
}

async function open(page: Page, history: unknown[]) {
  const sent: Sent[] = [];
  await page.addInitScript(() => localStorage.setItem('niuu.theme', 'light'));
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
    if (path.endsWith(`/sessions/${session.id}/messages`) && request.method() === 'POST') {
      const body = request.postDataJSON() as Sent;
      sent.push(body);
      return route.fulfill({
        json: { status: 'delivered', session_id: session.id, request_id: body.request_id },
      });
    }
    if (path.endsWith('/instances'))
      return route.fulfill({
        json: [{ id: 'local', name: 'Local', kind: 'volundr', enabled: true, baseUrl: origin }],
      });
    if (path.endsWith('/conversation') || path.endsWith('/api/conversation/history')) {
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
  await page.routeWebSocket('ws://forge-decision.invalid/**', (ws) => {
    if (new URL(ws.url()).pathname.endsWith('/session'))
      ws.send(JSON.stringify({ type: 'capabilities', interrupt: true, steer: true }));
  });
  await page.goto(`/volundr/sessions/${session.id}`);
  await page.locator('#tab-chat').click();
  return sent;
}

for (const viewport of [
  { name: 'phone', width: 390, height: 844 },
  { name: 'desktop', width: 1440, height: 900 },
]) {
  test(`a decision is answered on its card (${viewport.name})`, async ({ page }, info) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    const sent = await open(page, [...earlier, notificationTurn('t-q', decision, -60)]);
    const card = page.getByRole('article', { name: `Decision: ${title}` });
    const form = card.getByRole('form', { name: 'Answer the question' });
    await form.scrollIntoViewIfNeeded();

    const ship = form.getByRole('button', { name: 'Ship today (recommended)' });
    await expect(ship).toContainText('Recommended');
    await expect(form.getByText('If unanswered: Wait a day, after 4h')).toBeVisible();
    const submit = form.getByRole('button', { name: 'Submit' });
    await expect(submit).toBeDisabled();
    // The choices fit the card: nothing runs off the side of the screen.
    const box = await card.boundingBox();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(viewport.width);

    await ship.click();
    await submit.scrollIntoViewIfNeeded();
    await page.screenshot({ path: info.outputPath(`decision-open-${viewport.name}.png`) });
    await submit.click();

    await expect(form.getByRole('status')).toHaveText(
      'Answered, waiting for the session to confirm',
    );
    expect(sent).toEqual([
      {
        content: `Answer to the question: "${title}" — Ship today`,
        request_id: `answer-${questionId}`,
      },
    ]);
    await expect(form.getByRole('button', { name: 'Submit' })).toHaveCount(0);
    await expect(ship).toBeDisabled();
    await page.screenshot({ path: info.outputPath(`decision-answered-${viewport.name}.png`) });
  });

  test(`a resolved decision is read-only (${viewport.name})`, async ({ page }, info) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    const answer = {
      id: 'u-answer',
      role: 'user',
      content: `Answer to the question: "${title}" — Ship today`,
      created_at: iso(-40),
    };
    const sent = await open(page, [
      ...earlier,
      notificationTurn('t-q', decision, -60),
      answer,
      resolution,
    ]);
    const form = page
      .getByRole('article', { name: `Decision: ${title}` })
      .getByRole('form', { name: 'Answer the question' });
    await form.scrollIntoViewIfNeeded();
    await expect(form.getByRole('status')).toHaveText('Resolved');
    await expect(form.getByTestId('notice-answer')).toHaveText('Ship today');
    await expect(form.getByRole('button', { name: 'Ship today (recommended)' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await expect(form.getByRole('button', { name: 'Wait a day' })).toBeDisabled();
    await expect(form.getByRole('button', { name: 'Submit' })).toHaveCount(0);
    await page.screenshot({ path: info.outputPath(`decision-resolved-${viewport.name}.png`) });
    expect(sent).toEqual([]);
  });
}
