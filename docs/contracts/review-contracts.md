# Code Review Contracts: Schemas & Role Mandates

The Python type declarations below describe the existing JSON field names. Runtime validation must also enforce the documented invariants. The code blocks form one module.

## 1. Run Configuration & Surface Manifest

```python
from typing import Literal, NotRequired, TypedDict

ReviewMode = Literal["diff", "cold_repo"]
CriticalityTier = Literal["prototype", "standard", "mission_critical"]

LensId = Literal["correctness_domain", "security_trust", "reliability_perf", "data_migrations", "ops_rollout", "verification_maintainability"]

class SurfaceManifest(TypedDict):
    touchesAuthOrPermissions: bool
    touchesExternalInputOrQueries: bool
    touchesSecretsOrPii: bool
    touchesDbSchemaOrMigrations: bool
    touchesDataIntegrity: bool
    touchesExternalIoOrQueues: bool
    touchesInfraEnvOrFlags: bool
    touchesTests: bool
    changedFilesCount: int
    changedLinesCount: int

class ReviewSlice(TypedDict):
    sliceId: str  # e.g., "slice-01-billing-webhook"
    title: str
    mode: ReviewMode
    targetFiles: list[str]  # primary files in scope
    contextFiles: list[str]  # callers, callees, schemas, route tables
    diffPatch: NotRequired[str]  # populated in "diff" mode
    specContext: NotRequired[str]  # linked spec.md or PR description
    manifest: SurfaceManifest

```

## 2. Candidate & Verified Finding Schemas

```python
FindingSeverity = Literal["ship_blocker", "follow_up"]

ReviewDimension = Literal["business_logic", "edge_cases", "modularity_design", "simplicity", "auth", "input_validation_injection", "secrets_privacy", "error_handling_resilience", "performance_resources", "observability", "safe_rollout", "zero_downtime_migrations", "data_integrity", "config_env_parity", "test_quality_failure_paths", "readability_naming", "docs_runbooks"]

class CodeLocation(TypedDict):
    filePath: str
    startLine: int
    endLine: int

class CandidateFinding(TypedDict):
    id: str
    sliceId: str
    lens: LensId
    dimension: ReviewDimension
    proposedSeverity: FindingSeverity
    title: str
    location: CodeLocation
    failureScenario: str  # concrete step-by-step trigger path
    evidence: str  # code/config proof inspected via tools
    suggestedFix: str  # actionable fix guidance (no file edits)
    verificationCheck: str  # test or command that proves the fix works

class DisproverVerdict(TypedDict):
    findingId: str
    confirmed: bool
    rationale: str  # why it holds or why it was disproven
    adjustedSeverity: NotRequired[FindingSeverity]

```

## 3. Final Output Contract (`review-report.json`)
*Designed to be consumed both by humans/CI and directly by Spec-to-Build's Tier 1 Fixer.*

```python
ReviewVerdict = Literal["approve", "request_changes"]

class FinalFinding(TypedDict):
    id: str
    dimension: ReviewDimension
    severity: FindingSeverity
    title: str
    location: CodeLocation
    failureScenario: str
    evidence: str
    suggestedFix: str
    verificationCheck: str
    arbitrationNote: NotRequired[str]  # present if Arbitrator resolved a cross-lens tradeoff

class ReviewReport(TypedDict):
    runId: str
    mode: ReviewMode
    criticalityTier: CriticalityTier
    baseCommitSha: NotRequired[str]
    headCommitSha: str
    verdict: ReviewVerdict  # "request_changes" iff len(shipBlockers) > 0
    summary: str
    shipBlockers: list[FinalFinding]
    followUps: list[FinalFinding]
    deterministicFindingsCount: int
    disprovenCandidatesCount: int
    activatedLenses: list[LensId]

```

`data_integrity` covers broken application or persistent-data invariants; `zero_downtime_migrations` covers unsafe schema transitions. Consumers validating the `ReviewDimension` enum must accept the new literal.

## 4. LLM Role Mandates

| Role | Inputs | Output | Hard Rules |
| :--- | :--- | :--- | :--- |
| **Subsystem Partitioner (Cold Mode)** | Repo file tree, entrypoints, schemas, infra files | `list[ReviewSlice]` | Group tightly coupled modules together; keep each slice bounded in token/file scope. |
| **Triage Router** | `ReviewSlice` + `SurfaceManifest` + `AGENTS.md` | `list[LensId]` | Activate only lenses warranted by the manifest/intent; include `correctness_domain` for non-trivial changes and whenever `touchesTests` is true; include `data_migrations` when `touchesDataIntegrity` is true. |
| **Specialist Lenses (1..6)** | 1 `ReviewSlice` + deterministic pre-pass findings + read-only repo tools | `list[CandidateFinding]` | Return `[]` (`NO_MATERIAL_FINDINGS`) when clean; every finding requires file/line proof and a concrete trigger path. |
| **Adversarial Disprover** | 1 `CandidateFinding` + read-only repo tools (fresh context) | `DisproverVerdict` | Act as a skeptical defender of the codebase; check upstream guards/middleware/callers and reject unproven claims. |
| **Staff Arbitrator** | All confirmed findings + deterministic findings + `AGENTS.md` + `criticalityTier` | `ReviewReport` | Deduplicate overlaps, resolve cross-dimension conflicts into one coherent fix, and enforce `ship_blocker` vs. `follow_up` bar. |