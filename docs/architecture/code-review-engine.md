# Handoff: Code Review Graph Orchestrator (`code-review-engine`)

## 1. Objective
Build a strictly **read-only, evidence-verified Code Review Engine** capable of auditing both incremental branch diffs (`base..head`) and cold full-repository audits across all 17 engineering quality dimensions—without collapsing into noisy style nitpicks, empty-hands hallucinations, or conflicting recommendations.

### Core Design Thesis
1. **100% Read-Only & Purely Analytical:** The Code Review engine NEVER modifies repository files, creates branches, or runs its own repair loop. Its sole output is a strictly typed `review-report.json` (plus a human-readable Markdown summary). When fixes are desired, the outer meta-orchestrator pipes `review-report.json` directly into **Spec-to-Build's Tier 1 Fixer** on an isolated branch.
2. **Unified `ReviewSlice` Core:** Diff/PR reviews and Cold Full-Repo Audits share 100% of the investigation, disprover, and arbitration pipeline. They differ only in Step 1 (how the codebase is partitioned into bounded `ReviewSlice` units).
3. **Risk-Gated Activation (No Blind Specialist Fan-Out):** Deterministic surface profiling + lightweight triage wakes only the specialist lenses relevant to what was actually touched.
4. **Adversarial Disprover Gate:** Every candidate finding must survive a skeptical verifier with read-only repo tools before reaching the final report.
5. **Staff-Engineer Tradeoff Arbitrator:** Resolves head-on tensions across the 17 review areas (e.g., *Simplicity* vs. *Observability* / *Resilience*, or *Zero-Downtime Migrations* vs. *Readability*) using `AGENTS.md` and the repo's maturity tier.

---

## 2. The 17 Review Dimensions (Grouped into 6 Context-Aligned Lenses)

Instead of 17 fragmented micro-agents, lenses are grouped by the **context slice** they require:

| Specialist Lens | Covered Dimensions (from the 17) | Required Context Slice |
| :--- | :--- | :--- |
| **1. Correctness & Domain Fit** | Business logic & requirements; Edge cases & boundary conditions; Modularity & design fit; Simplicity | Linked `spec.md` / PR intent, callers & callees, core domain types |
| **2. Security & Trust Boundaries** | Auth & authorization; Input validation & injection defense; Secrets & data privacy | Route tables, auth middleware chain, tenant/role model, query builders |
| **3. Reliability & Resource Safety** | Error handling & resilience; Performance & resource management | External I/O, queues/workers, retry/timeout helpers, DB query plans/loops |
| **4. Data & Schema Evolution** | Zero-downtime migrations; Data integrity & invariants | DB schema, ORM models, application invariant enforcement, migration files, mixed-version deploy assumptions |
| **5. Operational & Rollout Readiness** | Observability; Safe rollout controls; Configuration & environment parity | Feature flags, `.env.example`, Docker/CI/Terraform manifests, logging/metrics |
| **6. Verification & Maintainability** | Test quality & failure-path coverage; Readability & naming; Documentation & runbooks | Diffed test suites, assertion quality, `AGENTS.md`, runbooks/READMEs |

The `data_migrations` lens covers `data_integrity` for broken application or persistent-data invariants and `zero_downtime_migrations` for unsafe schema transitions. Surface profiling must activate this lens for data invariant changes even when no migration changes. Test changes activate both `correctness_domain` and `verification_maintainability`.

---

## 3. Architecture Flow Diagram

```mermaid
flowchart TD
    subgraph intake["1. Mode-Specific Slicing (Code + Light Map)"]
        A{"Review Mode?"}
        A -- "Diff / Branch (base..head)" --> B1["Extract changed files + callers/callees + touched configs/schemas"]
        B1 --> C["Build 1..N bounded ReviewSlices + Surface Manifest"]
        A -- "Cold Full-Repo Audit" --> B2["Subsystem Partitioner: map entrypoints, domains, DB, jobs & infra"]
        B2 --> C
    end

    subgraph prepass["2. Deterministic Offload (Pure Code — Zero Tokens)"]
        C --> D["Run typecheck, linter, secret scanner, SAST (Semgrep) & migration analyzer"]
        D --> E["Attach deterministic findings as verified ground truth"]
    end

    subgraph investigate["3. Risk-Gated Specialist Investigation (Per Slice)"]
        E --> F["Triage Router: match Surface Manifest + intent to active Lenses (1..6)"]
        F --> G["Fan out active Specialist Lenses in parallel<br/>(Read-only repo tools: grep, read_file, git_blame;<br/>NO_MATERIAL_FINDINGS explicitly allowed)"]
        G --> H["Collect raw CandidateFindings"]
    end

    subgraph disprove["4. Adversarial Disprover Gate (Trust Filter)"]
        H --> I{"Any CandidateFindings?"}
        I -- "No" --> L
        I -- "Yes" --> J["Skeptical Disprover (per finding, read-only tools):<br/>Attempt to prove finding unreachable, guarded upstream, or irrelevant"]
        J --> K{"Proven real with file/line<br/>+ concrete trigger path?"}
        K -- "No (False Positive)" --> K1["Drop candidate & log rejection reason"]
        K -- "Yes (Verified)" --> L["VerifiedFindings pool"]
    end

    subgraph arbitrate["5. Cross-Slice Arbitration & Output (Once)"]
        L --> M["Staff-Engineer Arbitrator (Strong LLM + AGENTS.md + Repo Risk Tier):<br/>- Deduplicate across slices<br/>- Resolve cross-lens conflicts (e.g., Simplicity vs. Resilience)<br/>- Classify into ship_blocker vs. follow_up"]
        M --> N["Emit review-report.json + review-summary.md"]
        N --> O{"Caller policy & verdict?"}
        O -- "Standalone / Read-Only" --> P["Deliver report to human / CI"]
        O -- "Gating Spec-to-Build & ship_blockers > 0<br/>(round < max 2)" --> Q["Route review-report.json to Spec-to-Build Tier 1 Fixer"]
        Q -. "Re-run Diff Review on updated branch" .-> A
    end
```

---

## 4. Phased Implementation Plan

1. **Phase A — Contracts, Runner Skeleton & Deterministic Pre-Pass:**
   - Implement schemas in `CODE_REVIEW_CONTRACTS.md` (`ReviewSlice`, `SurfaceManifest`, `CandidateFinding`, `ReviewReport`).
   - Implement deterministic tool runner (typecheck, lint, secret scan, Semgrep, SQL/migration check) and convert tool outputs into verified findings.
   - Implement read-only repo tool sandbox (`read_file`, `grep_search`, `list_dir`, `git_log_blame`) with path traversal guards and output truncation.
2. **Phase B — Diff Slicer & Risk-Gated Triage Router:**
   - Build `base..head` diff slicer that resolves immediate callers/callees and generates a deterministic `SurfaceManifest` (e.g., `touchesAuth`, `touchesMigrations`, `touchesInfra`, `touchesExternalIO`).
   - Build Triage Router to activate only relevant Specialist Lenses from the 6 lens groups.
3. **Phase C — Specialist Lenses & Adversarial Disprover:**
   - Implement prompts and tool loops for the 6 Specialist Lenses, enforcing structured citations and `NO_MATERIAL_FINDINGS` when clean.
   - Implement the Adversarial Disprover worker with strict falsification instructions and file/line verification checks.
4. **Phase D — Cross-Slice Arbitrator & Spec-to-Build Integration:**
   - Implement Staff-Engineer Arbitrator with `AGENTS.md` and maturity-tier awareness (`prototype | standard | mission_critical`).
   - Emit `review-report.json` + `review-summary.md`, and wire the bounded (max 2 rounds) fix-and-recheck handshake with Spec-to-Build v2.
5. **Phase E — Cold Full-Repo Subsystem Partitioner:**
   - Add the Cold Repo mode adapter that partitions an entire codebase into bounded `ReviewSlice` units so full-repo audits reuse Phases A–D unchanged.

---

## 5. Definition of Done
- Diff mode runs end-to-end on a feature branch, activating only relevant lenses based on changed surfaces.
- Seeded false positives (e.g., validation handled upstream in middleware) are caught and dropped by the Adversarial Disprover.
- Conflicting recommendations between *Simplicity* and *Observability/Resilience* are cleanly resolved by the Arbitrator rather than emitted as contradictory blockers.
- `review-report.json` validates against strict runtime schemas and plugs directly into Spec-to-Build's Tier 1 Fixer without Code Review ever mutating git state.