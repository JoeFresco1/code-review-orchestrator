# AGENTS.md — `code-review-engine` Engineering Rules

Read [the architecture](../architecture/code-review-engine.md) and [review contracts](../contracts/review-contracts.md) before writing or modifying code.

## 1. Architectural Non-Negotiables
- **Strictly Read-Only Engine:** The Code Review engine MUST NEVER write, patch, format, or delete repository files, nor create or switch git branches. All code mutations belong exclusively to Spec-to-Build or human developers.
- **Pure TypeScript Control Plane:** Slicing, deterministic tool execution, surface manifest generation, parallel worker scheduling, timeouts, retries, and schema validation MUST be deterministic TypeScript code.
- **No Unbounded 16-Agent Fan-Out:** Never invoke all specialist lenses blindly on every review. Always route through the `SurfaceManifest` and Triage Router first.
- **Never Offload Deterministic Checks to LLMs:** Formatting, lint rules, type errors, hardcoded regex secrets, and basic SAST patterns must come from deterministic CLI tools, not LLM speculation.
- **No Style Nits by Default:** Unless explicitly enabled in run config, style/formatting preferences must never be emitted as `ship_blocker` or `follow_up` findings.

## 2. Anti-Noise & Trust Rules (Disprover & Specialists)
- **Normalize Empty Findings:** Every Specialist Lens prompt must explicitly state that returning `NO_MATERIAL_FINDINGS` is a successful, expected outcome. Penalize speculative "what-if" findings that lack a concrete trigger path.
- **Mandatory File & Line Grounding:** Every `CandidateFinding` must cite exact existing file paths and line ranges. Findings referencing non-existent files or lines are automatically rejected in code before reaching the Disprover.
- **Adversarial Disprover Independence:** The Disprover must run in a fresh context window with read-only repo tools and an explicit mandate to *falsify* the candidate finding (checking upstream callers, middleware, validation layers, and test coverage).
- **Anti-Cheating Audit in Lens 6:** Lens 6 (Verification & Maintainability) must explicitly flag weakened assertions, deleted tests, `.skip` additions, or broad `@ts-ignore` / `any` casts introduced in diffs.

## 3. Tradeoff Arbitration Rules
- **Respect Project Maturity Tier:** The Arbitrator must calibrate severity using the configured `criticalityTier` (`prototype` | `standard` | `mission_critical`) and repo `AGENTS.md`:
  - `prototype`: Block only on broken core logic, data corruption, or exposed secrets/auth bypasses.
  - `standard`: Block on logic bugs, security flaws, broken migrations, missing failure handling on critical I/O, and weakened tests.
  - `mission_critical`: Enforce full operational readiness (zero-downtime migration safety, rollout flags, observability, resilience) as blockers when applicable.
- **Single Coherent Voice:** When two lenses propose conflicting changes on the same code region, the Arbitrator must merge or choose one recommendation and explain the tradeoff.

## 4. Coding & Testing Standards
- Validate all LLM outputs with strict Zod schemas; retry malformed JSON at most once before failing the worker cleanly.
- Enforce wall-clock timeouts and max tool-call budgets on every Specialist and Disprover agent so an investigative loop cannot hang.
- Write unit tests with mocked repo fixtures covering: Surface Manifest routing, Disprover false-positive rejection, Arbitrator conflict resolution, and `review-report.json` schema compliance.
