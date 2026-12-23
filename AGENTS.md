# AGENTS.md

Working guidance for this repo. Terse on purpose.

## Never

- Never write to git or gh. Reading is fine; writing is not. No commits, branches, replies, pull requests, tags, or pushes under any circumstances. The only exception is a write the current task explicitly asks for.
- Never revert, reformat, or "fix" the user's edits without asking. If their code looks wrong, say so and let them decide.

## Tool & API design

- Keep tool schemas minimal: expose only what the caller needs to invoke the tool. Encoding/format/quality knobs are human-configurable (module constants, env-tunable), never tool parameters.
- Put descriptions and validation on flat params via `Annotated[T, Field(...)]`. Field supplies the schema description and ge/le bounds. No giant docstring Args blocks. Avoid top-level pydantic-model bodies where FastAPI noramlly flattens `body: Annotated[Struct, Body()]`; MCP does not flatten so the entire schema will be under `body: {}`.
- Validate at the boundary with pydantic types (e.g. `AnyHttpUrl`) so bad input fails before the body runs.
- Guard remote input: reject non-http(s) schemes and private/reserved/link-local addresses by default, re-check every redirect hop, gate behind an env var to allow private.

## Types

- Prefer static types over `getattr`. If a library lacks a common ABC, define a `runtime_checkable` Protocol instead of getattr or a concrete-class union.
- Mark module-level constants `Final[T]`.
- PEP 695 type parameters (`def f[T](...)`) only; never `typing.TypeVar` on 3.15.
- Read config consistently: one knob read lazily at call time while its siblings read at import is a smell. Use import-time unless there is a real reason.

## Comments & docs

- Comments carry non-obvious *why*, not narration. No explaining general knowledge, no restating the line, no self-talk.
- Docstrings: one functional line for what it does; expand only when behavior is genuinely non-obvious. Tool docstrings land in the schema; keep them plain and short.
- If a comment exists to justify a choice you made, it is probably too long.
- f-strings are not docstrings: they are expressions, so `__doc__` stays None and tool descriptions come out empty. Pass interpolated text via the decorator's `description=` instead.
- ASCII only in docs and comments: no em dashes, curly quotes, ellipses, or accented letters.

## General

- Do not inherit structure from a reference implementation without checking it still applies. (An alpha check survived from a JPEG/PNG split that meant nothing once output was WebP-only.)
- Do not over-engineer past the use case: pick the cheap option that is good enough, not the maximal one.
- Measure before claiming. Perf/size/quality tradeoffs get a real benchmark on real data, not an assertion.
- Run it before asserting it. Syntax, API behavior, and lint claims get verified by running the linter/interpreter, not by recall.
- Read the reference/existing codebase before reinventing; edge cases are usually already handled there.
- Before calling something done, lints must be run on ALL python files: `uv run ruff check src/ tests/`, `uv run ruff format --check src/ tests/`, `uv run ty check src/ tests/`
