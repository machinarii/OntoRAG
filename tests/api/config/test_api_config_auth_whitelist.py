"""The Ollama compatibility API is protected unless explicitly exempted."""

import sys

import pytest

from ontorag.api.config import parse_args


@pytest.mark.parametrize("api_key", ["", "synthetic-api-key"])
def test_default_whitelist_contains_only_health(monkeypatch, api_key):
    monkeypatch.setattr(sys, "argv", ["ontorag-server"])
    monkeypatch.delenv("WHITELIST_PATHS", raising=False)
    monkeypatch.setenv("ONTORAG_API_KEY", api_key)
    assert parse_args().whitelist_paths == "/health"


def test_operator_can_explicitly_exempt_ollama(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["ontorag-server"])
    monkeypatch.setenv("WHITELIST_PATHS", "/health,/api/*")
    assert parse_args().whitelist_paths == "/health,/api/*"
