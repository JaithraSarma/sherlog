# 0009 — Web viewer auth: a server-side read token

**Context.** The timeline viewer (`web/`) shows what Sherlog recorded: alerts, verdicts, findings and every tool
call's redacted response. The API's two read routes (`GET /v1/investigations`, `GET /v1/investigations/{id}`)
already require `Authorization: Bearer <SHERLOG_API_READ_TOKEN>`. A browser-side fetch would have to ship that
token to every visitor, where it can be copied out of the bundle or the network tab, and would need CORS on the
API. Sherlog v0.1 is single-tenant (ADR 0004) and has no user accounts to scope a token to.

**Decision.** Only the viewer's server talks to the API. Server components call it from `web/src/lib/api.ts`,
which imports `server-only` (importing it into a client component fails the build), reads `SHERLOG_API_URL` and
`SHERLOG_API_READ_TOKEN` from the server environment (never `NEXT_PUBLIC_*`), fetches with `cache: "no-store"`
and never echoes the token in an error. CI builds with a canary token and `npm run check:bundle` fails if the
canary or either variable name appears in anything under `.next/static`. The browser receives rendered HTML and
the React payload, served under a per-request nonce CSP with `frame-ancestors 'none'`. API text is rendered as
React text only, and no value from the API becomes a link target.

**Consequences.** The token never leaves the server, and the API needs no CORS. The viewer itself is
unauthenticated: anyone who can reach it can read every investigation, so it must sit behind the operator's own
access control (Vercel deployment protection, an identity-aware proxy, or a private network), as the README
says. Every page view costs one or two API calls counted against the API's per-client and global rate limits,
with the viewer as the single client. Per-user access and audit trails need real user identity, which is out of
scope for v0.1.
