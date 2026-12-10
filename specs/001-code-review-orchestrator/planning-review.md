# Planning review notes

This is an independent review of the worker's draft. It does not replace the specification or mark the plan accepted.

## Interpretation of flagged issues

- C-1/C-9: No user decision is needed: suppress style-only findings by default, including deterministic outputs; a materially misleading name backed by a concrete consequence may still be reviewed. Do not suppress non-style correctness diagnostics just because a linter produced them.
- C-2: FR-007 expressly permits model additions. Deterministic code owns mandatory routing and union; no model may remove mandatory lenses. Optional additions are a bounded advisory step. State this explicitly rather than blocking all work.
- C-3: FR-025 requires deterministic slicing, while the role table proposes a model partitioner. Preserve deterministic partitioning and validate coverage; model input cannot determine slices unless the product owner resolves that genuine conflict. The cold partition phase needs reconciliation, but other phases can proceed.
- C-4: FR-015 says every dropped candidate increments `disprovenCandidatesCount`; follow that wording, including grounding rejection, and record rationale separately.
- C-5: Diff-specific introduced-test checks are inapplicable when no baseline exists; cold mode can still assess current test quality. Record scope truthfully.
- C-6: Cold mode can resolve and pin repository HEAD for the required `headCommitSha`; no contract change required.
- C-7: The outer caller controls fixes and review rounds; enforce a maximum of two re-reviews in the gated coordinator, with explicit state passed per invocation or kept in the coordinator. Do not infer compliance from an unchecked caller-supplied integer.
- C-8/C-11: Map tool findings by semantic rule category, calibrate severity through the prescribed tiers, and fail or record a coverage gap if a rule cannot be classified; never fabricate a category or equate tool detection with proof of exploitability. Record any actual ambiguity exposed by tool integration.
- C-10/C-12: Run-level activated lenses can be the union across slices; report coverage gaps in Markdown as explicitly required, and document the limits for JSON-only downstream consumers.

## Verification gates

- Provider contract, sandbox, git safety, downstream compatibility, real defect detection and human review require evidence. Their absence is not a reason to claim success; it does not prevent independent foundational work.
- The checked-in plan's layered architecture, package choices and Python version need review for actual necessity, target environment, and contract fidelity. The default Python is 3.14 and the draft excludes 3.14; `uv python list --only-installed` confirms Python 3.12.14 is installed, so verify with that interpreter and justify the upper bound.
- The source's oversized-single-file fallback and strict bounds require careful explicit behavior: report exceptions rather than falsely claiming SC-009 passed for oversized inputs.

## Downstream compatibility observation

On 2026-12-10, CodeGraph inspection of the separate, dirty `Spec to Build Orchestrator` workspace found `src/dag/repair/ladder.py::invoke_tier1_fixer` accepts an internal `FailureContext` and constructs a provider request from failure logs and diff; the inspected function does not accept this project's `review-report.json` directly. Its current worktree is uncommitted and may be actively developed. Actual downstream compatibility and a bounded integration handshake remain unverified; do not alter that workspace or claim direct consumption on this evidence.

- C-13: In cold audits, `changedFilesCount` and `changedLinesCount` are change metrics with no diff, so set them to zero, not invented changed counts. Determine cold-slice correctness activation independently from whether it contains reviewable application code; document the mode-specific rule and verify seeded cold defects. This preserves the meaning of contract names while ensuring cold review is not silently skipped.
- Coordinator scope: a mock harness demonstrates a contract but does not establish the requested real Spec-to-Build handoff or bounded remediation/re-review workflow. Verify the actual external integration and its behavior before declaring FR-021 or SC-010 complete; do not treat an untrusted `--round` integer alone as enforcement.
