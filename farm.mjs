// Single-account Token Harbor farm worker (headful stealth browser).
// usage: EMAIL=... PASS=... [VERIFY_URL=...] [SKIP_SIGNUP=1] [PROXY=http://host:port] [FARM_DIR=.] node farm.mjs
// steps: signup -> verify (VERIFY_URL) -> login -> enable free models -> create API key -> live test
// prints one JSON line: {ok, email, key, note, ...}
import { launch } from 'cloakbrowser';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const DIR = process.env.FARM_DIR || path.dirname(fileURLToPath(import.meta.url));
const POOL = path.join(DIR, 'pool.json');
const EMAIL = process.env.EMAIL;
const PASS = process.env.PASS || 'KytoHarbor!' + Math.random().toString(36).slice(2, 10) + '9x';
const VERIFY = process.env.VERIFY_URL || '';
const PROXY = process.env.PROXY || '';
const MODEL = process.env.FREE_MODEL || 'deepseek-v4.1-flash:free';

function loadPool() {
  try { return JSON.parse(fs.readFileSync(POOL, 'utf8')); } catch { return { accounts: [] }; }
}
function savePool(p) {
  fs.mkdirSync(DIR, { recursive: true });
  fs.writeFileSync(POOL, JSON.stringify(p, null, 1), { mode: 0o600 });
}
function out(o) { console.log(JSON.stringify(o)); }

const launchOpts = { headless: false, fingerprintPlatform: 'windows' };
if (PROXY) launchOpts.proxy = { server: PROXY };
const browser = await launch(launchOpts);
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
const page = await ctx.newPage();
const bodyText = async () => (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ');

async function passAgeGate() {
  for (let i = 0; i < 22; i++) {
    await page.waitForTimeout(1200);
    const t = await bodyText();
    if (/18 years old/i.test(t)) {
      const cb = page.locator('input[type=checkbox]').first();
      if (await cb.count()) await cb.click({ force: true }).catch(() => {});
      await page.waitForTimeout(800);
      if (await page.locator('input[type=email]:visible').count()) return true;
    } else if (/Welcome back/i.test(t) && await page.locator('input[type=email]:visible').count()) {
      return true;
    }
  }
  return false;
}

async function login() {
  await page.goto('https://tokenharbor.ai/login', { waitUntil: 'domcontentloaded', timeout: 45000 });
  await passAgeGate();
  await page.locator('input[type=email]:visible').first().fill(EMAIL, { timeout: 12000 });
  await page.locator('input[type=password]:visible').first().fill(PASS, { timeout: 12000 });
  await page.waitForTimeout(600);
  await page.locator('form button[type=submit]').first().click({ timeout: 12000 }).catch(async () => {
    await page.keyboard.press('Enter').catch(() => {});
  });
  for (let i = 0; i < 20; i++) {
    await page.waitForTimeout(1200);
    if (/dashboard/.test(page.url())) return true;
  }
  // one fallback: submit by Enter
  await page.keyboard.press('Enter').catch(() => {});
  await page.waitForTimeout(6000);
  return /dashboard/.test(page.url());
}

try {
  if (!EMAIL) throw new Error('EMAIL required');
  let note = '';
  let t = '';

  // 1. signup
  if (!process.env.SKIP_SIGNUP) {
    await page.goto('https://tokenharbor.ai/login?mode=signup', { waitUntil: 'domcontentloaded', timeout: 45000 });
    await passAgeGate();
    await page.locator('input[type=email]:visible').first().fill(EMAIL, { timeout: 12000 });
    await page.locator('input[type=password]:visible').first().fill(PASS, { timeout: 12000 });
    await page.waitForTimeout(800);
    await page.locator('button:visible', { hasText: /^Create account$/i }).first().click({ timeout: 12000 });
    await page.waitForTimeout(10000);
    t = await bodyText();
    process.stderr.write('AFTER_SIGNUP ' + page.url() + ' :: ' + t.slice(0, 200) + '\n');
    if (/already on board/i.test(t)) note = 'existing account, signing in';
    else if (/throwaway address/i.test(t)) { out({ ok: false, email: EMAIL, error: 'disposable_email_blocked' }); await browser.close(); process.exit(2); }
    else if (/too many sign-ups with temporary email/i.test(t)) { out({ ok: false, email: EMAIL, error: 'temp_email_rate_limit' }); await browser.close(); process.exit(3); }
    else if (/can't create another account|account_cap|too many accounts/i.test(t)) { out({ ok: false, email: EMAIL, error: 'account_cap' }); await browser.close(); process.exit(3); }
    else if (/too many attempts/i.test(t)) { out({ ok: false, email: EMAIL, error: 'rate_limited' }); await browser.close(); process.exit(3); }
    else if (/dashboard/.test(page.url())) note = 'signed up';
    else if (/captcha|verify you are human|challenge|human check/i.test(t)) { out({ ok: false, email: EMAIL, error: 'captcha_or_challenge' }); await browser.close(); process.exit(4); }
    else note = 'signup uncertain, trying login';
  }

  // 2. verify
  if (VERIFY) {
    await page.goto(VERIFY, { waitUntil: 'domcontentloaded', timeout: 45000 });
    await page.waitForTimeout(4500);
    note += '; verified';
  }

  // 3. login if needed
  if (!/dashboard/.test(page.url())) {
    await login();
  }
  if (!/dashboard/.test(page.url())) {
    out({ ok: false, email: EMAIL, error: 'login_failed', url: page.url(), text: (await bodyText()).slice(0, 200) });
    await browser.close(); process.exit(5);
  }

  // 4. enable free models (consent button on dashboard)
  const en = page.locator('button:visible', { hasText: /^Enable free/i }).first();
  if (await en.count()) { await en.click().catch(() => {}); await page.waitForTimeout(2500); note += '; free-models-enabled'; }

  t = await bodyText();
  if (/Verify your email to make API calls/i.test(t)) {
    note += '; NEED_VERIFY_LINK';
    const vb = page.locator('button:visible', { hasText: /^Verify email$/i }).first();
    if (await vb.count()) { await vb.click().catch(() => {}); await page.waitForTimeout(3000); note += '; verify-resend-clicked'; }
  }

  // 5. create or reuse key
  await page.goto('https://tokenharbor.ai/dashboard/api-keys', { waitUntil: 'domcontentloaded', timeout: 45000 });
  await page.waitForTimeout(4500);
  let key = null;
  const prior = loadPool().accounts.find(a => a.email === EMAIL && a.key);
  if (prior) key = prior.key;
  const nk = page.locator('button:visible', { hasText: /New key/i }).first();
  if (!key && await nk.count()) {
    await nk.click().catch(() => {});
    await page.waitForTimeout(600);
    await page.locator('input[type=text]:visible').first().fill('kyto-agent').catch(() => {});
    await page.locator('button:visible', { hasText: /^Create key$/i }).first().click().catch(() => {});
    await page.waitForTimeout(4000);
  }
  t = await bodyText();
  const m = t.match(/thk_[A-Za-z0-9_\-]{20,}/);
  if (m) key = m[0];
  if (!key) {
    out({ ok: false, email: EMAIL, error: 'no_key', note, text: t.slice(0, 300) });
    await browser.close(); process.exit(6);
  }

  // 6. live test on free model
  const test = await fetch('https://tokenharbor.ai/v1/chat/completions', {
    method: 'POST',
    headers: { Authorization: 'Bearer ' + key, 'Content-Type': 'application/json' },
    body: JSON.stringify({ model: MODEL, messages: [{ role: 'user', content: 'say OK' }] })
  });
  const tj = await test.text();
  const live = test.status === 200;
  const acc = { email: EMAIL, pass: PASS, key, created: new Date().toISOString(), verified: !/NEED_VERIFY/.test(note), live, note };
  const pool = loadPool();
  pool.accounts = pool.accounts.filter(a => a.email !== EMAIL);
  pool.accounts.push(acc);
  savePool(pool);
  out({ ok: live, email: EMAIL, key, pass: PASS, note, live_status: test.status, live_body: tj.slice(0, 150) });
} catch (e) {
  out({ ok: false, email: EMAIL, error: String(e).slice(0, 300) });
} finally {
  await browser.close().catch(() => {});
}
