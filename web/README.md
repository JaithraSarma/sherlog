# Sherlog web viewer

The read-only deep dive linked from Sherlog's Slack messages. `/` lists the newest investigations; `/i/<id>`
shows one: the verdict first, the findings it cites, then the timeline of the alert, every tool call (args,
duration, error and truncated flags, the full redacted response) and the end of the run. Hovering or focusing a
finding or an evidence reference highlights the tool call it cites, and following it scrolls there and expands
the response.

Next.js 15 (App Router), React 19, TypeScript strict, one stylesheet, no UI kit.

## Environment

Both variables are read on the server only and never reach the browser (ADR 0009).

| Variable | Example | Meaning |
|---|---|---|
| `SHERLOG_API_URL` | `https://sherlog.example.com` | Base URL of the Sherlog API (`sherlog api`). A path prefix is kept. |
| `SHERLOG_API_READ_TOKEN` | (secret) | The API's read token, the same value as the API's `SHERLOG_API_READ_TOKEN`. |

The viewer has no login of its own. Anyone who can open it can read every investigation, so put it behind your
own access control: Vercel deployment protection, an identity-aware proxy, or a private network.

## Run locally

Needs Node 22 or later and a running Sherlog API.

```sh
cd web
npm ci
SHERLOG_API_URL=http://127.0.0.1:8080 SHERLOG_API_READ_TOKEN=<token> npm run dev
```

Open http://localhost:3000. For a production build, run `npm run build` and then `npm start` with the same
variables.

## Checks

```sh
npm run lint     # eslint, then tsc --noEmit
npm test         # vitest: formatting helpers, API parsing, evidence threading, colour contrast
npm run build
SHERLOG_API_READ_TOKEN=<canary of 16+ chars> npm run build && SHERLOG_API_READ_TOKEN=<same canary> npm run check:bundle
```

`check:bundle` fails if the canary token or the server-only variable names appear in any file a browser can
download. CI runs all of these.

## Deploy on Vercel

1. Import the repository and set the project's root directory to `web`. The framework preset is Next.js, and
   the default build command (`npm run build`) and install command (`npm ci`) are right.
2. Under Settings, Environment Variables, add `SHERLOG_API_URL` and `SHERLOG_API_READ_TOKEN` for Production
   (and Preview if previews should read real data). Do not prefix them with `NEXT_PUBLIC_`.
3. Turn on deployment protection (Vercel Authentication or password protection) so only your team can open the
   viewer.
4. Set the worker's `SHERLOG_UI_BASE_URL` to the deployment's URL so Slack messages link to `/i/<id>`.

The API must be reachable from Vercel over HTTPS. Its rate limits count the viewer as one client: each page
view is one API call.

When the API is unreachable, refuses the token or answers with something unreadable, the page shows why and
responds with HTTP 500, so uptime checks and the Vercel logs see the failure. A Next.js App Router page can only
set 404, 403 or 401 itself, so it cannot send 502 or 503. An unknown investigation id is a 404.

## Security

- Content Security Policy with a per-request nonce (`src/middleware.ts`): no `unsafe-eval` or `unsafe-inline`
  in production, `frame-ancestors 'none'`, `base-uri 'none'`, `form-action 'none'`. Other headers are set in
  `next.config.ts`.
- Everything from the API is untrusted text. It is rendered as React text (never `dangerouslySetInnerHTML`,
  which lint forbids), and nothing from the API becomes a link target; the only links are to pages and anchors
  within the viewer.
- Responses are parsed and checked in `src/lib/parse.ts`. A response with an unexpected shape is reported as
  such, not shown with made-up defaults.
