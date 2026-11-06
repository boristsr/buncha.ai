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
| `scripts/docker-automate.sh <script.js> [artifact-dir]` | sign-in, clicking, element shots, reading page text | everything the script wrote under `/tmp`, copied to `[artifact-dir]` (default `/tmp/pw-output`) |

Environment overrides: `PW_TIMEOUT` (seconds for the script, default 240; 120 for the one-shot),
`PW_INSTALL_TIMEOUT`, `PW_IMAGE`, `PW_NETWORK` (default `host`, which is what makes a router on
`127.0.0.1` reachable from inside the container).

Each run: `docker create --network host … sleep infinity`, `docker start`, install the package,
`docker cp` the script in, run it under `timeout`, copy the artifacts out, `docker rm -f` — the
removal is on an `EXIT` trap, so an interrupted run leaves no container behind. Roughly **3–5 s**
end to end once the image is cached (~3.6 GB, pulled once).

**What the image has and what it does not.** `mcr.microsoft.com/playwright:v1.52.0-noble` ships the
*browsers* under `/ms-playwright` with `PLAYWRIGHT_BROWSERS_PATH` set, and **no** `playwright`
package and no `playwright` on `PATH`. So the harness installs the package into `/pw-app` inside the
container (two packages, ~1 s, registry access required) and runs the script from there —
`require('playwright')` resolves from the script's own directory, which keeps `/tmp` free for
artifacts. Do not add `playwright install`: it refetches a browser the image already has, prints a
box that reads like a failure, and costs 30 s+.

Run the script with an absolute path — it is `docker cp`'d, not mounted:

```bash
.opencode/skills/ui-screenshot/scripts/docker-automate.sh /tmp/opencode/shots/automate.js /tmp/opencode/shots/out
```

Then read the picture back with the `read` tool, which returns the image directly:

```
read /tmp/opencode/shots/out/settings-branding-card.png
```

Artifacts are copied **even when the script fails or times out** — the screenshots taken before the
crash are usually the whole point. Browser scratch directories are pruned from the copy.

### Write the automation script like this

```javascript
const { chromium } = require('playwright');

(async () => {
  const browser = await chromium.launch({ headless: true });
  // Await the context before the page: `browser.newContext(...).newPage()` is a
  // "newPage is not a function" crash, because newContext returns a promise.
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  // Never leave the 30 s default in place. An element inside a collapsed <details> is not
  // actionable, so a click on one waits out the full action timeout — several of those is how a
  // run vanishes for 15 minutes with nothing printed.
  page.setDefaultTimeout(8000);
  await page.goto('http://127.0.0.1:8000/settings', { waitUntil: 'networkidle' });
  await page.screenshot({ path: '/tmp/settings-full.png', fullPage: true });
  await browser.close();
})().catch((e) => console.log('SCRIPT ERROR: ' + e.message));
```

Screenshots must be written to `/tmp/…` **inside the container** — that is the directory the harness
copies out. Anything outside it is lost when the container is destroyed. Print the facts you
measured with `console.log` alongside the pictures: stdout is streamed live, so a run that dies
still tells you where it died.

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
* **A collapsed section.** `#save-bar` is `hidden` until a field changes (#74), the register form is
  `<details class="register-server">` closed by default, and every server card's settings block is
  `<details class="server-settings">`. That card's `<summary>` carries the slug and the model counts,
  **not** the display name — `locator('details.server-settings', { hasText: 'Studio on the 3090' })`
  matches nothing and then waits out its action timeout. Open the section first, then shoot:
  ```javascript
  await page.locator('details.register-server > summary').click();
  await page.locator('details.server-settings').first().locator('summary').click();
  await page.waitForTimeout(300);
  ```
  Fill/click, then read the result back:
  ```javascript
  await page.locator('#server_name').fill('My Instance Name');
  await page.waitForTimeout(600);
  await page.locator('#save-bar button').first().click({ timeout: 8000 });
  await page.waitForLoadState('networkidle');
  console.log('FLASH:', await page.locator('.flash').innerText());
  ```
  `{ force: true }` on a click is the escape hatch for an element that exists but is off-screen or
  overlaid.
* **Did a JavaScript control actually work?** A button that fills a box from a `fetch` writes
  `input.value` and fires no event, so nothing downstream of the form notices it (#346 found exactly
  this on the instance-name dice: the box filled and the #74 Save bar stayed hidden). Measure both
  sides of the interaction rather than the box alone:
  ```javascript
  console.log('visible before ui.js:', await dice.isVisible());   // hidden in markup
  await dice.click();
  console.log('value after:', await box.inputValue());
  console.log('save bar:', await page.locator('#save-bar').isVisible());
  ```
  The same shape proves a control is *scoped* correctly — one dice on the Settings page
  (`server_name`), zero on `ui_locale`, and the public-id warning staying hidden when a **label** is
  rolled rather than a slug.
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
* **Do not leave a container behind.** Both scripts remove theirs on an `EXIT` trap, including when
  the run is interrupted — that trap is the fix for a run that was killed mid-copy and left
  `pw-automate-…` running for a quarter of an hour. Check with `docker ps -a --filter name=pw-` and
  `docker rm` anything still there.
* **Set a timeout, and take the exit code seriously.** `PW_TIMEOUT` bounds the script, and a 124 is
  reported as a timeout rather than silence. Inside the script, `page.setDefaultTimeout(8000)` plus a
  `try/catch` per step is what turns a hang into a printed failure with its screenshots still copied.
* **Screenshots are evidence, not artefacts.** They land in the artifact directory you passed (default
  `/tmp/pw-output`), which is not durable. Quote the measured numbers in the ticket, and attach the
  PNG when the tracker accepts uploads — issue attachments were answering `500` when this skill was
  written (#373), so a ticket that carries only `/tmp` paths proves nothing three days later.
