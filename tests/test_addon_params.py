"""Configuration updates must not leave derived caches out of sync."""

from unittest.mock import Mock

import pytest

from ontorag.addon_params import ObservableAddonParams


@pytest.mark.parametrize("operation", ["update", "__ior__"])
def test_malformed_update_is_atomic(operation):
    changed = Mock()
    params = ObservableAddonParams(language="English", on_change=changed)
    with pytest.raises(ValueError):
        getattr(params, operation)(iter([("language", "French"), ("invalid",)]))
    assert params == {"language": "English"}
    changed.assert_not_called()
    getattr(params, operation)(iter([("language", "French")]))
    assert params == {"language": "French"}
    changed.assert_called_once_with()
