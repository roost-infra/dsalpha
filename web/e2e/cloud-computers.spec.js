import { Buffer } from 'node:buffer';

import { mockAPI, test, expect } from './fixtures.js';
import { defaultResponses, sampleWorkspace } from './helpers/mockResponses.js';

const COMPUTER_ID = 'c0000001-0000-4000-8000-000000000001';
const WORKSPACE_ID = 'a0000001-0000-4000-8000-000000000001';
const SESSION_ID = 'e0000001-0000-4000-8000-000000000001';
const WS_PATH = `/ws/v1/computers/${COMPUTER_ID}/desktop`;
const DESKTOP_ROUTE = `/computers/${COMPUTER_ID}/desktop`;
const COMPUTER = {
  computer_id: COMPUTER_ID, user_id: 'local-dev-user', name: 'Research Linux', kind: 'daytona',
  provider_ref: 'sandbox-1', status: 'running', os_platform: 'linux', desktop_transport: 'novnc',
  desktop_state: 'off', resource_tier: 'standard', region: 'us-west', estimated_credits: 32,
};

test('opens a desktop deep link before model setup', async ({ page }) => {
  await mockAPI(page, {
    'GET /users/me': { ...defaultResponses['GET /users/me'], has_api_key: false, deployment_serves: false },
    'GET /computers': { computers: [COMPUTER] },
  });

  await page.goto(`${DESKTOP_ROUTE}?workspace=${WORKSPACE_ID}`);
  await expect(page.getByRole('heading', { name: 'Research Linux' })).toBeVisible();
  await expect(page).toHaveURL(`${DESKTOP_ROUTE}?workspace=${WORKSPACE_ID}`);

  await page.goto('/computers');
  await page.getByRole('button', { name: 'Add computer' }).click();
  await expect(page.getByRole('dialog')).toBeVisible();

  await page.goto('/chat');
  await expect(page).toHaveURL(/\/setup\/method$/);
});

test('opens a desktop, releases its session, and links back through workspace files', async ({ page }) => {
  const workspace = sampleWorkspace({ workspace_id: WORKSPACE_ID, computer_id: COMPUTER_ID });
  let connected = false;
  let released = false;
  await page.routeWebSocket(`**${WS_PATH}`, (socket) => {
    connected = true;
    socket.send(Buffer.from([0xff, 0xd8, 0xff, 0xd9]));
  });
  await mockAPI(page, {
    'GET /computers': { computers: [COMPUTER] },
    'GET /computers/providers': { providers: [{ kind: 'daytona', is_default: true, os_platforms: ['linux'], supports_ssh: true }] },
    'GET /workspaces': { workspaces: [workspace], total: 1 },
    'GET /workspaces/*': workspace,
    'GET /workspaces/*/files': { files: [] },
    [`GET /computers/${COMPUTER_ID}/desktop/sessions`]: (route) => route.fulfill({ json: [] }),
    [`POST /computers/${COMPUTER_ID}/desktop/session`]: async (route) => {
      expect(route.request().postDataJSON()).toEqual({ role: 'view' });
      await route.fulfill({ json: { role: 'view', transport: 'screenshot', ticket: 'test-ticket', session_id: SESSION_ID, ws_url: WS_PATH } });
    },
    [`DELETE /computers/${COMPUTER_ID}/desktop/session/${SESSION_ID}`]: async (route) => {
      released = true;
      await route.fulfill({ status: 204 });
    },
  });

  await page.goto('/computers');
  const card = page.getByRole('article', { name: 'Research Linux' });
  await expect(card).toContainText('32 credits');
  await card.getByRole('link', { name: 'Open desktop' }).click();
  await expect(page).toHaveURL(new RegExp(`${DESKTOP_ROUTE}$`));
  await page.getByRole('button', { name: 'View only' }).click();
  await expect.poll(() => connected).toBe(true);

  await page.getByRole('button', { name: 'Full screen' }).click();
  const fullscreen = page.locator('section:fullscreen');
  await expect(fullscreen).toBeVisible();
  await fullscreen.getByRole('button', { name: 'Desktop history' }).click();
  await expect(fullscreen.getByRole('dialog', { name: 'Desktop history' })).toContainText('No desktop sessions yet');
  await page.evaluate(() => document.exitFullscreen());
  const history = page.getByRole('dialog', { name: 'Desktop history' });
  await expect(history).toBeVisible();
  await history.getByRole('button', { name: 'Close' }).click();
  await expect(history).toBeHidden();

  await page.getByRole('link', { name: 'Browse files' }).click();
  await expect.poll(() => released).toBe(true);
  await expect(page).toHaveURL(new RegExp(`/chat/${WORKSPACE_ID}\\?panel=files$`));
  await page.getByRole('button', { name: 'Open desktop' }).click();
  await expect(page).toHaveURL(new RegExp(`${DESKTOP_ROUTE}\\?workspace=${WORKSPACE_ID}$`));
});

test('sends screenshot input only while controlling the remote computer', async ({ page }) => {
  const messages = [];
  const releases = [];
  let frame;
  await page.routeWebSocket(`**${WS_PATH}`, (socket) => {
    socket.onMessage((message) => messages.push(JSON.parse(message)));
    socket.send(frame);
  });
  await mockAPI(page, {
    'GET /computers': { computers: [{ ...COMPUTER, name: 'Research Windows', os_platform: 'windows', desktop_transport: 'screenshot' }] },
    [`POST /computers/${COMPUTER_ID}/desktop/session`]: async (route) => {
      const { role } = route.request().postDataJSON();
      await route.fulfill({ json: { role, transport: 'screenshot', ticket: 'test-ticket', session_id: role, ws_url: WS_PATH } });
    },
    [`DELETE /computers/${COMPUTER_ID}/desktop/session/*`]: async (route) => {
      releases.push(route.request().url().split('/').pop());
      await route.fulfill({ status: 204 });
    },
  });

  await page.goto('/computers');
  frame = Buffer.from(await page.evaluate(() => {
    const canvas = document.createElement('canvas');
    canvas.width = 320;
    canvas.height = 160;
    return canvas.toDataURL('image/jpeg').split(',')[1];
  }), 'base64');
  await page.getByRole('link', { name: 'Remote control' }).click();
  const screen = page.getByRole('img', { name: 'Desktop of Research Windows' });
  await page.getByRole('button', { name: 'Remote control' }).click();
  await expect(screen).toBeVisible();
  await expect.poll(() => screen.evaluate((img) => img.naturalWidth)).toBe(320);
  const box = await screen.boundingBox();
  await screen.click({ position: { x: Math.floor(box.width / 2), y: Math.floor(box.height / 2) } });
  await page.keyboard.press('Control+a');
  await page.getByRole('textbox', { name: 'Text to type on the remote computer' }).fill('研究');
  await page.getByRole('button', { name: 'Send text' }).click();
  await expect.poll(() => messages.length).toBe(3);
  expect(messages[0].type).toBe('click');
  expect(Math.abs(messages[0].x - 160)).toBeLessThanOrEqual(1);
  expect(Math.abs(messages[0].y - 80)).toBeLessThanOrEqual(1);
  expect(messages.slice(1)).toEqual([{ type: 'key', key: 'a', modifiers: ['ctrl'] }, { type: 'text', text: '研究' }]);

  await page.getByRole('button', { name: 'Disconnect' }).click();
  await page.getByRole('button', { name: 'View only' }).click();
  await expect(screen).toBeVisible();
  await screen.click();
  await expect(page.getByRole('button', { name: 'Send text' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Disconnect' }).click();
  await expect.poll(() => releases).toEqual(['control', 'view']);
  expect(messages).toHaveLength(3);
});

test('shows recent desktop sessions on a stopped computer', async ({ page }) => {
  let reads = 0;
  await mockAPI(page, {
    'GET /computers': { computers: [{ ...COMPUTER, status: 'stopped' }] },
    [`GET /computers/${COMPUTER_ID}/desktop/sessions`]: (route) => {
      reads += 1;
      return route.fulfill({ json: [
        { session_id: SESSION_ID, role: 'control', started_at: '2026-11-23T15:00:00Z',
          ended_at: '2026-11-23T15:05:00Z', end_reason: 'revoked' },
        { session_id: 'e0000001-0000-4000-8000-000000000002', role: 'view', started_at: '2026-11-23T14:00:00Z',
          ended_at: '2026-11-23T14:03:00Z', end_reason: 'disconnected' },
      ] });
    },
  });

  await page.goto(DESKTOP_ROUTE);
  await expect(page.getByRole('heading', { name: 'Research Linux' })).toBeVisible();
  expect(reads).toBe(0);
  await page.getByRole('button', { name: 'Desktop history' }).click();
  const dialog = page.getByRole('dialog', { name: 'Desktop history' });
  const sessions = dialog.getByRole('listitem');
  await expect(sessions).toHaveCount(2);
  await expect(sessions.nth(0)).toContainText('Take control');
  await expect(sessions.nth(0)).toContainText('Access revoked');
  await expect(sessions.nth(0)).toContainText('Started');
  await expect(sessions.nth(1)).toContainText('View only');
  await expect(sessions.nth(1)).toContainText('Ended');
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(page.getByRole('button', { name: 'Desktop history' })).toBeFocused();
});

for (const transport of ['novnc', 'rdp-ssh']) test(transport === 'novnc'
  ? 'reconnects a dropped RFB desktop with a new ticket and stops when access changes'
  : 'sends Windows credentials before RFB and requires fresh credentials after a disconnect', async ({ page }) => {
  const rdp = transport === 'rdp-ssh';
  const fingerprint = 'ab'.repeat(32);
  const version = Buffer.from('RFB 003.008\n');
  const name = Buffer.from('Test desktop');
  // RFB ServerInit: 2x2 framebuffer, 32 bpp with 24-bit RGB, then its name.
  const init = Buffer.from([0, 2, 0, 2, 32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0, 0, 0, 0, name.length]);
  const sockets = [];
  let grants = 0;
  let allowReconnect;
  const reconnectReady = new Promise((resolve) => { allowReconnect = resolve; });
  await page.routeWebSocket(`**${WS_PATH}`, (socket) => {
    sockets.push(socket);
    let step = rdp ? -1 : 0;
    socket.onMessage((message) => {
      switch (step++) {
        case -1:
          expect(typeof message).toBe('string');
          expect(JSON.parse(message)).toEqual({ username: 'test-user', password: 'test-password', domain: 'TEST', certificate_sha256: fingerprint });
          socket.send(version);
          break;
        case 0:
          expect(message).toEqual(version);
          socket.send(Buffer.from([1, 1])); // One security type, None.
          break;
        case 1:
          expect(message).toEqual(Buffer.from([1]));
          socket.send(Buffer.alloc(4)); // SecurityResult succeeded.
          break;
        case 2:
          socket.send(Buffer.concat([init, name]));
          break;
      }
    });
    if (!rdp) socket.send(version);
  });

  await mockAPI(page, {
    'GET /computers': { computers: [rdp ? { ...COMPUTER, os_platform: 'windows', kind: 'ssh', desktop_transport: transport } : COMPUTER] },
    [`POST /computers/${COMPUTER_ID}/desktop/session`]: async (route) => {
      expect(route.request().postDataJSON()).toEqual({ role: 'control' });
      grants += 1;
      if (grants === 2) await reconnectReady;
      await route.fulfill({ json: { role: 'control', transport, ticket: `test-ticket-${grants}`, session_id: `${SESSION_ID}-${grants}`, ws_url: WS_PATH } });
    },
    [`DELETE /computers/${COMPUTER_ID}/desktop/session/*`]: (route) => route.fulfill({ status: 204 }),
  });

  await page.goto(DESKTOP_ROUTE);
  await page.evaluate(() => {
    // Playwright's routed WebSocket adds a subclass. noVNC checks the direct
    // prototype, where browsers expose these methods on a native socket.
    const prototype = WebSocket.prototype;
    const parent = Object.getPrototypeOf(prototype);
    for (const key of ['send', 'close', 'binaryType', 'onclose', 'onerror', 'onmessage', 'onopen', 'protocol', 'readyState']) {
      const descriptor = Object.getOwnPropertyDescriptor(parent, key);
      if (descriptor && !Object.hasOwn(prototype, key)) Object.defineProperty(prototype, key, descriptor);
    }
  });
  if (rdp) {
    await expect(page.getByRole('button', { name: 'View only' })).toHaveCount(0);
    await page.getByLabel('Windows username').fill('test-user');
    await page.getByLabel('Windows password').fill('test-password');
    await page.getByLabel('Windows domain').fill('TEST');
    await expect(page.getByRole('button', { name: 'Connect to Windows' })).toBeDisabled();
    await page.getByLabel('RDP certificate SHA-256 fingerprint').fill(fingerprint.match(/../g).join(':'));
    await page.getByRole('button', { name: 'Connect to Windows' }).click();
  } else {
    await page.getByRole('button', { name: 'Take control' }).click();
  }
  await expect(page.locator('canvas')).toBeVisible();
  await sockets[0].close({ code: 1011 });
  if (rdp) {
    await expect(page.getByLabel('Windows password')).toHaveValue('');
    await expect(page.getByRole('button', { name: 'Connect to Windows' })).toBeDisabled();
    expect(grants).toBe(1);
    return;
  }
  await expect(page.getByText('Connection interrupted. Reconnecting…')).toBeVisible();
  allowReconnect();
  await expect.poll(() => grants).toBe(2);
  await expect(page.locator('canvas')).toBeVisible();
  await sockets[1].close({ code: 1008 });
  await expect(page.getByText('Desktop access changed. Reopen the desktop when it is available.')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Take control' })).toBeVisible();
  expect(grants).toBe(2);
});
