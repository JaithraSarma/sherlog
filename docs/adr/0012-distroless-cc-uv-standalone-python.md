# 0012 — Distroless cc + uv's standalone Python for the one image

**Context.** One image runs every entrypoint (`sherlog api|worker|migrate|maintain|mcp`, `sherlog-eval`) on a
2-OCPU arm64 VM and in CI on amd64. It must run as non-root with a read-only root filesystem and no shell, and
trivy must find nothing HIGH or CRITICAL in it. `python:3.12-slim` carries a shell, apt and a full Debian
userland, all of which are attack surface and CVE noise; `gcr.io/distroless/python3-debian12` pins Debian's
Python 3.11, not the 3.12 the project targets. **Decision.** The build stage (Debian 12 slim, the same glibc as
the runtime) installs uv's standalone CPython 3.12 under `/python` and runs `uv sync --frozen --no-dev
--no-editable` into `/app/.venv` with bytecode compiled; the final stage is `gcr.io/distroless/cc-debian12:nonroot`
(glibc, libgcc, libstdc++, CA certificates, nothing else) with the interpreter and the venv copied to the same
paths, `USER 65532` and `ENTRYPOINT ["/app/.venv/bin/sherlog"]`. Every base image is pinned by tag and digest.

**Consequences.** No shell, package manager or Debian Python in the runtime image; `kubectl exec` into it gets
nothing to run, and debugging uses an ephemeral debug container instead. The interpreter version comes from the
pinned uv release, so bumping Python means bumping uv. `psycopg[binary]` expects the system `libz.so.1`, which
distroless cc lacks, so the build copies Debian 12's `zlib1g` library and its dpkg record into the image (trivy
and syft still see the package). Nothing writes next to the code: bytecode is precompiled and
`PYTHONDONTWRITEBYTECODE=1`; the only writable path a pod gets is a `/tmp` emptyDir. `sherlog-eval` in the image
reads `evals/scenarios` (copied in) and must be given `--out` under `/tmp`.
