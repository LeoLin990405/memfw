"""Empty sensitivity field on the resolve branch (catalog-v1 §4).

A top-level sensitivity value that is whitespace or the string none/null
adds no level. Privacy public stays public.
"""

from __future__ import annotations

import pytest

from memfw.index import read_path
from memfw.ports.privacy import effective_level
from memfw.ports.reference._vault import parse_memory


def _memory(front: str):
    raw = f"---\nid: m1\nprivacy: public\n{front}\nversion: 1\n---\nbody\n".encode()
    memory = parse_memory("m1", raw)
    assert memory is not None, front
    return memory


@pytest.mark.parametrize("field", ["   ", "\t", "none", "null", " NONE ", "Null"])
def test_blank_or_none_sensitivity_field_is_absent(field: str) -> None:
    assert effective_level("public", (), sensitivity=field) == "public"
    assert read_path.effective_level("public", (), sensitivity=field) == "public"


@pytest.mark.parametrize(
    "tag",
    [
        '"sensitivity:"',
        "sensitivity:NONE",
        '"sensitivity: none"',
        "sensitivity:NULL",
        "sensitivity:null",
    ],
)
def test_empty_or_unliteral_sensitivity_tag_stays_unknown(tag: str) -> None:
    """The empty-field rule is the top-level field only. Tag class stays unknown."""

    memory = _memory(f"tags:\n- {tag}")
    assert memory.privacy_class() == "unknown"
    assert read_path.effective_level("public", memory.tags()) == "unknown"


def test_sensitivity_private_tag_stays_local_private() -> None:
    memory = _memory("tags:\n- sensitivity:private")
    assert memory.privacy_class() == "local-private"


def test_blank_sensitivity_field_stays_absent_on_the_reference_reader() -> None:
    memory = _memory('sensitivity: "   "')
    assert memory.privacy_class() == "none"
