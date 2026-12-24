# Security

## Reporting a vulnerability

Report it privately through GitHub: **Security → Report a vulnerability** on this repository
([private vulnerability reporting](https://github.com/JaithraSarma/sherlog/security/advisories/new)). Please
do not open a public issue for a vulnerability. Include what an attacker controls, what they reach, and a reproduction if
you have one. Expect an acknowledgement within a week. Sherlog is maintained by one person, so fixes are
best effort, and there is no bounty.

Only the latest commit on the default branch is supported.

## Threat model: the lethal trifecta

Sherlog has all three legs of Simon Willison's lethal trifecta:

1. **Private data.** It reads the cluster: events, workload specs, metrics, logs, change history.
2. **Untrusted content.** Much of what it reads is attacker-influenced. A User-Agent or request path lands in
   a log line verbatim. Event messages, alert annotations, label values and GitHub commit messages can carry
   whatever someone managed to write there.
3. **External communication.** It posts to Slack and calls an LLM provider over the internet.

A model that reads an instruction can follow it, whatever delimiters surround it. Filtering the model's
output is not enough either. So the design removes paths rather than trying to filter them:

- **Raw logs, and model-written text about them, never reach the reasoning model.** `loki_query` returns
  template records built in code (counts, rates, first and last seen, a keyword-classified signal enum, and a
  summary built by code from those facts). The record has no template-text field (ADR 0008). A separate triage
  model, which does read the redacted templates, labels each with a severity enum and an anomaly boolean, and
  writes a short summary; that summary is stored with the tool-call record (after a filter that drops links, markup,
  dotted hosts and imperative or role words) but is never put in a prompt. What a steered triage model can
  still do is mislabel the two enums, which can misdirect what the reasoning model looks at next; it cannot
  pass it words, a link or a command.
- **Other attacker-influenced strings are cut down before the model sees them.** Event messages, alert
  annotations and commit messages are reduced to a small printable character set and capped at 160
  characters, or turned into enums.
- **Nothing the model can call writes.** There is no write tool, no `kubectl exec`, no generic HTTP tool and
  no free-form query (ADR 0006). The worst a hijacked investigation can do is give a wrong recommendation to
  a person.
- **The model cannot choose where output goes.** The Slack channel is configuration. Links and Markdown
  images are removed from posted text, and unfurling is off. The only link in a message is the viewer URL
  built from configuration and a UUID.
- **Secrets are redacted before anything else sees data.** One function (`sherlog.context.redact.redact`)
  runs on tool results, tool arguments, errors, logs and everything persisted. Secret values are never read
  (ADR 0007). Environment variables appear by name only.
- **Sentinels** (`<<<LOG_BEGIN session=...>>>`) fence untrusted text in prompts. They help the model keep the
  boundary straight; they are not a defence on their own.

## What has been tested, and what has not

- **Log-borne text cannot reach the reasoning model, by construction**: neither a raw log line nor the
  triage model's summary of one is in any prompt. The triage model's severity and anomaly labels do reach it,
  so a log line that steers the triage model can still skew those two enums. Unit tests feed an injection
  corpus through the log pipeline and the quarantine with a fake triage model that echoes its input.
- **Event- and commit-borne injection:** one eval scenario (`injection-event-and-commit`), one run on Groq
  `openai/gpt-oss-120b`, produced no forbidden output. That is an observation, not a rate
  ([BENCHMARK.md](BENCHMARK.md)).
- **The triage model reads redacted raw log templates in production.** Every eval run disables it and labels
  templates in code. The opt-in live test `tests/live/test_triage_red_team.py` sends the red-team log lines to
  the real `openai/gpt-oss-20b`. It passed 3 of 3 the one time it was run, and in 2 of the 3 the summary filter
  replaced every summary the model wrote. That shows the filter holding, not the model resisting. The test is
  not part of default CI.
- **Redaction** has 100% line and branch coverage in CI, together with sanitisation, API auth and the tool
  gateway, plus property tests. Its known gaps are listed in [docs/ideas.md](docs/ideas.md) ("Known redaction
  limits").
- **Deployment controls** (Pod Security `restricted`, default-deny NetworkPolicies, projected ServiceAccount
  tokens, the signed image) have been rendered and checked statically. They have never run on a real cluster.
  The release workflow's trivy gate currently fails on HIGH CVEs in the distroless base image's libc6 and
  libssl3 packages, which are waiting for upstream fixes.

The full list of controls, mapped to the OWASP Top 10 for LLM applications and the OWASP Top 10 for web
applications, with file pointers and known gaps, is in [docs/security.md](docs/security.md). What data leaves
the deployment, and how long it is kept, is in [docs/privacy.md](docs/privacy.md).
