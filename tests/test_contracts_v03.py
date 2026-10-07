"""Contract v0.3 smoke tests.

These tests are intentionally independent of the v0.2 runtime tests: the
contract package can evolve behind a stable boundary without changing the
existing ``abs_lab`` behaviour.
"""
from __future__ import annotations

from core.contracts.openapi import export_openapi
from core.mock import MOCK_DATA, validate_mocks


def test_every_contract_mock_validates() -> None:
    validated = validate_mocks()
    assert set(validated) == set(MOCK_DATA)
    assert len(validated) >= 11


def test_openapi_contains_each_contract_mock_model() -> None:
    schemas = export_openapi()["components"]["schemas"]
    assert set(MOCK_DATA).issubset(schemas)
    assert schemas["ContextItem"]["type"] == "object"
