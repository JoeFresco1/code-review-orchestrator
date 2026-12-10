"""Deterministic lens routing for FR-007, FR-008, and FR-008a.

This module is pure control-plane logic: it performs no file inspection, model
calls, cold slicing, or repository access. Callers supply the eight surface
manifest booleans (with or without the two manifest counts), the explicit
non-trivial determination, optional model lens suggestions, and the
data-integrity uncertainty signal; the router returns the activated lens IDs.

The returned tuple is unique and always ordered by :data:`LENS_ORDER`, so the
same inputs produce the same output. Model-suggested lenses are add-only: they
can add a valid lens but can never remove a mandatory one. When the
data-integrity surface is uncertain, ``data_migrations`` is forced; recording
that uncertainty as a coverage note remains the caller's responsibility.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Literal, get_args

LensId = Literal[
    "correctness_domain",
    "security_trust",
    "reliability_perf",
    "data_migrations",
    "ops_rollout",
    "verification_maintainability",
]

# The eight boolean touch flags from the SurfaceManifest contract.
SURFACE_FLAG_KEYS: tuple[str, ...] = (
    "touchesAuthOrPermissions",
    "touchesExternalInputOrQueries",
    "touchesSecretsOrPii",
    "touchesDbSchemaOrMigrations",
    "touchesDataIntegrity",
    "touchesExternalIoOrQueues",
    "touchesInfraEnvOrFlags",
    "touchesTests",
)

# Canonical output order for deterministic reports, derived from the alias so
# lens literals are declared only once.
LENS_ORDER: tuple[LensId, ...] = get_args(LensId)

# FR-007 routing table: every true flag activates exactly these lenses.
_FLAG_ROUTES: Mapping[str, tuple[LensId, ...]] = {
    "touchesAuthOrPermissions": ("security_trust",),
    "touchesExternalInputOrQueries": ("security_trust",),
    "touchesSecretsOrPii": ("security_trust",),
    "touchesDbSchemaOrMigrations": ("data_migrations",),
    "touchesDataIntegrity": ("data_migrations",),
    "touchesExternalIoOrQueues": ("reliability_perf",),
    "touchesInfraEnvOrFlags": ("ops_rollout",),
    "touchesTests": ("correctness_domain", "verification_maintainability"),
}

SURFACE_COUNT_KEYS: tuple[str, ...] = ("changedFilesCount", "changedLinesCount")

_REQUIRED_FLAGS = frozenset(SURFACE_FLAG_KEYS)
_REQUIRED_COUNTS = frozenset(SURFACE_COUNT_KEYS)
_SURFACE_MANIFEST_KEYS = frozenset((*SURFACE_FLAG_KEYS, *SURFACE_COUNT_KEYS))
_VALID_LENSES = frozenset(LENS_ORDER)


def route_lenses(
    surface_flags: Mapping[str, object],
    *,
    non_trivial: bool,
    additional_lenses: Iterable[str] = (),
    data_integrity_uncertain: bool = False,
) -> tuple[LensId, ...]:
    """Return the deterministic, unique lens IDs mandated for one slice.

    Args:
        surface_flags: Mapping containing the eight ``SurfaceManifest`` boolean
            touch flags. It may optionally include both ``changedFilesCount``
            and ``changedLinesCount`` as non-negative integers. Missing,
            unknown, non-boolean, or invalid count entries are rejected.
        non_trivial: Whether the change is non-trivial. Non-trivial changes
            always activate ``correctness_domain``.
        additional_lenses: Optional add-only lens IDs suggested by model
            judgment. Unknown lens IDs are rejected. Suggestions can never
            remove a mandatory lens.
        data_integrity_uncertain: When the data-integrity surface cannot be
            determined, force ``data_migrations`` conservatively (FR-008a).

    Returns:
        A unique tuple of valid lens IDs in :data:`LENS_ORDER`.

    Raises:
        TypeError: If a value has the wrong container or scalar type.
        ValueError: If required flags are missing, unknown keys are supplied,
            flag values are not booleans, counts are invalid, or a lens ID is
            invalid.
    """
    _validate_surface_flags(surface_flags)
    _validate_bool("non_trivial", non_trivial)
    _validate_bool("data_integrity_uncertain", data_integrity_uncertain)
    additions = _validate_additional_lenses(additional_lenses)

    activated: set[LensId] = set()

    # FR-008: non-trivial changes and test changes activate correctness.
    if non_trivial or surface_flags["touchesTests"] is True:
        activated.add("correctness_domain")

    # FR-007: every true manifest flag contributes its mandated lenses.
    for flag, lenses in _FLAG_ROUTES.items():
        if surface_flags[flag] is True:
            activated.update(lenses)

    # FR-008a: uncertainty conservatively forces the data lens.
    if data_integrity_uncertain:
        activated.add("data_migrations")

    # Add-only model suggestions: union with the mandatory set.
    activated.update(additions)

    return tuple(lens for lens in LENS_ORDER if lens in activated)


def _validate_surface_flags(surface_flags: Mapping[str, object]) -> None:
    if not isinstance(surface_flags, Mapping):
        raise TypeError(
            "surface_flags must be a mapping of the eight SurfaceManifest flag booleans"
        )

    supplied_keys = set(surface_flags.keys())
    missing = _REQUIRED_FLAGS - supplied_keys
    unknown = supplied_keys - _SURFACE_MANIFEST_KEYS
    supplied_counts = supplied_keys & _REQUIRED_COUNTS

    problems: list[str] = []
    if missing:
        problems.append(f"missing flags: {sorted(missing)}")
    if unknown:
        problems.append(f"unknown flags: {sorted(map(repr, unknown))}")
    if supplied_counts and supplied_counts != _REQUIRED_COUNTS:
        problems.append("changedFilesCount and changedLinesCount must be provided together")
    if problems:
        raise ValueError("; ".join(problems))

    invalid_flags = sorted(
        flag for flag in SURFACE_FLAG_KEYS if type(surface_flags[flag]) is not bool
    )
    if invalid_flags:
        raise ValueError(
            f"surface flag values must be booleans; non-boolean flags: {invalid_flags}"
        )

    invalid_counts: list[str] = []
    for key in SURFACE_COUNT_KEYS:
        if key not in supplied_counts:
            continue
        value = surface_flags[key]
        if type(value) is not int or value < 0:
            invalid_counts.append(key)
    if invalid_counts:
        raise ValueError(
            "changedFilesCount and changedLinesCount must be non-negative integers; "
            f"invalid counts: {sorted(invalid_counts)}"
        )


def _validate_bool(name: str, value: object) -> None:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")


def _validate_additional_lenses(additional_lenses: Iterable[str]) -> set[LensId]:
    if isinstance(additional_lenses, str):
        raise TypeError("additional_lenses must be an iterable of lens IDs, not a single string")
    if not isinstance(additional_lenses, Iterable):
        raise TypeError("additional_lenses must be an iterable of lens IDs")

    validated: set[LensId] = set()
    invalid: list[str] = []
    for lens in additional_lenses:
        if not isinstance(lens, str) or lens not in _VALID_LENSES:
            invalid.append(repr(lens))
            continue
        validated.add(lens)

    if invalid:
        raise ValueError(
            f"invalid additional lens IDs: {sorted(invalid)}; valid IDs are {sorted(_VALID_LENSES)}"
        )
    return validated
