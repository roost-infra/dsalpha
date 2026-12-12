// Run pnpm build in web/ first, then use a local OSS backend configured for the Docker desktop image:
// node scripts/docker-desktop-smoke.mjs --api http://127.0.0.1:8000 --minutes 30
// Creates and deletes one non-primary Linux computer. It must use the local Docker daemon.
/* global document -- evaluated by Chromium */
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import { parseArgs } from 'node:util';
import { chromium } from '@playwright/test';
import { preview } from 'vite';

const { values } = parseArgs({ options: {
  api: { type: 'string', default: 'http://127.0.0.1:8000' },
  minutes: { type: 'string', default: '0' },
  port: { type: 'string', default: '0' },
} });
const api = new URL(values.api);
assert(api.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(api.hostname) && api.href === api.origin + '/',
  'Pass the loopback origin of your local development API');
const minutes = Number(values.minutes);
assert(Number.isFinite(minutes) && minutes >= 0, 'minutes must be a non-negative number');
const port = Number(values.port);
assert(Number.isInteger(port) && port >= 0 && port <= 65535, 'port must be a valid TCP port');
const name = 'Desktop-smoke-' + randomUUID().slice(0, 8);

async function request(path, method = 'GET', body) {
  const response = await fetch(new URL('/api/v1/computers' + path, api), {
    method, redirect: 'error', signal: AbortSignal.timeout(60_000),
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  assert(response.ok, method + ' ' + path + ' returned ' + response.status);
  return response.json();
}

async function waitForReady(id) {
  const deadline = Date.now() + 240_000;
  while (Date.now() < deadline) {
    const row = (await request('')).computers.find(computer => computer.computer_id === id);
    assert(row && row.name === name && row.kind === 'docker', 'Test computer changed');
    if (row.status === 'running' && row.desktop_state === 'ready') return row;
    assert(!['error', 'deleted'].includes(row.status), 'Computer preparation failed');
    await delay(500);
  }
  throw Error('The disposable computer did not reach desktop_state=ready within four minutes');
}

// Run in Chromium. The test terminal is at a fixed X11 geometry. Read a pixel
// inside its background, away from the caret, decorations, and text.
function backgroundIs(channel) {
  const canvas = document.querySelector('canvas');
  if (!canvas || canvas.width < 640) return false;
  const color = canvas.getContext('2d').getImageData(160, 120, 1, 1).data;
  return color[channel] > 230 && color[channel === 0 ? 2 : 0] < 30;
}

async function exercise(page, computer, readyMs) {
  await page.goto('/computers/' + computer.computer_id + '/desktop');
  const connect = page.getByRole('button', { name: 'Take control', exact: true });
  await connect.waitFor();
  let sockets = 0;
  page.on('framenavigated', frame => {
    if (frame === page.mainFrame()) console.log(JSON.stringify({ event: 'navigation', at: new Date().toISOString() }));
  });
  page.on('request', request => {
    if (request.method() === 'DELETE' && new URL(request.url()).pathname.includes('/desktop/session/')) {
      console.log(JSON.stringify({ event: 'client_release', at: new Date().toISOString() }));
    }
  });
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/ws/v1/computers/' + computer.computer_id + '/desktop') return;
    sockets++;
    socket.on('close', () => console.log(JSON.stringify({ event: 'socket_closed', at: new Date().toISOString(), sockets })));
  });
  const opening = performance.now();
  const grant = page.waitForResponse(r => r.url().endsWith('/desktop/session') && r.request().method() === 'POST');
  await connect.click();
  assert((await grant).ok(), 'Desktop failed to start');
  const screen = page.locator('canvas').last();
  await screen.waitFor();
  await page.waitForFunction(() => {
    const canvas = document.querySelector('canvas');
    if (!canvas || canvas.width < 640) return false;
    const data = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data;
    for (let i = 0; i < data.length; i += 160) {
      if (data[i] > 48 || data[i + 1] > 48 || data[i + 2] > 48) return true;
    }
    return false;
  });
  const firstFrameMs = Math.round(performance.now() - opening);
  const connectedAt = performance.now();
  const frame = await screen.evaluate(c => ({ width: c.width, height: c.height }));
  console.log(JSON.stringify({ event: 'desktop_ready', readyMs, firstFrameMs, frame }));

  assert(/^docker-[a-zA-Z0-9-]+$/.test(computer.provider_ref), 'Missing local Docker runtime');
  const program = 'stty -echo -icanon; while IFS= read -r -n 1 key; do '
    + 'if [ "$key" = r ]; then printf "\\033]11;#ff0000\\007"; else printf "\\033]11;#0000ff\\007"; fi; done';
  execFileSync('docker', ['exec', '-d', '-u', 'workspace', '-e', 'DISPLAY=:99',
    'langalpha-sandbox-' + computer.provider_ref, 'xterm', '-title', name,
    '-geometry', '80x24+20+20', '-bg', '#0000ff', '-e', 'bash', '-c', program], { windowsHide: true });
  await page.waitForFunction(backgroundIs, 2, { polling: 'raf', timeout: 12_000 });
  const box = await screen.boundingBox();
  await screen.click({ position: { x: 160 * box.width / frame.width, y: 120 * box.height / frame.height } });

  const samples = [];
  let red = true;
  async function echo() {
    const start = performance.now();
    await page.keyboard.press(red ? 'r' : 'b');
    await page.waitForFunction(backgroundIs, red ? 0 : 2, { polling: 'raf', timeout: 3500 });
    red = !red;
    return Math.round(performance.now() - start);
  }
  for (let i = 0; i < 20; i++) samples.push(await echo());
  samples.sort((a, b) => a - b);
  const p95Ms = samples[18];
  console.log(JSON.stringify({ event: 'input_echo', samplesMs: samples, p95Ms }));
  const deadline = connectedAt + minutes * 60_000;
  while (performance.now() < deadline) {
    await delay(Math.min(15_000, deadline - performance.now()));
    try {
      await echo();
    } catch (error) {
      const row = (await request('')).computers.find(item => item.computer_id === computer.computer_id);
      const browserState = await page.evaluate(() => {
        const canvas = document.querySelector('canvas');
        return {
          canvasVisible: !!canvas?.checkVisibility(),
          focus: document.activeElement?.tagName,
          pixel: canvas ? [...canvas.getContext('2d').getImageData(160, 120, 1, 1).data] : null,
        };
      });
      console.error(JSON.stringify({ event: 'echo_failed', heldSeconds: (performance.now() - connectedAt) / 1000,
        sockets, status: row?.status, desktopState: row?.desktop_state, ...browserState }));
      throw error;
    }
    assert.equal(sockets, 1, 'Desktop reconnected during continuity check');
  }
  const heldSeconds = Math.floor((performance.now() - connectedAt) / 1000);
  await page.getByRole('button', { name: 'Disconnect', exact: true }).click();
  await connect.waitFor();
  return { readyMs, firstFrameMs, p95Ms, heldSeconds, sockets };
}

async function run() {
  const existing = (await request('')).computers;
  assert(existing.some(row => row.is_primary), 'Initialize the local app first; a primary computer cannot be deleted');
  process.env.VITE_PROXY_BACKEND = api.origin;
  process.env.VITE_API_BASE_URL = '';
  process.env.VITE_HOST_MODE = 'oss';
  // Run the built application without a Vite watcher or HMR connection.
  const server = await preview({ preview: { host: '127.0.0.1', port, strictPort: true }, logLevel: 'error' });
  let browser, id;
  try {
    browser = await chromium.launch({ headless: true });
    const page = await browser.newPage({ baseURL: server.resolvedUrls.local[0], locale: 'en-US',
      viewport: { width: 1400, height: 1000 } });
    await page.goto('/computers');
    await page.getByRole('heading', { name: 'Computers', exact: true }).waitFor();
    const started = performance.now();
    const row = await request('', 'POST', { name, kind: 'docker', os_platform: 'linux', resource_tier: 'standard' });
    id = row.computer_id;
    console.log(JSON.stringify({ event: 'created', name, id }));
    const running = await waitForReady(id);
    // The monotonic upper bound includes create RTT and one polling interval.
    const readyMs = Math.round(performance.now() - started);
    console.log(JSON.stringify({ event: 'primed', createdAt: running.created_at,
      runningSince: running.running_since, desktopState: running.desktop_state, readyMs }));
    const result = await exercise(page, running, readyMs);
    console.log(JSON.stringify({ event: 'completed', ...result }));
    assert(result.firstFrameMs < 3000 && result.p95Ms < 150 && result.readyMs <= 45_000, 'Desktop timing thresholds exceeded');
  } finally {
    try {
      await browser?.close();
    } finally {
      await server.close();
      if (id) {
        const own = (await request('')).computers.find(row => row.computer_id === id);
        assert(own?.name === name && !own.is_primary && own.workspace_count === 0, 'Cleanup identity check failed');
        await request('/' + id, 'DELETE', { delete_workspaces: [] });
        console.log(JSON.stringify({ event: 'removed', id }));
      }
    }
  }
}
await run();
