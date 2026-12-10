# Implementation Plan: Code Review Graph Orchestrator

**Branch**: `001-code-review-orchestrator` | **Date**: 2026-12-10 | **Spec**: [spec.md](./spec.md)

**Input**: Feature specification from `/specs/001-code-review-orchestrator/spec.md`

**Planning status**: Phase 0 and Phase 1 artifacts are complete. Implementation is blocked on the owner decisions in [research.md](./research.md) §14 and the external verification gates in §15. No gate is silently resolved in this plan; where a design needs a working assumption, it is labelled **provisional**.

## Coordinator review

Planning artifacts are working design inputs. The interpretations in [planning-review.md](./planning-review.md) and the task list govern routine choices; research entries marked provisional or requiring an owner are not automatic approval gates. Genuine conflicts and release evidence must remain visible and must not be claimed resolved without proof.

## Summary

Build a strictly read-only Python CLI/library that reviews a branch diff (`base..head`) or a whole repository and emits exactly two artifacts: a schema-valid `review-report.json` and a Markdown summary. Both modes share one pipeline: bounded slicing → deterministic surface manifest → deterministic pre-pass → risk-gated triage → parallel specialist lenses → grounding validation → independent adversarial verification → one cross-slice arbitration pass → validated report. The control plane is deterministic Python; models are used only for the five investigative/judgment roles named in the contracts. Every model call is bounded by a wall-clock deadline and a tool-call budget, and every model tool is read-only. Fixes and git mutation are outside the engine boundary.

## Technical Context

**Language/Version**: Python `>=3.12`; primary target 3.14 (host default), with 3.12 in the CI matrix. No upper bound until dependency compatibility is proven (gate G-9).

**Primary Dependencies**: `pydantic` 2.x (strict runtime schemas, JSON Schema export), `httpx` (model provider HTTP), `tree-sitter` plus per-language grammar packs (deterministic symbol/call indexing for slicing), standard-library `argparse`, `tomllib`, `subprocess`, `asyncio`. Dev/test: `pytest`, `pytest-asyncio`, `respx` (HTTP mocking), `pytest-cov`.

**Storage**: None. No database, queue, cache service, or run history. The reviewed repository is accessed read-only; tool caches and temporary files are redirected to a disposable directory outside the repository; artifacts are written only to an operator-supplied output directory outside the repository. `review-report.json` and `review-summary.md` are the only durable outputs.

**Testing**: `pytest`; unit tests for manifest/routing/grounding/budget/dedupe; contract tests for report schema and invariants; integration tests over fixture git repositories with a scripted fake model provider; opt-in live-provider smoke tests (never in the default test run); read-only mutation tests; golden-report comparisons with volatile fields normalized. CI runs the offline suite on 3.12 and 3.14 (gate G-9).

**Target Platform**: Cross-platform CLI (Linux CI is first-class; Windows and macOS are developer platforms). Read-only deterministic tools may be unavailable on platforms without an enforceable sandbox; that becomes a recorded coverage gap (spec Edge Cases), never an unsandboxed run.

**Project Type**: Single project — importable library core plus a thin CLI composition root.

**Performance Goals**: Defaults: 300 s wall clock and 40 tool calls per model worker; 60 min per run; at most 4 concurrent lenses; 25 target files, 60 context files, 512 KiB patch per slice. A 50-file / 3 000-line diff at defaults should finish within 15 min on a 4-vCPU reference runner; a cold audit is bounded by the run budget and slice limits, not by repository size. All values are configuration, not constants (spec Assumptions).

**Constraints**: Zero writes to the reviewed repository (files, index, refs, hooks, caches); no network egress except the model provider; deterministic checks only through allowlisted tools in an enforceable read-only sandbox; no style-only findings by default; malformed model output retried at most once; no partial report on failure; deterministic ordering of report entries; no persistence between runs.

**Scale/Scope**: Diff reviews up to ~500 changed files; cold audits up to ~20 000 reviewable files partitioned into bounded slices. 6 lenses, 17 fixed review dimensions, 2 modes, 3 criticality tiers. Single process per run, no server.

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Constitution requirement | Pre-design | Post-design | Evidence / note |
| :--- | :--- | :--- | :--- |
| 1. Read-only review (no edits, branches, repair loop) | PASS | PASS | §Security boundaries: port surface has no write API; git allowlist; sandboxed tools; output-path guard; pre/post hash check. Handshake re-runs are caller-driven, not repairs by the engine. |
| 2. Evidence before findings (existing path, line range, trigger path, adversarial verification) | PASS | PASS | §Architecture: grounding validator rejects before verification; FR-014 fresh-context verifier; report validator re-checks locations. |
| 3. Risk-gated investigation (no blind fan-out) | PASS | PASS | Deterministic manifest → FR-007 table; lenses cannot be dropped by a model. |
| 4. Deterministic checks stay deterministic | PASS | PASS | Pre-pass tool adapters only; model-facing prompts forbid tool-owned findings; FR-005 mapped in traceability. |
| 5. One coherent report (dedupe, conflict resolution, strict schemas) | PASS | PASS | Single arbitration pass; deterministic dedupe pre-pass; pydantic report validation with contract invariants. |
| 6. Bounded work (timeouts, tool-call budgets, one retry) | PASS | PASS | §Worker execution and defaults; budget exceeded is a named-worker failure with no report. |
| 7. No style noise by default | PASS | PASS | Style opt-in default `false`; filter applies to model and deterministic findings (provisional scope, see C-9 in research). |
| Review quality: `NO_MATERIAL_FINDINGS` is success | PASS | PASS | Empty candidate set is a valid path to `approve`. |
| Review quality: validate against callers/guards/tests | PASS | PASS | Verifier mandate; read-only tool set includes callers/tests inspection. |
| Review quality: severity calibrated to maturity tier | PASS | PASS | FR-017 bars encoded as arbitration inputs plus post-validation. |
| Review quality: report compatible with `ReviewReport` | PASS | PASS | Contract tests; field names unchanged from `docs/contracts/review-contracts.md`. |
| Workflow: Python control plane for slicing/routing/scheduling/validation/tools | PASS | PASS (with pending C-2/C-3) | All of it lives in `control/`. The contracts' LLM "Triage Router" and "Subsystem Partitioner" roles conflict with FR-025; see research C-2/C-3. Not silently resolved. |
| Workflow: focused tests for routing, false-positive rejection, arbitration, schema | PASS | PASS | §Phases and quickstart scenario map. |
| Workflow: update source docs only on approved design change | PASS | PASS | This planning task changes no source documents. Any decision that alters contract/architecture semantics is a gate. |

**Result**: no constitution violations, so Complexity Tracking stays empty. The open owner decisions are C-1–C-14; C-2, C-3, C-7, C-8, and C-14 most directly block phases or acceptance claims and must be settled before those claims are made. They are not silently resolved.

## Architecture

### Dependency direction

```text
cli (composition root)
  └── adapters            (git, filesystem repo reader, provider, sandbox, tools, artifacts)
        └── ports         (Protocols only; no I/O)
              └── control (use cases; deterministic orchestration)
                    └── domain (contract types, enums, invariants, errors)
```

Rules enforced by import-linter style tests:

- `domain` imports only the standard library and pydantic; it contains no I/O.
- `control` imports `domain` and `ports` only; it never imports an adapter.
- `adapters` implement `ports`; they may import `domain` and the standard library/external SDKs.
- `cli` is the only place that constructs adapters and wires them into control.
- `control` owns every deterministic decision required by FR-025: slicing, manifest, FR-007 routing, tool execution order, scheduling, wall-clock and tool-call budgets/timeouts, retries, grounding, dedupe, and report validation.
- `adapters` never decide review policy; they translate and enforce boundaries.

### Pipeline and dependencies

```text
validate run config ──► resolve repo (realpath, SHAs, reviewable set) ──► slice
                                                                     │
                                    ┌────────────────────────────────┘
                                    ▼
                        surface manifest (per slice)
                                    ▼
                 deterministic pre-pass (tool registry + sandbox)
                                    ▼
                  triage: mandatory FR-007 set (deterministic)
                                    ▼
                  optional model "intent add" suggestion (add-only)
                                    ▼
                  lens workers (parallel, active lenses only)
                                    ▼
                  grounding validation (path + line span)
                                    ▼
                  adversarial verifiers (one fresh context each)
                                    ▼
                  dedupe ──► single arbitration pass
                                    ▼
                  report assembly ──► schema/invariant validation
                                    ▼
                  atomic write: review-report.json + review-summary.md
                                    ▼
                  optional caller-driven handshake (round input, max 2 re-reviews)
```

Hard dependencies:

- Slicing requires a resolved repository and a non-empty reviewable set; diff mode also requires `base` and `head` and at least one changed file, else a named error and no artifacts.
- Manifest requires slices. Pre-pass requires slices so findings can be attached; it also requires the tool sandbox to be available.
- Triage requires the manifest and the non-trivial determination. Lenses require triage output and the pre-pass results.
- Verification requires grounded candidates. Arbitration requires all verifiers to finish (or the run fails). Report emission requires arbitration and validation.
- Cold mode adds only `control/slicing/cold.py` and its coverage checks; it reuses manifest, pre-pass, triage, lens, verifier, arbitration, and reporting unchanged.

### Layering of responsibilities

| Layer | Component | Owns |
| :--- | :--- | :--- |
| domain | `models`, `enums`, `invariants`, `errors` | `ReviewMode`, `CriticalityTier`, `LensId`, `ReviewDimension`, `FindingSeverity`, `CodeLocation`, `SurfaceManifest`, `ReviewSlice`, `CandidateFinding`, `DisproverVerdict`, `FinalFinding`, `ReviewReport`; invariant helpers; typed error taxonomy. |
| control | `config` | Run-configuration validation, defaults, output-path containment, tier default `standard`, style opt-in default `false`. |
| control | `slicing/diff` | `git diff` intake, changed-file classification, immediate caller/callee resolution (one hop), config/schema attachment, patch capture, zero-change error. |
| control | `slicing/cold` | Subsystem partition (entrypoints, domains, database, jobs, infrastructure), bounded split loop, single-file-over-limit flag, full-coverage/non-overlap checks. |
| control | `manifest` | Deterministic touch-flag computation, changed counts, conservative `touchesDataIntegrity` fallback with coverage note. |
| control | `prepass` | Tool selection, invocation order, output parsing, deterministic-finding attachment and dimension mapping (pending C-8), unavailable-check recording. |
| control | `triage` | Mandatory lens union from the FR-007 table, test-flag correctness rule, non-trivial rule, add-only model suggestion handling. |
| control | `scheduling` / `budgets` | Concurrency, per-worker deadline and tool-call counters, run budget, one-retry policy, cancellation and named failure. |
| control | `grounding` | Repo-relative path resolution, file existence, line-count/ordering checks, rejection counting. |
| control | `verification` | Fresh-context verifier invocation, verdict validation, rejection rationale retention, `disprovenCandidatesCount`. |
| control | `arbitration` | Deterministic dedupe key, conflict candidates, one arbitrator call, tier calibration, `arbitrationNote` requirement, style filter. |
| control | `reporting` | Field assembly, verdict rule, count rules, deterministic ordering, pydantic validation, Markdown generation, atomic write. |
| control | `handshake` | Round-metadata validation (1–3) and report pass-through contract. The stop-after-two rule is enforced by the external gated coordinator; the engine has no history and does not claim it. |
| adapters | `git_repo`, `fs_repo` | Read-only git allowlist and file reads; path containment; truncation. |
| adapters | `model/openai_compat` | HTTPS structured-output calls, timeouts, error mapping, no logging of secrets or raw repository bodies. |
| adapters | `tools/*` + `sandbox/*` | Tool discovery, fixed argv, sandboxed execution, cache redirection, output truncation, network denial. |
| adapters | `artifacts/fs` | Output-directory guard, atomic two-file write, refusal to overwrite. |

## Security boundaries

### Trust zones

| Zone | Trust | Boundary controls |
| :--- | :--- | :--- |
| Operator invocation and configuration | Trusted, but validated | Argument/config validation; output dir must resolve outside the reviewed repo; budgets and scope limits must be positive and set before the run; unknown config keys rejected. |
| Reviewed repository content (code, comments, `AGENTS.md`, specs, patches) | **Untrusted data** | Never executed as code; only read through the repo port; treated as quoted evidence in prompts; path containment; output truncation; prompt-injection instructions cannot change tool policy or routing. |
| Deterministic tool binaries | Trusted executables, **untrusted repository config** | Fixed argv templates, no shell, allowlisted binaries, read-only sandbox with repo mounted read-only, caches/temp outside repo, network denied, environment scrubbed, timeout and output cap. A tool that needs to execute repo-configured plugins only runs inside the sandbox; if no sandbox is available the check is recorded as unavailable. |
| Model provider | External processor | Only the provider adapter can egress; repository excerpts are sent by design (documented gate G-1); API key read from environment, never logged or written; TLS verification on; response size and token limits enforced. |
| Output artifacts/logs | Trusted output | Written outside the repo; atomic; JSON logs on stderr; no secrets, no full source dumps. |

### Read-only enforcement (defense in depth)

1. **No write capability in the port surface.** `RepoReader` exposes only `read_text`, `list_dir`, `grep`, `git_log`, `git_blame`, `resolve`; there is no write, rename, delete, or exec method. Model tools are a restricted view over this port.
2. **Path containment.** Every path is resolved (symlinks included) and must remain under the repository realpath. Absolute paths, `..` escapes, device paths, and symlink escapes are rejected before any read.
3. **Git allowlist.** Only `rev-parse`, `diff`, `log`, `blame`, `show`, `ls-files`, `status` may run, with `--no-pager`, `--no-ext-diff`, `--no-textconv`, and `GIT_OPTIONAL_LOCKS=0`. `checkout`, `switch`, `branch`, `commit`, `add`, `stash`, `worktree`, `clean`, `reset`, `config`, `gc`, and any hook-triggering command are unreachable by construction. Never `shell=True`.
4. **Subprocess sandbox for deterministic tools.** Linux: container or `bwrap` with the repository bind-mounted read-only, tmpfs for caches, no network namespace. Windows/macOS: an equivalent enforceable sandbox is an external gate (G-2); without one, tools are reported unavailable rather than run unenforced. Environment is allowlisted; `TMPDIR`/`XDG_CACHE_HOME`/tool-specific cache flags point outside the repository; `PYTHONDONTWRITEBYTECODE=1`; no credentials in child env.
5. **Output guard.** `--output-dir` must resolve outside the repository realpath; the artifact writer refuses otherwise. Files are written once, atomically (`temp file + replace` inside the output dir), and existing artifacts are not overwritten unless `--force` is explicit.
6. **Evidence of non-mutation.** Every run captures a pre-run snapshot (tracked-file hashes plus `git status --porcelain` plus ref list) and a post-run comparison; a mismatch fails the run with `RepositoryMutationDetected` and no report. This is both a runtime guard and the SC-005 test oracle.
7. **Model isolation.** Verifiers get a fresh context and only read-only tools; prompts include no write instructions; tool requests are validated against the allowlist, argument-checked, and counted before execution.

### Residual risks and required gates

- Repository-configured linters/SAST can execute arbitrary code even when the repo is read-only; only the sandbox control is sufficient. Gate G-2.
- Sending repository content to an external provider is a data-governance decision, not a technical one. Gate G-1.
- Prompt injection from repository text can bias findings; mitigations are schema-constrained output, independent verification, and deterministic routing, not a guarantee. Residual risk is accepted subject to G-1.

## Model provider and worker execution

- **Real provider**: OpenAI over HTTPS through an OpenAI-compatible adapter (`/v1/chat/completions` with JSON-Schema `response_format`), base URL configurable for an approved gateway. This is a production path, not a mock; tests use a scripted fake behind the same port.
- **Default models (provisional, must be confirmed)**: `gpt-4.1` for arbitration; `gpt-4.1-mini` for lenses and verifiers; configurable per role. Model IDs are required configuration; the adapter checks availability at startup when the provider exposes it, otherwise the first call fails closed with a named provider error (G-1). They are not invented constants.
- **Port shape**: `ModelProvider.complete(task, response_schema, deadline, tool_policy) -> ModelResult | ToolRequest`. The control plane owns the tool loop, budget accounting, schema validation, and retry-once policy; the adapter owns transport, auth, TLS, timeouts, and usage accounting.
- **Determinism**: temperature 0 and fixed prompts where supported; reports are deterministic in ordering, not guaranteed bit-identical in prose. `runId`/timestamps are the only volatile fields.
- **Failure mapping**: transport error/timeout → named worker failure; invalid JSON/schema → exactly one repair retry, then fail; budget exceeded → named worker failure; run emits no report on any of these.
- **Cost/abuse**: max output tokens per call, per-role concurrency, run budget; no unbounded tool loops; repeated identical tool calls count against the budget.
- **Contracts' role table**: the model roles (lenses, verifier, arbitrator, partitioner, triage) are implemented as the contracts require, except where FR-025 requires deterministic control. C-2 and C-3 are open gates; the provisional design gives deterministic code final authority and models only advisory, add-only input.
- **Budgets for every model worker**: each lens, each verifier, the arbitrator, and — when enabled — the partitioner and triage-advisory calls have their own wall-clock and tool-call budget (FR-024). Deterministic triage itself consumes no model budget.

## Severity calibration (FR-017, exact bars)

The arbitrator receives these bars verbatim. The report validator enforces their structural consequences (verdict, style ban, field completeness); semantic tier calibration is verified by the QS-8.10 fixture tests rather than claimed by a schema check.

| Tier | Ship blockers |
| :--- | :--- |
| `prototype` | Broken core logic, data corruption, exposed secrets, auth bypasses. Everything else is `follow_up`. |
| `standard` | Logic bugs, security flaws, broken migrations, missing failure handling on critical I/O, weakened tests. |
| `mission_critical` | The `standard` bar plus zero-downtime migration risk, missing rollout controls, missing observability, and missing resilience on critical paths. |

FR-018 applies at every tier: unless style findings are explicitly enabled, a style-only finding is not emitted at any severity.

## Defaults (configuration, not constants)

| Setting | Default | Source |
| :--- | :--- | :--- |
| `criticalityTier` | `standard` | Spec Assumptions |
| `styleFindingsEnabled` | `false` | FR-018 |
| Model-added lenses | enabled; `--no-model-lens-add` disables | FR-007 (provisional, C-2) |
| Per-model-worker wall clock | 300 s | FR-024 |
| Per-model-worker tool calls | 40 | FR-024 |
| Run wall clock | 60 min | SC-006 |
| Max target files / context files / patch per slice | 25 / 60 / 512 KiB | FR-003, FR-013 |
| Max parallel lenses | 4 | Performance goal |
| Lens retry on malformed output | 1 | FR-022 |
| Handshake re-review rounds | 2 (rounds 1–3 total; coordinator-enforced) | FR-021, SC-010, C-7 |
| Artifact names | `review-report.json`, `review-summary.md` | FR-019 |

## Requirement traceability

Every requirement in [spec.md](./spec.md) has an owner and a proof. "QS" refers to a section in [quickstart.md](./quickstart.md).

| Requirement | Owner component | Phase | Proof |
| :--- | :--- | :--- | :--- |
| FR-001 two modes, shared pipeline | `control/slicing`, `control/run` | B, E | QS-2, QS-5; identical report contract in both modes |
| FR-002 diff slicing + zero-change error | `control/slicing/diff` | B | QS-2.1, QS-8.11 |
| FR-003 cold partition, coverage, split-on-limit | `control/slicing/cold` | E | QS-5.1–5.3, QS-8.13 |
| FR-004 deterministic pre-pass before models | `control/prepass`, `adapters/tools` | A | QS-6; ordering assertion in integration test |
| FR-005 no tool-owned findings from models | `control/prepass`, lens prompts | A, C | QS-6; prompt/contract tests |
| FR-006 surface manifest per slice | `control/manifest` | B | QS-4.2; manifest unit tests |
| FR-007 exact routing table, add-only model | `control/triage` | B | QS-4.1–4.4; SC-004 tests |
| FR-008 correctness activation rules | `control/triage` | B | QS-4.1, QS-4.2 |
| FR-008a data-integrity flag without migration | `control/manifest` | B | QS-4.5; conservative fallback test |
| FR-009 17 dimensions / 6 lenses, fixed mapping | `domain/enums`, report validation | A | Contract tests; QS-3.1 |
| FR-010 grounding + required evidence fields | `control/grounding`, `domain/invariants` | A, C | QS-8.1; SC-002 tests |
| FR-011 empty result success, speculative rejection | lens prompts, `control/verification` | C | QS-3.3, QS-8.5 |
| FR-012 anti-cheat signals in lens 6 | lens 6 prompt, diff slicer | C | QS-4.6 (diff mode) |
| FR-013 read-only model tools + truncation | `ports/repo`, `adapters/fs_repo` | A | QS-7.2, QS-7.3 |
| FR-014 independent adversarial verifier | `control/verification` | C | QS-3.2; context-isolation test |
| FR-015 drop without evidence, count, rationale | `control/verification` | C | QS-3.2, QS-8.5; SC-003 |
| FR-016 single arbitration pass, dedupe, conflicts | `control/arbitration` | D | QS-8.6, QS-8.7; SC-007 |
| FR-017 tier severity bars | `control/arbitration`, report validator | D | QS-8.10; tier fixture tests |
| FR-018 no style-only findings by default | `control/arbitration`, filter | D | QS-4.3; SC-008 |
| FR-019 both artifacts + exact fields + summary content | `control/reporting` | D | QS-2.1, QS-5.4, QS-9.3; contract tests |
| FR-020 verdict iff ship blockers | `domain/invariants`, `control/reporting` | A, D | QS-3.3; SC-001 |
| FR-021 report-only handoff, 2-round cap | `control/handshake`, CLI, coordinator | D | QS-9.1–9.4; SC-010 (coordinator harness) |
| FR-022 strict runtime schemas, retry once | `domain/models`, `control/scheduling` | A, C | QS-8.3 |
| FR-023 strict read-only incl. handshake | all layers, sandbox | A–E | QS-7; SC-005 |
| FR-024 per-worker budgets | `control/budgets` | C | QS-8.4 |
| FR-025 deterministic control plane | `control/*` | A–E | Architecture import tests; QS-4 |
| US1 evidence-verified diff review | full pipeline | B–D | QS-2, QS-3 |
| US2 risk-gated activation | manifest + triage | B | QS-4 |
| US3 cold audit | cold slicer | E | QS-5 |
| US4 handoff and gated re-review | reporting + handshake | D | QS-9 |

## Success-criteria traceability

| Criterion | Verification |
| :--- | :--- |
| SC-001 | Contract test validates every emitted fixture report against pydantic model + invariants; QS-3.1 |
| SC-002 | Grounding tests over all emitted findings; QS-8.1 |
| SC-003 | 10-candidate fixture (5 guarded false positives, 5 true defects); QS-3.2 |
| SC-004 | Parametrized routing fixtures, exact set equality; QS-4.1–4.5 |
| SC-005 | Pre/post hashes and `git status` in every integration run; QS-7.1 |
| SC-006 | Timeout/budget injection tests; no-hang and no-partial-report assertions; QS-8.4 |
| SC-007 | Conflict fixtures, one recommendation + `arbitrationNote`; QS-8.7 |
| SC-008 | Clean fixtures, approve + zero style-only findings; QS-3.3, QS-4.3 |
| SC-009 | Cold coverage/non-overlap/limit invariant tests; QS-5.1–5.3. The single-file-over-limit exception is reported, and SC-009 is not claimed for that fixture (C-14) |
| SC-010 | Coordinator harness holds the round state and stops after 2 re-reviews; engine rejects `--round > 3`; QS-9.2 |
| SC-011 | Field-completeness test (six fields) + external human study; QS-8.9, G-6 |

## Project Structure

### Documentation (this feature)

```text
specs/001-code-review-orchestrator/
├── plan.md              # This file
├── spec.md              # Feature requirements
├── research.md          # Phase 0 decisions, contradictions, gates
├── data-model.md        # Phase 1 entities, invariants, state machines
├── contracts/
│   └── cli.md           # CLI invocation, artifacts, exit codes, errors
├── quickstart.md        # Acceptance-scenario validation guide
└── checklists/
    └── requirements.md  # Existing spec-quality checklist
```

`tasks.md` is intentionally not created by this step.

### Source Code (repository root)

```text
pyproject.toml

src/code_review_engine/
├── __init__.py
├── cli.py                     # Composition root; argument parsing; exit codes
├── config.py                  # RunConfiguration load/validate/default
├── domain/
│   ├── enums.py               # ReviewMode, tiers, lenses, dimensions, severity
│   ├── models.py              # Contract pydantic models
│   ├── invariants.py          # Verdict, field, location, lens, count invariants
│   └── errors.py              # Named errors (worker, budget, grounding, mutation)
├── ports/
│   ├── repo.py                # Read-only repository port
│   ├── model.py               # ModelProvider port + task/result types
│   ├── tools.py               # Deterministic tool port
│   ├── sandbox.py             # Sandbox capability/execution port
│   ├── artifacts.py           # Artifact writer port
│   └── clock.py               # Injectable time/budget clock
├── control/
│   ├── run.py                 # Pipeline state machine
│   ├── slicing/diff.py
│   ├── slicing/cold.py
│   ├── manifest.py
│   ├── prepass.py
│   ├── triage.py
│   ├── scheduling.py
│   ├── budgets.py
│   ├── grounding.py
│   ├── verification.py
│   ├── arbitration.py
│   ├── reporting.py
│   └── handshake.py
└── adapters/
    ├── git_repo.py            # Read-only git allowlist
    ├── fs_repo.py             # Path-contained reads, grep, list
    ├── model/openai_compat.py # Real HTTP provider adapter
    ├── tools/registry.py      # Tool discovery/selection
    ├── tools/{typecheck,lint,secrets,sast,migrations}.py
    ├── sandbox/{linux,windows,macos,none}.py
    └── artifacts/fs.py

tests/
├── unit/
├── contract/
├── integration/
└── fixtures/
    ├── diff-seeded-defect/
    ├── diff-guarded-false-positive/
    ├── diff-clean/
    ├── routing-surfaces/
    ├── cold-subsystems/
    ├── cold-oversized-file/
    ├── handshake/
    └── mutation-probes/
```

**Structure Decision**: Single Python project. The library core is importable for embedding; the CLI is the only composition root and the only place that constructs adapters. Tests are split by confidence level, with fixtures as real temporary git repositories created by test setup (never committed mutable state). No generated code, no server, no persistence layer.

## Phases and dependencies

```text
Phase A (contracts, repo/sandbox ports, deterministic pre-pass)
   └──► Phase B (diff slicer, manifest, triage)
           ├──► Phase C (provider adapter, lenses, grounding, verifier)
           │       └──► Phase D (dedupe, arbitration, report, CLI, handshake contract)
           └──► Phase E (cold partitioner; completes after D for report reuse)
```

- **Phase A**: domain models/invariants; run config; read-only repo + git adapters; sandbox capability detection; tool registry; deterministic finding ingest; named-error taxonomy; contract tests. Blocks everything.
- **Phase B**: diff slicer with one-hop callers/callees; manifest incl. FR-008a fallback; triage table; zero-change error. Depends on A.
- **Phase C**: provider port + real adapter + scripted fake; lens prompts; grounding; fresh-context verifier; per-worker budgets/retry. Depends on A, B for activation inputs.
- **Phase D**: deterministic dedupe; single arbitration; tier/style filters; report assembly and validation; Markdown summary; CLI; atomic artifacts; handshake metadata and coordinator contract. Depends on C.
- **Phase E**: cold partitioner, bounded split, over-limit file handling, coverage checks. Depends on B; reuses D for output.

No phase may begin while an applicable open gate (research §14–§15) is unresolved. Phase A can start before G-1 because it does not need a provider; G-2 must be settled before tool adapters are accepted, and G-3/G-4 must be evidenced before Phase A exit.

## Complexity Tracking

No constitution violations. The design deliberately adds a sandbox port and a provider port, but both are required by FR-023/FR-013 and the constitution's read-only principle; no simpler compliant alternative exists.

## Out of scope for this feature

Code fixes, branch management, report dashboards, run history/persistence, model training/fine-tuning, multi-repo aggregations, additional review dimensions, and any write to the reviewed repository. Also out of scope: changing `docs/` or the constitution as part of planning; those are gated follow-ups if a decision requires it.
