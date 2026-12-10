# Acceptance evidence register

Status is unverified until direct evidence is linked. The specification remains authoritative; excerpts below identify the requirement being tracked.

## FR-001

The system MUST support two review modes — incremental diff review (`base..head`) and cold full-repository audit — that share the identical investigation, verification, and arbitration pipeline; the modes differ only in how review slices are produced.

**Evidence:** Pending. **Status:** Not verified.

## FR-002

In diff mode, the system MUST build slices from changed files plus their immediate callers and callees and any touched configuration/schema files, attaching the diff patch and, when provided, the linked specification or PR intent. A diff with zero changed files MUST fail with an explicit error.

**Evidence:** Pending. **Status:** Not verified.

## FR-003

In cold mode, the system MUST partition the full set of reviewable files into slices grouped by tightly coupled subsystems (entrypoints, domains, database, jobs, infrastructure), such that slices are non-overlapping, their union equals the reviewable file set, and each slice is within its configured scope limit (splitting on violation, per Story 3, scenario 3).

**Evidence:** Pending. **Status:** Not verified.

## FR-004

The system MUST run deterministic checks (type checking, linting, secret scanning, static analysis, SQL/migration analysis) before any model-driven investigation and attach their results as deterministic findings to the relevant slices.

**Evidence:** Pending. **Status:** Not verified.

## FR-005

The system MUST NEVER delegate deterministic checks — formatting, lint rules, type errors, hardcoded secrets, basic static analysis patterns — to model judgment. Models never report a lint, type, or formatting error that a tool could have produced.

**Evidence:** Pending. **Status:** Not verified.

## FR-006

The system MUST compute a surface manifest for every slice before triage, with one boolean per touch category (auth/permissions, external input/queries, secrets/PII, DB schema/migrations, data integrity/invariants, external I/O or queues, infra/environment/flags, tests) plus changed-file and changed-line counts.

**Evidence:** Pending. **Status:** Not verified.

## FR-007

Lens activation MUST follow these routing rules exactly — `correctness_domain` is activated for non-trivial changes and whenever `touchesTests` is true. Each true flag activates the lenses listed below; the mandatory set is their union plus `correctness_domain` for non-trivial changes. Model judgment (PR intent, repository guidance) may ADD a lens but MUST NOT remove a mandated lens. The final activated set is recorded in `activatedLenses`.

**Evidence:** Partial: `tests/test_routing.py` validates the isolated mandatory routing table, including test-only and data-integrity uncertainty. Pipeline integration and model additions remain unverified. **Status:** Not verified.

## FR-008

`correctness_domain` MUST be activated for non-trivial changes and when `touchesTests` is true. Test-only changes do not meet the definition of non-trivial, but activate correctness through the test flag. Other changes activate it only when another rule or the add-only model decision selects it.

**Evidence:** Pending. **Status:** Not verified.

## FR-008a

The deterministic manifest MUST set `touchesDataIntegrity` for a slice whose target application code or configuration defines or enforces a persistent data invariant (and, in diff mode, is added, modified, or deleted), including validation, constraints, or state transitions; a migration file is not required. The flag applies in both review modes. When that surface cannot be determined, the router MUST conservatively activate `data_migrations` and record the uncertainty as a coverage note.

**Evidence:** Pending. **Status:** Not verified.

## FR-009

The six specialist lenses MUST cover exactly these 17 review dimensions (the exact `ReviewDimension` literals from the contracts), and no finding may use a dimension outside this list:

**Evidence:** Partial: `tests/test_schemas.py` validates 17 dimension literals and lens mapping. Actual specialist output and integration remain unverified. **Status:** Not verified.

## FR-010

Every candidate finding MUST cite a file path that exists in the repository, a `startLine`/`endLine` pair within that file's actual line count (`startLine <= endLine`), a step-by-step failure scenario describing how the defect is triggered, the evidence inspected, an actionable suggested fix (guidance only — no file edits), and a verification check (a test or command that proves the fix works). Findings failing this grounding MUST be rejected before verification and counted.

**Evidence:** Partial: `tests/test_grounding.py` checks paths and line ranges against an injected reader; integration with the pinned Git reader remains unverified. **Status:** Not verified.

## FR-011

Every specialist lens prompt MUST state that returning an empty result is a successful, expected outcome; a run with zero candidate findings MUST complete successfully. Findings without a concrete trigger path MUST be rejected as speculative.

**Evidence:** Pending. **Status:** Not verified.

## FR-012

The `verification_maintainability` lens MUST flag these anti-cheat signals when introduced by the diff: weakened assertions (loosened matchers, removed checks), deleted or skipped tests, and broad type/analysis suppressions.

**Evidence:** Pending. **Status:** Not verified.

## FR-013

Every model-facing repository tool MUST be read-only (read file, search/grep, list directory, git log/blame) and MUST resolve paths against the repository root, rejecting any path that escapes it; tool output MUST be truncated at the configured output limit.

**Evidence:** Pending. **Status:** Not verified.

## FR-014

Every candidate finding MUST be verified by an adversarial verifier that runs with its own fresh context (no memory of the finding's originator), read-only tools, and an explicit mandate to falsify the finding by checking upstream callers, middleware, validation layers, and test coverage.

**Evidence:** Pending. **Status:** Not verified.

## FR-015

A candidate MUST be dropped unless the verifier confirms it with file/line evidence and a concrete trigger path. Every dropped candidate MUST have its rejection rationale recorded, and every drop MUST increment `disprovenCandidatesCount`.

**Evidence:** Pending. **Status:** Not verified.

## FR-016

After all verification completes across all slices, a single arbitration pass MUST run once over all confirmed findings plus all deterministic findings to: deduplicate findings describing the same defect (emit once), resolve conflicting recommendations on the same code region into one recommendation with an `arbitrationNote`, and classify each finding as `ship_blocker` or `follow_up`.

**Evidence:** Pending. **Status:** Not verified.

## FR-017

Severity MUST be calibrated to the configured criticality tier using exactly these bars:

**Evidence:** Pending. **Status:** Not verified.

## FR-018

Unless the run configuration explicitly enables style findings, no finding may be emitted whose sole complaint is formatting, indentation, or naming preference — at any severity.

**Evidence:** Pending. **Status:** Not verified.

## FR-019

The system MUST emit two artifacts per successful run: (a) `review-report.json` containing exactly the documented contract fields — `runId`, `mode`, `criticalityTier`, `baseCommitSha` (diff mode only), `headCommitSha`, `verdict`, `summary`, `shipBlockers`, `followUps`, `deterministicFindingsCount`, `disprovenCandidatesCount`, `activatedLenses` — and (b) a Markdown summary containing: run identity and commits, verdict, counts (ship blockers, follow-ups, deterministic findings, disproven candidates), the activated lens list, the full findings list with severity and file/line location, and any coverage gaps (checks that did not run; absent repository guidance; over-limit single-file slices).

**Evidence:** Pending. **Status:** Not verified.

## FR-020

`verdict` MUST be `"request_changes"` if and only if `shipBlockers` is non-empty; otherwise it MUST be `"approve"`.

**Evidence:** Pending. **Status:** Not verified.

## FR-021

The report MUST be consumable by the downstream fixer by reading `review-report.json` alone — no Markdown parsing, no side-channel data. Every finding in the report MUST carry `suggestedFix` and `verificationCheck`, which is what the fixer acts on. The handshake MUST stop after at most 2 re-review rounds.

**Evidence:** Pending. **Status:** Not verified.

## FR-022

All model outputs MUST be validated against strict runtime schemas before use; malformed output MAY be retried exactly once, after which the run fails cleanly per the Edge Cases section.

**Evidence:** Partial: schema tests validate strict models and `tests/test_worker_budget.py` exercises one retry; real model output and full worker integration remain unverified. **Status:** Not verified.

## FR-023

The system MUST be strictly read-only toward the reviewed repository: no file writes, patches, formatting, or deletions, and no branch creation, switching, or deletion — in any mode, at any pipeline stage, in any handshake round. Attempted writes MUST be blocked, not merely discouraged.

**Evidence:** Pending. **Status:** Not verified.

## FR-024

Every model-driven worker (each lens, each verifier, the arbitrator, the partitioner, the triage step) MUST have a wall-clock timeout and a maximum tool-call count configured before the run starts; exceeding either aborts that worker and fails the run with an explicit error (per Edge Cases).

**Evidence:** Partial: `tests/test_worker_budget.py` tests cooperative time/call limits; forced termination and end-to-end worker enforcement remain unverified. **Status:** Not verified.

## FR-025

The following MUST be deterministic Python control-plane logic, never model-decided: slicing, surface-manifest computation, the FR-007 routing table, deterministic tool execution, worker scheduling, timeouts, retries, grounding validation, deduplication, and report schema validation.

**Evidence:** Pending. **Status:** Not verified.

## SC-001

100% of emitted reports validate against the documented report contract, in every run and every mode — zero contract violations across the test suite.

**Evidence:** Pending. **Status:** Not verified.

## SC-002

100% of findings in emitted reports cite a file path that exists and an in-range line span — zero findings reference nonexistent code locations across the test suite.

**Evidence:** Pending. **Status:** Not verified.

## SC-003

On a fixture suite of at least 10 seeded candidates (at least 5 of which are upstream-guarded false positives and at least 5 of which are true defects): at least 90% of the false positives are dropped by adversarial verification, and all 5 true defects appear in the final report.

**Evidence:** Pending. **Status:** Not verified.

## SC-004

With model-added lenses disabled, activated lens sets match the FR-007 routing table exactly in 100% of fixture runs — including: test-only change → exactly `{correctness_domain, verification_maintainability}`; multi-surface change → the exact union of its flags' lenses; and no run ever activates all six lenses for a change whose manifest sets only one flag.

**Evidence:** Partial: `tests/test_routing.py` covers routing inputs; manifest detection, integrated pipeline, and the full fixture matrix remain unverified. **Status:** Not verified.

## SC-005

Zero repository mutations across all runs: 100% of runs leave reviewed files and git state byte-for-byte unchanged (verified by pre/post hash and `git status` comparison).

**Evidence:** Pending. **Status:** Not verified.

## SC-006

100% of runs terminate within their configured wall-clock and tool-call budgets, ending in either a complete valid report or an explicit named-worker error — zero hangs, zero partial reports.

**Evidence:** Pending. **Status:** Not verified.

## SC-007

Zero contradictory ship blockers on the same code region across the test suite — every cross-lens conflict is resolved into a single recommendation carrying an `arbitrationNote`.

**Evidence:** Pending. **Status:** Not verified.

## SC-008

100% of clean fixture runs (no seeded defects) yield `verdict: "approve"` with empty `shipBlockers` and `followUps`, and zero style-only findings under default configuration.

**Evidence:** Pending. **Status:** Not verified.

## SC-009

On a fixture repository, cold mode produces slices that are non-overlapping, cover 100% of reviewable files, and have every slice within its configured scope limit — zero uncovered, zero duplicated, zero oversized slices.

**Evidence:** Pending. **Status:** Not verified.

## SC-010

100% of gated handshake runs stop after the initial review plus at most 2 re-reviews, regardless of remaining ship blockers.

**Evidence:** Pending. **Status:** Not verified.

## SC-011

100% of emitted ship blockers contain all six required fields (file, line range, failure scenario, evidence, suggested fix, verification check); in acceptance testing with at least 3 human reviewers, at least 90% of sampled ship blockers are rated "actionable without opening the code."

**Evidence:** Pending. **Status:** Not verified.
