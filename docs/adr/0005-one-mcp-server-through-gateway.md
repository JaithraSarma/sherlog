# 0005 — One MCP server, all calls through ToolGateway

**Context.** The blueprint (§3) describes the tools as MCP servers, each a separate module with its own schema,
permissions and tests. Run literally, that means one MCP process per tool, each needing its own copy of the
allowlist, secret redaction, response truncation and call recording. Those controls are the security and eval
boundary (§16, §18): if an MCP client could reach a tool by a path that skips them, an unredacted secret or an
unrecorded call is one misconfiguration away. The agent, the LLM-free baseline and the deterministic first sweep
call the same tools in-process and need exactly the same controls.

**Decision.** One MCP server (`sherlog.tools.mcp_server`, stdio, official `mcp` SDK, low-level `Server` API) exposes
the whole registry, and its `tools/call` handler is a thin adapter over `ToolGateway.call`, the same method the agent,
baseline and sweep use. The gateway applies allowlist, pydantic validation, redaction of args/responses/errors,
caching, live-or-cassette dispatch, truncation, digests and recording, in that order. Tool failures, including
invalid arguments and unknown tool names, come back as `isError: true` results rather than JSON-RPC errors (§26).
Tools stay separate modules with their own argument models, digests and tests, listed explicitly in
`build_registry`. The pinned spec revision is `MCP_SPEC_REVISION = "2025-11-25"`; a snapshot of `tools/list`
(`tests/snapshots/tools_list.json`) makes any schema or description change a reviewed diff.

**Consequences.** There is one place to audit and one 100%-branch-covered module (`tools/gateway.py`) guarding every
call, and the MCP surface cannot drift from what the agent sees. The cost is that tools cannot be deployed or
versioned independently, which a single-image project (ADR 0002) does not need. The gateway's own pydantic validation
replaces the SDK's JSON Schema input validation, so the published schema and the enforced one come from the same
model. Until the Postgres recorder lands (Task 5), the MCP server keeps only its newest 1,000 calls in memory.
With SDK 2.3.0 the server also negotiates the stateless 2026-07-28 revision for clients that ask for it; the
pinned revision is what the contract tests exercise. Wiring `serve()`/`main()` into `sherlog mcp` lands with the CLI
in Task 5.
