"""Reserved names must be rejected before legacy workspace sanitization."""

import sys

import pytest

from ontorag.api.config import parse_args


@pytest.mark.parametrize("from_environment", [False, True])
def test_reserved_workspace_is_rejected(monkeypatch, from_environment):
    monkeypatch.delenv("WORKSPACE", raising=False)
    if from_environment:
        monkeypatch.setenv("WORKSPACE", "$configuration")
        argv = ["ontorag-server"]
    else:
        argv = ["ontorag-server", "--workspace", "$configuration"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(ValueError, match="reserved"):
        parse_args()


def test_previously_sanitized_workspace_remains_usable(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["ontorag-server", "--workspace", "_configuration"]
    )
    assert parse_args().workspace == "_configuration"
