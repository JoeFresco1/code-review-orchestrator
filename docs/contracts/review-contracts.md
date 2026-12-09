# Code Review Contracts: Schemas & Role Mandates

## 1. Run Configuration & Surface Manifest

```typescript
export type ReviewMode = "diff" | "cold_repo";
export type CriticalityTier = "prototype" | "standard" | "mission_critical";

export type LensId =
  | "correctness_domain"
  | "security_trust"
  | "reliability_perf"
  | "data_migrations"
  | "ops_rollout"
  | "verification_maintainability";

export interface SurfaceManifest {
  touchesAuthOrPermissions: boolean;
  touchesExternalInputOrQueries: boolean;
  touchesSecretsOrPii: boolean;
  touchesDbSchemaOrMigrations: boolean;
  touchesExternalIoOrQueues: boolean;
  touchesInfraEnvOrFlags: boolean;
  touchesTests: boolean;
  changedFilesCount: number;
  changedLinesCount: number;
}

export interface ReviewSlice {
  sliceId: string;                  // e.g., "slice-01-billing-webhook"
  title: string;
  mode: ReviewMode;
  targetFiles: string[];            // primary files in scope
  contextFiles: string[];           // callers, callees, schemas, route tables
  diffPatch?: string;               // populated in "diff" mode
  specContext?: string;             // linked spec.md or PR description
  manifest: SurfaceManifest;
}
```

## 2. Candidate & Verified Finding Schemas

```typescript
export type FindingSeverity = "ship_blocker" | "follow_up";

export type ReviewDimension =
  | "business_logic"
  | "edge_cases"
  | "modularity_design"
  | "simplicity"
  | "auth"
  | "input_validation_injection"
  | "secrets_privacy"
  | "error_handling_resilience"
  | "performance_resources"
  | "observability"
  | "safe_rollout"
  | "zero_downtime_migrations"
  | "config_env_parity"
  | "test_quality_failure_paths"
  | "readability_naming"
  | "docs_runbooks";

export interface CodeLocation {
  filePath: string;
  startLine: number;
  endLine: number;
}

export interface CandidateFinding {
  id: string;
  sliceId: string;
  lens: LensId;
  dimension: ReviewDimension;
  proposedSeverity: FindingSeverity;
  title: string;
  location: CodeLocation;
  failureScenario: string;          // concrete step-by-step trigger path
  evidence: string;                 // code/config proof inspected via tools
  suggestedFix: string;             // actionable fix guidance (no file edits)
  verificationCheck: string;        // test or command that proves the fix works
}

export interface DisproverVerdict {
  findingId: string;
  confirmed: boolean;
  rationale: string;                // why it holds or why it was disproven
  adjustedSeverity?: FindingSeverity;
}
```

## 3. Final Output Contract (`review-report.json`)
*Designed to be consumed both by humans/CI and directly by Spec-to-Build's Tier 1 Fixer.*

```typescript
export type ReviewVerdict = "approve" | "request_changes";

export interface FinalFinding {
  id: string;
  dimension: ReviewDimension;
  severity: FindingSeverity;
  title: string;
  location: CodeLocation;
  failureScenario: string;
  evidence: string;
  suggestedFix: string;
  verificationCheck: string;
  arbitrationNote?: string;         // present if Arbitrator resolved a cross-lens tradeoff
}

export interface ReviewReport {
  runId: string;
  mode: ReviewMode;
  criticalityTier: CriticalityTier;
  baseCommitSha?: string;
  headCommitSha: string;
  verdict: ReviewVerdict;           // "request_changes" iff shipBlockers.length > 0
  summary: string;
  shipBlockers: FinalFinding[];
  followUps: FinalFinding[];
  deterministicFindingsCount: number;
  disprovenCandidatesCount: number;
  activatedLenses: LensId[];
}
```

## 4. LLM Role Mandates

| Role | Inputs | Output | Hard Rules |
| :--- | :--- | :--- | :--- |
| **Subsystem Partitioner (Cold Mode)** | Repo file tree, entrypoints, schemas, infra files | `ReviewSlice[]` | Group tightly coupled modules together; keep each slice bounded in token/file scope. |
| **Triage Router** | `ReviewSlice` + `SurfaceManifest` + `AGENTS.md` | `LensId[]` | Activate only lenses warranted by the manifest/intent; always include `correctness_domain` on non-trivial code changes. |
| **Specialist Lenses (1..6)** | 1 `ReviewSlice` + deterministic pre-pass findings + read-only repo tools | `CandidateFinding[]` | Return `[]` (`NO_MATERIAL_FINDINGS`) when clean; every finding requires file/line proof and a concrete trigger path. |
| **Adversarial Disprover** | 1 `CandidateFinding` + read-only repo tools (fresh context) | `DisproverVerdict` | Act as a skeptical defender of the codebase; check upstream guards/middleware/callers and reject unproven claims. |
| **Staff Arbitrator** | All confirmed findings + deterministic findings + `AGENTS.md` + `criticalityTier` | `ReviewReport` | Deduplicate overlaps, resolve cross-dimension conflicts into one coherent fix, and enforce `ship_blocker` vs. `follow_up` bar. |