# Repository guidance

Read [the architecture](docs/architecture/code-review-engine.md), [review contracts](docs/contracts/review-contracts.md), and [engineering guardrails](docs/engineering/guardrails.md) before implementation.

## CodeGraph

When `.codegraph/` exists, use CodeGraph before grep/find or reading files to understand or locate code. Prefer the `codegraph_explore` MCP tool when available; otherwise run `codegraph explore "<question or symbols>"`. Do not initialize or re-index CodeGraph unless the repository owner asks.

## Core constraints

- The engine is read-only: it must not modify reviewed repositories or create/switch their branches.
- Route specialist work through deterministic surface profiling and triage; never blindly fan out every lens.
- Deterministic checks must come from deterministic tools, not LLM guesses.
- Ground findings in exact existing paths, line ranges, evidence, and a concrete failure scenario.
- Allow a clean specialist result (`NO_MATERIAL_FINDINGS`) and reject speculative findings.
- Keep outputs schema-validated and preserve the report contract for downstream consumers.
- Use Spec Kit for feature work; do not create implementation plans/specifications from the architecture alone without a defined feature scope.
