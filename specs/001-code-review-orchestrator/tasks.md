# Tasks: Code Review Graph Orchestrator

**Feature**: `001-code-review-orchestrator` | **Date**: 2026-12-10

**Status**: Execution plan; all tasks remain open. This file records planned work, not results. No task, test, gate, or acceptance result is claimed as passed. A task is done only when its implementation exists **and** its evidence artifact is linked; independent verification (WP-13) may still overturn it.

**Inputs**: [spec.md](./spec.md), [plan.md](./plan.md), [planning-review.md](./planning-review.md), [research.md](./research.md), [data-model.md](./data-model.md), [the CLI contract](./contracts/cli.md), [review-contracts.md](../../docs/contracts/review-contracts.md), [guardrails.md](../../docs/engineering/guardrails.md), and [the architecture](../../docs/architecture/code-review-engine.md).

## Decision basis

Routine interpretations are decided here so work is not blocked by artificial sign-off gates. Genuine conflicts are implemented conservatively and recorded as open limitations; they are not silently declared resolved.

| Decision | Applied rule | Enforced by |
| :--- | :--- | :--- |
| C-1 | `readability_naming` is emitted only when a concrete failure, ambiguity, or operational cost is shown with a trigger path. Pure naming preference is suppressed. | T066 |
| C-2 | Deterministic code owns the mandatory FR-007 set. A model may propose an **addition** only; code validates and appends it. No model may remove a mandated lens. Residual model influence is documented, not hidden. | T039, T065 |
| C-4 | Every dropped candidate, including pre-verification grounding rejection, increments `disprovenCandidatesCount`; rejection rationale is retained separately in the rejection ledger and summary. | T041, T051 |
| C-6 | Cold mode pins `headCommitSha` to the repository HEAD resolved at intake; `baseCommitSha` is absent. | T043, T072 |
| C-8 / C-11 | Deterministic tool results are mapped by semantic rule category, then calibrated through the FR-017 tier bars. A rule that cannot be classified becomes a coverage gap or a named failure — never an invented category, and tool detection is never equated with proven exploitability. | T025, T052 |
| C-9 | The default style filter applies to model findings **and** deterministic formatting/style-class output. Correctness diagnostics produced by a linter are not suppressed merely because a tool produced them. | T025, T066 |
| C-13 | Cold-mode `changedFilesCount` and `changedLinesCount` are `0`; `correctness_domain` activates from the presence of reviewable non-test application code in a slice, not from invented change counts. | T035, T072 |
| C-5 | Diff-relative anti-cheat checks are marked not applicable in cold mode; current test quality is still reviewed statically. | T068 |

**Integration and interpretation notes** (verify behavior against the requirements):

- **C-3** — Contracts §4 names a model “Subsystem Partitioner”, while FR-003/FR-025 and SC-009 require deterministic, provably complete slicing. Deterministic code owns slice construction, bounds and coverage. A bounded model may advise on subsystem grouping, but its advice cannot bypass those guarantees; verify the model role and deterministic outcomes independently.
- **C-7** — `ReviewReport` has no round field and the engine has no run history, so the 2-re-review cap cannot be proven from the report alone. Enforcement moves to a caller-owned coordinator that passes explicit chain state per invocation; `--round` is validated but never treated as the sole proof. The limitation is documented for consumers.
- **C-12** — Coverage gaps exist only in the Markdown summary per FR-019. JSON-only consumers cannot see them; this limitation is documented, and no field is added to the report.
- **C-2 residual** — Model lens additions remain a bounded advisory input to routing. Deterministic code has final authority, but model influence on the activated set is disclosed as residual risk.

## Execution conventions

- **Bounded work package (WP)**: one layer or one acceptance increment. Each WP lists scope, dependencies, and exit evidence; no WP mixes production code, security evidence, and release claims.
- **Evidence rule**: tests and security probes record observed output at a path under `specs/001-code-review-orchestrator/verification/` or the repository docs named in the task. The words “passed”, “verified”, or “accepted” are used only after independent evidence review (WP-13) or, where required, human review (WP-14), and only with linked raw evidence.
- **No partial report rule**: artifact-writing tasks are ordered after validation; failure tasks assert that no `review-report.json` or `review-summary.md` exists after a failed run.
- **Read-only rule**: every task that touches a reviewed repository uses the read-only ports. No task in this feature may add a write, patch, checkout, branch, or commit path to the engine.
- **Fixture isolation**: test runs create writable fixture repositories in temporary directories; small static fixture source files may be committed.
- **Parallelism**: `[P]` means different files and no dependency on unfinished work in the same WP.
- **Python**: verify against the installed Python 3.12.14; do not silently change the supported range. The installed Python versions and supported range must be validated against the dependencies.

## Dependency graph

```text
WP-01 Setup
  └── WP-02 Domain, contracts, configuration
        ├── WP-03 Read-only repo and git
        ├── WP-04 Sandbox and deterministic tools
        └── WP-05 Provider port, real provider, budgets
              └── WP-06 Shared analysis core (manifest, routing, grounding)
                    ├── WP-07 US1 diff review end-to-end
                    │     ├── WP-08 US2 routing/noise conformance
                    │     ├── WP-09 US3 cold audit
                    │     └── WP-10 US4 handoff and downstream integration
                    └── (WP-06 also unblocks WP-09 slicing reuse)

WP-11 Cross-platform security evidence  ← depends on WP-03, WP-04, WP-07
WP-12 Fixtures, dogfooding, documentation ← depends on WP-07..WP-10
WP-13 Independent verification ← depends on WP-11, WP-12
WP-14 Final acceptance and human review ← depends on WP-13
```

US2, US3, and US4 implementation may proceed in parallel after WP-07 provides the shared pipeline, but their acceptance evidence is ordered after their own tests. WP-11 and WP-12 may overlap; WP-13 is independently reviewed by the coordinator, separate from the implementation worker.

---

## Phase 1 — WP-01 Setup and reproducible environment

**Scope**: packaging, layout, test harness, runtime proof. **Excludes**: review logic. **Exit evidence**: an installable package, an offline test skeleton, and a recorded runtime check.

- [ ] T001 Create `pyproject.toml` with the `src` layout, Python `>=3.12`, runtime dependencies (`pydantic`, `httpx`, `tree-sitter` plus grammar packs), dev dependencies (`pytest`, `pytest-asyncio`, `respx`, `pytest-cov`), and the `code-review` console script (FR-001, FR-025).
- [ ] T002 Create the package skeleton `src/code_review_engine/__init__.py`, `cli.py`, `config.py`, and the `domain/`, `ports/`, `control/`, `adapters/` package directories with `__init__.py` files matching the structure in `plan.md` (FR-025).
- [x] T003 [P] Configure pytest markers (`offline` default, `live` opt-in), coverage settings, and ruff/mypy targets in `pyproject.toml` plus `tests/conftest.py`, ensuring the default suite needs no network or provider credential (SC-001, SC-006).
- [ ] T004 [P] Add `tests/unit/test_layering.py` enforcing the import direction `cli → adapters → ports → control → domain`, with `domain` free of I/O and `control` free of adapter imports (FR-025).
- [ ] T005 Verify the installed interpreter with `uv run python --version` (record 3.12.14) and document in `docs/engineering/runtime-support.md` supported Python versions based on passing evidence (FR-025).
- [ ] T006 Implement `code-review --version` and a `doctor --json` skeleton in `src/code_review_engine/cli.py` that reports git, repository read access, sandbox availability, tool availability, and optional provider reachability without running a review; use the stable exit codes from `contracts/cli.md` (FR-023).

## Phase 2 — WP-02 Domain contracts and configuration

**Scope**: fixed literals, strict schemas, invariants, typed errors, run configuration. **Excludes**: pipeline behavior. **Exit evidence**: contract tests with positive and negative fixtures.

- [x] T007 Implement `src/code_review_engine/schemas.py` with the exact contract literals: `ReviewMode`, `CriticalityTier`, all six `LensId` values, all 17 `ReviewDimension` literals including `data_integrity`, `FindingSeverity`, and `ReviewVerdict`; encode the fixed lens → allowed-dimension mapping from FR-009 (FR-009).
- [x] T008 Implement `src/code_review_engine/schemas.py` as strict pydantic 2.x models for `SurfaceManifest`, `ReviewSlice`, `CodeLocation`, `CandidateFinding`, `DisproverVerdict`, `FinalFinding`, and `ReviewReport`; forbid extra fields and preserve the exact contract field names and optionality (FR-019, FR-022).
- [ ] T009 Implement `src/code_review_engine/domain/invariants.py` for verdict iff ship blockers, `baseCommitSha` iff diff mode, in-range ordered locations, disjoint ship-blocker/follow-up ids, six required evidence fields, mandatory-lens retention, non-negative counts, deterministic ordering, and a style-only finding guard (FR-010, FR-019, FR-020, SC-011).
- [ ] T010 Implement `src/code_review_engine/domain/errors.py` with the named error taxonomy and exit-code mapping from `contracts/cli.md`: `ConfigError`, `UsageError`, `RepositoryUnavailable`, `NoChangedFiles`, `ProviderError`, `WorkerSchemaFailure`, `WorkerTimeout`, `ToolBudgetExceeded`, `RunBudgetExceeded`, `SandboxUnavailable`, `RepositoryMutationDetected`, `ReportValidationError`, `InternalError` (FR-019, FR-023, FR-024).
- [ ] T011 Add `tests/contract/test_report_contract.py` covering every field, literal, optionality rule, the 17-dimension set, the lens/dimension mapping, verdict invariants, and negative cases (extra field, missing field, wrong literal, approve with blockers, out-of-range line, duplicate id) (FR-009, FR-019, FR-020, SC-001).
- [ ] T012 Implement `src/code_review_engine/config.py` loading CLI > TOML > built-in defaults, rejecting unknown keys, requiring `outputDir` to resolve outside the repository realpath, requiring positive budgets and scope limits, defaulting tier to `standard` and style to `false`, and validating all model IDs before intake (FR-001, FR-018, FR-023, FR-024).

## Phase 3 — WP-03 Read-only repository and git boundary

**Scope**: read-only ports, path containment, git allowlist, mutation oracle. **Excludes**: review logic and model tools. **Exit evidence**: blocked-probe tests and snapshot behavior.

- [ ] T013 Define `src/code_review_engine/ports/repo.py` with only `read_text`, `list_dir`, `grep`, `git_log`, `git_blame`, and `resolve`; no write, rename, delete, exec, checkout, or branch method exists in the protocol (FR-013, FR-023).
- [ ] T014 Implement `src/code_review_engine/adapters/fs_repo.py` with realpath containment, symlink resolution, rejection of absolute paths, `..` escapes, device paths, drive/UNC paths, and platform case folding; truncate tool output at the configured limit (FR-013, FR-023).
- [ ] T015 Add `tests/unit/test_path_containment.py` probing `../`, absolute paths, symlink escapes, Windows drive/UNC forms, case variants, and long paths; assert rejection before any read and no content leakage (FR-013, SC-005).
- [ ] T016 Implement `src/code_review_engine/adapters/git_repo.py` with a fixed allowlist (`rev-parse`, `diff`, `log`, `blame`, `show`, `ls-files`, `status`), `--no-pager --no-ext-diff --no-textconv`, `GIT_OPTIONAL_LOCKS=0`, argument arrays, and no `shell=True`; unreachable commands are absent by construction (FR-023).
- [ ] T017 Implement `src/code_review_engine/control/snapshot.py` capturing tracked-file hashes, `git status --porcelain`, refs, and HEAD before and after a run; raise `RepositoryMutationDetected` and suppress artifacts on any difference (FR-023, SC-005).
- [ ] T018 Add `tests/integration/test_git_safety.py` using a hostile repo with a custom diff driver and textconv filter, asserting no external command runs, no index/ref/hook change, and no checkout/switch/branch path exists (FR-023, SC-005).
- [ ] T019 Add `tests/integration/test_read_only_probes.py` attempting file writes, deletes, renames, ref updates, and output inside the repository; assert every attempt is blocked and the pre/post snapshot is identical (FR-023, SC-005).

## Phase 4 — WP-04 Sandbox and deterministic pre-pass

**Scope**: sandbox capability, tool adapters, deterministic finding ingest. **Excludes**: model prompts. **Exit evidence**: ordering, ownership, unavailability, and style-filter tests.

- [ ] T020 Define `src/code_review_engine/ports/sandbox.py` with capability detection and a single execute entry point that requires an enforceable sandbox; no “best effort” unsandboxed execution path exists (FR-023).
- [ ] T021 Implement `src/code_review_engine/adapters/sandbox/linux.py` using a read-only repository bind mount or equivalent, no network namespace, tmpfs caches outside the repository, scrubbed environment, wall-clock limit, and output cap (FR-023).
- [ ] T022 Implement sandbox adapters for `windows.py` and `macos.py` that either prove an equivalent enforceable mechanism or report unavailable; when unavailable, deterministic checks become coverage gaps and are never run unenforced (FR-023).
- [ ] T023 Implement `src/code_review_engine/adapters/tools/registry.py` selecting checks deterministically from file types, manifests, and config files, with fixed argv templates, allowlisted binaries, and no repository-controlled plugin execution outside the sandbox (FR-004).
- [ ] T024 Implement `typecheck.py`, `lint.py`, `secrets.py`, `sast.py`, and `migrations.py` adapters that parse machine-readable output, preserve the tool’s raw severity verbatim, and emit no finding when the tool is missing or errors (FR-004, FR-005).
- [ ] T025 Implement `src/code_review_engine/control/prepass.py` to run before any model call, attach deterministic findings to the slice containing the named file, map rules by semantic category, apply the style-class filter when style is disabled, and record unavailable/error results as coverage gaps; unclassifiable rules become a gap or named failure, never a fabricated dimension (FR-004, FR-005, FR-018).
- [ ] T026 Add `tests/integration/test_prepass.py` asserting pre-pass ordering before lenses, tool-owned findings never appear from model output, cache/temp redirection, unavailable-tool gaps, no fabricated results, and style-class suppression under default configuration (FR-004, FR-005, FR-018, SC-005).

## Phase 5 — WP-05 Production provider, scheduling, and budgets

**Scope**: real OpenAI-compatible provider, scripted fake, per-worker budgets, run budget, retry-once semantics. **Excludes**: lens prompts. **Exit evidence**: offline adapter contract tests, opt-in live smoke artifact, and budget-failure tests.

- [ ] T027 Implement `src/code_review_engine/control/budgets.py` with per-role wall-clock, tool-call, and max-output-token budgets plus a run budget; every model role used by a run must have a budget set before intake (FR-024).
- [ ] T028 Implement `src/code_review_engine/control/scheduling.py` with an asyncio supervisor, bounded concurrency (default 4), deadlines, tool-call counters, cancellation, malformed-output retry exactly once, and named-worker failures that emit no artifacts (FR-022, FR-024, SC-006).
- [ ] T029 Add `tests/unit/test_budgets_and_scheduling.py` using a fake clock and scripted provider to drive wall-clock expiry, tool-call exhaustion, run-budget expiry, retry-once-then-fail, cancellation, and no-partial-report assertions (FR-022, FR-024, SC-006).
- [ ] T030 Define `src/code_review_engine/ports/model.py` with `ModelProvider.complete(task, response_schema, deadline, tool_policy)`, `ModelResult`, `ToolRequest`, and usage accounting; the control plane owns the tool loop and budget accounting (FR-022, FR-025).
- [ ] T031 Implement `tests/fakes/provider.py` as a scripted implementation of the provider port (not a monkeypatch), capable of returning valid objects, invalid JSON, schema-invalid objects, tool requests, stalls, and transport errors (FR-022).
- [ ] T032 Implement the production adapter `src/code_review_engine/adapters/model/openai_compat.py` for HTTPS Chat Completions with JSON-Schema `response_format`, configurable base URL, API key from `CODE_REVIEW_MODEL_API_KEY`, TLS verification, timeouts, output-token caps, and no secret or raw-repository logging (FR-022, FR-023).
- [ ] T033 Add `tests/contract/test_provider_adapter.py` with `respx` covering request shape, schema response handling, timeout mapping, provider error mapping, retry-once boundary, and absence of credentials in logs and errors (FR-022).
- [ ] T034 Add the opt-in live smoke `tests/live/test_provider_smoke.py` and `doctor --check-provider`; it must be skipped in the default suite, never print the key, and record observed model IDs, structured-output support, tool-call support, token/latency limits, region, and retention metadata to `specs/001-code-review-orchestrator/verification/provider-live-smoke.md` (FR-022, G-1, G-10).

## Phase 6 — WP-06 Shared analysis core: manifest, routing, grounding

**Scope**: deterministic surface profile, non-trivial determination, FR-007 table, add-only suggestion handling, grounding validator. **Excludes**: slicing and lens execution. **Exit evidence**: unit tests with exact-set and rejection fixtures.

- [ ] T035 Implement `src/code_review_engine/control/manifest.py` computing all eight touch booleans plus changed-file and changed-line counts deterministically from slice files; classify test files deterministically; in cold mode set change counts to `0` and derive activation from reviewable non-test application code (FR-006, FR-008a, C-13).
- [ ] T036 Implement the non-trivial-change determination in `control/manifest.py`: diff mode requires a new/modified/deleted line in a reviewable non-test, non-documentation file, excluding comment-only and whitespace-only changes; cold mode uses the presence of reviewable application code (FR-008, C-13).
- [ ] T037 Implement FR-008a data-integrity detection in `control/manifest.py`: set `touchesDataIntegrity` when target application code or configuration defines or enforces a persistent invariant through validation, constraints, or state transitions, with no migration file required; set it conservatively and record a manifest-uncertainty coverage gap when the surface cannot be determined (FR-008a).
- [ ] T038 Add `tests/unit/test_manifest.py` covering each touch flag, counts recomputed independently, test-file classification, invariant-without-migration detection, conservative fallback, cold zero counts, and both-mode applicability (FR-006, FR-008a, C-13).
- [ ] T039 Implement `src/code_review_engine/control/triage.py` with the FR-007 table as deterministic code, the mandatory union, `correctness_domain` for non-trivial and test changes, mandatory-lens retention, and a bounded add-only model suggestion that cannot remove or replace a mandated lens; record the sorted run-level union in `activatedLenses` (FR-007, FR-008, FR-025, C-2, C-10).
- [ ] T040 Add `tests/unit/test_triage.py` asserting exact set equality for test-only, non-trivial application, single-flag, and multi-surface manifests; assert no single-flag manifest activates all six lenses; assert an invalid or subtractive model suggestion is ignored (FR-007, FR-008, SC-004).
- [ ] T041 Implement `src/code_review_engine/control/grounding.py` to resolve the path under the repository realpath, require an existing reviewable text file, require `1 <= startLine <= endLine <= lineCount`, require the six evidence fields and a concrete trigger path, reject speculative claims, record a `RejectionRecord` for each rejection, and increment `disprovenCandidatesCount` for every drop including grounding drops (FR-010, FR-011, FR-015, C-4).
- [ ] T042 Add `tests/unit/test_grounding.py` with nonexistent paths, `startLine=0`, `startLine > endLine`, `endLine > lineCount`, empty evidence, empty suggested fix, empty verification check, and speculative text; assert rejection before verification and correct counting (FR-010, FR-011, FR-015, SC-002).

## Phase 7 — WP-07 US1: evidence-verified diff review

**Story goal**: a diff review emits a schema-valid report with grounded findings and a Markdown summary, with no repository mutation. **Independent test**: seeded defect appears with exact evidence; guarded false positive is dropped; clean diff approves (FR-001, FR-002, FR-010–FR-021, FR-023).

- [ ] T043 [US1] Implement `src/code_review_engine/control/run.py` intake and `ResolvedRunContext`: realpath, run id, base/head SHAs (cold pins HEAD), reviewable-file set with recorded exclusions, optional root `AGENTS.md` as untrusted text, tool availability, and the pre-run snapshot (FR-001, FR-002, C-6).
- [ ] T044 [US1] Implement diff slicing in `control/slicing/diff.py` using `git diff --name-status` and hunks to build changed reviewable files, capture the patch with `--no-ext-diff --no-textconv`, and attach the slice patch and provided spec/intent (FR-002).
- [ ] T045 [US1] Implement one-hop immediate callers/callees in `control/slicing/diff.py` using a deterministic tree-sitter index, attach touched configuration/schema files, and record a reduced-context coverage note when a grammar is unavailable (FR-002).
- [ ] T046 [US1] Enforce the zero-changed-file rule in diff slicing: raise `NoChangedFiles` before any model call, exit `1`, and write no artifacts (FR-002).
- [ ] T047 [US1] Add `tests/integration/test_diff_slicing.py` for changed-file selection, one-hop bound, config/schema attachment, patch capture, binary/generated/lockfile exclusion, and the zero-change error (FR-002, SC-005).
- [ ] T048 [US1] Implement the six lens prompt templates in `src/code_review_engine/control/prompts.py` covering exactly the FR-009 dimensions, `NO_MATERIAL_FINDINGS` as a successful outcome, the prohibition on tool-owned findings, required evidence fields, and lens 6 anti-cheat signals (FR-005, FR-009, FR-011, FR-012).
- [ ] T049 [US1] Implement lens execution in `control/verification.py` or a dedicated `control/lenses.py`: one slice plus pre-pass findings, read-only tools only, schema validation at the worker boundary, truncation, and no cross-worker context (FR-013, FR-022).
- [ ] T050 [US1] Implement the adversarial verifier in `control/verification.py`: one fresh context per candidate, no originator prompt and no other candidates, read-only tools, explicit falsification mandate over upstream callers/middleware/validation/tests, validated `DisproverVerdict`, and confirmation only with file/line evidence and a trigger path (FR-014, FR-015).
- [ ] T051 [US1] Add `tests/integration/test_adversarial_verification.py` over the 10-candidate fixture (at least 5 upstream-guarded false positives and 5 true defects); assert all true defects survive, at least 90% of guarded false positives are dropped, every drop increments the counter, rationale is retained, and verifier context isolation is observable (FR-014, FR-015, SC-003).
- [ ] T052 [US1] Implement `control/arbitration.py`: deterministic pre-dedupe, one arbitration call over confirmed plus deterministic findings, validation of the decision list against the input set (no invented or dropped findings), conflict merge with `arbitrationNote`, FR-017 tier bars, FR-018 style filter, and deterministic-finding semantic mapping/calibration (FR-016, FR-017, FR-018, C-8, C-11).
- [ ] T053 [US1] Add `tests/integration/test_arbitration.py` for duplicate defects across lenses and slices, simplicity-vs-observability/resilience conflicts, tier differences across `prototype`/`standard`/`mission_critical`, deterministic-finding classification, style-only suppression, and zero contradictory ship blockers on one region (FR-016, FR-017, FR-018, SC-007).
- [ ] T054 [US1] Implement `control/reporting.py` report assembly: exact contract fields, deterministic sorting, counts, verdict from the ship-blocker list, and rejection of tier/verdict combinations that cannot follow from FR-017 (FR-019, FR-020, SC-001).
- [ ] T055 [US1] Implement Markdown summary generation with the six required sections from `contracts/cli.md`, including all findings and coverage gaps (unavailable checks, absent guidance, over-limit single-file slices, manifest uncertainty, exclusions, reduced context); the summary must not introduce a finding or count absent from JSON (FR-019, C-12).
- [ ] T056 [US1] Implement `adapters/artifacts/fs.py`: output-directory guard outside the repository, atomic two-file write after validation, refusal to overwrite without `--force`, no other durable files, and no artifacts on failure (FR-019, FR-023).
- [ ] T057 [US1] Add `tests/contract/test_reporting.py` validating every emitted fixture report and summary: exact fields, verdict rule, `baseCommitSha` presence, counts, ordering, six-field completeness, summary parity, and no extra keys (FR-019, FR-020, FR-021, SC-001, SC-011).
- [ ] T058 [US1] Implement the pipeline state machine in `control/run.py` in the mandated order: validate → resolve → slice → manifest → pre-pass → triage → lenses → grounding → verification → dedupe/arbitration → report validation → atomic emit; failure is terminal before emission (FR-001, FR-004, FR-016, FR-025).
- [ ] T059 [US1] Wire the `diff` command in `src/code_review_engine/cli.py` with the options, stdout JSON, stderr terminal error, and exit codes `0/1/2/3` from `contracts/cli.md` (FR-001, FR-019).
- [ ] T060 [US1] Add end-to-end fixtures and runs for seeded-defect, guarded-false-positive, and clean diffs; assert seeded evidence completeness, guarded candidate absence with counter increment, approve with empty lists, and both artifacts (FR-010, FR-020, SC-003, SC-008).
- [ ] T061 [US1] Add `tests/integration/test_grounding_e2e.py` asserting no emitted finding cites a nonexistent path or out-of-range line and that grounding rejections are counted and summarized (FR-010, FR-015, SC-002).
- [ ] T062 [US1] Wrap every US1 integration run in the pre/post snapshot and assert unchanged files, `git status`, refs, and HEAD, with no branch created, switched, or deleted (FR-023, SC-005).

## Phase 8 — WP-08 US2: risk-gated activation and noise control

**Story goal**: activated lens sets equal the FR-007 union exactly, data-integrity surfaces activate the migration lens without a migration file, and style noise is absent by default. **Independent test**: exact-set fixture runs plus the FR-008a and anti-cheat fixtures.

- [ ] T063 [US2] Add the full routing conformance matrix in `tests/integration/test_routing.py`: test-only → `{correctness_domain, verification_maintainability}`; non-trivial logic → includes `correctness_domain`; auth + migration + external I/O → exact union; single-flag changes never activate all six lenses (FR-007, FR-008, SC-004).
- [ ] T064 [US2] Add `tests/integration/test_data_integrity_surface.py`: an application invariant change without a migration activates `data_migrations`, a confirmed broken invariant is classified `data_integrity`, and an indeterminate surface sets the flag conservatively with a coverage note (FR-008a, FR-009, SC-004).
- [ ] T065 [US2] Add `tests/unit/test_model_lens_additions.py` proving an addition is accepted only after deterministic validation, a subtraction is ignored, an unknown lens is rejected, and the mandatory set is retained in `activatedLenses` (FR-007, C-2).
- [ ] T066 [US2] Add style-suppression tests for both model and deterministic findings under default configuration, plus the `--enable-style` flip and the C-1 rule that `readability_naming` survives only with a concrete consequence (FR-018, SC-008, C-1, C-9).
- [ ] T067 [US2] Add the lens 6 anti-cheat diff fixture with a weakened matcher, removed assertion, deleted test, added `.skip`, and broad type/analysis suppression; assert `test_quality_failure_paths` findings for introduced signals only (FR-012).
- [ ] T068 [US2] Add the cold-mode anti-cheat check that marks diff-relative signals not applicable in coverage while still reviewing current test quality statically (FR-012, C-5).
- [ ] T069 [US2] Add a regression test that a manifest with exactly one true flag never yields all six lenses, and that `activatedLenses` is the sorted unique union across slices (FR-007, SC-004, C-10).

## Phase 9 — WP-09 US3: cold full-repository audit

**Story goal**: cold mode partitions every reviewable file into bounded, non-overlapping slices and emits the same report contract. **Independent test**: coverage union, disjointness, per-slice limits, seeded defect, oversized handling.

- [ ] T070 [US3] Implement `src/code_review_engine/control/slicing/cold.py` with deterministic subsystem grouping (entrypoints, domains, database, jobs, infrastructure) using directory/role heuristics and import-graph clustering; assert deterministic ordering and stable `slice-NN-<slug>` ids (FR-003, SC-009).
- [ ] T071 [US3] Implement the bounded split loop in cold slicing: split oversized slices until within target/context/patch limits; flag an unsplittable single file, process it file-by-file, and record the exception instead of claiming SC-009 conformance for it (FR-003, SC-009).
- [ ] T072 [US3] Implement cold-mode manifest and activation: `changedFilesCount = 0`, `changedLinesCount = 0`, `headCommitSha` pinned to resolved HEAD, no `baseCommitSha`, and `correctness_domain` from reviewable application-code presence (FR-001, FR-006, C-6, C-13).
- [ ] T073 [US3] Build cold fixtures in `tests/fixtures/builders/`: a multi-subsystem repo, an oversized subsystem, an unsplittable large file, a seeded defect, and binary/generated/lockfile exclusions (FR-003, SC-009).
- [ ] T074 [US3] Add `tests/integration/test_cold_slicing.py` asserting pairwise-disjoint targets, union equal to the reviewable set, every compliant slice within limits, the explicit over-limit exception path, and a valid report for the covered set (FR-003, SC-009, SC-001).
- [ ] T075 [US3] Add the cold seeded-defect test asserting the same evidence fields and grounding rules as diff mode, with `mode = "cold_repo"` and no `baseCommitSha` (FR-001, FR-010, SC-002).
- [ ] T076 [US3] Wire the `cold` command and assert it reuses the same manifest, pre-pass, lens, verifier, arbitration, and reporting code paths as diff mode rather than a fork (FR-001, FR-025).

## Phase 10 — WP-10 US4: downstream handoff and bounded re-review

**Story goal**: the report is consumable alone, the fixer receives it unchanged, and no more than two re-reviews occur. **Independent test**: mock fixer loop stops after round 3 with blockers remaining; round 4 is a usage error.

- [ ] T077 [US4] Implement `src/code_review_engine/control/handshake.py`: validate rounds 1–3 before intake, reject 4+ as a usage error, accept explicit coordinator chain state per invocation, never infer the cap from an unchecked integer alone, and never invoke a fixer or mutate git (FR-021, SC-010, C-7).
- [ ] T078 [US4] Enforce report-only handoff: the fixer harness reads `review-report.json` alone, requires `suggestedFix` and `verificationCheck` on every finding, and passes the file through byte-identically; no Markdown parse and no side channel (FR-021, SC-011).
- [ ] T079 [US4] Add `tests/integration/test_handshake.py` with a mock downstream fixer: approve triggers no fix round; blockers trigger a fix and re-review; after the initial review plus two re-reviews no further round occurs even with blockers; round 4 exits `2` (FR-021, SC-010).
- [ ] T080 [US4] Add a cross-round assertion that the engine only reads and analyzes: pre/post snapshots unchanged, no branch created/switched/deleted, no file edited in any round (FR-023, SC-005).
- [ ] T081 [US4] Perform the G-5 downstream compatibility check against the separate Spec-to-Build workspace using read-only inspection: confirm the fixer accepts the 17-literal `ReviewDimension`, exact report fields, and no Markdown dependency; do not modify that workspace or claim compatibility without the observed check (FR-021, G-5).
- [ ] T082 [US4] Document the handoff contract, the C-7 round-state limitation, and the C-12 JSON-only coverage-gap limitation in `docs/integration/downstream.md` (FR-021, C-7, C-12).
- [ ] T083 [US4] Add `examples/gated_handshake.py` as a caller-owned coordinator that fixes on an isolated branch, re-invokes the review with explicit chain state, stops after two re-reviews, and keeps no engine-side history (FR-021, SC-010).

## Phase 11 — WP-11 Cross-platform security evidence

**Scope**: prove read-only enforcement and sandbox behavior per platform. **Excludes**: code changes unless a probe finds a defect; a defect reopens the owning WP. **Exit evidence**: raw probe output and a platform matrix, not assertions.

- [ ] T084 [P] Capture Linux sandbox write-probe evidence: repository mounted read-only, no network egress, caches/temp outside the repository, and write/delete/ref probes failing; record commands and raw output in `specs/001-code-review-orchestrator/verification/cross-platform-security.md` (FR-023, SC-005, G-2).
- [ ] T085 [P] Capture the Windows mechanism evidence (restricted token/ACL or container): the same write, delete, ref, cache, and network probes; if no enforceable mechanism exists, record checks as unavailable and confirm no unsandboxed fallback runs (FR-023, SC-005, G-2, G-9).
- [ ] T086 [P] Capture the macOS mechanism evidence with the same probe set, or record the capability as unavailable with the resulting coverage-gap behavior (FR-023, SC-005, G-2).
- [ ] T087 [P] Capture cross-platform path-containment evidence for absolute paths, `..`, symlinks, case-insensitive collisions, drive/UNC forms, separators, and long paths on Linux and Windows in the same evidence file (FR-013, G-9).
- [ ] T088 Capture git-safety evidence on the target git versions, including Windows: hostile diff driver/textconv, index-lock behavior, `GIT_OPTIONAL_LOCKS=0`, and unchanged refs/index/hooks (FR-023, SC-005, G-4).
- [ ] T089 Capture output-containment and atomicity evidence: output inside the repository rejected, existing artifacts not overwritten without `--force`, no partial files after failure, no writes outside `--output-dir` (FR-019, FR-023).
- [ ] T090 Aggregate the SC-005 evidence: for every integration run, compare pre/post hashes, `git status`, refs, and HEAD; list any mismatch as a defect rather than reporting zero mutations if one occurred (FR-023, SC-005).
- [ ] T091 Record residual risks (prompt injection from repository text, provider data governance, repository-configured tool plugins) in `docs/security/read-only-evidence.md` with the mitigation actually implemented and the residual accepted risk (FR-023, G-1).

## Phase 12 — WP-12 Deterministic fixtures, dogfooding, documentation

**Scope**: reproducible test data, self-review, operator and consumer docs, decision record. **Excludes**: changing authoritative `docs/architecture` or `docs/contracts`; a needed semantic change is a separate gated feature. **Exit evidence**: fixture determinism proof, dogfood report, docs review.

- [ ] T092 [P] Implement deterministic fixture builders in `tests/fixtures/builders/` that create temporary git repositories with fixed content, commits, and file modes; record content hashes; no fixture repository is committed or mutated in place (SC-003, SC-004, SC-009).
- [ ] T093 [P] Complete the fixture inventory: seeded defect, at least five guarded false positives, at least five true defects, clean diff, routing surfaces (test-only, auth, migration, external I/O, infra, data-integrity, multi-surface), anti-cheat diff, cold subsystems, oversized/unsplittable file, handshake repo, mutation probes, and one defect per dimension family (FR-009, SC-003, SC-004, SC-007).
- [ ] T094 [P] Add golden report snapshots under `tests/fixtures/golden/` with `runId`, timestamps, and non-contract prose normalized, and assert deterministic ordering and stable counts on re-run (SC-001, SC-007).
- [ ] T095 Run the engine against this repository in a disposable clone in both diff and cold modes; record the report, coverage gaps, findings triage, and the pre/post snapshot in `specs/001-code-review-orchestrator/verification/dogfood.md`; the engine must make no fix and no git change (FR-001, SC-005).
- [ ] T096 [P] Write `README.md` covering install, provider configuration, the two modes, artifact locations, exit codes, and the read-only boundary (FR-019, FR-023).
- [ ] T097 [P] Write `docs/operations/runbook.md` covering `doctor`, budget tuning, failure codes, coverage-gap interpretation, re-review operation, and incident handling for a detected mutation (FR-023, FR-024).
- [ ] T098 [P] Write `docs/integration/report-consumers.md` documenting the exact fields, the 17 literals, JSON-only sufficiency, the Markdown-only coverage gaps (C-12), deterministic ordering, and the no-schema-version rule (FR-019, FR-021, C-12).
- [ ] T099 Write `specs/001-code-review-orchestrator/decisions.md` recording the routine resolutions (C-1, C-2, C-4, C-6, C-8/C-11, C-9, C-10, C-13) with task/evidence pointers and the open genuine conflicts (C-3, C-7, C-12) with their implemented limitations; record actual unresolved integration gaps without treating routine choices as approval gates (all FRs, all SCs).

## Phase 13 — WP-13 Independent verification

**Scope**: verification performed by someone who did not author the implementation, using its own commands and evidence. **Excludes**: rewriting implementation during verification; defects return to the owning WP. **Exit evidence**: a verification record with observed output and a defect ledger.

- [ ] T100 Independent verifier reviews the implementation and re-runs the default offline suite from a clean checkout, recording commands, versions, and raw output in `specs/001-code-review-orchestrator/verification/independent-verification.md`; statuses are “observed”, never “passed” until the evidence supports it (SC-001, SC-006).
- [ ] T101 Independently verify FR-025 determinism: inspect slicing, manifest, FR-007 routing, tool execution, scheduling, timeouts, retries, grounding, dedupe, and report validation; confirm models only supply bounded add-only/advisory input and no adapter decides review policy (FR-025).
- [ ] T102 Independently re-run read-only and mutation probes on Linux and Windows, cross-check WP-11 evidence, and report any unproven platform rather than assuming parity (FR-013, FR-023, SC-005).
- [ ] T103 Independently verify security boundaries: path containment, git allowlist, sandbox-unavailable behavior, output guard, secret handling, and that no write API is reachable from model tools (FR-013, FR-023).
- [ ] T104 Independently cross-check the SC-001–SC-011 evidence matrix, including SC-009’s explicit oversized-file exception and SC-011’s human-study dependency; flag any criterion without evidence as unverified (SC-001–SC-011).
- [ ] T105 Independently verify fixture determinism: rebuild fixtures from scratch, compare hashes and counts, confirm no committed mutable state, and confirm the 10-candidate suite composition (SC-003, SC-004, SC-009).
- [ ] T106 Independently exercise downstream handoff with a separate mock fixer, confirm JSON-only sufficiency, byte-identical pass-through, and the two-re-review stop, and record observed behavior (FR-021, SC-010).
- [ ] T107 Independently perform an adversarial prompt-injection review: repository text, `AGENTS.md`, spec context, and tool output cannot change routing, tool policy, or schema constraints; record residual risk without claiming immunity (FR-013, FR-014).
- [ ] T108 Produce a defect ledger in the independent verification record: every failing check with file/line, severity, and owning WP; release is blocked on unresolved critical defects, not on a subjective approval (all FRs).

## Phase 14 — WP-14 Final acceptance and human release evidence

**Scope**: evidence consolidation, real human review, production rehearsal, final read-only attestation. **Excludes**: new features. **Exit evidence**: acceptance matrix, human-review record, live rehearsal record, final attestation.

- [ ] T109 Compile `specs/001-code-review-orchestrator/verification/acceptance-matrix.md` mapping FR-001–FR-025 (including FR-008a) and SC-001–SC-011 to task ids, evidence paths, and status (`evidence recorded` / `unverified` / `defect open`); do not mark a criterion met without linked evidence (all FRs, all SCs).
- [ ] T110 Conduct the SC-011 human actionability study: at least three independent reviewers rate sampled ship blockers “actionable without opening the code” before reading source; record raw responses, sample selection, and the resulting percentage in `specs/001-code-review-orchestrator/verification/human-review.md` (SC-011, G-6).
- [ ] T111 Conduct a real human code review of the implementation, separate from report actionability: architecture boundaries, security-critical read-only paths, schema/invariant code, and test quality; record reviewer findings and severity in the same human-review record (release evidence).
- [ ] T112 Reconcile human-review and independent-verification findings through normal development; rerun the affected checks and add new evidence rather than editing old evidence or upgrading status by assertion (all FRs).
- [ ] T113 Run the production rehearsal with the real provider on clean and seeded fixtures: record model IDs, latency, token usage, spend against the approved cap, structured-output behavior, and emitted reports in `specs/001-code-review-orchestrator/verification/production-rehearsal.md`; keep it out of the default CI suite (FR-022, G-1, G-10).
- [ ] T114 Complete the release checklist in `specs/001-code-review-orchestrator/verification/release-checklist.md`: contract-valid artifacts, docs complete, cross-platform security evidence current, genuine conflicts documented, no out-of-scope repository mutation, and no unresolved critical defect from T108 (all FRs, all SCs).
- [ ] T115 Perform the final read-only attestation on a fresh clone: before/after tracked-file hashes, `git status --porcelain`, refs, and HEAD; no branch created or switched; record raw output (FR-023, SC-005).
- [ ] T116 Update task statuses and evidence pointers in `specs/001-code-review-orchestrator/tasks.md` only after T109–T115 evidence exists; coordinate with the planning worker and do not edit other planning artifacts as part of implementation (all FRs, all SCs).

---

## Parallel execution examples

- **After WP-02**: WP-03 (repo/git), WP-04 (sandbox/tools), and WP-05 (provider/budgets) can run in parallel; they touch different files.
- **Within WP-07**: the six lens prompt templates (T048) can be drafted in parallel with the verifier (T050) once the slice and pre-pass shapes are fixed; the reporter (T054–T056) can run in parallel with arbitration tests (T053).
- **After WP-07**: WP-08 (routing conformance), WP-09 (cold slicing), and WP-10 (handshake) can proceed in parallel, with WP-09 reusing WP-06/WP-07 components.
- **WP-11**: T084, T085, T086, and T087 are parallel across platforms; T088–T090 depend on the git and snapshot code from WP-03.
- **WP-12**: T092–T094 (fixtures) and T096–T098 (docs) are parallel; T095 (dogfood) depends on stable fixtures and the CLI.
- **WP-13** is intentionally not parallel with its own authors: T100–T107 are separate verification activities and may be split across two independent verifiers.

## Implementation strategy

1. **MVP (US1)**: WP-01 → WP-02 → WP-03 → WP-05 (fake provider first) → WP-06 → WP-07. This yields a diff review that emits both artifacts with grounded, adversarially verified findings and an unchanged repository. Do not claim SC completion until WP-13 observes it.
2. **Increments**: WP-08 (routing/noise exactness), WP-09 (cold mode), WP-10 (handoff), each independently testable and each reusing the same pipeline.
3. **Production hardening**: WP-05 real provider plus WP-11 security evidence, then WP-12 fixtures/dogfood/docs.
4. **Release**: WP-13 independent verification, then WP-14 human review, live rehearsal, and final attestation. Any defect reopens the owning WP; no phase is declared complete on the strength of a green author-run test alone.

## Coverage index

| Requirement | Tasks |
| :--- | :--- |
| FR-001 | T001, T012, T043, T058, T059, T072, T075, T076 |
| FR-002 | T043–T047 |
| FR-003 | T070–T074 |
| FR-004 | T023–T026, T058 |
| FR-005 | T024–T026, T048 |
| FR-006 | T035, T038, T072 |
| FR-007 | T039, T040, T063, T065, T069 |
| FR-008 | T036, T040, T063 |
| FR-008a | T035, T037, T038, T064 |
| FR-009 | T007, T011, T048, T064 |
| FR-010 | T009, T041, T042, T060, T061 |
| FR-011 | T041, T042, T048 |
| FR-012 | T048, T067, T068 |
| FR-013 | T013–T015, T087, T102, T103 |
| FR-014 | T050, T051 |
| FR-015 | T041, T050, T051, T061 |
| FR-016 | T052, T053, T058 |
| FR-017 | T052, T053, T054 |
| FR-018 | T012, T025, T026, T066 |
| FR-019 | T008, T009, T054–T057, T059, T089 |
| FR-020 | T009, T054, T057, T060 |
| FR-021 | T077–T083, T106 |
| FR-022 | T028, T029, T031, T033, T049, T113 |
| FR-023 | T013–T026, T062, T080, T084–T091, T115 |
| FR-024 | T027–T029, T097 |
| FR-025 | T004, T039, T058, T076, T101 |
| SC-001 | T011, T057, T074, T094, T100 |
| SC-002 | T042, T061, T075 |
| SC-003 | T051, T093, T105 |
| SC-004 | T040, T063, T064, T069 |
| SC-005 | T015, T018, T019, T062, T080, T090, T102, T115 |
| SC-006 | T029, T100 |
| SC-007 | T053, T094 |
| SC-008 | T060, T066 |
| SC-009 | T070, T071, T074, T104, T105 |
| SC-010 | T077–T079, T083, T106 |
| SC-011 | T057, T078, T109, T110 |


## Verified implementation evidence

- T003, T007, T008: local commit `82a6ef7`; Python 3.12 focused suite plus current suite 161 passed; Ruff, formatter, and mypy passed after remediation. Contract-level checks do not verify repository grounding, actual review execution or integration.
