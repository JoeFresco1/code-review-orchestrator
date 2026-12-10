# Feature Specification: Code Review Graph Orchestrator

**Feature Branch**: `001-code-review-orchestrator`

**Created**: 2026-12-09

**Status**: Draft

**Input**: User description: "Build the specs for this graph orchestrator based on the materials in the folder" (source materials: `docs/architecture/code-review-engine.md`, `docs/contracts/review-contracts.md`, `docs/engineering/guardrails.md`, `.specify/memory/constitution.md`)

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Evidence-Verified Diff Review (Priority: P1)

A developer or CI pipeline points the orchestrator at a branch diff (`base..head`). The orchestrator partitions the change into review slices, runs deterministic checks, activates only the lenses the change's surface warrants, adversarially verifies every candidate finding, and produces two artifacts: a typed `review-report.json` and a Markdown summary. Every finding in the report cites an exact file path and line range, a step-by-step failure scenario, and the evidence inspected. A change with no defects yields zero findings and an "approve" verdict.

**Why this priority**: This is the core value of the product — a trustworthy review report that does not hallucinate, does not nitpick, and does not contradict itself. Without it there is nothing to deliver.

**Independent Test**: Run a review over a fixture branch containing one seeded real defect and one harmless change; assert the report validates against the documented report contract, contains the seeded defect with exact file/line citations, and contains no finding for the harmless change.

**Acceptance Scenarios**:

1. **Given** a branch diff containing a seeded defect with a reproducible trigger path, **When** a diff review runs, **Then** the report contains that defect with `filePath`, `startLine`, `endLine`, evidence, failure scenario, suggested fix, and verification check all populated, classified as `ship_blocker` or `follow_up`.
2. **Given** a branch diff where a suspected problem is already guarded upstream (e.g., input validation enforced in middleware before the changed code runs), **When** the review runs, **Then** adversarial verification rejects the candidate, the finding does not appear in `shipBlockers` or `followUps`, and `disprovenCandidatesCount` is incremented.
3. **Given** a diff with no defects, **When** the review runs, **Then** `shipBlockers` and `followUps` are both empty, `verdict` is `"approve"`, and the run is recorded as successful.
4. **Given** any review run, **When** the run completes, **Then** `git status` of the reviewed repository is unchanged from before the run and no branch has been created, switched, or deleted.

---

### User Story 2 - Risk-Gated Lens Activation & Noise Control (Priority: P2)

The orchestrator profiles what each change touches using the surface manifest (auth, migrations, external I/O, secrets, tests, infra, etc.) and activates exactly the lenses that profile maps to — see the Lens Routing Rules in FR-007 — plus the correctness lens for non-trivial changes and test changes. Style and formatting preferences are never reported unless the run configuration explicitly enables them.

**Why this priority**: It is what makes reviews fast, affordable, and trusted. Activating every lens on every change would be slow, expensive, and noisy — undermining Story 1.

**Independent Test**: Run reviews with model-added lenses disabled over fixture changes with known surface profiles (a test-only change; an authentication change) and assert the activated lens set equals the exact set prescribed by the routing rules.

**Acceptance Scenarios**:

1. **Given** a change that modifies only test files, with `touchesTests` as the only true flag and model-added lenses disabled, **When** triage runs, **Then** the activated lens set is exactly `{correctness_domain, verification_maintainability}` — no security, migration, reliability, or ops lens runs.
1a. **Given** a non-test application change that affects a persistent data invariant and contains no migration, **When** triage runs, **Then** `data_migrations` is activated and a confirmed broken invariant is classified as `data_integrity`.
2. **Given** a change that adds business logic to a non-test source file, **When** triage runs, **Then** `correctness_domain` is in the activated lens set.
3. **Given** a run with default configuration (style findings not enabled), **When** the report is produced, **Then** it contains zero findings whose sole complaint is formatting, naming preference, or style.
4. **Given** a non-trivial change whose only true flags are auth, migration, and external I/O, with model-added lenses disabled, **When** triage runs, **Then** the activated lens set is exactly `{correctness_domain, security_trust, data_migrations, reliability_perf}`.

---

### User Story 3 - Cold Full-Repository Audit (Priority: P3)

An operator points the orchestrator at an entire repository with no diff. The orchestrator partitions every reviewable file into review slices (grouped by subsystem: entrypoints, domains, database, jobs, infrastructure) and runs the identical investigation, verification, and arbitration pipeline used for diffs, producing a report with the same contract.

**Why this priority**: Valuable for assessing repository maturity, but it reuses the entire Story 1/2 pipeline and differs only in how slices are produced, so it can follow them.

**Independent Test**: Run a cold audit over a fixture repository and assert (a) every reviewable file belongs to exactly one slice, (b) no slice exceeds the configured scope limits, and (c) the final report validates against the same contract as diff reviews.

**Acceptance Scenarios**:

1. **Given** a repository with distinct subsystems (web, database, jobs, infrastructure), **When** a cold audit runs, **Then** the set of slices is non-overlapping and their union equals the full set of reviewable files — no reviewable file is in zero slices or in two slices.
2. **Given** a cold audit over a repository with a seeded defect, **When** the review runs, **Then** the defect is reported with the same evidence requirements (file, line range, failure scenario, evidence) as in diff mode.
3. **Given** a slice that exceeds a configured scope limit after partitioning, **When** partitioning continues, **Then** it is split until every slice is within limits; a slice that cannot be split (single file over limit) is flagged in the summary and processed file-by-file.

---

### User Story 4 - Downstream Handoff & Gated Fix-and-Recheck (Priority: P4)

A caller (human, CI, or the outer Spec-to-Build meta-orchestrator) consumes the report. Standalone callers read the verdict and findings. Gating callers hand `review-report.json` to a downstream fixer and re-run the diff review on the updated branch — at most 2 re-review rounds after the initial review. The orchestrator itself never performs fixes.

**Why this priority**: It makes the report actionable in automated pipelines, but the report already delivers value standalone (Stories 1–3).

**Independent Test**: Feed a `request_changes` report to a mock downstream fixer, re-run the review on the updated branch, and assert re-reviews stop after 2 rounds even if ship blockers remain.

**Acceptance Scenarios**:

1. **Given** a report with zero ship blockers, **When** a gating caller evaluates it, **Then** `verdict` is `"approve"` and no fix round is triggered.
2. **Given** a report with ship blockers and a gating caller, **When** the handshake runs, **Then** the report is passed to the downstream fixer unchanged and the review re-runs on the updated branch; after the initial review plus 2 re-reviews, no further round occurs regardless of remaining ship blockers.
3. **Given** a human or CI consumer, **When** a run completes, **Then** both `review-report.json` and the Markdown summary exist at the run's output location.
4. **Given** any handshake round, **When** the orchestrator acts, **Then** it only reads and analyzes — it never edits files or manipulates git state itself.

---

### Edge Cases

- A finding cites a file or line range that does not exist (path absent from the repo, or `startLine`/`endLine` outside the file's actual line count) → the finding is rejected by schema/grounding validation before reaching verification, and is counted as rejected.
- A specialist or verifier returns malformed output → retried exactly once; if the second attempt is also malformed, the run terminates with an explicit error naming the failed worker. No partial or unvalidated report is emitted.
- A specialist or verifier exceeds its configured wall-clock timeout or tool-call budget → the worker is aborted, and the run terminates with an explicit error naming the worker and which budget was exceeded. No partial report is emitted.
- No candidate findings are produced anywhere → a valid report with empty `shipBlockers`, empty `followUps`, and `verdict: "approve"` is emitted; the run is successful.
- Two lenses propose conflicting recommendations for the same code region → arbitration merges them into one recommendation with an `arbitrationNote` explaining the tradeoff; two contradictory ship blockers on the same code region are never both emitted.
- The repository has no `AGENTS.md` and no linked specification → the run proceeds with the configured criticality tier alone; the Markdown summary records that repository guidance was absent.
- A deterministic check (type check, lint, secret scan, static analysis, migration analyzer) is unavailable or exits with an error → the run continues with the remaining checks; the Markdown summary lists each check that did not run; no result is fabricated for it.
- The same defect is found by multiple lenses or multiple slices → it appears exactly once in the final report after deduplication.
- The criticality tier is `prototype` vs `standard` vs `mission_critical` → the ship-blocker bar is applied per FR-017's tier rules, so the same finding may block on `mission_critical` but not on `prototype`.
- Diff mode is requested but `base..head` contains zero changed files → the run terminates with an explicit error; an empty review is not a valid run.
- A reviewable file is a binary (image, compiled asset) or sits in a dependency/generated directory → it is excluded from slicing and from cold-audit coverage; the summary lists the exclusion rule applied.

## Requirements *(mandatory)*

### Definitions *(terms used by the requirements below)*

- **Reviewable file**: A text file tracked by version control under the repository root, excluding: dependency/vendor directories, generated/build-output directories, lockfiles, binaries, and images. This is the set diff mode analyzes and the set cold mode must cover.
- **Bounded slice**: A slice whose target files plus context files fit within the run's configured scope limits (maximum target files, maximum context files, maximum patch size — all set in run configuration before the run starts). Any slice over limit must be split until compliant.
- **Non-trivial change**: A diff that adds, modifies, or deletes at least one line in a reviewable file that is neither a test file nor a documentation-only change. Comment-only and whitespace-only changes are not non-trivial.
- **Immediate caller/callee**: A function or method that directly calls, or is directly called by, a symbol defined in a changed file and resolvable within the repository — one hop only, no transitive closure.
- **Surface manifest**: The per-slice boolean profile (auth/permissions, external input/queries, secrets/PII, DB schema/migrations, data integrity/invariants, external I/O or queues, infra/environment/flags, tests) plus `changedFilesCount` and `changedLinesCount`, computed deterministically from the slice's files before any model runs.
- **Deterministic finding**: A finding produced by a deterministic pre-pass tool (type check, lint, secret scan, static analysis, migration analysis), attached to the slice containing the file it names.
- **Re-review round**: One fix-and-recheck cycle after the initial review. The handshake allows at most 2 re-review rounds.

### Functional Requirements

**Modes & slicing**

- **FR-001**: The system MUST support two review modes — incremental diff review (`base..head`) and cold full-repository audit — that share the identical investigation, verification, and arbitration pipeline; the modes differ only in how review slices are produced.
- **FR-002**: In diff mode, the system MUST build slices from changed files plus their immediate callers and callees and any touched configuration/schema files, attaching the diff patch and, when provided, the linked specification or PR intent. A diff with zero changed files MUST fail with an explicit error.
- **FR-003**: In cold mode, the system MUST partition the full set of reviewable files into slices grouped by tightly coupled subsystems (entrypoints, domains, database, jobs, infrastructure), such that slices are non-overlapping, their union equals the reviewable file set, and each slice is within its configured scope limit (splitting on violation, per Story 3, scenario 3).

**Deterministic pre-pass**

- **FR-004**: The system MUST run deterministic checks (type checking, linting, secret scanning, static analysis, SQL/migration analysis) before any model-driven investigation and attach their results as deterministic findings to the relevant slices.
- **FR-005**: The system MUST NEVER delegate deterministic checks — formatting, lint rules, type errors, hardcoded secrets, basic static analysis patterns — to model judgment. Models never report a lint, type, or formatting error that a tool could have produced.
- **FR-006**: The system MUST compute a surface manifest for every slice before triage, with one boolean per touch category (auth/permissions, external input/queries, secrets/PII, DB schema/migrations, data integrity/invariants, external I/O or queues, infra/environment/flags, tests) plus changed-file and changed-line counts.

**Risk-gated triage**

- **FR-007**: Lens activation MUST follow these routing rules exactly — `correctness_domain` is activated for non-trivial changes and whenever `touchesTests` is true. Each true flag activates the lenses listed below; the mandatory set is their union plus `correctness_domain` for non-trivial changes. Model judgment (PR intent, repository guidance) may ADD a lens but MUST NOT remove a mandated lens. The final activated set is recorded in `activatedLenses`.

  | Manifest flag (`true`) | Lenses activated |
  | :--- | :--- |
  | `touchesAuthOrPermissions` | `security_trust` |
  | `touchesExternalInputOrQueries` | `security_trust` |
  | `touchesSecretsOrPii` | `security_trust` |
  | `touchesDbSchemaOrMigrations` | `data_migrations` |
  | `touchesDataIntegrity` | `data_migrations` |
  | `touchesExternalIoOrQueues` | `reliability_perf` |
  | `touchesInfraEnvOrFlags` | `ops_rollout` |
  | `touchesTests` | `correctness_domain`, `verification_maintainability` |

- **FR-008**: `correctness_domain` MUST be activated for non-trivial changes and when `touchesTests` is true. Test-only changes do not meet the definition of non-trivial, but activate correctness through the test flag. Other changes activate it only when another rule or the add-only model decision selects it.
- **FR-008a**: The deterministic manifest MUST set `touchesDataIntegrity` for a slice whose target application code or configuration defines or enforces a persistent data invariant (and, in diff mode, is added, modified, or deleted), including validation, constraints, or state transitions; a migration file is not required. The flag applies in both review modes. When that surface cannot be determined, the router MUST conservatively activate `data_migrations` and record the uncertainty as a coverage note.
- **FR-009**: The six specialist lenses MUST cover exactly these 17 review dimensions (the exact `ReviewDimension` literals from the contracts), and no finding may use a dimension outside this list:
  1. `correctness_domain` → `business_logic`, `edge_cases`, `modularity_design`, `simplicity`
  2. `security_trust` → `auth`, `input_validation_injection`, `secrets_privacy`
  3. `reliability_perf` → `error_handling_resilience`, `performance_resources`
  4. `data_migrations` → `zero_downtime_migrations`, `data_integrity`. Classify broken application or persistent-data invariants as `data_integrity`; classify unsafe schema transitions as `zero_downtime_migrations`.
  5. `ops_rollout` → `observability`, `safe_rollout`, `config_env_parity`
  6. `verification_maintainability` → `test_quality_failure_paths`, `readability_naming`, `docs_runbooks`

**Investigation & evidence**

- **FR-010**: Every candidate finding MUST cite a file path that exists in the repository, a `startLine`/`endLine` pair within that file's actual line count (`startLine <= endLine`), a step-by-step failure scenario describing how the defect is triggered, the evidence inspected, an actionable suggested fix (guidance only — no file edits), and a verification check (a test or command that proves the fix works). Findings failing this grounding MUST be rejected before verification and counted.
- **FR-011**: Every specialist lens prompt MUST state that returning an empty result is a successful, expected outcome; a run with zero candidate findings MUST complete successfully. Findings without a concrete trigger path MUST be rejected as speculative.
- **FR-012**: The `verification_maintainability` lens MUST flag these anti-cheat signals when introduced by the diff: weakened assertions (loosened matchers, removed checks), deleted or skipped tests, and broad type/analysis suppressions.
- **FR-013**: Every model-facing repository tool MUST be read-only (read file, search/grep, list directory, git log/blame) and MUST resolve paths against the repository root, rejecting any path that escapes it; tool output MUST be truncated at the configured output limit.

**Adversarial verification**

- **FR-014**: Every candidate finding MUST be verified by an adversarial verifier that runs with its own fresh context (no memory of the finding's originator), read-only tools, and an explicit mandate to falsify the finding by checking upstream callers, middleware, validation layers, and test coverage.
- **FR-015**: A candidate MUST be dropped unless the verifier confirms it with file/line evidence and a concrete trigger path. Every dropped candidate MUST have its rejection rationale recorded, and every drop MUST increment `disprovenCandidatesCount`.

**Arbitration & severity**

- **FR-016**: After all verification completes across all slices, a single arbitration pass MUST run once over all confirmed findings plus all deterministic findings to: deduplicate findings describing the same defect (emit once), resolve conflicting recommendations on the same code region into one recommendation with an `arbitrationNote`, and classify each finding as `ship_blocker` or `follow_up`.
- **FR-017**: Severity MUST be calibrated to the configured criticality tier using exactly these bars:
  - `prototype`: block only on broken core logic, data corruption, or exposed secrets/auth bypasses; everything else is `follow_up`.
  - `standard`: block on logic bugs, security flaws, broken migrations, missing failure handling on critical I/O, and weakened tests.
  - `mission_critical`: additionally block on zero-downtime migration risk, missing rollout controls, missing observability, and missing resilience on critical paths.
- **FR-018**: Unless the run configuration explicitly enables style findings, no finding may be emitted whose sole complaint is formatting, indentation, or naming preference — at any severity.

**Output & handoff**

- **FR-019**: The system MUST emit two artifacts per successful run: (a) `review-report.json` containing exactly the documented contract fields — `runId`, `mode`, `criticalityTier`, `baseCommitSha` (diff mode only), `headCommitSha`, `verdict`, `summary`, `shipBlockers`, `followUps`, `deterministicFindingsCount`, `disprovenCandidatesCount`, `activatedLenses` — and (b) a Markdown summary containing: run identity and commits, verdict, counts (ship blockers, follow-ups, deterministic findings, disproven candidates), the activated lens list, the full findings list with severity and file/line location, and any coverage gaps (checks that did not run; absent repository guidance; over-limit single-file slices).
- **FR-020**: `verdict` MUST be `"request_changes"` if and only if `shipBlockers` is non-empty; otherwise it MUST be `"approve"`.
- **FR-021**: The report MUST be consumable by the downstream fixer by reading `review-report.json` alone — no Markdown parsing, no side-channel data. Every finding in the report MUST carry `suggestedFix` and `verificationCheck`, which is what the fixer acts on. The handshake MUST stop after at most 2 re-review rounds.
- **FR-022**: All model outputs MUST be validated against strict runtime schemas before use; malformed output MAY be retried exactly once, after which the run fails cleanly per the Edge Cases section.

**Read-only enforcement & bounded work**

- **FR-023**: The system MUST be strictly read-only toward the reviewed repository: no file writes, patches, formatting, or deletions, and no branch creation, switching, or deletion — in any mode, at any pipeline stage, in any handshake round. Attempted writes MUST be blocked, not merely discouraged.
- **FR-024**: Every model-driven worker (each lens, each verifier, the arbitrator, the partitioner, the triage step) MUST have a wall-clock timeout and a maximum tool-call count configured before the run starts; exceeding either aborts that worker and fails the run with an explicit error (per Edge Cases).
- **FR-025**: The following MUST be deterministic Python control-plane logic, never model-decided: slicing, surface-manifest computation, the FR-007 routing table, deterministic tool execution, worker scheduling, timeouts, retries, grounding validation, deduplication, and report schema validation.

### Key Entities *(include if feature involves data)*

- **Run configuration**: A review invocation's settings — mode (`diff` | `cold_repo`), criticality tier (`prototype` | `standard` | `mission_critical`), base and head commits (diff mode), optional linked specification/PR intent, worker budgets (wall-clock, tool calls), scope limits, and the style-findings opt-in (default: off).
- **Surface manifest**: Per-slice boolean touch profile (auth, external input, secrets, DB/migrations, data integrity, external I/O, infra/flags, tests) plus `changedFilesCount` and `changedLinesCount`; together with the non-trivial change determination, inputs to the mandatory FR-007 routing rules.
- **Review slice**: `sliceId`, title, mode, `targetFiles` (primary files in scope), `contextFiles` (immediate callers/callees/schemas), optional `diffPatch` and `specContext`, and its surface manifest.
- **Candidate finding**: An unverified claim — `id`, `sliceId`, `lens`, `dimension` (one of the 17 in FR-009), `proposedSeverity`, `title`, `location` (file + line range), `failureScenario`, `evidence`, `suggestedFix`, `verificationCheck`.
- **Verification verdict**: Per-candidate adversarial result — `findingId`, `confirmed` (boolean), `rationale`, optional `adjustedSeverity`.
- **Final finding**: A confirmed, deduplicated, arbitrated report entry — same evidence fields as a candidate plus `severity` and optional `arbitrationNote`.
- **Review report**: The typed output contract — run identity, mode, tier, commits, verdict, summary, `shipBlockers`, `followUps`, deterministic/disproven counts, `activatedLenses`.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 100% of emitted reports validate against the documented report contract, in every run and every mode — zero contract violations across the test suite.
- **SC-002**: 100% of findings in emitted reports cite a file path that exists and an in-range line span — zero findings reference nonexistent code locations across the test suite.
- **SC-003**: On a fixture suite of at least 10 seeded candidates (at least 5 of which are upstream-guarded false positives and at least 5 of which are true defects): at least 90% of the false positives are dropped by adversarial verification, and all 5 true defects appear in the final report.
- **SC-004**: With model-added lenses disabled, activated lens sets match the FR-007 routing table exactly in 100% of fixture runs — including: test-only change → exactly `{correctness_domain, verification_maintainability}`; multi-surface change → the exact union of its flags' lenses; and no run ever activates all six lenses for a change whose manifest sets only one flag.
- **SC-005**: Zero repository mutations across all runs: 100% of runs leave reviewed files and git state byte-for-byte unchanged (verified by pre/post hash and `git status` comparison).
- **SC-006**: 100% of runs terminate within their configured wall-clock and tool-call budgets, ending in either a complete valid report or an explicit named-worker error — zero hangs, zero partial reports.
- **SC-007**: Zero contradictory ship blockers on the same code region across the test suite — every cross-lens conflict is resolved into a single recommendation carrying an `arbitrationNote`.
- **SC-008**: 100% of clean fixture runs (no seeded defects) yield `verdict: "approve"` with empty `shipBlockers` and `followUps`, and zero style-only findings under default configuration.
- **SC-009**: On a fixture repository, cold mode produces slices that are non-overlapping, cover 100% of reviewable files, and have every slice within its configured scope limit — zero uncovered, zero duplicated, zero oversized slices.
- **SC-010**: 100% of gated handshake runs stop after the initial review plus at most 2 re-reviews, regardless of remaining ship blockers.
- **SC-011**: 100% of emitted ship blockers contain all six required fields (file, line range, failure scenario, evidence, suggested fix, verification check); in acceptance testing with at least 3 human reviewers, at least 90% of sampled ship blockers are rated "actionable without opening the code."

## Assumptions

- **Scope boundary**: This feature covers the review orchestrator only. Fixing defects belongs to the external Spec-to-Build workflow or a human developer; the orchestrator's role ends at emitting the report and (when gated) handing `review-report.json` to the downstream fixer.
- **Source materials are authoritative**: The architecture, contracts, guardrails, and constitution in `docs/` and `.specify/memory/` define the required behavior; where this spec is silent, those documents govern.
- **External dependencies exist**: The reviewed repository uses standard version control; deterministic check tooling is installed in the execution environment; a model provider is available for the specialist/verifier/arbitrator/partitioner/triage roles; an outer caller (human, CI, or meta-orchestrator) triggers runs.
- **Repository guidance is optional**: `AGENTS.md` and linked specifications may be absent; runs proceed with the criticality tier alone, which defaults to `standard` when unset.
- **Review dimensions are fixed**: The 17 review dimensions and their grouping into 6 lenses are fixed for this version; adding dimensions is out of scope.
- **Budgets and scope limits are configuration, not constants**: Their default values are chosen in the planning phase; the spec requires only that they exist, are set before a run starts, and are enforced (FR-003, FR-013, FR-024).
- **Reporting artifacts**: Exactly two artifacts per successful run — `review-report.json` and the Markdown summary. No dashboards, databases, or persistent run history are in scope.
- **Failure semantics**: A failed worker or exceeded budget fails the whole run with an explicit error and emits no report; only deterministic-check unavailability is a non-fatal, recorded coverage gap (FR-019).
- **Language/stack choice**: Deferred to the planning phase, constrained by the architecture document's control-plane requirements.
