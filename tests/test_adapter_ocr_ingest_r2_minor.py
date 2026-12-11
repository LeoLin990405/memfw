"""r2 regressions for the audit Minors fixed in this round (synthetic data only)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _src in (
    REPO_ROOT / "packages" / "memfw-mcp-stdio" / "src",
    REPO_ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from memfw_adapter_ocr_ingest.errors import OcrIngestError  # noqa: E402
from memfw_adapter_ocr_ingest.ingest import _parse_pdf_info  # noqa: E402
from memfw_mcp_stdio.parsing import ToolResult  # noqa: E402


def _info(payload: dict[str, object]) -> ToolResult:
    return ToolResult(payload=payload, raw_text=None, is_json=True)


@pytest.mark.parametrize("rec", ["ocr_submit", "pdf_text", "ocr_pdf", None])
def test_m6_pdf_info_without_words_per_page_is_bad_tool_result(rec: str | None) -> None:
    """Audit M-6 (i1_wpp_missing_rec_ocrsubmit): no words_per_page -> bad_tool_result,
    whatever recommendation says (``ocr_submit`` is not even a contract value)."""

    payload: dict[str, object] = {"pages": 3}
    if rec is not None:
        payload["recommendation"] = rec
    with pytest.raises(OcrIngestError) as info:
        _parse_pdf_info(_info(payload))
    assert info.value.code == "bad_tool_result"
    assert info.value.tool == "pdf_info"


@pytest.mark.parametrize(("wpp", "text_layer"), [(49.9, False), (50, True), (0, False)])
def test_m6_words_per_page_still_routes(wpp: float, text_layer: bool) -> None:
    assert _parse_pdf_info(_info({"pages": 2, "words_per_page": wpp})) == (2, text_layer)


def test_m7_server_argv_keeps_a_literal_double_dash() -> None:
    """Audit M-7: ``--server-command python fake.py -- -x`` is taken verbatim."""

    from memfw_adapter_ocr_ingest.cli import parse_args

    ns = parse_args(
        ["add", "x.pdf", "--candidates-dir", "c", "--server-command", "python", "f.py", "--", "-x"]
    )
    assert ns.server_command == ("python", "f.py", "--", "-x")
    ns = parse_args(["add", "x.pdf", "--server-command", "bin", "--title", "T", "--"])
    assert ns.server_command == ("bin", "--title", "T", "--")
    assert ns.title is None


def test_m5_job_timeout_beyond_timeout_max_is_invalid_config(tmp_path: Path) -> None:
    """Audit M-5: --job-timeout over threading.TIMEOUT_MAX is a usage error (exit 2)."""

    import threading

    from memfw_adapter_ocr_ingest.cli import main

    src = tmp_path / "x.pdf"
    src.write_bytes(b"%PDF-1.4 synthetic\n")
    big = str(threading.TIMEOUT_MAX * 10)
    rc = main(
        ["add", str(src), "--candidates-dir", str(tmp_path / "c"), "--job-timeout", big]
        + ["--server-command", sys.executable, "-c", "pass"]
    )
    assert rc == 2
    assert not (tmp_path / "c").exists()


def test_m5_huge_rpc_codes_do_not_reach_the_error_line_or_hide_the_reply() -> None:
    """Audit M-5: a 5000-digit JSON-RPC code is dropped, the reply still parses."""

    from memfw_mcp_stdio.parsing import parse_stdio_frame

    huge = "9" * 5000
    frame = ('{"jsonrpc":"2.0","id":3,"error":{"code":' + huge + ',"message":"x"}}\n').encode()
    msg = parse_stdio_frame(frame)
    assert msg is not None and msg["id"] == 3 and msg["error"]["code"] is None
    err = OcrIngestError("tool_error", tool="ocr_pdf", rpc_code=10**80)
    assert err.format_stderr_line() == "error: tool_error tool=ocr_pdf"
    assert OcrIngestError("tool_error", rpc_code=-32000).rpc_code == -32000
