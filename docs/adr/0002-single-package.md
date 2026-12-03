# 0002 — Single package, one image, multiple entrypoints

**Context.** The original blueprint sketched top-level `core/`, `api/`, `integrations/` and `evals/runner/`
directories. Those are one program with one dependency set: the API, worker, maintenance jobs, MCP server and eval
runner all share the same config, vocabulary, tool gateway and recorder. Splitting them into separately installable
trees would mean path hacks or several `pyproject.toml` files with nothing gained for a small project.

**Decision.** One Python package, `src/sherlog` (src layout, so tests run against the installed package rather than
the working directory), built into one container image. Behaviour is selected by entrypoint:
`sherlog <api|worker|migrate|maintain|mcp>` and `sherlog-eval`. The Next.js viewer is the only separate build.

**Consequences.** One lockfile, one image to scan and pin, and every process sees identical code. The image carries
code a given process never uses, which is acceptable at this size. Internal boundaries are kept by module layout and
review rather than packaging.

**Amendment (Task 4).** The eval runner lives in `evals/runner/sherlog_evals/`, outside `src/`. `uv_build` takes a
single module root, so the build backend is hatchling, whose wheel target lists both packages
(`src/sherlog`, `evals/runner/sherlog_evals`): still one `pyproject.toml`, one lockfile and one wheel. The wheel
does not contain `evals/scenarios/`; `sherlog-eval` reads scenarios from a path relative to the working
directory (default `evals/scenarios`), so the image build must copy that directory and run evals from the
directory holding it.
