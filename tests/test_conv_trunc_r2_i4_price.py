"""Price knobs must be finite and non-negative at load (R2 / I4).

NaN, +inf and -inf are ``bad_option``. A finite 0 is allowed.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest
import yaml

from memfw.conversations.backends import BackendRefused, load_backend
from memfw.ports.models import BackendUnavailable

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_deepseek import Settings, factory  # noqa: E402

TEST_KEY = "unit-test-key-0000-not-real"
_FACTORY = "memfw_adapter_deepseek:factory"

_YAML_NAN_INF = (
    "price_in_per_mtok: .nan\n"
    "price_out_per_mtok: .inf\n"
    "max_run_cost_usd: 0\n"
)


def test_yaml_dot_nan_is_float_nan() -> None:
    parsed = yaml.safe_load("price_in_per_mtok: .nan\nmax_run_cost_usd: 0\n")
    assert math.isnan(parsed["price_in_per_mtok"])
    assert parsed["max_run_cost_usd"] == 0


@pytest.mark.parametrize("field", ("price_in_per_mtok", "price_out_per_mtok"))
@pytest.mark.parametrize("bad", (math.nan, math.inf, -math.inf))
def test_non_finite_price_is_bad_option(field: str, bad: float) -> None:
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options({field: bad})
    assert raised.value.code == "bad_option"


def test_yaml_nan_and_inf_load_backend_without_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stand-in would see 0 requests: construction fails before a backend exists.
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    options = yaml.safe_load(_YAML_NAN_INF)
    assert math.isnan(options["price_in_per_mtok"])
    assert math.isinf(options["price_out_per_mtok"])
    with pytest.raises(BackendRefused) as raised:
        load_backend(_FACTORY, allow_cloud=True, options=options)
    assert raised.value.code == "unavailable:bad_option"
    assert "nan" not in str(raised.value).lower()


def test_yaml_nan_and_inf_factory_with_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", TEST_KEY)
    options = yaml.safe_load(_YAML_NAN_INF)
    with pytest.raises(BackendUnavailable) as raised:
        factory(options)
    assert raised.value.code == "bad_option"
    assert "nan" not in str(raised.value).lower()


def test_zero_prices_are_allowed() -> None:
    settings = Settings.from_options(
        {
            "price_in_per_mtok": 0.0,
            "price_out_per_mtok": 0,
            "max_run_cost_usd": 0,
        }
    )
    assert settings.price_in_per_mtok == 0.0
    assert settings.price_out_per_mtok == 0
    assert settings.max_run_cost_usd == 0.0
    assert math.isfinite(settings.price_in_per_mtok)
    assert math.isfinite(settings.price_out_per_mtok)


def test_negative_finite_price_is_bad_option() -> None:
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options({"price_in_per_mtok": -0.1})
    assert raised.value.code == "bad_option"


def test_yaml_negative_inf_price_out_is_bad_option() -> None:
    options = yaml.safe_load("price_out_per_mtok: -.inf\n")
    assert math.isinf(options["price_out_per_mtok"])
    assert options["price_out_per_mtok"] < 0
    with pytest.raises(BackendUnavailable) as raised:
        Settings.from_options(options)
    assert raised.value.code == "bad_option"
