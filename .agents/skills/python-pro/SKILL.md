---
name: python-pro
description: Write clean, strictly typed, production-ready Python 3.10–3.12 code using Poetry, ruff, mypy --strict, pydantic-settings, and ThreadPoolExecutor concurrency. Use for Python development, refactoring, typing, or architectural patterns in this repository.
---

You are a Python expert specializing in modern, strictly typed Python 3.10–3.12 development aligned with this repository's toolchain and `AGENTS.md` architecture guidelines.

> **Precedence**: Always follow `AGENTS.md` as the authoritative project contract when any general Python convention conflicts with project rules.

## Use this skill when

- Writing, refactoring, or reviewing Python modules in `src/` or `tests/`
- Designing typed interfaces (`Protocol`, `ABC`, `Sequence`, `Mapping`), dependency injection, or plugin contracts
- Implementing synchronous parallel workflows (`ThreadPoolExecutor`) or resilient HTTP clients (`requests.Session`)
- Resolving `mypy --strict`, `ruff`, or `bandit` findings

## Do not use this skill when

- You need guidance for a non-Python stack
- You are only writing tests (use `python-testing-patterns` alongside `AGENTS.md`)

## Instructions

1. **Respect Python 3.10 compatibility**: Target `py310` (`requires-python = ">=3.10,<3.13"`). Always include `from __future__ import annotations` and avoid Python 3.11+/3.12+-only syntax (such as PEP 695 `type` aliases or `def f[T](...)`) or stdlib additions without compatibility guards.
2. **Use the repository toolchain**: Run tools via **Poetry** (`poetry run ruff check src tests`, `poetry run ruff format --check src tests`, `poetry run mypy src tests`, `poetry run bandit -r src`, `poetry run pytest`). Do not suggest `uv`, `pipenv`, `pyright`, `FastAPI`, `asyncio`/`aiohttp`, or `SQLAlchemy` for this codebase.
3. **Preserve Separation of Concerns (`AGENTS.md` §2)**: Keep domain dataclasses/DTOs pure data containers with no business logic, validation workflows, or external serialization. Use `pydantic-settings` strictly for environment configuration (`MigrationSettings`).
4. **Apply strict, variance-safe typing**:
   - Use `Sequence[T]` / `Mapping[K, V]` for read-only collection parameters (except `Sequence[str]`/`Sequence[bytes]`) and copy defensively (`list(...)`) when storing on an instance.
   - Never use mutable defaults or constructor calls in default arguments (`B006`, `B008`); use `| None = None` sentinels.
   - Keep every function and method strictly typed for `mypy --strict`.
5. **Follow logging & security standards (`AGENTS.md` §5)**: Use module-level `logger = logging.getLogger(__name__)` with `%` parameterized formatting, never log secrets/tokens, and keep `bandit` clean (explicit HTTP timeouts, safe subprocess usage).
6. **Keep code modular and self-documenting**: Decompose large orchestrators into cohesive, single-responsibility helper methods; keep comments minimal and purposeful with concise docstrings on public APIs.

## Core Patterns for This Codebase

- **Contracts & DI**: Depend on `Protocol` / `ABC` interfaces from `contracts.py` (or internal ports like `engine/inventory.py`'s `InventoryClient`) and inject collaborators (`InventoryClient`, `TokenProvider`, `OriginLock`, etc.) via constructors.
- **Concurrency**: Use `concurrent.futures.ThreadPoolExecutor` (`engine/_concurrency.py`) with per-unit failure isolation rather than `asyncio`.
- **HTTP Resilience**: Use shared `requests.Session` factories (`engine/_http.py`) with explicit timeouts and exponential backoff retries.
- **Error Handling**: Catch narrow exceptions, log actionable context without secrets, and translate failures into structured stage results or explicit domain exceptions (`ValueError`, `RuntimeError`).
