"""Schema contract tests for the review engine.

These tests exercise the strict Pydantic models in
``code_review_engine.schemas`` without touching the filesystem.  Grounding
against real repository files is intentionally out of scope here.
"""

from __future__ import annotations

import json
from typing import get_args

import pytest
from pydantic import ValidationError

from code_review_engine.schemas import (
    CRITICALITY_TIERS,
    FINDING_SEVERITIES,
    LENS_DIMENSIONS,
    LENS_IDS,
    REVIEW_DIMENSIONS,
    REVIEW_MODES,
    REVIEW_VERDICTS,
    CandidateFinding,
    CodeLocation,
    DisproverVerdict,
    FinalFinding,
    ReviewDimension,
    ReviewReport,
    ReviewSlice,
    SurfaceManifest,
)

REPORT_FIELDS = {
    "runId",
    "mode",
    "criticalityTier",
    "baseCommitSha",
    "headCommitSha",
    "verdict",
    "summary",
    "shipBlockers",
    "followUps",
    "deterministicFindingsCount",
    "disprovenCandidatesCount",
    "activatedLenses",
}

FINAL_FINDING_FIELDS = {
    "id",
    "dimension",
    "severity",
    "title",
    "location",
    "failureScenario",
    "evidence",
    "suggestedFix",
    "verificationCheck",
    "arbitrationNote",
}


def location(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "filePath": "src/app/service.py",
        "startLine": 10,
        "endLine": 12,
    }
    data.update(overrides)
    return data


def manifest(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "touchesAuthOrPermissions": False,
        "touchesExternalInputOrQueries": False,
        "touchesSecretsOrPii": False,
        "touchesDbSchemaOrMigrations": False,
        "touchesDataIntegrity": False,
        "touchesExternalIoOrQueues": False,
        "touchesInfraEnvOrFlags": False,
        "touchesTests": False,
        "changedFilesCount": 1,
        "changedLinesCount": 7,
    }
    data.update(overrides)
    return data


def candidate(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "id": "cand-slice-01-correctness_domain-1",
        "sliceId": "slice-01-billing",
        "lens": "correctness_domain",
        "dimension": "business_logic",
        "proposedSeverity": "ship_blocker",
        "title": "Webhook retry drops the refund id",
        "location": location(),
        "failureScenario": (
            "A duplicate webhook arrives; the retry branch overwrites the "
            "refund id with None and the refund is never issued."
        ),
        "evidence": (
            "src/app/service.py lines 10-12 assign None to refund_id on the "
            "retry path before the persistence call."
        ),
        "suggestedFix": "Preserve the existing refund id on the retry branch.",
        "verificationCheck": ("pytest tests/test_webhooks.py::test_retry_preserves_refund_id"),
    }
    data.update(overrides)
    return data


def final_finding(
    finding_id: str = "cand-slice-01-correctness_domain-1",
    severity: str = "ship_blocker",
    **overrides: object,
) -> dict[str, object]:
    data: dict[str, object] = {
        "id": finding_id,
        "dimension": "business_logic",
        "severity": severity,
        "title": "Webhook retry drops the refund id",
        "location": location(),
        "failureScenario": (
            "A duplicate webhook arrives; the retry branch overwrites the "
            "refund id with None and the refund is never issued."
        ),
        "evidence": "src/app/service.py lines 10-12 overwrite refund_id.",
        "suggestedFix": "Preserve the existing refund id on the retry branch.",
        "verificationCheck": ("pytest tests/test_webhooks.py::test_retry_preserves_refund_id"),
    }
    data.update(overrides)
    return data


def report(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "runId": "cr-20261210T120000Z-0123abcd",
        "mode": "diff",
        "criticalityTier": "standard",
        "baseCommitSha": "a" * 40,
        "headCommitSha": "b" * 40,
        "verdict": "approve",
        "summary": "No material findings.",
        "shipBlockers": [],
        "followUps": [],
        "deterministicFindingsCount": 0,
        "disprovenCandidatesCount": 0,
        "activatedLenses": ["correctness_domain"],
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# Literals and lens/dimension mapping
# ---------------------------------------------------------------------------


def test_contract_literals_are_exact() -> None:
    assert set(REVIEW_MODES) == {"diff", "cold_repo"}
    assert set(CRITICALITY_TIERS) == {
        "prototype",
        "standard",
        "mission_critical",
    }
    assert set(LENS_IDS) == {
        "correctness_domain",
        "security_trust",
        "reliability_perf",
        "data_migrations",
        "ops_rollout",
        "verification_maintainability",
    }
    assert len(REVIEW_DIMENSIONS) == 17
    assert set(REVIEW_DIMENSIONS) == {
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
    }
    assert set(FINDING_SEVERITIES) == {"ship_blocker", "follow_up"}
    assert set(REVIEW_VERDICTS) == {"approve", "request_changes"}

    assert set(get_args(ReviewDimension)) == set(REVIEW_DIMENSIONS)


def test_lens_mapping_covers_every_dimension_exactly_once() -> None:
    assert set(LENS_DIMENSIONS) == set(LENS_IDS)

    mapped = [dimension for dimensions in LENS_DIMENSIONS.values() for dimension in dimensions]
    assert len(mapped) == 17
    assert len(set(mapped)) == 17
    assert set(mapped) == set(REVIEW_DIMENSIONS)

    # The two literals called out by the contract changes.
    assert LENS_DIMENSIONS["data_migrations"] == {
        "zero_downtime_migrations",
        "data_integrity",
    }
    assert "test_quality_failure_paths" in LENS_DIMENSIONS["verification_maintainability"]


# ---------------------------------------------------------------------------
# SurfaceManifest and ReviewSlice
# ---------------------------------------------------------------------------


def test_surface_manifest_accepts_all_contract_fields() -> None:
    parsed = SurfaceManifest.model_validate(manifest())
    assert parsed.changedFilesCount == 1
    assert parsed.changedLinesCount == 7
    assert set(parsed.model_dump()) == set(manifest())


@pytest.mark.parametrize(
    "overrides",
    [
        {"changedFilesCount": -1},
        {"changedLinesCount": -1},
        {"changedFilesCount": "1"},
        {"touchesTests": 1},
        {"unexpectedFlag": True},
    ],
)
def test_surface_manifest_rejects_invalid_fields(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        SurfaceManifest.model_validate(manifest(**overrides))


def test_review_slice_optional_fields_are_omitted_when_absent() -> None:
    parsed = ReviewSlice.model_validate(
        {
            "sliceId": "slice-01-billing",
            "title": "Billing webhook",
            "mode": "diff",
            "targetFiles": ["src/app/service.py"],
            "contextFiles": ["src/app/models.py"],
            "manifest": manifest(),
        }
    )

    dumped = parsed.to_contract_dict()
    assert set(dumped) == {
        "sliceId",
        "title",
        "mode",
        "targetFiles",
        "contextFiles",
        "manifest",
    }
    assert "diffPatch" not in dumped
    assert "specContext" not in dumped


def test_review_slice_accepts_optional_context() -> None:
    parsed = ReviewSlice.model_validate(
        {
            "sliceId": "slice-01-billing",
            "title": "Billing webhook",
            "mode": "diff",
            "targetFiles": ["src/app/service.py"],
            "contextFiles": [],
            "diffPatch": "@@ -10,2 +10,3 @@",
            "specContext": "FR-002 requires changed files.",
            "manifest": manifest(),
        }
    )
    assert parsed.diffPatch == "@@ -10,2 +10,3 @@"
    assert parsed.specContext == "FR-002 requires changed files."


@pytest.mark.parametrize(
    "overrides",
    [
        {"mode": "full_repo"},
        {"targetFiles": []},
        {"targetFiles": [""]},
        {"title": "   "},
        {"extraSliceField": "nope"},
    ],
)
def test_review_slice_rejects_invalid_fields(
    overrides: dict[str, object],
) -> None:
    data: dict[str, object] = {
        "sliceId": "slice-01-billing",
        "title": "Billing webhook",
        "mode": "diff",
        "targetFiles": ["src/app/service.py"],
        "contextFiles": [],
        "manifest": manifest(),
    }
    data.update(overrides)
    with pytest.raises(ValidationError):
        ReviewSlice.model_validate(data)


# ---------------------------------------------------------------------------
# CodeLocation
# ---------------------------------------------------------------------------


def test_code_location_accepts_ordered_positive_lines() -> None:
    parsed = CodeLocation.model_validate(location(startLine=10, endLine=10))
    assert parsed.startLine == 10
    assert parsed.endLine == 10
    assert parsed.model_dump() == location(startLine=10, endLine=10)


@pytest.mark.parametrize(
    "overrides",
    [
        {"startLine": 0},
        {"startLine": -1},
        {"endLine": 0},
        {"startLine": 12, "endLine": 10},
        {"startLine": True},
        {"startLine": "10"},
        {"filePath": ""},
        {"filePath": "  "},
        {"startLine": 1, "endLine": 2, "lineCount": 10},
    ],
)
def test_code_location_rejects_invalid_locations(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        CodeLocation.model_validate(location(**overrides))


def test_code_location_does_not_validate_against_file_length() -> None:
    # Filesystem grounding happens later; the schema only enforces ordering.
    parsed = CodeLocation.model_validate(location(startLine=1, endLine=10_000_000))
    assert parsed.endLine == 10_000_000


# ---------------------------------------------------------------------------
# CandidateFinding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lens", "dimension"),
    [
        (lens, dimension)
        for lens, dimensions in LENS_DIMENSIONS.items()
        for dimension in sorted(dimensions)
    ],
)
def test_candidate_accepts_every_allowed_lens_dimension_pair(lens: str, dimension: str) -> None:
    parsed = CandidateFinding.model_validate(candidate(lens=lens, dimension=dimension))
    assert parsed.lens == lens
    assert parsed.dimension == dimension


def test_candidate_serializes_with_exact_contract_keys() -> None:
    parsed = CandidateFinding.model_validate(candidate())
    dumped = parsed.to_contract_dict()

    assert set(dumped) == {
        "id",
        "sliceId",
        "lens",
        "dimension",
        "proposedSeverity",
        "title",
        "location",
        "failureScenario",
        "evidence",
        "suggestedFix",
        "verificationCheck",
    }
    assert dumped["location"] == location()


def test_candidate_rejects_dimension_outside_lens() -> None:
    with pytest.raises(ValidationError, match="not allowed for lens"):
        CandidateFinding.model_validate(
            candidate(
                lens="correctness_domain",
                dimension="auth",
            )
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"lens": "unknown_lens"},
        {"lens": "data_migrations", "dimension": "business_logic"},
        {"dimension": "unknown_dimension"},
        {"proposedSeverity": "critical"},
        {"extraCandidateField": True},
    ],
)
def test_candidate_rejects_invalid_fields(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        CandidateFinding.model_validate(candidate(**overrides))


@pytest.mark.parametrize(
    "field",
    [
        "id",
        "sliceId",
        "title",
        "failureScenario",
        "evidence",
        "suggestedFix",
        "verificationCheck",
    ],
)
@pytest.mark.parametrize("blank", ["", "   "])
def test_candidate_requires_non_empty_evidence_strings(field: str, blank: str) -> None:
    with pytest.raises(ValidationError):
        CandidateFinding.model_validate(candidate(**{field: blank}))


# ---------------------------------------------------------------------------
# DisproverVerdict
# ---------------------------------------------------------------------------


def test_disprover_verdict_accepts_confirmed_and_adjusted_severity() -> None:
    parsed = DisproverVerdict.model_validate(
        {
            "findingId": "cand-slice-01-correctness_domain-1",
            "confirmed": True,
            "rationale": (
                "The retry branch at src/app/service.py:10-12 overwrites the "
                "refund id; no upstream guard restores it."
            ),
            "adjustedSeverity": "ship_blocker",
        }
    )
    assert parsed.confirmed is True
    assert parsed.adjustedSeverity == "ship_blocker"


def test_disprover_verdict_optional_severity_is_omitted() -> None:
    parsed = DisproverVerdict.model_validate(
        {
            "findingId": "cand-slice-01-correctness_domain-1",
            "confirmed": False,
            "rationale": "Middleware validates the refund id before this call.",
        }
    )
    dumped = parsed.to_contract_dict()
    assert set(dumped) == {"findingId", "confirmed", "rationale"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"findingId": ""},
        {"rationale": "   "},
        {"adjustedSeverity": "critical"},
        {"extraVerdictField": True},
        {"confirmed": 1},
    ],
)
def test_disprover_verdict_rejects_invalid_fields(
    overrides: dict[str, object],
) -> None:
    data: dict[str, object] = {
        "findingId": "cand-slice-01-correctness_domain-1",
        "confirmed": True,
        "rationale": "Confirmed by source inspection.",
    }
    data.update(overrides)
    with pytest.raises(ValidationError):
        DisproverVerdict.model_validate(data)


# ---------------------------------------------------------------------------
# FinalFinding
# ---------------------------------------------------------------------------


def test_final_finding_serializes_with_exact_contract_keys() -> None:
    parsed = FinalFinding.model_validate(final_finding())
    dumped = parsed.to_contract_dict()

    assert set(dumped) == FINAL_FINDING_FIELDS - {"arbitrationNote"}
    assert "lens" not in dumped
    assert "sliceId" not in dumped
    assert "proposedSeverity" not in dumped


def test_final_finding_keeps_optional_arbitration_note() -> None:
    parsed = FinalFinding.model_validate(
        final_finding(arbitrationNote="Merged simplicity and observability concerns.")
    )
    assert parsed.arbitrationNote == ("Merged simplicity and observability concerns.")


@pytest.mark.parametrize(
    "overrides",
    [
        {"severity": "critical"},
        {"dimension": "not_a_dimension"},
        {"lens": "correctness_domain"},
        {"sliceId": "slice-01-billing"},
        {"proposedSeverity": "ship_blocker"},
        {"arbitrationNote": "   "},
        {"evidence": ""},
    ],
)
def test_final_finding_rejects_invalid_or_invented_fields(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        FinalFinding.model_validate(final_finding(**overrides))


# ---------------------------------------------------------------------------
# ReviewReport
# ---------------------------------------------------------------------------


def test_report_approve_serializes_with_exact_contract_keys() -> None:
    parsed = ReviewReport.model_validate(report())
    dumped = parsed.to_contract_dict()

    assert set(dumped) == REPORT_FIELDS
    assert dumped["verdict"] == "approve"
    assert dumped["shipBlockers"] == []
    assert dumped["followUps"] == []


def test_report_includes_base_commit_in_diff_mode() -> None:
    parsed = ReviewReport.model_validate(report())
    dumped = parsed.to_contract_dict()
    assert dumped["baseCommitSha"] == "a" * 40


def test_report_accepts_cold_mode_without_base_commit() -> None:
    parsed = ReviewReport.model_validate(report(mode="cold_repo", baseCommitSha=None))
    dumped = parsed.to_contract_dict()
    assert dumped["mode"] == "cold_repo"
    assert "baseCommitSha" not in dumped


def test_report_accepts_cold_mode_with_base_commit_field_omitted() -> None:
    data = report(mode="cold_repo")
    del data["baseCommitSha"]
    parsed = ReviewReport.model_validate(data)
    assert parsed.baseCommitSha is None


@pytest.mark.parametrize(
    "data",
    [
        report(baseCommitSha=None),
        {key: value for key, value in report().items() if key != "baseCommitSha"},
    ],
)
def test_report_diff_mode_requires_base_commit(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="baseCommitSha is required"):
        ReviewReport.model_validate(data)


def test_report_cold_mode_rejects_base_commit() -> None:
    with pytest.raises(ValidationError, match="baseCommitSha must be absent"):
        ReviewReport.model_validate(report(mode="cold_repo", baseCommitSha="a" * 40))


def test_contract_export_omits_optional_none_fields() -> None:
    cold_report = ReviewReport.model_validate(report(mode="cold_repo", baseCommitSha=None))
    report_data = cold_report.to_contract_dict()
    assert "baseCommitSha" not in report_data
    assert "baseCommitSha" not in json.loads(cold_report.to_contract_json())

    finding = FinalFinding.model_validate(final_finding())
    assert "arbitrationNote" not in finding.to_contract_dict()

    verdict = DisproverVerdict.model_validate(
        {
            "findingId": "cand-slice-01-correctness_domain-1",
            "confirmed": False,
            "rationale": "Guarded upstream.",
        }
    )
    assert "adjustedSeverity" not in verdict.to_contract_dict()


def test_report_request_changes_requires_a_ship_blocker() -> None:
    parsed = ReviewReport.model_validate(
        report(
            verdict="request_changes",
            shipBlockers=[final_finding(severity="ship_blocker")],
        )
    )
    assert parsed.verdict == "request_changes"
    assert len(parsed.shipBlockers) == 1


def test_report_accepts_follow_ups_under_approve() -> None:
    parsed = ReviewReport.model_validate(
        report(
            verdict="approve",
            followUps=[final_finding(finding_id="follow-1", severity="follow_up")],
        )
    )
    assert parsed.followUps[0].severity == "follow_up"


@pytest.mark.parametrize(
    "overrides",
    [
        # verdict iff blockers
        {"verdict": "approve", "shipBlockers": [final_finding()]},
        {"verdict": "request_changes", "shipBlockers": []},
        # severity categories
        {
            "verdict": "request_changes",
            "shipBlockers": [final_finding(severity="follow_up")],
        },
        {
            "verdict": "approve",
            "followUps": [final_finding(severity="ship_blocker")],
        },
        # duplicate ids across lists
        {
            "verdict": "request_changes",
            "shipBlockers": [final_finding(finding_id="dup")],
            "followUps": [final_finding(finding_id="dup", severity="follow_up")],
        },
        # literals, counts, and extra fields
        {"mode": "full_repo"},
        {"criticalityTier": "critical"},
        {"verdict": "pass"},
        {"deterministicFindingsCount": -1},
        {"disprovenCandidatesCount": -1},
        {"deterministicFindingsCount": "0"},
        {"activatedLenses": ["not_a_lens"]},
        {"schemaVersion": 1},
        {"summary": ""},
        {"headCommitSha": ""},
    ],
)
def test_report_rejects_invalid_invariants_and_fields(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        ReviewReport.model_validate(report(**overrides))


def test_report_rejects_missing_required_field() -> None:
    data = report()
    del data["headCommitSha"]
    with pytest.raises(ValidationError):
        ReviewReport.model_validate(data)


def test_report_json_round_trip_is_stable() -> None:
    original = report(
        verdict="request_changes",
        shipBlockers=[final_finding()],
        followUps=[final_finding(finding_id="follow-1", severity="follow_up")],
        deterministicFindingsCount=2,
        disprovenCandidatesCount=3,
        activatedLenses=[
            "correctness_domain",
            "data_migrations",
            "verification_maintainability",
        ],
    )

    parsed = ReviewReport.model_validate_json(json.dumps(original))
    serialized = parsed.to_contract_json()
    reparsed = ReviewReport.model_validate_json(serialized)

    assert reparsed == parsed
    assert set(json.loads(serialized)) == REPORT_FIELDS
    assert json.loads(serialized)["shipBlockers"][0]["severity"] == "ship_blocker"
