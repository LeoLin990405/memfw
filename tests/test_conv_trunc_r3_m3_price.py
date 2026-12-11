"""R3 / M3: an integer price that cannot be a finite float is ``bad_option``.

``math.isfinite(10**309)`` raises ``OverflowError``. Status must return the
config code instead of letting that exception out.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from memfw.conversations.backends import backend_status
from memfw.ports.models import BackendUnavailable

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import Settings  # noqa: E402

HUGE = 10**309
_FACTORY = "memfw_adapter_deepseek:factory"


@pytest.mark.parametrize("field", ("price_in_per_mtok", "price_out_per_mtok"))
@pytest.mark.parametrize("bad", (HUGE, -HUGE))
def test_non_finite_integer_price_is_bad_option(field: str, bad: int) -> None:
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options({field: bad})
    assert raised.value.code == "bad_option"


def test_yaml_huge_integer_price_status_is_bad_option(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-key-0000-not-real")
    text = "price_in_per_mtok: 1" + "0" * 309 + "\nprice_out_per_mtok: -1" + "0" * 309 + "\n"
    options = yaml.safe_load(text)
    assert options["price_in_per_mtok"] == HUGE
    assert options["price_out_per_mtok"] == -HUGE
    status = backend_status(
        {
            "conversations": {
                "backend": _FACTORY,
                "cloud": True,
                "options": options,
            }
        }
    )
    assert status is not None
    assert status["state"] == "degraded"
    assert status["reason"] == "unavailable:bad_option"
