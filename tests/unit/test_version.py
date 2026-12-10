"""Packaging and ``--version`` contract checks."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from code_review_engine import __version__
from code_review_engine.cli import CONTRACT_DATE, main

ROOT = Path(__file__).resolve().parents[2]


def test_version_flag_prints_version_and_contract_date(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])

    assert exc_info.value.code == 0
    expected = f"code-review {__version__} (contract {CONTRACT_DATE})"
    assert capsys.readouterr().out.strip() == expected


def test_pyproject_declares_installable_package() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert data["build-system"]["build-backend"] == "setuptools.build_meta"
    assert data["project"]["name"] == "code-review-engine"
    assert data["project"]["requires-python"] == ">=3.12"
    assert data["project"]["dynamic"] == ["version"]
    assert data["project"]["scripts"]["code-review"] == "code_review_engine.cli:main"
    assert (
        data["tool"]["setuptools"]["dynamic"]["version"]["attr"] == "code_review_engine.__version__"
    )
