"""Empty sensitivity field on the resolve branch (catalog-v1 §4).

A top-level sensitivity value that is whitespace or the string none/null
adds no level. Privacy public stays public.
"""

from __future__ import annotations

import pytest

from memfw.index import read_path
from memfw.ports.privacy import effective_level


@pytest.mark.parametrize("field", ["   ", "\t", "none", "null", " NONE ", "Null"])
def test_blank_or_none_sensitivity_field_is_absent(field: str) -> None:
    assert effective_level("public", (), sensitivity=field) == "public"
    assert read_path.effective_level("public", (), sensitivity=field) == "public"
