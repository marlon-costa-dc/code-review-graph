"""The suite's ``CRG_`` scrub must not swallow the switches that select tests."""

from __future__ import annotations

import os

import pytest

from tests.conftest import pytest_configure


@pytest.mark.parametrize(
    "switch",
    [
        "CRG_CONCURRENCY_TESTS",
        "CRG_RUN_PACKAGING_TESTS",
        "CRG_SURFACE_TESTS",
        "CRG_UPGRADE_TEST",
    ],
)
def test_opt_in_switch_survives_the_host_settings_scrub(switch, monkeypatch):
    monkeypatch.setenv(switch, "1")
    monkeypatch.setenv("CRG_SHARED_DB", "/nonexistent/shared.db")

    pytest_configure(config=None)

    assert os.environ.get(switch) == "1"
    assert "CRG_SHARED_DB" not in os.environ
