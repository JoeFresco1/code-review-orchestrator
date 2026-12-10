# Code Review Orchestrator

A read-only, evidence-verified code review engine for branch diffs and cold full-repository audits. The design uses risk-gated specialist lenses, an adversarial disprover, and a single arbitration step to produce typed JSON and Markdown reports.

## Project documents

- [Architecture and phased implementation](docs/architecture/code-review-engine.md)
- [Review schemas and role contracts](docs/contracts/review-contracts.md)
- [Engineering guardrails](docs/engineering/guardrails.md)
- [Spec Kit constitution](.specify/memory/constitution.md)

The implementation language is Python.

## Development setup

- Spec Kit is initialized for Codex. Start feature work with `/speckit-specify`, then `/speckit-plan`, `/speckit-tasks`, and `/speckit-implement`.
- CodeGraph is initialized locally. Run `codegraph status` to check its index; run `codegraph init --yes` after cloning if needed.
- Project skills live in `.agents/skills/`, including Spec Kit, Ponytail, and Context Handoff.

## Scope

The review engine is strictly read-only. Any code fixes belong to the external Spec-to-Build workflow or a human developer. Implementation is in progress: the repository contains contract schemas and deterministic lens routing. The complete review pipeline is not yet available.
