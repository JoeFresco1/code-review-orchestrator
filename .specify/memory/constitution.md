# Code Review Engine Constitution

## Core Principles

1. **Read-only review.** The engine analyzes repositories and emits reports. It never edits reviewed files, creates branches, or runs a repair loop.
2. **Evidence before findings.** Every finding must cite an existing path and line range, describe a concrete trigger path, and survive independent adversarial verification.
3. **Risk-gated investigation.** Deterministic surface profiling and triage select relevant review lenses. Do not launch all lenses by default.
4. **Deterministic checks stay deterministic.** Formatting, lint, type, secret, and basic static analysis results come from tools, not model speculation.
5. **One coherent report.** Deduplicate findings, resolve conflicts, and validate all model output against strict schemas before emitting the report.
6. **Bounded work.** Apply explicit timeouts and tool-call budgets to investigative workers; malformed output may be retried at most once.
7. **No style noise by default.** Style preferences are not actionable findings unless the run configuration explicitly enables them.

## Review quality

- `NO_MATERIAL_FINDINGS` is a successful expected result.
- Validate findings against callers, guards, middleware, and relevant tests.
- Calibrate severity to the configured repository maturity tier.
- Keep review output compatible with the documented `ReviewReport` contract.

## Development workflow

- Use Spec Kit to specify and plan implementation features before coding.
- Keep slicing, routing, scheduling, validation, and deterministic tool execution in the TypeScript control plane as defined in the architecture.
- Add focused tests for routing, false-positive rejection, arbitration, and report schema compliance as those components are implemented.
- Update the architecture, contracts, and this constitution when an approved design decision changes them.

## Governance

These principles derive from the supplied architecture, contracts, and guardrails in `docs/`. Amendments must retain the read-only review boundary and evidence-verification requirements unless the product owner explicitly revises them.
