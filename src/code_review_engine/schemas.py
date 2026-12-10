"""Strict runtime schemas for the review contract.

The field names and literals mirror ``docs/contracts/review-contracts.md``
exactly.  Models are strict Pydantic v2 models: unknown fields are rejected,
types are not coerced, and required evidence is non-empty.  File-system
grounding (does the path exist, is the line inside the file's line count) is
deliberately *not* performed here; that belongs to the grounding control step.

The enum literals are declared once as ``Literal`` aliases for Pydantic
fields; the inspectable tuples are derived from those aliases, so there is a
single source of truth for both runtime validation and introspection.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# Contract literals (T007)
# ---------------------------------------------------------------------------

ReviewMode = Literal["diff", "cold_repo"]
CriticalityTier = Literal["prototype", "standard", "mission_critical"]
LensId = Literal[
    "correctness_domain",
    "security_trust",
    "reliability_perf",
    "data_migrations",
    "ops_rollout",
    "verification_maintainability",
]
ReviewDimension = Literal[
    "business_logic",
    "edge_cases",
    "modularity_design",
    "simplicity",
    "auth",
    "input_validation_injection",
    "secrets_privacy",
    "error_handling_resilience",
    "performance_resources",
    "observability",
    "safe_rollout",
    "zero_downtime_migrations",
    "data_integrity",
    "config_env_parity",
    "test_quality_failure_paths",
    "readability_naming",
    "docs_runbooks",
]
FindingSeverity = Literal["ship_blocker", "follow_up"]
ReviewVerdict = Literal["approve", "request_changes"]

# The tuples are derived from the Literal aliases so the contract has one
# source of truth and remains inspectable without duplicating values.
REVIEW_MODES: tuple[str, ...] = get_args(ReviewMode)
CRITICALITY_TIERS: tuple[str, ...] = get_args(CriticalityTier)
LENS_IDS: tuple[str, ...] = get_args(LensId)
REVIEW_DIMENSIONS: tuple[str, ...] = get_args(ReviewDimension)
FINDING_SEVERITIES: tuple[str, ...] = get_args(FindingSeverity)
REVIEW_VERDICTS: tuple[str, ...] = get_args(ReviewVerdict)

# Fixed lens -> allowed-dimension mapping from FR-009.
LENS_DIMENSIONS: dict[str, frozenset[str]] = {
    "correctness_domain": frozenset(
        {"business_logic", "edge_cases", "modularity_design", "simplicity"}
    ),
    "security_trust": frozenset({"auth", "input_validation_injection", "secrets_privacy"}),
    "reliability_perf": frozenset({"error_handling_resilience", "performance_resources"}),
    "data_migrations": frozenset({"zero_downtime_migrations", "data_integrity"}),
    "ops_rollout": frozenset({"observability", "safe_rollout", "config_env_parity"}),
    "verification_maintainability": frozenset(
        {"test_quality_failure_paths", "readability_naming", "docs_runbooks"}
    ),
}


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must be a non-empty string")
    return value


NonEmptyStr = Annotated[str, AfterValidator(_non_blank)]


class _ContractModel(BaseModel):
    """Base for all contract models: exact fields only, no type coercion."""

    model_config = ConfigDict(extra="forbid", strict=True)

    def to_contract_dict(self) -> dict[str, Any]:
        """Return JSON-ready values, omitting absent optional (``None``) fields."""
        return self.model_dump(mode="json", exclude_none=True)

    def to_contract_json(self) -> str:
        """Serialize as JSON, omitting absent optional (``None``) fields."""
        return self.model_dump_json(exclude_none=True)


# ---------------------------------------------------------------------------
# Configuration and slicing models (T008)
# ---------------------------------------------------------------------------


class SurfaceManifest(_ContractModel):
    touchesAuthOrPermissions: bool
    touchesExternalInputOrQueries: bool
    touchesSecretsOrPii: bool
    touchesDbSchemaOrMigrations: bool
    touchesDataIntegrity: bool
    touchesExternalIoOrQueues: bool
    touchesInfraEnvOrFlags: bool
    touchesTests: bool
    changedFilesCount: int = Field(ge=0)
    changedLinesCount: int = Field(ge=0)


class ReviewSlice(_ContractModel):
    sliceId: NonEmptyStr
    title: NonEmptyStr
    mode: ReviewMode
    targetFiles: list[NonEmptyStr] = Field(min_length=1)
    contextFiles: list[NonEmptyStr]
    diffPatch: str | None = None
    specContext: str | None = None
    manifest: SurfaceManifest


# ---------------------------------------------------------------------------
# Finding models (T008)
# ---------------------------------------------------------------------------


class CodeLocation(_ContractModel):
    filePath: NonEmptyStr
    startLine: int = Field(ge=1)
    endLine: int = Field(ge=1)

    @model_validator(mode="after")
    def _lines_are_ordered(self) -> CodeLocation:
        if self.endLine < self.startLine:
            raise ValueError("endLine must be greater than or equal to startLine")
        return self


class CandidateFinding(_ContractModel):
    id: NonEmptyStr
    sliceId: NonEmptyStr
    lens: LensId
    dimension: ReviewDimension
    proposedSeverity: FindingSeverity
    title: NonEmptyStr
    location: CodeLocation
    failureScenario: NonEmptyStr
    evidence: NonEmptyStr
    suggestedFix: NonEmptyStr
    verificationCheck: NonEmptyStr

    @model_validator(mode="after")
    def _dimension_belongs_to_lens(self) -> CandidateFinding:
        allowed = LENS_DIMENSIONS[self.lens]
        if self.dimension not in allowed:
            raise ValueError(
                f"dimension {self.dimension!r} is not allowed for lens "
                f"{self.lens!r}; allowed: {sorted(allowed)}"
            )
        return self


class DisproverVerdict(_ContractModel):
    findingId: NonEmptyStr
    confirmed: bool
    rationale: NonEmptyStr
    adjustedSeverity: FindingSeverity | None = None


class FinalFinding(_ContractModel):
    id: NonEmptyStr
    dimension: ReviewDimension
    severity: FindingSeverity
    title: NonEmptyStr
    location: CodeLocation
    failureScenario: NonEmptyStr
    evidence: NonEmptyStr
    suggestedFix: NonEmptyStr
    verificationCheck: NonEmptyStr
    arbitrationNote: NonEmptyStr | None = None


class ReviewReport(_ContractModel):
    runId: NonEmptyStr
    mode: ReviewMode
    criticalityTier: CriticalityTier
    baseCommitSha: NonEmptyStr | None = None
    headCommitSha: NonEmptyStr
    verdict: ReviewVerdict
    summary: NonEmptyStr
    shipBlockers: list[FinalFinding]
    followUps: list[FinalFinding]
    deterministicFindingsCount: int = Field(ge=0)
    disprovenCandidatesCount: int = Field(ge=0)
    activatedLenses: list[LensId]

    @model_validator(mode="after")
    def _report_integrity(self) -> ReviewReport:
        if self.mode == "diff" and self.baseCommitSha is None:
            raise ValueError("baseCommitSha is required when mode is 'diff'")
        if self.mode == "cold_repo" and self.baseCommitSha is not None:
            raise ValueError("baseCommitSha must be absent when mode is 'cold_repo'")

        if (self.verdict == "request_changes") != bool(self.shipBlockers):
            raise ValueError(
                "verdict must be 'request_changes' if and only if shipBlockers is non-empty"
            )

        for finding in self.shipBlockers:
            if finding.severity != "ship_blocker":
                raise ValueError(f"ship blocker {finding.id!r} must have severity 'ship_blocker'")
        for finding in self.followUps:
            if finding.severity != "follow_up":
                raise ValueError(f"follow-up {finding.id!r} must have severity 'follow_up'")

        ids = [finding.id for finding in self.shipBlockers]
        ids.extend(finding.id for finding in self.followUps)
        if len(ids) != len(set(ids)):
            raise ValueError("final finding ids must be unique across the report")

        return self


__all__ = [
    "CRITICALITY_TIERS",
    "FINDING_SEVERITIES",
    "LENS_DIMENSIONS",
    "LENS_IDS",
    "REVIEW_DIMENSIONS",
    "REVIEW_MODES",
    "REVIEW_VERDICTS",
    "CandidateFinding",
    "CodeLocation",
    "CriticalityTier",
    "DisproverVerdict",
    "FindingSeverity",
    "FinalFinding",
    "LensId",
    "ReviewDimension",
    "ReviewMode",
    "ReviewReport",
    "ReviewSlice",
    "ReviewVerdict",
    "SurfaceManifest",
]
