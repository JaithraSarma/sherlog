# One image for every entrypoint: `sherlog <api|worker|migrate|maintain|mcp>`, and `sherlog-eval` via
# `--entrypoint /app/.venv/bin/sherlog-eval`. Why distroless cc + uv's standalone Python: docs/adr/0012.
# Base images are pinned by tag and digest; dependabot (docker ecosystem) proposes digest bumps.

FROM ghcr.io/astral-sh/uv:0.11.26@sha256:3d868e555f8f1dbc324afa005066cd11e1053fc4743b9808ca8025283e65efa5 AS uv

# bookworm = Debian 12, the same glibc the distroless cc-debian12 runtime ships, so the interpreter and the
# manylinux wheels built against it load unchanged in the final stage.
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS build
COPY --from=uv /uv /usr/local/bin/uv
# The interpreter lives at the same path in both stages: the venv's `python` is a symlink into it.
ENV UV_PYTHON_INSTALL_DIR=/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv
RUN uv python install 3.12
WORKDIR /src
# Dependencies first, so a source-only change reuses this layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --python 3.12
COPY README.md LICENSE ./
COPY src ./src
COPY evals/runner ./evals/runner
# --no-editable installs sherlog and sherlog_evals into site-packages, so /src is not needed at runtime.
RUN uv sync --frozen --no-dev --no-editable --python 3.12
# psycopg[binary] bundles libpq but, as manylinux allows, expects the system libz, which distroless cc lacks.
# Staged under an arch-independent path; /usr/lib is on the loader's default search path. Its dpkg record goes
# where distroless keeps one per package, so trivy and syft still see (and scan) zlib1g.
# Upgraded first: the pinned slim digest can trail Debian's security fixes for zlib.
RUN apt-get update && apt-get install -y --no-install-recommends --only-upgrade zlib1g \
    && mkdir -p /out/usr/lib /out/var/lib/dpkg/status.d \
    && cp -L "/lib/$(uname -m)-linux-gnu/libz.so.1" /out/usr/lib/libz.so.1 \
    && dpkg -s zlib1g > /out/var/lib/dpkg/status.d/zlib1g

FROM gcr.io/distroless/cc-debian12:nonroot@sha256:9dac0a79194e45a7da0158a9c6da57b217585af0786db3845d1f0ec1a0dd182f
COPY --from=build /out/ /
COPY --from=build /python /python
COPY --from=build /app/.venv /app/.venv
# sherlog-eval resolves evals/scenarios relative to the working directory; its default output directory is
# not writable on a read-only root FS, so pass `--out /tmp/...` there.
COPY evals/scenarios /app/evals/scenarios
WORKDIR /app
# Bytecode was compiled at build time; nothing may write next to the code on a read-only root FS.
ENV PATH=/app/.venv/bin:/usr/bin:/bin \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# 65532 = distroless `nonroot`, numeric so runAsNonRoot can verify it without reading /etc/passwd.
USER 65532:65532
ENTRYPOINT ["/app/.venv/bin/sherlog"]
