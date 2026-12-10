# CLI and Artifact Contract: Code Review Graph Orchestrator

**Feature**: `001-code-review-orchestrator` | **Date**: 2026-12-10

This contract defines the externally observable command-line interface and the two artifacts. `review-report.json` field names and invariants are authoritative in `docs/contracts/review-contracts.md` and are restated only where the CLI must enforce them. Internal ports (repository reader, model provider, tool registry, sandbox) are not public contracts and are documented in `plan.md` and `research.md`.

## 1. Commands

```text
code-review diff   --repo PATH --base REV --head REV --output-dir PATH [options]
code-review cold   --repo PATH --output-dir PATH [options]
code-review validate-report PATH [--repo PATH]
code-review doctor --repo PATH [options]
code-review --version
```

`diff` performs an incremental branch review over `base..head`. `cold` audits the whole repository. `validate-report` checks an existing file against the report contract and invariants without touching a repository. `doctor` reports environment readiness and never runs a review.

## 2. Options

### Shared by `diff` and `cold`

| Option | Type | Default | Rules |
| :--- | :--- | :--- | :--- |
| `--repo PATH` | path | required | Existing directory containing `.git`; resolved to a real path |
| `--output-dir PATH` | path | required (CLI or config) | Must resolve **outside** the repository; must be empty of artifacts or `--force` |
| `--tier {prototype,standard,mission_critical}` | enum | `standard` | Severity calibration target (FR-017) |
| `--spec PATH` | path | none | Readable file containing the linked specification; read as untrusted text. Inside or outside the repo is allowed; the engine never writes it |
| `--intent TEXT` | string | none | PR intent; untrusted text |
| `--config PATH` | path | none | TOML configuration; CLI flags override it |
| `--enable-style` | flag | off | Enables style-only findings (FR-018) |
| `--no-model-lens-add` | flag | additions enabled | Disables the add-only model lens suggestion; mandatory FR-007 routing is unaffected (provisional, C-2) |
| `--round N` | int | `1` | 1–3. 1 = initial review, 2–3 = caller-driven re-review. Metadata only; the engine rejects `>3` but the gated coordinator must enforce the stop rule (provisional, C-7) |
| `--fail-on-blocker` | flag | off | Exit `3` when the emitted verdict is `request_changes`; the report is still written |
| `--force` | flag | off | Allow overwriting existing artifacts in `--output-dir` |
| `--log-level {error,warn,info,debug}` | enum | `info` | Affects stderr only; `debug` must never print secrets or full source |

### `diff` only

| Option | Type | Default | Rules |
| :--- | :--- | :--- | :--- |
| `--base REV` | git rev | required | Resolvable commit/tag/branch; resolved to a SHA |
| `--head REV` | git rev | required | Resolvable; must not require checkout |

A diff with zero changed reviewable files fails with `NoChangedFiles` (exit `1`, no artifacts). `--base`/`--head` on `cold` is a usage error.

### `doctor`

| Option | Type | Rules |
| :--- | :--- | :--- |
| `--repo PATH` | path | Required; used to test read-only git access |
| `--check-provider` | flag | Performs a minimal provider metadata call; off by default |
| `--json` | flag | Machine-readable readiness report on stdout |

### `validate-report`

| Option | Type | Rules |
| :--- | :--- | :--- |
| `PATH` | path | Required; the report to validate |
| `--repo PATH` | path | Optional; when supplied, re-checks every finding location against the repository. Without it, structural and semantic invariants are checked but existence/in-range grounding cannot be re-proven |

`doctor` exits `0` when the review pipeline can run, even if some deterministic checks will be recorded as unavailable; `1` when a review-essential capability is missing (git, repository read access, or a requested provider check that fails); `2` on usage errors. A missing sandbox or tool is a warning in the capability report, not an exit-`1` condition, because the spec permits checks to be unavailable and recorded as coverage gaps. It never writes to the repository and never emits review artifacts.

## 3. Configuration file (TOML)

Optional; every key has a CLI equivalent where meaningful. Unknown keys are errors. Secrets are not permitted in this file.

```toml
tier = "standard"
enable_style = false
model_lens_additions = true          # --no-model-lens-add sets false
output_dir = "C:/reviews/out"        # or /var/tmp/reviews/out
max_target_files = 25
max_context_files = 60
max_patch_bytes = 524288
run_budget_seconds = 3600
parallel_lenses = 4

[models]
# Required in production. Defaults are provisional until gate G-1.
arbitrator = "gpt-4.1"
specialist = "gpt-4.1-mini"
verifier = "gpt-4.1-mini"
triage = "gpt-4.1-mini"        # add-only lens suggestion (C-2); omit when disabled
partitioner = "gpt-4.1-mini"   # advisory grouping only (C-3)

[budgets.specialist]
wall_clock_seconds = 300
max_tool_calls = 40
max_output_tokens = 4096

[budgets.verifier]
wall_clock_seconds = 300
max_tool_calls = 40
max_output_tokens = 4096

[budgets.arbitrator]
wall_clock_seconds = 600
max_tool_calls = 0
max_output_tokens = 8192
```

Precedence: CLI flag > config file > built-in default. Budgets must exist for every model role the run uses; missing required model IDs are a configuration error.

### Provider environment

| Variable | Required | Purpose |
| :--- | :--- | :--- |
| `CODE_REVIEW_MODEL_API_KEY` | production runs | Bearer credential; never logged, never written |
| `CODE_REVIEW_MODEL_BASE_URL` | no | OpenAI-compatible base URL; default `https://api.openai.com/v1` |

## 4. Exit codes

| Code | Meaning | Artifacts |
| :--- | :--- | :--- |
| `0` | Run completed and a valid report was emitted (verdict is in the report) | Both artifacts |
| `1` | Run failed: usage-independent operational error before a valid report (named worker/budget, provider, mutation detected, report validation failure, zero changed files) | None |
| `2` | Usage or configuration error detected before intake (bad flag, bad tier, output inside repo, unknown config key, round > 3) | None |
| `3` | Run completed with `request_changes` **and** `--fail-on-blocker` was supplied | Both artifacts |

Exit `3` never means "no report"; the report path is still on stdout. A failed run must not leave partial `review-report.json` or `review-summary.md`; stale artifacts from a previous run are never mistaken for this run because the output directory must be fresh unless `--force` is used.

## 5. Standard streams

- **stdout** on success: exactly one JSON object, no logs:

```json
{
  "runId": "cr-20261210T101500Z-1a2b3c4d",
  "mode": "diff",
  "verdict": "request_changes",
  "reportPath": "C:/reviews/out/review-report.json",
  "summaryPath": "C:/reviews/out/review-summary.md"
}
```

- **stdout** for `validate-report`: one JSON object `{"valid": true|false, "errors": [...]}`.
- **stdout** for `doctor --json`: one readiness object with `capabilities` and `blocking` arrays.
- **stderr**: structured logs, one JSON object per line, and on failure exactly one terminal error object:

```json
{
  "error": {
    "code": "WorkerTimeout",
    "message": "verifier for cand-... exceeded its 300s wall-clock budget",
    "phase": "verifying",
    "failedWorker": "verifier:cand-3f2a",
    "budgetExceeded": "wall_clock"
  }
}
```

Error codes are stable: `ConfigError`, `UsageError`, `RepositoryUnavailable`, `NoChangedFiles`, `ProviderError`, `WorkerSchemaFailure`, `WorkerTimeout`, `ToolBudgetExceeded`, `RunBudgetExceeded`, `RepositoryMutationDetected`, `ReportValidationError`, `InternalError`. Unavailable sandbox/tools are coverage gaps, not errors.

## 6. Artifacts

Exactly two files are produced per successful run, in `--output-dir`:

| File | Format | Contract |
| :--- | :--- | :--- |
| `review-report.json` | JSON (UTF-8, LF, two-space indent, stable key order) | `docs/contracts/review-contracts.md` §3 and `data-model.md` §11. Exactly the documented fields; no extra fields |
| `review-summary.md` | Markdown (UTF-8, LF) | FR-019 required sections below |

Write rules: both files are written atomically after full validation; no other durable files are created (logs are stderr only); existing artifacts are not overwritten without `--force`; the writer rejects an output directory that resolves inside the reviewed repository (FR-023).

### Markdown summary required sections

1. **Run identity** — `runId`, mode, criticality tier, base and head SHAs, round (when supplied), start/finish timestamps.
2. **Verdict** — `approve` or `request_changes`, with the ship-blocker count that justifies it.
3. **Counts** — ship blockers, follow-ups, deterministic findings, disproven candidates.
4. **Activated lenses** — the report's `activatedLenses` list.
5. **Findings** — every entry in `shipBlockers` and `followUps` with severity, title, `path:startLine-endLine`, and the remaining evidence fields (failure scenario, evidence, suggested fix, verification check, arbitration note when present).
6. **Coverage gaps** — each check that did not run and why, absent repository guidance, over-limit single-file slices, manifest uncertainties, exclusions, and reduced context. "None" when there are none.

The Markdown summary must not introduce findings, severities, or counts that are absent from `review-report.json`. Coverage gaps are the only summary-only content (C-12).

### Report invariants enforced by the CLI

- `verdict === "request_changes"` iff `shipBlockers.length > 0` (FR-020).
- `baseCommitSha` present iff `mode === "diff"` (FR-019).
- Every finding location exists and is in range at emission time (FR-010, SC-002).
- `activatedLenses` contains only unique `LensId` values and retains the mandatory set (FR-007; union semantics provisional, C-10).
- Ship blockers and follow-ups share no finding id; every finding has the six required evidence fields (FR-010, SC-011).
- `deterministicFindingsCount` and `disprovenCandidatesCount` are non-negative integers (counting semantics provisional, C-4).
- No finding whose sole complaint is style/formatting/naming preference when style is disabled (FR-018; deterministic scope provisional, C-9).

## 7. Handoff contract

- The downstream fixer consumes `review-report.json` alone (FR-021). No Markdown parsing, no side channel, no environment lookups.
- The engine never edits files, never creates/switches/deletes branches, and never invokes the fixer.
- For gated runs, the caller fixes on an isolated branch and invokes `code-review diff` again with `--round` incremented. The initial review is round 1; the gated coordinator must stop after rounds 2 and 3. The engine only rejects `--round > 3`; it cannot prove the cap from a stateless invocation (provisional, C-7).
- The engine re-reads `base`/`head` as supplied; it does not pull, fetch, or fast-forward.

## 8. Read-only guarantees exposed to the caller

1. Only `--output-dir` is written. Any attempt to write elsewhere, including tool caches, is a defect and is caught by the pre/post snapshot.
2. Git is used read-only: no ref, index, worktree, or hook mutation. If a mutation is detected, the run fails with `RepositoryMutationDetected` and emits no report.
3. Model-facing tools are limited to read, list, search, `git log`, and `git blame`, path-constrained to the repository root with output truncation (FR-013).
4. Deterministic checks run only in an enforceable sandbox with the repository read-only and no network; otherwise they are reported as unavailable (G-2).

## 9. Compatibility and versioning

- The report contract has no schema-version field. Consumers must rely on the documented field set; adding a field is a breaking change and requires updating `docs/contracts/review-contracts.md`.
- `ReviewDimension` now has 17 literals including `data_integrity`; downstream consumers must accept it (contracts §3 note; gate G-5).
- CLI flags listed here are the supported surface. Additional flags are additive; removing or renaming one is breaking.
- `--version` prints the package version and the contract document date; it does not print environment details or secrets.

## 10. Examples

```text
# Diff review, standard tier, artifacts outside the repo
code-review diff --repo C:/work/service --base main --head feature/x \
  --output-dir C:/reviews/service-feature-x --tier standard

# Diff review with linked spec and CI gating
code-review diff --repo /srv/app --base origin/main --head HEAD \
  --spec docs/spec.md --intent "Adds invoice export" \
  --output-dir /var/tmp/reviews/invoice-export-1 --fail-on-blocker

# Cold audit
code-review cold --repo /srv/app --output-dir /var/tmp/reviews/cold-2026-12-10 --tier mission_critical

# Re-review after a fixer round (round 2 of 3)
code-review diff --repo /srv/app --base origin/main --head fix/invoice-export \
  --output-dir /var/tmp/reviews/invoice-export-2 --round 2

# Validate a report received from another pipeline
code-review validate-report /var/tmp/reviews/invoice-export-1/review-report.json

# Readiness check before a production run
code-review doctor --repo /srv/app --check-provider --json
```

## 11. Unresolved contract questions

- The round input is a CLI-only mechanism required because the report contract has no round field and the engine keeps no history (C-7). Owner approval is required before it is treated as stable.
- Deterministic-finding dimension mapping, style filtering, and count semantics are not specified by the source documents (C-4, C-8, C-9, C-11). The CLI enforces the provisional semantics until those decisions are made.
- The `doctor` command is a planning addition to make external gates G-1–G-3 observable; it is not required by the spec and can be dropped without affecting FR coverage.
