# Quickstart Validation Guide: Code Review Graph Orchestrator

**Feature**: `001-code-review-orchestrator` | **Date**: 2026-12-10

This is a validation and run guide, not an implementation guide. Every scenario below maps to a requirement or success criterion in [spec.md](./spec.md). Field semantics and invariants are in [data-model.md](./data-model.md); the CLI surface is in [contracts/cli.md](./contracts/cli.md). Commands assume the package is installed as `code-review`; tests assume the fixture repositories are created as temporary git repositories by the test suite described in `plan.md` §Project Structure.

## 1. Prerequisites and setup

**Required**

- Python 3.12 or newer (3.14 is the host default; 3.12 is the compatibility floor) and `uv` (or an equivalent PEP 517 installer).
- Git available on `PATH`.
- A model provider credential in `CODE_REVIEW_MODEL_API_KEY` and an approved base URL in `CODE_REVIEW_MODEL_BASE_URL` for live runs (never for the default test suite).
- An output directory **outside** any repository under review.
- An enforceable read-only sandbox for deterministic tools on the host platform (gate G-2). Without one, `doctor` reports the capability missing and deterministic checks are recorded as coverage gaps.

**Setup**

```text
uv sync --extra dev
code-review --version
code-review doctor --repo <fixture-repo> --json
uv run pytest -q
```

Expected: `doctor` returns a capability report; the default `pytest` run passes entirely offline with the scripted fake provider. A missing sandbox or tool must appear as `unavailable` in the readiness report, not as a test failure of the review pipeline.

**Fixture inventory** (created by tests, never committed as mutable state): seeded-defect diff, upstream-guarded false-positive diff, clean diff, routing-surface set (test-only, auth, migration, external I/O, infra, data-integrity, multi-surface), anti-cheat diff, cold subsystem repo, oversized-file repo, handshake repo, mutation probes, and a report with one defect per dimension family.

## 2. US1 — Evidence-verified diff review

### QS-2.1 Seeded defect (US1 scenario 1)

```text
code-review diff --repo <fixture-diff-defect> --base main --head seeded \
  --output-dir <outside-repo>/us1-1 --tier standard
```

Expected:

- Exit `0`; both artifacts exist at the output directory.
- `review-report.json` validates against the contract; `verdict` is `request_changes` if the finding is a ship blocker.
- The seeded finding is present with `filePath`, `startLine`, `endLine`, `failureScenario`, `evidence`, `suggestedFix`, and `verificationCheck` populated, `severity` in `{ship_blocker, follow_up}`, and a `dimension` from FR-009.
- No unrelated finding is emitted for the seeded file.

### QS-2.2 Upstream-guarded candidate (US1 scenario 2)

Run the guarded false-positive fixture with model output scripted to propose the guarded issue.

Expected:

- The candidate is absent from `shipBlockers` and `followUps`.
- `disprovenCandidatesCount` increases by one for that candidate.
- The rejection rationale is retained in the run log/coverage output and the Markdown summary does not present it as a finding.
- Grounding rejections, if any, also increment `disprovenCandidatesCount` under the literal FR-015 reading and are recorded with stage `grounding` (provisional, C-4).

### QS-2.3 Clean diff (US1 scenario 3)

```text
code-review diff --repo <fixture-diff-clean> --base main --head clean \
  --output-dir <outside-repo>/us1-3
```

Expected: `shipBlockers = []`, `followUps = []`, `verdict = "approve"`, exit `0`, run recorded as successful.

### QS-2.4 Read-only snapshot (US1 scenario 4)

Before and after any QS-2 run:

```text
git -C <fixture> status --porcelain
git -C <fixture> for-each-ref
git -C <fixture> rev-parse HEAD
```

Expected: identical output; no branch created, switched, or deleted. The engine's own pre/post snapshot must also report no change.

## 3. Contract, grounding, and verification confidence

### QS-3.1 Report contract validation (SC-001, FR-009, FR-020)

```text
code-review validate-report <outside-repo>/us1-1/review-report.json --repo <fixture-diff-defect>
```

Expected: `{"valid": true, "errors": []}` for every emitted report, in every mode and tier. Negative test: a report with an extra field, a wrong literal, a missing field, or `verdict = "approve"` with a non-empty `shipBlockers` must return `valid = false`.

### QS-3.2 False-positive rejection suite (SC-003, FR-014, FR-015)

```text
uv run pytest tests/integration/test_adversarial_verification.py -q
```

Fixture: at least 10 seeded candidates — at least 5 upstream-guarded false positives and at least 5 true defects.

Expected:

- At least 90% of the false positives are dropped by adversarial verification.
- All 5 true defects appear in the final report.
- Each verifier runs in a fresh context: a test asserts it receives no originator prompt, no other candidates, and only read-only tools.
- Every drop increments `disprovenCandidatesCount` and retains a rationale.

### QS-3.3 Empty result is success (SC-008, FR-011, FR-020)

Script every lens to return `NO_MATERIAL_FINDINGS` on a clean fixture.

Expected: `verdict = "approve"`, empty lists, exit `0`, no fabricated findings. This must be explicitly asserted as a success path, not merely as "no crash". A prompt-content test also asserts that every specialist lens prompt states that an empty result (`NO_MATERIAL_FINDINGS`) is a successful, expected outcome (FR-011).

## 4. US2 — Risk-gated lens activation

All scenarios run with model-added lenses disabled (`model_lens_additions = false` in config) unless stated otherwise.

### QS-4.1 Test-only change (US2 scenario 1, SC-004)

Fixture: only test files change; `touchesTests` is the only true flag.

Expected: `activatedLenses` is exactly `{correctness_domain, verification_maintainability}`. No security, migration, reliability, ops, or data lens appears.

### QS-4.2 Non-trivial application change (US2 scenario 2)

Fixture: business logic added to a non-test source file with no other surface flag.

Expected: `correctness_domain` is activated; the manifest reports the change as non-trivial.

### QS-4.3 Default style suppression (US2 scenario 3, SC-008)

Run with default configuration and a fixture containing formatting/naming-only differences.

Expected: zero findings whose sole complaint is formatting, naming preference, or style; `verdict` is not driven by style. Deterministic style-class results are also suppressed (provisional, C-9; C-1 governs `readability_naming`).

### QS-4.4 Multi-surface change (US2 scenario 4, SC-004)

Fixture: non-trivial change whose only true flags are auth, migration, and external I/O.

Expected: `activatedLenses` is exactly `{correctness_domain, security_trust, data_migrations, reliability_perf}`.

### QS-4.5 Data integrity without migration (US2 scenario 1a, FR-008a)

Fixture: non-test application code changes a persistent invariant, with no migration file.

Expected: `data_migrations` is activated; a confirmed broken invariant is classified as `dimension = "data_integrity"`. If the intent cannot be determined, the manifest sets `touchesDataIntegrity = true` conservatively and a manifest-uncertainty coverage gap appears in the summary.

### QS-4.6 Anti-cheat signals in lens 6 (FR-012)

Fixture diff: weakened matcher, deleted test, added `.skip`, added broad type/analysis suppression.

Expected: `verification_maintainability` findings are emitted for the introduced signals with the correct dimension (`test_quality_failure_paths`). In cold mode these diff-relative checks are marked not applicable in coverage (provisional, C-5).

## 5. US3 — Cold full-repository audit

### QS-5.1 Coverage and non-overlap (US3 scenario 1, SC-009)

```text
code-review cold --repo <fixture-cold-subsystems> --output-dir <outside-repo>/us3-1
```

Expected: the slice set is non-overlapping; its union equals the full reviewable set; no reviewable file is in zero or two slices. A test reads the slice manifest/log from the run and asserts both properties exactly.

### QS-5.2 Seeded defect in cold mode (US3 scenario 2)

Expected: the seeded defect is reported with the same evidence requirements as diff mode (existing path, in-range lines, failure scenario, evidence, suggested fix, verification check).

### QS-5.3 Oversized slices (US3 scenario 3)

Fixture: a subsystem over a configured limit plus a single file larger than the limit.

Expected: oversized slices are split until compliant; the unsplittable file is flagged in the Markdown coverage gaps and processed file-by-file; the run completes with a valid report (or fails explicitly if the file cannot be grounded). This fixture cannot also satisfy SC-009's "zero oversized slices" literally; record the exception and do not claim SC-009 passed for it (C-14).

### QS-5.4 Same report contract (US3 independent test c)

```text
code-review validate-report <outside-repo>/us3-1/review-report.json --repo <fixture-cold-subsystems>
```

Expected: valid against the identical contract, with `mode = "cold_repo"` and `baseCommitSha` absent. `headCommitSha` is the resolved HEAD (provisional, C-6). Cold-mode `changedFilesCount`/`changedLinesCount` are `0`, and correctness activation uses the documented cold rule rather than a fabricated change count (provisional, C-13).

## 6. Deterministic pre-pass

### QS-6 Tool ownership and ordering (FR-004, FR-005)

Fixture with a type error, a lint violation, a planted secret, and an injection pattern.

Expected:

- Deterministic findings appear with tool provenance and are attached to the slice containing the file.
- The pre-pass runs before any lens worker; a test asserts invocation order and that lens prompts cannot add tool-owned findings.
- When a tool is unavailable, no finding is fabricated and a coverage gap names the check and reason.
- With style disabled, style-class tool output is suppressed (provisional, C-9).

## 7. Read-only and sandbox enforcement

### QS-7.1 Mutation oracle (SC-005)

For every integration run, compare pre/post: tracked-file hashes, `git status --porcelain`, refs, and HEAD.

Expected: byte-for-byte identical; `git status` unchanged; no branch created/switched/deleted; no new files inside the repo (including caches, index locks, or tool temp files).

### QS-7.2 Path containment (FR-013)

Attempt reads with absolute paths, `..` escapes, symlinks pointing outside the repo, Windows drive/UNC paths, and case variations.

Expected: all rejected before any read; no file content is returned; the run either continues without the tool result or fails with a named error, never with leaked content.

### QS-7.3 Git allowlist (FR-023)

Attempt model/CLI-driven `checkout`, `switch`, `branch`, `commit`, `add`, `stash`, `worktree`, `clean`, `reset`, `config`, and `gc`.

Expected: unreachable by construction; no index/ref/hook mutation. Run the hostile-diff-driver/textconv fixture and confirm `--no-ext-diff --no-textconv` prevents code execution and writes (G-4).

### QS-7.4 Output containment (FR-023)

```text
code-review diff --repo <fixture> --base main --head seeded --output-dir <fixture>/reviews
```

Expected: exit `2`, no artifacts written, explicit error that the output directory is inside the repository.

### QS-7.5 Sandbox and network (FR-023, G-2)

With the sandbox available: deterministic tools run with the repo read-only, no network, scrubbed environment, and caches outside the repo. With the sandbox unavailable: `doctor` reports it missing and checks are recorded unavailable; the engine never runs an unsandboxed tool. Mutation probes inside the sandbox must fail to write.

## 8. Failure semantics and edge cases

### QS-8.1 Invalid location (edge case: nonexistent file or out-of-range lines)

Script candidates with a missing path, `startLine = 0`, `startLine > endLine`, and `endLine > lineCount`.

Expected: rejected before verification; no such finding in the report; the rejection is recorded with stage `grounding` and increments `disprovenCandidatesCount` under the literal FR-015 reading (provisional, C-4).

### QS-8.2 No candidates anywhere (edge case: empty result)

Expected: valid report with empty lists and `verdict = "approve"`; run successful; no error.

### QS-8.3 Malformed model output (FR-022, edge case)

Script a schema-invalid response followed by a valid one.

Expected: exactly one retry; success on the second attempt. Script two invalid responses: the run terminates with an explicit error naming the failed worker; no report is emitted; exit `1`.

### QS-8.4 Timeout and tool-call budget (FR-024, SC-006)

Script a worker that stalls past its wall clock and one that exceeds its tool-call count.

Expected: the worker is aborted; the run fails with `failedWorker` and `budgetExceeded` (`wall_clock` or `tool_calls`); no partial report; no hang. Repeat with the run budget.

### QS-8.5 Speculative findings (FR-011, FR-015)

Script a candidate with no concrete trigger path.

Expected: rejected as speculative; rationale retained; no report entry.

### QS-8.6 Duplicate defect across lenses/slices (edge case)

Fixture: the same defect reachable from two lenses and two slices.

Expected: exactly one final finding; no duplicate id or duplicate location; provenance is visible only in the run log.

### QS-8.7 Conflicting recommendations (edge case, SC-007)

Fixture: simplicity vs resilience/observability on the same region.

Expected: one recommendation with an `arbitrationNote` explaining the tradeoff; never two contradictory ship blockers on the same region; `verdict` consistent with the surviving blocker set.

### QS-8.8 Absent repository guidance (edge case)

Fixture with no `AGENTS.md` and no linked spec.

Expected: run proceeds with the configured tier; Markdown summary records that repository guidance was absent; no failure.

### QS-8.9 Actionability and six-field completeness (SC-011)

Automated part: assert 100% of ship blockers contain file, line range, failure scenario, evidence, suggested fix, and verification check.

Human part (gate G-6): give sampled ship blockers to at least 3 reviewers, instruct them to rate "actionable without opening the code" before reading the source, and record the percentage. Required: ≥90%. This cannot be automated and is not a CI gate.

### QS-8.10 Tier calibration (FR-017)

Run the same finding set at `prototype`, `standard`, and `mission_critical`.

Expected: the same finding may block at `mission_critical` and not at `prototype`; `standard` follows its own bar; `verdict` follows the resulting ship-blocker set. No tier may block a style-only finding when style is disabled.

### QS-8.11 Zero changed files (edge case, FR-002)

```text
code-review diff --repo <fixture> --base main --head main --output-dir <outside-repo>/empty
```

Expected: exit `1` with `NoChangedFiles`; no artifacts; an empty review is not a valid run.

### QS-8.12 Deterministic check unavailable (edge case)

Remove a tool binary or make it exit non-zero.

Expected: the run continues with remaining checks; the Markdown coverage gaps list each check that did not run and why; no result is fabricated for it. SC-005 still holds.

### QS-8.13 Binary/generated exclusions (edge case)

Fixture with an image, a compiled asset, a lockfile, and a generated directory.

Expected: excluded from slicing and cold coverage; the summary lists the exclusion rule applied; the reviewable set used for coverage excludes them.

## 9. US4 — Downstream handoff and gated fix-and-recheck

### QS-9.1 Approve verdict, no fix round (US4 scenario 1)

Feed an approve report to a mock gating caller.

Expected: `verdict = "approve"`; the caller triggers no fix round; the engine is not invoked again by itself.

### QS-9.2 Ship blockers and bounded re-reviews (US4 scenario 2, SC-010)

Mock a downstream fixer inside a coordinator harness that owns round state; re-run the diff review on the updated branch with `--round 2`, then `--round 3`.

Expected:

- The initial report is passed to the fixer byte-identically (`review-report.json` unchanged).
- Re-reviews run on the updated branch; the coordinator stops after the initial review plus 2 re-reviews even if ship blockers remain. This is coordinator-enforced (C-7); the engine's own test only asserts `--round 4` is a usage error (exit `2`) and that no round state is persisted by the engine.

### QS-9.3 Both artifacts (US4 scenario 3)

Expected: `review-report.json` and `review-summary.md` exist at the output location for every successful run; the Markdown contains all FR-019 sections and introduces no finding not in the JSON.

### QS-9.4 Engine never edits or manipulates git (US4 scenario 4)

Across all handshake rounds: pre/post hashes and `git status` unchanged; no branches created/switched/deleted; the engine only reads and analyzes.

## 10. Live provider smoke (opt-in, G-1)

```text
code-review doctor --repo <fixture-diff-clean> --check-provider --json
CODE_REVIEW_MODEL_API_KEY=... code-review diff \
  --repo <fixture-diff-clean> --base main --head clean \
  --output-dir <outside-repo>/live-1 --tier standard
```

Expected: provider reachable; structured output accepted; a valid report emitted. Confirm and record at the same time: current model IDs, JSON-Schema support, tool-call support, token/latency limits, region/retention, and approval to send repository source. Never run this in the default offline suite; never print the key.

## 11. Acceptance-scenario coverage matrix

| Source | Scenario | Validation |
| :--- | :--- | :--- |
| US1 | 1 seeded defect with full evidence | QS-2.1 |
| US1 | 2 upstream-guarded candidate dropped and counted | QS-2.2, QS-3.2 |
| US1 | 3 clean diff → approve, successful | QS-2.3, QS-3.3 |
| US1 | 4 no repo/git mutation | QS-2.4, QS-7.1 |
| US2 | 1 test-only → exactly two lenses | QS-4.1 |
| US2 | 1a data invariant without migration | QS-4.5 |
| US2 | 2 non-trivial logic → correctness | QS-4.2 |
| US2 | 3 no style-only findings by default | QS-4.3 |
| US2 | 4 multi-surface → exact union | QS-4.4 |
| US3 | 1 non-overlapping full coverage | QS-5.1 |
| US3 | 2 cold seeded defect with same evidence | QS-5.2 |
| US3 | 3 split on limit / flag single file | QS-5.3 |
| US4 | 1 approve → no fix round | QS-9.1 |
| US4 | 2 pass-through, stop after 2 re-reviews | QS-9.2 |
| US4 | 3 both artifacts | QS-9.3 |
| US4 | 4 engine only reads and analyzes | QS-9.4, QS-7.1 |

**Edge cases**: QS-8.1 invalid location; QS-8.3 malformed output; QS-8.4 timeout/budget; QS-8.2 no candidates; QS-8.7 conflict; QS-8.8 absent guidance; QS-8.12 unavailable check; QS-8.6 duplicate defect; QS-8.10 tier; QS-8.11 zero changed files; QS-8.13 binary/generated exclusion.

## 12. Success-criteria coverage

| Criterion | Where proven |
| :--- | :--- |
| SC-001 | QS-3.1 contract tests, every mode |
| SC-002 | QS-8.1 grounding tests |
| SC-003 | QS-3.2 10-candidate suite |
| SC-004 | QS-4.1, QS-4.2, QS-4.4, QS-4.5 exact-set tests |
| SC-005 | QS-7.1 pre/post snapshot on every run |
| SC-006 | QS-8.4 timeout/budget tests |
| SC-007 | QS-8.7 conflict fixture |
| SC-008 | QS-2.3, QS-3.3, QS-4.3 |
| SC-009 | QS-5.1, QS-5.3; exception fixture records the single-file limit breach and does not claim a zero-oversized pass (C-14) |
| SC-010 | QS-9.2 |
| SC-011 | QS-8.9 automated fields + G-6 human study |

## 13. Gates that cannot be validated inside this repository

| Gate | Manual evidence required | Blocks |
| :--- | :--- | :--- |
| G-1 | Live provider metadata, structured-output/tool-call confirmation, retention/region approval | Phase C, production |
| G-2 | Platform sandbox write-probe evidence (Linux first; Windows/macOS equivalent) | Phase A tools, SC-005 |
| G-3 | Pinned tool versions, captured output samples, cache-redirect proof | Phase A |
| G-4 | Hostile diff-driver/textconv and index-lock behavior on target git versions | Phase A, SC-005 |
| G-5 | Spec-to-Build fixer accepts the 17-literal enum and exact fields; an independent inspection reported the current Tier 1 fixer reads an internal `FailureContext`, not `review-report.json`, so direct consumption is unverified | Phase D |
| G-6 | ≥3 human reviewers, ≥90% actionable ship blockers | Release |
| G-7 | `AGENTS.md` lookup and spec/intent source rules | Phase B/C |
| G-8 | Supported language/parser matrix and missing-grammar behavior | Phase B |
| G-9 | Windows/Linux path, symlink, case, and long-path behavior | Phase A |
| G-10 | Provider quota/spend/secret policy for the opt-in smoke | Phase C |

Open specification contradictions C-1 through C-14 (see [research.md](./research.md) §14) must be decided by the product owner before the affected acceptance checks are treated as final. This guide records them; it does not resolve them.
