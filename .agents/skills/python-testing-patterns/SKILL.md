---
name: python-testing-patterns
description: Implement comprehensive, strictly typed Python tests with pytest, fixtures, mocking, and BDD-style Given-When-Then naming aligned with AGENTS.md. Use when writing unit or integration tests, setting up test fixtures, or debugging failing tests.
---

# Python Testing Patterns

Comprehensive guide to implementing robust testing strategies in Python using `pytest`, fixtures, `responses`, `unittest.mock` / `pytest-mock`, parameterization, and BDD-style naming aligned with `AGENTS.md`.

> **Precedence**: Always follow `AGENTS.md` §4 as the authoritative testing contract. Where generic examples in `resources/implementation-playbook.md` differ, `AGENTS.md` wins.

## Use this skill when

- Writing unit tests in `tests/unit/` or integration tests in `tests/integration/`
- Designing `pytest` fixtures, parameterization, or isolated HTTP/collaborator mocks
- Implementing test-driven development (TDD) or adding regression tests for bug fixes
- Debugging failing tests or improving behavioral coverage

## Do not use this skill when

- The task is unrelated to Python testing patterns
- You are asked to unit-test pure dataclasses/DTOs without custom logic (excluded by `AGENTS.md` §4)

## Instructions

1. **Follow BDD Given-When-Then naming**: Name every test function/method strictly as `test_given_<precondition>_when_<action>_then_<outcome>`.
2. **Place tests in the right suite**:
   - `tests/unit/`: Fast, deterministic, completely offline tests with all I/O and external dependencies mocked or injected.
   - `tests/integration/`: Multi-stage end-to-end orchestration tests using controlled fixtures.
3. **Mirror implementation structure with test classes**: Split unit tests by class (`class Test<ClassName>:`) whenever testing class-based implementations, following the same structure as the implementation (one test class per behavioral class; keep standalone module-level functions for function-only modules or group related helpers cleanly).
4. **Test exclusively through public APIs**: Never invoke or inspect private methods (`_method`). Skip unit tests for pure dataclasses/DTOs unless they contain custom validation, state transitions, or computed `@property` logic.
5. **Cover all 4 mandatory behavioral scenarios** for every behavioral class:
   - Successful collaboration (valid input + valid dependency outputs)
   - Internal behavior & state mutations
   - Dependency failure handling (timeouts, HTTP 4xx/5xx, raised exceptions)
   - Invalid input handling (`ValueError`, `TypeError`, empty/missing inputs)
6. **Assert returned data structures thoroughly**: Validate all relevant attribute values of returned objects rather than stopping at a single assertion.
7. **Keep tests strictly typed (`mypy --strict`)**: Annotate every test function with `-> None` and type helper/stub classes and fixtures cleanly.
8. **Use the repo's mocking tools**: Prefer `responses` for HTTP mocking and `unittest.mock` / `pytest-mock` or lightweight contract stubs for injected collaborators.
9. **Open detailed examples when needed**: Refer to `resources/implementation-playbook.md` for `pytest` patterns (fixtures, parameterization, `monkeypatch`, `tmp_path`, HTTP mocking, markers).

## Resources

- `resources/implementation-playbook.md` for detailed `pytest` patterns and code examples.
