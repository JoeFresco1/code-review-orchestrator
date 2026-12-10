"""Table-driven conformance tests for deterministic FR-007 lens routing."""

from __future__ import annotations

import pytest

from code_review_engine.routing import LENS_ORDER, route_lenses

ALL_LENSES = frozenset(LENS_ORDER)
FLAGS = (
    "touchesAuthOrPermissions",
    "touchesExternalInputOrQueries",
    "touchesSecretsOrPii",
    "touchesDbSchemaOrMigrations",
    "touchesDataIntegrity",
    "touchesExternalIoOrQueues",
    "touchesInfraEnvOrFlags",
    "touchesTests",
)


def make_flags(**true_flags: bool) -> dict[str, bool]:
    unknown = set(true_flags) - set(FLAGS)
    assert not unknown, f"unknown test flags: {sorted(unknown)}"
    return {flag: true_flags.get(flag, False) for flag in FLAGS}


def make_manifest(
    changed_files: object = 3,
    changed_lines: object = 42,
    **true_flags: bool,
) -> dict[str, object]:
    manifest: dict[str, object] = dict(make_flags(**true_flags))
    manifest["changedFilesCount"] = changed_files
    manifest["changedLinesCount"] = changed_lines
    return manifest


def as_set(result: tuple[str, ...]) -> set[str]:
    assert len(result) == len(set(result)), f"routing returned duplicates: {result}"
    return set(result)


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        ("touchesAuthOrPermissions", {"security_trust"}),
        ("touchesExternalInputOrQueries", {"security_trust"}),
        ("touchesSecretsOrPii", {"security_trust"}),
        ("touchesDbSchemaOrMigrations", {"data_migrations"}),
        ("touchesDataIntegrity", {"data_migrations"}),
        ("touchesExternalIoOrQueues", {"reliability_perf"}),
        ("touchesInfraEnvOrFlags", {"ops_rollout"}),
        ("touchesTests", {"correctness_domain", "verification_maintainability"}),
    ],
)
def test_each_single_flag_activates_only_its_lenses(flag: str, expected: set[str]) -> None:
    result = route_lenses(make_flags(**{flag: True}), non_trivial=False)

    assert as_set(result) == expected


@pytest.mark.parametrize("flag", FLAGS)
def test_single_flag_never_activates_every_lens(flag: str) -> None:
    result = route_lenses(make_flags(**{flag: True}), non_trivial=False)

    assert len(as_set(result)) < len(ALL_LENSES)


def test_all_false_flags_without_non_trivial_activate_nothing() -> None:
    result = route_lenses(make_flags(), non_trivial=False)

    assert result == ()


def test_non_trivial_change_activates_correctness_even_without_flags() -> None:
    result = route_lenses(make_flags(), non_trivial=True)

    assert as_set(result) == {"correctness_domain"}


def test_test_only_change_is_exactly_correctness_and_verification() -> None:
    result = route_lenses(make_flags(touchesTests=True), non_trivial=False)

    assert as_set(result) == {"correctness_domain", "verification_maintainability"}
    assert "security_trust" not in result
    assert "data_migrations" not in result
    assert "reliability_perf" not in result
    assert "ops_rollout" not in result


def test_non_trivial_test_change_does_not_add_unrelated_lenses() -> None:
    result = route_lenses(make_flags(touchesTests=True), non_trivial=True)

    assert as_set(result) == {"correctness_domain", "verification_maintainability"}


def test_multi_surface_union_is_exact() -> None:
    flags = make_flags(
        touchesAuthOrPermissions=True,
        touchesDbSchemaOrMigrations=True,
        touchesExternalIoOrQueues=True,
    )

    result = route_lenses(flags, non_trivial=True)

    assert as_set(result) == {
        "correctness_domain",
        "security_trust",
        "data_migrations",
        "reliability_perf",
    }


def test_all_flags_union_produces_all_six_lenses() -> None:
    flags = make_flags(**{flag: True for flag in FLAGS})

    result = route_lenses(flags, non_trivial=True)

    assert as_set(result) == ALL_LENSES


@pytest.mark.parametrize(
    ("true_flags", "expected"),
    [
        (
            {"touchesAuthOrPermissions": True, "touchesSecretsOrPii": True},
            {"security_trust"},
        ),
        (
            {
                "touchesDbSchemaOrMigrations": True,
                "touchesDataIntegrity": True,
            },
            {"data_migrations"},
        ),
        (
            {
                "touchesExternalInputOrQueries": True,
                "touchesInfraEnvOrFlags": True,
            },
            {"security_trust", "ops_rollout"},
        ),
        (
            {
                "touchesTests": True,
                "touchesExternalIoOrQueues": True,
            },
            {
                "correctness_domain",
                "verification_maintainability",
                "reliability_perf",
            },
        ),
    ],
)
def test_flag_combinations_union_without_duplicates(
    true_flags: dict[str, bool], expected: set[str]
) -> None:
    result = route_lenses(make_flags(**true_flags), non_trivial=False)

    assert as_set(result) == expected


def test_uncertain_data_integrity_forces_data_migrations_conservatively() -> None:
    result = route_lenses(
        make_flags(),
        non_trivial=False,
        data_integrity_uncertain=True,
    )

    assert as_set(result) == {"data_migrations"}


def test_uncertain_data_integrity_adds_to_mandatory_set() -> None:
    result = route_lenses(
        make_flags(touchesAuthOrPermissions=True),
        non_trivial=False,
        data_integrity_uncertain=True,
    )

    assert as_set(result) == {"security_trust", "data_migrations"}


def test_additions_are_add_only_and_cannot_remove_mandatory_lenses() -> None:
    result = route_lenses(
        make_flags(touchesAuthOrPermissions=True),
        non_trivial=False,
        additional_lenses=["ops_rollout"],
    )

    assert as_set(result) == {"security_trust", "ops_rollout"}


def test_addition_can_add_correctness_when_no_rule_mandates_it() -> None:
    result = route_lenses(
        make_flags(),
        non_trivial=False,
        additional_lenses=["correctness_domain"],
    )

    assert as_set(result) == {"correctness_domain"}


def test_additions_that_repeat_mandatory_lenses_are_deduplicated() -> None:
    result = route_lenses(
        make_flags(touchesDbSchemaOrMigrations=True),
        non_trivial=False,
        additional_lenses=[
            "data_migrations",
            "data_migrations",
            "ops_rollout",
        ],
    )

    assert as_set(result) == {"data_migrations", "ops_rollout"}


def test_addition_cannot_subtract_from_test_only_mandatory_set() -> None:
    result = route_lenses(
        make_flags(touchesTests=True),
        non_trivial=False,
        additional_lenses=["reliability_perf"],
    )

    assert as_set(result) == {
        "correctness_domain",
        "verification_maintainability",
        "reliability_perf",
    }


def test_output_order_is_canonical_and_stable() -> None:
    flags = make_flags(
        touchesTests=True,
        touchesInfraEnvOrFlags=True,
        touchesExternalIoOrQueues=True,
        touchesDbSchemaOrMigrations=True,
        touchesSecretsOrPii=True,
    )
    first = route_lenses(flags, non_trivial=True)
    second = route_lenses(flags, non_trivial=True)

    assert first == second
    assert first == tuple(lens for lens in LENS_ORDER if lens in set(first))


def test_full_serialized_manifest_is_accepted() -> None:
    flags = make_flags(
        touchesAuthOrPermissions=True,
        touchesDbSchemaOrMigrations=True,
        touchesTests=True,
    )
    full_manifest = make_manifest(
        changed_files=2,
        changed_lines=87,
        touchesAuthOrPermissions=True,
        touchesDbSchemaOrMigrations=True,
        touchesTests=True,
    )

    assert route_lenses(full_manifest, non_trivial=False) == route_lenses(flags, non_trivial=False)


@pytest.mark.parametrize(
    ("changed_files", "changed_lines"),
    [(0, 0), (1, 0), (12, 345)],
)
def test_non_negative_manifest_counts_are_accepted(changed_files: int, changed_lines: int) -> None:
    manifest = make_manifest(
        changed_files=changed_files,
        changed_lines=changed_lines,
        touchesTests=True,
    )

    assert as_set(route_lenses(manifest, non_trivial=False)) == {
        "correctness_domain",
        "verification_maintainability",
    }


@pytest.mark.parametrize(
    ("count_key", "bad_value"),
    [
        ("changedFilesCount", -1),
        ("changedLinesCount", -5),
        ("changedFilesCount", 1.5),
        ("changedLinesCount", "3"),
        ("changedFilesCount", True),
        ("changedLinesCount", None),
    ],
)
def test_invalid_manifest_counts_are_rejected(count_key: str, bad_value: object) -> None:
    manifest = make_manifest(touchesTests=True)
    manifest[count_key] = bad_value

    with pytest.raises(ValueError, match=f"non-negative integers.*{count_key}"):
        route_lenses(manifest, non_trivial=False)


def test_manifest_counts_must_be_provided_together() -> None:
    manifest: dict[str, object] = dict(make_flags(touchesTests=True))
    manifest["changedFilesCount"] = 1

    with pytest.raises(ValueError, match="changedFilesCount.*provided together"):
        route_lenses(manifest, non_trivial=False)


def test_missing_surface_flag_is_rejected() -> None:
    flags = make_flags(touchesTests=True)
    del flags["touchesAuthOrPermissions"]

    with pytest.raises(ValueError, match="missing flags.*touchesAuthOrPermissions"):
        route_lenses(flags, non_trivial=False)


def test_unknown_surface_flag_is_rejected() -> None:
    manifest = make_manifest(touchesTests=True)
    manifest["notARealManifestField"] = True

    with pytest.raises(ValueError, match="unknown flags.*notARealManifestField"):
        route_lenses(manifest, non_trivial=False)


def test_non_boolean_surface_flag_value_is_rejected() -> None:
    flags: dict[str, object] = make_flags(touchesTests=True)
    flags["touchesTests"] = "yes"

    with pytest.raises(ValueError, match="must be booleans.*touchesTests"):
        route_lenses(flags, non_trivial=False)  # type: ignore[arg-type]


def test_non_mapping_surface_flags_are_rejected() -> None:
    with pytest.raises(TypeError, match="surface_flags must be a mapping"):
        route_lenses(["touchesTests"], non_trivial=False)  # type: ignore[arg-type]


def test_invalid_additional_lens_id_is_rejected() -> None:
    with pytest.raises(ValueError, match="invalid additional lens IDs.*style_cleanup"):
        route_lenses(
            make_flags(touchesTests=True),
            non_trivial=False,
            additional_lenses=["style_cleanup"],
        )


def test_additional_lens_string_is_not_accepted_as_one_lens() -> None:
    with pytest.raises(TypeError, match="not a single string"):
        route_lenses(
            make_flags(touchesTests=True),
            non_trivial=False,
            additional_lenses="security_trust",  # type: ignore[arg-type]
        )


def test_non_boolean_non_trivial_is_rejected() -> None:
    with pytest.raises(TypeError, match="non_trivial must be a bool"):
        route_lenses(
            make_flags(touchesTests=True),
            non_trivial=1,  # type: ignore[arg-type]
        )


def test_non_boolean_uncertainty_is_rejected() -> None:
    with pytest.raises(TypeError, match="data_integrity_uncertain must be a bool"):
        route_lenses(
            make_flags(touchesTests=True),
            non_trivial=False,
            data_integrity_uncertain="yes",  # type: ignore[arg-type]
        )
