---
name: Screenshot and drive the router's UI in Docker
description: Take screenshots of, and script interactions with, a running LLM Router's web UI using the Playwright Docker image — Chromium in an ephemeral container, nothing installed on the host — for UI tickets, review evidence, and before/after checks
---

## Overview

Use this skill when a UI question needs a **picture**: "where does this card sit", "is that control
actually visible", "what does the page say after I press Save". The browser runs in
`mcr.microsoft.com/playwright:v1.52.0-noble`; the container is created, used and `docker rm -f`'d per
run, so no browser, npm package or Python package lands on the host and no session survives the run.

**Never install Playwright on the host for this.** A scratch venv plus `playwright install chromium`
puts a ~120 MB browser in `~/.cache/ms-playwright` and ~137 MB of wheels in the uv cache, and it is
the wrong tool here. If that has already happened, undo it with
`uv cache clean playwright && rm -rf ~/.cache/ms-playwright <the-scratch-venv>`.

### The two entry points

| Script | Use it for | Output |
|---|---|---|
| `scripts/docker-screenshot.sh <url> [out.png] [w] [h]` | one anonymous page, no script | the named file |
| `scripts/docker-automate.sh <script.js>` | sign-in, clicking, element shots, reading page text | every `/tmp/*.png` the script writes, copied to `/tmp/pw-output/tmp/` |

Both call `docker create --network host … sleep infinity`, `docker cp` the script in, run
`npm install playwright@1.52.0` and `npx playwright install chromium` **inside** the container, run
`node /tmp/automate.js`, copy `/tmp` out, and destroy the container. The npm/browser install is the
slow part of each run (~40 s); the image itself is pulled once and cached (~3.6 GB uncompressed).

Run the script with an absolute path — it is `docker cp`'d, not mounted:

```bash
.opencode/skills/ui-screenshot/scripts/docker-automate.sh /tmp/opencode/shots/automate.js
```

Then read the picture back with the `read` tool, which returns the image directly:

```
read /tmp/pw-output/tmp/settings-branding-card.png
```

### Write the automation script like this

```javascript
const { chromium } = require('playwright');

(async () => {
  const browser = await chromium.launch({ headless: true });
  // Await the context before the page: `browser.newContext(...).newPage()` is a
  // "newPage is not a function" crash, because newContext returns a promise.
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await page.goto('http://127.0.0.1:8000/settings', { waitUntil: 'networkidle', timeout: 30000 });
  await page.screenshot({ path: '/tmp/settings-full.png', fullPage: true });
  await browser.close();
})();
```

Screenshots must be written to `/tmp/…` **inside the container** — that is the directory the script
copies out. Anything outside it is lost when the container is destroyed.

## Signing in

Prefer a **throwaway instance** for anything that writes. A fresh router on another port with its own
data directory has the same pages and no one's fleet on it:

```bash
mkdir -p /tmp/opencode/repro-ui && cd /tmp/opencode/repro-ui
LLM_ROUTER_DATA_DIR=/tmp/opencode/repro-ui LLM_ROUTER_SECRET_KEY=ui-skill-secret-key-0123456789 \
LLM_ROUTER_SESSION_SECRET=ui-skill-session-secret LLM_ROUTER_ENGINE_SECRET=ui-skill-engine-secret \
LLM_ROUTER_COOKIE_SECURE=false LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME=admin \
LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD=repro-pass-123 LLM_ROUTER_PORT=8001 LLM_ROUTER_HOST=127.0.0.1 \
  <repo>/.venv/bin/llm-router > /tmp/opencode/repro-ui.log 2>&1 &
```

Then sign in through the form — the CSRF token is a hidden field on the page, so read it from the
rendered form rather than from the cookie:

```javascript
await page.goto('http://127.0.0.1:8001/login', { waitUntil: 'networkidle' });
await page.locator('input[name="username"]').fill('admin');
await page.locator('input[name="password"]').fill('repro-pass-123');
await page.locator('form[action="/login"] button[type="submit"]').click();
await page.waitForLoadState('networkidle');
```

`page.request` shares that context's cookies, so an admin API call can follow the sign-in without a
bearer token — `POST /admin/api/v1/tokens` with `{"name": …}` (the field is `name`, not `label`) to
mint one, then `PUT /admin/api/v1/settings` with `Authorization: Bearer …`. Both secrets are shown
once and the container keeps neither.

To shoot pages on an instance you are already signed into, add its session cookie instead:

```javascript
await context.addCookies([{ name: 'lr_session', value: '<lr_session cookie>', url: 'http://127.0.0.1:8000' }]);
```

## Recipes that have already produced ticket evidence

* **One card, not the page.** `/settings` is 18 cards in one 195 kB document, so a whole-page shot is
  unreadable. Scope the locator:
  ```javascript
  await page.locator('section.settings-section', { hasText: 'Branding' })
          .screenshot({ path: '/tmp/settings-branding-card.png' });
  ```
* **Reading the layout, not just the pixels.** Get the facts with `allInnerTexts` / `count()` and
  print them alongside the images — that is what fixed #371's "4th of 18 cards" claim:
  ```javascript
  const heads = await page.locator('section.settings-section h2').allInnerTexts();
  console.log(heads.map((h, i) => `${i + 1}.${h.trim()}`).join(' | '));
  ```
  `count()` is how you prove a control is *absent* — the language-switch check for #353 was
  `locator('nav, .brand, header, aside').locator('[name="locale"], [data-locale], a[href*="lang"]').count()`,
  which returned 0.
* **A collapsed section.** `#save-bar` is `hidden` until a field changes (#74), and the server card's
  register form is a `<details>` closed by default. Fill/click first, then shoot:
  ```javascript
  await page.locator('#server_name').fill('My Instance Name');
  await page.waitForTimeout(600);
  await page.locator('#save-bar button').first().click({ timeout: 8000 });
  await page.waitForLoadState('networkidle');
  console.log('FLASH:', await page.locator('.flash').innerText());
  ```
  `{ force: true }` on a click is the escape hatch for an element that exists but is off-screen or
  overlaid.
* **Two locators that match.** `locator('aside nav, .brand')` raises a strict-mode violation when both
  match. Ask for one element per locator, or `.first()`.
* **A locale check.** `?lang=pir` renders the pseudo-locale (#353) on any page, which is how you
  screenshot translated chrome without changing a setting.

## Rules

* **Only load and drive instances you own.** Screenshots are GETs, which is harmless, but an
  automation that clicks *Save settings* or *Reset* writes real settings on a real instance — that is
  why the write recipes above point at a throwaway instance on 8001.
* **Kill by PID and pattern, never by port.** Stop the throwaway router with
  `lsof -ti:8001 -sTCP:LISTEN | xargs -r kill`. A bare `lsof -ti:8000 | xargs kill` also kills the
  OpenCode server, which holds client sockets on that port while its agent is testing the router.
* **Do not leave a container behind.** `docker-automate.sh` removes its own; if a run is interrupted,
  `docker ps -a --filter name=pw-automate` and `docker rm` the leftovers.
* **Screenshots are evidence, not artefacts.** They live in `/tmp/pw-output/tmp/`, which is not
  durable. Quote the measured numbers in the ticket and attach the PNG to it — a screenshot nobody can
  open after the reboot proves nothing three days later.
