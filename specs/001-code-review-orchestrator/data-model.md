# Phase 1 Data Model: Code Review Graph Orchestrator

**Feature**: `001-code-review-orchestrator` | **Date**: 2026-12-10

**Source of field names**: `docs/contracts/review-contracts.md`. Contract entities keep their exact names, literals, and optionality. Internal entities are control-plane data that never appear in `review-report.json`. Nothing here is persisted between runs; all entities are in-memory except the two report artifacts.

Legend: **C** = contract entity (serialized or schema-validated), **I** = internal control-plane entity. Fields marked *provisional* depend on an open decision in research §14.

## 1. Enumerations (fixed, contract)

| Type | Values |
| :--- | :--- |
| `ReviewMode` | `diff`, `cold_repo` |
| `CriticalityTier` | `prototype`, `standard`, `mission_critical` |
| `LensId` | `correctness_domain`, `security_trust`, `reliability_perf`, `data_migrations`, `ops_rollout`, `verification_maintainability` |
| `ReviewDimension` (17) | `business_logic`, `edge_cases`, `modularity_design`, `simplicity`, `auth`, `input_validation_injection`, `secrets_privacy`, `error_handling_resilience`, `performance_resources`, `observability`, `safe_rollout`, `zero_downtime_migrations`, `data_integrity`, `config_env_parity`, `test_quality_failure_paths`, `readability_naming`, `docs_runbooks` |
| `FindingSeverity` | `ship_blocker`, `follow_up` |
| `ReviewVerdict` | `approve`, `request_changes` |

Lens → dimension mapping is fixed by FR-009 and must be enforced: a candidate whose `dimension` is not in its lens's set is invalid.

| Lens | Allowed dimensions |
| :--- | :--- |
| `correctness_domain` | `business_logic`, `edge_cases`, `modularity_design`, `simplicity` |
| `security_trust` | `auth`, `input_validation_injection`, `secrets_privacy` |
| `reliability_perf` | `error_handling_resilience`, `performance_resources` |
| `data_migrations` | `zero_downtime_migrations`, `data_integrity` |
| `ops_rollout` | `observability`, `safe_rollout`, `config_env_parity` |
| `verification_maintainability` | `test_quality_failure_paths`, `readability_naming`, `docs_runbooks` |

## 2. RunConfiguration (I)

| Field | Type | Required | Validation | Requirement |
| :--- | :--- | :--- | :--- | :--- |
| `mode` | `ReviewMode` | yes | Literal | FR-001 |
| `repoPath` | path | yes | Existing directory; realpath recorded; `.git` present | FR-001 |
| `criticalityTier` | `CriticalityTier` | no (default `standard`) | Literal | Assumptions |
| `baseRef` | string | diff only | Required and resolvable in diff mode; rejected in cold mode | FR-002 |
| `headRef` | string | diff only | Required and resolvable in diff mode; rejected in cold mode (cold uses resolved HEAD) | FR-002 |
| `specContext` | string / path | no | If a path, must be readable; loaded as untrusted text. Not required to be inside the repo; never written | FR-002 |
| `prIntent` | string | no | Free text; untrusted | FR-002 |
| `outputDir` | path | yes | Must resolve **outside** the repository realpath; writable; empty or `--force` | FR-023 |
| `styleFindingsEnabled` | bool | no (default `false`) | — | FR-018 |
| `modelLensAdditions` | bool | no (default `true`; `--no-model-lens-add` sets false) | Only an add-only model suggestion; never removes a mandated lens | FR-007, C-2 |
| `round` | int | no | 1–3; 1 = initial review; >3 rejected. *Provisional, C-7* | FR-021, SC-010 |
| `budgets` | `WorkerBudget` map + run budget | no (defaults) | Positive; all required roles present | FR-024 |
| `scopeLimits` | object | no (defaults) | Positive integers/bytes; max target ≥1, context ≥0, patch ≥0 | FR-003, FR-013 |
| `models` | role → model ID | yes in production | Non-empty strings; validated at startup | Assumptions, G-1 |
| `toolSelection` | list / auto | no | Allowlisted tool IDs only | FR-004 |

Invariants: unknown keys rejected; flags override TOML; no secret values in the file; the output directory is created only after config validation succeeds.

## 3. ResolvedRunContext (I)

Produced once at intake and immutable for the run.

| Field | Type | Notes |
| :--- | :--- | :--- |
| `runId` | string | `cr-YYYYMMDDTHHMMSSZ-<8 hex>`; unique per invocation |
| `repoRootRealPath` | path | Canonical root used for all containment checks |
| `baseCommitSha` | string (40/64 hex) | Diff only; resolved from `baseRef` |
| `headCommitSha` | string (40/64 hex) | Diff: resolved from `headRef`. Cold: resolved repository HEAD (*provisional, C-6*) |
| `reviewableFiles` | ordered set of paths | Definition in spec §Definitions; exclusion rules recorded |
| `exclusions` | list of `{pathPattern, rule}` | Binary/generated/vendor/lockfile exclusions |
| `agentsGuidance` | text or absent | Root `AGENTS.md` only (*provisional, G-7*) |
| `toolAvailability` | map tool → available/unavailable(reason) | Drives coverage gaps |
| `preRunSnapshot` | `{fileHashes, gitStatus, refs}` | SC-005 oracle; compared post-run |

## 4. SurfaceManifest (C, embedded in slices)

| Field | Type | Validation | Requirement |
| :--- | :--- | :--- | :--- |
| `touchesAuthOrPermissions` | bool | — | FR-006 |
| `touchesExternalInputOrQueries` | bool | — | FR-006 |
| `touchesSecretsOrPii` | bool | — | FR-006 |
| `touchesDbSchemaOrMigrations` | bool | — | FR-006 |
| `touchesDataIntegrity` | bool | Conservative `true` when the surface is indeterminate; uncertainty recorded as `CoverageGap` | FR-008a |
| `touchesExternalIoOrQueues` | bool | — | FR-006 |
| `touchesInfraEnvOrFlags` | bool | — | FR-006 |
| `touchesTests` | bool | Test-file classification is deterministic | FR-006 |
| `changedFilesCount` | int ≥0 | Recomputed independently in tests. Diff: changed files. Cold: `0` because there is no diff (*provisional, C-13*) | FR-006 |
| `changedLinesCount` | int ≥0 | Diff: added + deleted + modified lines in target files. Cold: `0` (*provisional, C-13*) | FR-006 |

Derived, not a field: `isNonTrivialChange` (diff: new/old line in a reviewable, non-test, non-doc-only file; comment/whitespace-only changes excluded; cold: slice contains reviewable non-test, non-doc application code — a separate mode-specific correctness rule, not a fabricated change count; *provisional, C-13*).

Routing derived from the manifest is computed by `control/triage` and is not stored on the manifest itself.

## 5. ReviewSlice (C)

| Field | Type | Validation | Requirement |
| :--- | :--- | :--- | :--- |
| `sliceId` | string | Unique in run; stable format `slice-NN-<slug>` | FR-002/FR-003 |
| `title` | string | Non-empty | — |
| `mode` | `ReviewMode` | Matches run mode | FR-001 |
| `targetFiles` | list[path] | Non-empty; all reviewable; within `maxTargetFiles`; repo-relative | FR-003 |
| `contextFiles` | list[path] | All exist; within `maxContextFiles`; no duplicates with target | FR-002 |
| `diffPatch` | string (optional) | Required in diff mode; ≤ `maxPatchBytes`; empty in cold | FR-002 |
| `specContext` | string (optional) | Untrusted text | FR-002 |
| `manifest` | `SurfaceManifest` | Computed after files are fixed | FR-006 |

Slice-set invariants (cold): unique `sliceId`; targets pairwise disjoint; union of targets = `reviewableFiles`; every slice within limits; over-limit unsplittable file flagged and processed alone (FR-003, SC-009). That last case is the explicit C-14 exception: it is reported in coverage gaps and is not claimed as a compliant, in-limit slice for SC-009. Diff slices may overlap in `contextFiles`; dedupe handles duplicate findings (FR-016).

## 6. DeterministicFinding (I)

Internal representation before it is arbitrated into a final finding.

| Field | Type | Validation | Requirement |
| :--- | :--- | :--- | :--- |
| `id` | string | `det-<tool>-<hash>` | FR-004 |
| `tool` | enum/string | Allowlisted tool ID | FR-004 |
| `ruleId` | string | Non-empty when the tool provides one | FR-004 |
| `rawSeverity` | string | Tool's own severity, preserved verbatim | FR-005 |
| `dimension` | `ReviewDimension` | Required by the final contract; the tool/rule classification table is pending approval (C-8). Unclassifiable results are a coverage gap, not a guessed dimension | FR-019 |
| `location` | `CodeLocation` | Must pass the same grounding validator | FR-010 |
| `message` | string | Tool message, truncated | FR-004 |
| `sliceId` | string | Slice containing the file | FR-004 |
| `status` | `available` / `unavailable` / `error` | Unavailable/error is a `CoverageGap`, never a finding | Edge Cases |

Deterministic findings are deduplicated against each other and against model findings before arbitration (FR-016).

## 7. CandidateFinding (C)

| Field | Type | Validation | Requirement |
| :--- | :--- | :--- | :--- |
| `id` | string | Unique per run; `cand-<slice>-<lens>-<n>` | — |
| `sliceId` | string | Must reference an existing slice | — |
| `lens` | `LensId` | Must be an activated lens for that slice | FR-007 |
| `dimension` | `ReviewDimension` | Must belong to `lens`'s allowed set | FR-009 |
| `proposedSeverity` | `FindingSeverity` | Literal | — |
| `title` | string | Non-empty | — |
| `location` | `CodeLocation` | `filePath` exists; `1 ≤ startLine ≤ endLine ≤ lineCount`; path under repo root | FR-010 |
| `failureScenario` | string | Non-empty; must describe a concrete trigger path (speculative claims rejected) | FR-010/FR-011 |
| `evidence` | string | Non-empty; references inspected code/config | FR-010 |
| `suggestedFix` | string | Non-empty; guidance only, no applied edits | FR-010 |
| `verificationCheck` | string | Non-empty; a test/command that proves the fix | FR-010 |

No candidate is accepted from a malformed model response; schema validation happens at the worker boundary.

## 8. DisproverVerdict (C)

| Field | Type | Validation | Requirement |
| :--- | :--- | :--- | :--- |
| `findingId` | string | Must match an input candidate | FR-014 |
| `confirmed` | bool | — | FR-015 |
| `rationale` | string | Non-empty; confirmed verdicts must cite file/line evidence and a trigger path | FR-014/FR-015 |
| `adjustedSeverity` | `FindingSeverity` (optional) | Literal | FR-017 |

Verifier context contains only the candidate, the slice reference, and read-only tools — no originator prompt, no other candidates.

## 9. VerifiedFinding and RejectionRecord (I)

| Entity | Fields | Notes |
| :--- | :--- | :--- |
| `VerifiedFinding` | `candidate`, `verdict` | Exists only when `confirmed = true` |
| `RejectionRecord` | `candidateId`, `stage` (`grounding` / `verification`), `rationale`, `at` | Retained for the run's coverage/rejection summary; not serialized into the report |

`RejectionRecord.stage` is what makes the C-4 counting question explicit: grounding rejections and verifier rejections are distinguishable even if the report only exposes one counter.

## 10. FinalFinding (C)

| Field | Type | Validation | Requirement |
| :--- | :--- | :--- | :--- |
| `id` | string | Unique across the report | — |
| `dimension` | `ReviewDimension` | One of 17 | FR-009 |
| `severity` | `FindingSeverity` | Literal; calibrated per FR-017 | FR-016/FR-017 |
| `title` | string | Non-empty | — |
| `location` | `CodeLocation` | Re-validated against the repo before emission | FR-010/SC-002 |
| `failureScenario` | string | Non-empty | FR-010 |
| `evidence` | string | Non-empty | FR-010 |
| `suggestedFix` | string | Non-empty | FR-021 |
| `verificationCheck` | string | Non-empty | FR-021 |
| `arbitrationNote` | string (optional) | Required when two findings complained about the same region and were merged/resolved | FR-016 |

A final finding has no `lens`, `sliceId`, or `proposedSeverity`: the contract omits them. Provenance is retained internally for logs and arbitration, not in the report.

## 11. ReviewReport (C)

| Field | Type | Validation | Requirement |
| :--- | :--- | :--- | :--- |
| `runId` | string | Matches the run | FR-019 |
| `mode` | `ReviewMode` | Literal | FR-019 |
| `criticalityTier` | `CriticalityTier` | Literal | FR-019 |
| `baseCommitSha` | string (optional) | Present iff `mode = diff` | FR-019 |
| `headCommitSha` | string | Required in both modes | FR-019, C-6 |
| `verdict` | `ReviewVerdict` | `request_changes` iff `shipBlockers` non-empty | FR-020 |
| `summary` | string | Non-empty, human-readable | FR-019 |
| `shipBlockers` | list[`FinalFinding`] | Sorted deterministically; no duplicates | FR-016/FR-019 |
| `followUps` | list[`FinalFinding`] | Sorted; disjoint ids from ship blockers | FR-016/FR-019 |
| `deterministicFindingsCount` | int ≥0 | Ingested deterministic findings, pre-dedupe (*provisional, C-11*) | FR-019 |
| `disprovenCandidatesCount` | int ≥0 | Every dropped candidate, including grounding rejection (literal FR-015; stage recorded separately) | FR-015/FR-019; provisional (C-4) |
| `activatedLenses` | list[`LensId`] | Unique; sorted; union across slices (*provisional, C-10*); must contain the mandatory set | FR-007/FR-019 |

Serialization rules: UTF-8, LF, stable key order as declared, two-space JSON indentation, no extra fields (FR-019), no `NaN`/`Infinity`, paths repo-relative with `/` separators for portability. Report validation failure is a run failure; no artifact is written.

## 12. CoverageGap (I, rendered into Markdown only)

| Field | Type | Examples | Requirement |
| :--- | :--- | :--- | :--- |
| `kind` | enum | `check_unavailable`, `tool_error`, `guidance_absent`, `over_limit_single_file`, `manifest_uncertainty`, `excluded_files`, `reduced_context` | FR-019, Edge Cases |
| `detail` | string | Tool name + exit reason; rule applied; file path | FR-019 |
| `affectedSlices` | list[string] | Empty when run-level | — |

Coverage gaps are required in the Markdown summary and have no JSON field; see C-12.

## 13. WorkerBudget, WorkerExecution, RunFailure (I)

| Entity | Fields | Validation |
| :--- | :--- | :--- |
| `WorkerBudget` | `role`, `wallClockSeconds > 0`, `maxToolCalls ≥ 0`, per-call `maxOutputTokens > 0` | Set before the run; every model role has one |
| `WorkerExecution` | `role`, `workerId`, `startedAt`, `deadline`, `toolCallsUsed`, `attempts`, `status` (`running`/`succeeded`/`failed`/`aborted`) | Attempts ≤ 2 for schema failures; counters never reset on retry |
| `RunFailure` | `failedWorker`, `budgetExceeded` (`wall_clock`/`tool_calls`/`run_budget`/`none`), `message`, `phase` | Explicit, names the worker and budget; no report emitted |

Run-level failure taxonomy: `ConfigError`, `RepositoryUnavailable`, `NoChangedFiles`, `WorkerSchemaFailure`, `WorkerTimeout`, `ToolBudgetExceeded`, `RunBudgetExceeded`, `ProviderError`, `RepositoryMutationDetected`, `ReportValidationError`, `InternalError`. An unavailable sandbox or tool is not a run failure; it is a `CoverageGap`.

## 14. HandshakeInvocation (I, caller-driven)

| Field | Type | Validation |
| :--- | :--- | :--- |
| `round` | int | 1–3; 1 = initial, 2–3 = re-reviews; >3 rejected before intake (C-7) |
| `previousReportPath` | path (optional) | Read-only existence check only; the engine does not validate or modify it |
| `updatedHeadRef` | string | Resolved like any other head; the engine never checks out or pulls |

The engine writes a fresh `runId` per round and never stores previous rounds. `review-report.json` is passed to the fixer unchanged (FR-021).

## 15. Relationships

```text
RunConfiguration 1 ──► 1 ResolvedRunContext
ResolvedRunContext 1 ──► 1..N ReviewSlice (each with 1 SurfaceManifest)
ReviewSlice 1 ──► 0..N DeterministicFinding (attached by file)
ReviewSlice 1 ──► 0..N CandidateFinding (from active lenses)
CandidateFinding 1 ──► 0..1 DisproverVerdict
Confirmed candidate + verdict ──► 1 VerifiedFinding
Confirmed findings + deterministic findings ──► arbitration ──► ReviewReport
Rejections ──► RejectionRecord 0..N (not serialized)
Unavailable/uncertain ──► CoverageGap 0..N ──► Markdown summary
Each model worker ──► WorkerExecution 1, governed by 1 WorkerBudget
```

## 16. State machines

### Run

```text
created → validating → resolved → slicing → manifest → prepass → triage
        → investigating → verifying → arbitrating → validating_report → emitting → completed
Any non-terminal state ──(named failure, timeout, budget, mutation, schema)──► failed (terminal; no artifacts)
```

Artifacts are written only in `emitting`; `failed` never reaches it. A report validation error in `validating_report` transitions to `failed`.

### Candidate finding

```text
proposed → schema_valid → grounded → verified_confirmed → arbitrated → emitted
proposed → schema_invalid (retry once, then run failure)
schema_valid → grounding_rejected (RejectionRecord.stage = grounding)
grounded → verification_rejected (RejectionRecord.stage = verification; increments disprovenCandidatesCount)
verified_confirmed → merged_into_other (dedupe/conflict resolution; arbitrationNote on survivor)
```

### Handshake (outside the engine's run state machine)

```text
round 1 (initial) → caller fixes → round 2 → caller fixes → round 3 → stop
```

The engine cannot advance this state itself; it only validates the supplied round (C-7).

## 17. Counting and identity rules

| Rule | Definition | Status |
| :--- | :--- | :--- |
| `deterministicFindingsCount` | Count of deterministic findings ingested before dedupe, including ones later merged | Provisional |
| `disprovenCandidatesCount` | Count of all dropped candidates: grounding rejections plus verifier rejections (literal FR-015) | Provisional (C-4) |
| Grounding rejections | Also retained separately with stage = `grounding` for diagnostics/coverage, and included in `disprovenCandidatesCount` | Provisional (C-4) |
| Finding ids | Model: `cand-…`; deterministic: `det-…`; final: stable id derived from the surviving candidate/deterministic id | Design choice; contract only requires a string |
| `activatedLenses` | Sorted union of per-slice activated sets, deduplicated | Provisional (C-10) |
| Ordering | `shipBlockers` and `followUps` sorted by `location.filePath`, `startLine`, `dimension`, `id` | Design choice; supports reproducible tests |

## 18. Persistence and retention

No database, no run history, no cache of reports. The only durable data is the two artifacts in the operator-supplied output directory outside the reviewed repository. Logs go to stderr and are not part of the contract. This is required by the spec assumptions and by the read-only boundary; any future run history is a new feature with its own contract.

## 19. Open model questions

Every validation rule above is implementable except the ones explicitly labelled provisional. C-4, C-6, C-7, C-8, C-9, C-10, C-11, C-13, and C-14 are decision gates in [research.md](./research.md) §14; they change field semantics or report content and must not be treated as settled by this document. The single-file-over-limit case is an explicit exception, not a satisfied SC-009.
