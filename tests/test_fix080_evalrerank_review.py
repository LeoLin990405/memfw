"""Review follow-ups for the eval rerank arm (fix080/evalrerank).

EVT-4/5 says the validated endpoint is the address requested. These cases
passed validation on e0ab88f0 but urllib requested a different host string:
an empty userinfo (``http://@127.0.0.1/``), a percent sign in the host (IPv6
zone id), and non-ASCII text that fails only at request time. ``HttpRerank``
also re-validates its whole config, so a block that skipped
``validate_rerank_config`` gets the same default backend and rejections.
"""

from __future__ import annotations

from typing import Any

import pytest

from eval.tool import rerank

_GOOD = "http://127.0.0.1:8099/v1/rerank"


def _cfg(endpoint: str = _GOOD, **extra: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "endpoint": endpoint,
        "backend": "llama.cpp",
        "model": "fake-model",
        "timeout_seconds": 2,
        "candidates": 5,
    }
    cfg.update(extra)
    return cfg


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://@127.0.0.1:8099/v1/rerank",
        "http://:@127.0.0.1:8099/v1/rerank",
        "http://@localhost:8099/v1/rerank",
        "http://[::1%25evil]:8099/v1/rerank",
        "http://[::1%2540evil.com]/v1/rerank",
        "http://127.0.0.1:8099/v1/重排",
        "http://127.0.0.1:8099/v1/rerank?q=é",
    ],
    ids=[
        "empty-userinfo",
        "empty-user-pass",
        "empty-userinfo-localhost",
        "zone-id",
        "zone-id-at",
        "cjk-path",
        "latin1-query",
    ],
)
def test_endpoint_whose_requested_host_would_differ_is_rejected(endpoint: str) -> None:
    with pytest.raises(ValueError, match=r"^rerank_config_invalid:endpoint$"):
        rerank.validate_rerank_config(_cfg(endpoint))


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8099/v1/rerank",
        "http://[::1]:8099/v1/rerank",
        "https://localhost/v1/rerank?tag=7",
    ],
)
def test_plain_loopback_endpoints_still_pass(endpoint: str) -> None:
    assert rerank.validate_rerank_config(_cfg(endpoint))["endpoint"] == endpoint


def test_http_rerank_without_backend_defaults_to_llamacpp() -> None:
    cfg = rerank.validate_rerank_config(_cfg())
    del cfg["backend"]
    client = rerank.HttpRerank(cfg)
    assert client.config["backend"] == "llama.cpp"


@pytest.mark.parametrize("backend", [None, "TEI", "garbage", ""])
def test_http_rerank_rejects_a_bad_backend(backend: Any) -> None:
    cfg = rerank.validate_rerank_config(_cfg())
    cfg["backend"] = backend
    with pytest.raises(ValueError, match=r"^rerank_config_invalid:backend$"):
        rerank.HttpRerank(cfg)


def test_http_rerank_accepts_a_normalised_block_unchanged() -> None:
    cfg = rerank.validate_rerank_config(_cfg(backend="tei", batch_size=4, retries=0))
    assert rerank.HttpRerank(cfg).config == cfg
