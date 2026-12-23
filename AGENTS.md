# Agent Development & Architecture Guidelines

This document outlines key architectural principles, runtime constraints, and testing conventions to adhere to across the codebase. These guidelines apply universally to any module and file.

> **Precedence & Skill Coordination**: `AGENTS.md` is the authoritative project contract. Whenever a skill (`python-pro`, `python-testing-patterns`, or any other) conflicts with this document, **`AGENTS.md` takes precedence**. Use `python-pro` for Python typing/design idioms and `python-testing-patterns` for `pytest` mechanics, always constrained by the rules below.

---

## Coding Guidelines

### 1. Project Structure & Runtime Constraints

The package lives under `src/gh_migration_tool/` and follows a modular, dependency-injected 7-stage wave orchestration architecture:

- `contracts.py`: Pure domain DTOs/dataclasses (`MigrationUnit`, `WaveContext`, `CheckResult`, `WaveReport`, etc.) and pluggable ABC/Protocol interfaces (`PreCheck`, `GitHubSetup`, `Migrator`, `PipelineMigrator`, `PostCheck`, `OriginLock`, `TokenProvider`).
- `runner.py`: Per-unit `UnitRunner` (pure migration workflow + rollbacks) and `MigrationTool` (loads wave, executes `UnitRunner` in parallel via `ThreadPoolExecutor`, aggregates `WaveReport`).
- `engine/`: Core pipeline stages and internal helpers (`loader.py`, `prepare.py`, `git_sync.py`, `inventory.py` including `InventoryClient`, `report.py`, `_concurrency.py`, `_http.py`).
- `origins/`: Source-platform adapters (e.g., `jenkins/checks.py`, `bitbucket_cloud/lock.py`).
- `destinations/`: Destination-platform adapters (e.g., `github/auth.py`, `github/setup.py`, `github/checks.py`).
- `settings.py`: Environment-driven `MigrationSettings` (`pydantic-settings`).
- `cli.py`: CLI entrypoint (`gh-migration-tool`) wiring dependencies into `MigrationTool`.

**Runtime & Toolchain Constraints:**

- **Python Compatibility**: `>=3.10,<3.13` with `py310` target (`from __future__ import annotations`). Do not introduce Python 3.11+ or 3.12+-only syntax or stdlib APIs.
- **Dependency & Execution Manager**: **Poetry** (`poetry run ...`, `pyproject.toml`, `poetry.lock`).
- **Concurrency & HTTP**: Synchronous execution using `ThreadPoolExecutor` (`engine/_concurrency.py`) and `requests.Session` with explicit timeouts/retries (`engine/_http.py`). Do not introduce `asyncio` or async HTTP clients.
- **Quality Gates**: `ruff check`, `ruff format --check`, `mypy` (`strict = true` on both `src` and `tests`), `bandit -r src`, and `pytest` (`tests/unit`, `tests/integration`).

### 2. Data Classes & Separation of Concerns

- **Pure Data Containers**: Domain dataclasses, models, and DTOs (e.g., in `contracts.py`) represent state and hold data only. They must not contain business rules, validation workflows, or external serialization logic. Use `pydantic-settings` strictly for environment/config models (`MigrationSettings`).
- **Service/Client Encapsulation**: Any formatting, parsing, padding, or protocol-specific serialization rules for external systems belong inside the responsible client/service (as private helper methods) or within dedicated converter components, never inside the data models.
- **Read-Only Collection Parameters**: Prefer read-only abstractions (`Sequence[T]`, `Mapping[K, V]`) for public function/constructor parameters that are not mutated by the callee (except `Sequence[str]`/`Sequence[bytes]`), and defensively copy into internal collections when stored on an instance.

### 3. Code Comments & Documentation

- **Minimal & Purposeful Comments**: Code comments should only be added in public methods or complex logic that is not immediately clear from reading the code.
- **Self-Documenting Code**: Avoid redundant comments that merely restate what readable code is doing.
- **Public API Documentation**: Use clear, concise docstrings on public classes, methods, and functions to describe parameters, return types, and exceptions.

### 4. Testing Principles

Test assertions must make a best effort to validate returned data structures. When a method or function returns a data structure, assert against all relevant attribute values:

```python
result = function_being_tested()

assert result.name == "Expected name"
assert result.status == 400
```

All test functions and helpers must include type annotations (e.g., `-> None`) so `mypy --strict` passes on `tests/`.

#### Unit Tests (`tests/unit/`)

- **Scope & Isolation**: Unit tests must execute fast, deterministically, and offline without accessing external systems, APIs, or databases. All external dependencies and I/O collaborators must be mocked or injected (using `responses` for HTTP and `unittest.mock` / `pytest-mock` for collaborators).
- **Mandatory Behavior Coverage (Exclude Pure Dataclasses)**: Every class that encapsulates behavior, business logic, workflows, or transformations must be covered by unit tests. Pure dataclasses, models, and DTOs that serve strictly as data containers without business logic must not be unit tested; test data structures only if they encapsulate custom validation, state transitions, or computed properties (`@property` with logic).
- **Test Exclusively via Public Methods**: Tests must only exercise behaviors through public methods and public APIs. Never test, invoke, or inspect private methods (`_method`) in unit tests.
- **Required Test Scenarios**: A comprehensive unit test suite for any behavioral class must systematically cover:
  1. *Successful Collaboration (Valid Input & Valid Dependency Output)*: Valid input is given, external dependencies/collaborators return valid outputs, and the method orchestrates and returns the expected results.
  2. *Internal Behavior & State (Valid Input)*: Valid input is given, validating internal business logic, data transformations, calculations, and expected state mutations.
  3. *Dependency Failure Handling (Valid Input & Failing Dependencies)*: Valid input is given, but external dependencies or collaborators reply with errors or raise exceptions (e.g., network timeouts, HTTP 4xx/5xx responses), validating proper error translation, logging, resilience, or exception propagation.
  4. *Invalid Input Handling (Negative Scenarios)*: Invalid, missing, null, empty, or malformed inputs are given, validating that proper validation errors or domain exceptions (`ValueError`, `TypeError`) are raised.
- **Scenario Naming ("Given..When..Then" Pattern)**: Test function and method names must strictly follow the `test_given_<precondition>_when_<action>_then_<outcome>` pattern to clearly document test intent and expected behavior.
  - *Examples*:
    - `test_given_mixed_stage_failures_when_running_wave_then_assigns_exact_terminal_statuses`
    - `test_given_none_inventory_client_when_initializing_wave_runner_then_raises_value_error`
    - `test_given_transient_503_when_verifying_repo_exists_then_retries_and_passes`
    - `test_given_invalid_destination_url_when_parsing_owner_repo_then_raises_value_error`
    - `test_given_inventory_update_failure_after_lock_when_running_wave_then_rolls_back_only_newly_locked_units`

#### Integration Tests (`tests/integration/`)

- Exercise multi-stage end-to-end orchestration (e.g., YAML manifest loading through `MigrationTool` execution) with controlled local fixtures or mocked external boundaries.

### 5. Logging Guidelines & Standards

- **Default Level**: The application-wide default logging level is `INFO`. Operational execution should provide meaningful progress and lifecycle visibility out-of-the-box without inundating stdout/stderr.
- **Logger Initialization**: Always declare a module-level logger via standard library:
  ```python
  import logging

  logger = logging.getLogger(__name__)
  ```
- **Level Standards & Criteria**:
  - `DEBUG`: Fine-grained operational tracing and diagnostics intended for debugging and troubleshooting.
    - *When to use*: Detailed per-unit diff breakdowns, skipped malformed manifest entries (with index and reason), retry/backoff details, raw response status codes, and parsed entity keys.
  - `INFO`: Coarse-grained operational milestones and lifecycle progress markers (default visibility).
    - *When to use*: Wave start/completion, high-level summary metrics (e.g., `"Starting Migration Wave with %d units"`), stage transitions, and rollback triggers.
  - `ERROR`: Unrecoverable errors, unexpected operational failures, network drops, or corrupt configuration states.
    - *When to use*: Unhandled exceptions, failed non-retriable API executions, authentication failures, missing/corrupted credential files, or rollback failures.
- **Rules of Conduct**:
  - **Zero Secret Leakage**: Never log credentials, bearer tokens, passwords, API keys, or private authorization headers.
  - **Parameterized Formatting**: Use parameterized format arguments (`logger.info("Processed %d items", count)`) rather than f-strings to avoid unnecessary string interpolation overhead when log levels are inactive.
  - **Domain Separation**: Do not pollute pure dataclasses or abstract structural protocols with logging statements. Logging belongs within service orchestrators, stage processors, transport adapters, and CLI dispatchers.

### 6. Continuous Integration

- **Code Commits**: Use Conventional Commits patterns whenever code needs to be committed into working branches.
- **Commit Frequency**: Commit code after completing a logical sequence of changes (e.g., implementing a test scenario, finishing a documentation section, completing a workflow step). DO NOT commit unstable code with failing tests or broken builds.
- **Branch Naming Conventions**: Use conventional branch patterns to name feature branches (e.g., `feat/...`, `fix/...`, `refactor/...`). Code changes must never be implemented directly on `main`.
- **Completion Criteria**: When implementing a feature, bug fix, or any code changes during agentic loops, work is complete ONLY when:
  - All plan tasks are completed and no further code changes remain.
  - All tests are passing (`tests/unit` and `tests/integration`).
  - A Pull Request is open.
  - All quality gates are passing (`ruff`, `mypy`, `bandit`, `pytest`, CI checks).
  - No merge conflicts remain.
  - Current branch is up to date with `main`.

---
