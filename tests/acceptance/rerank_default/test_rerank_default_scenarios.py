"""Acceptance tests for OpenSpec change ``rerank-default-llamacpp`` (A2.10).

Requirement "Default rerank backend" (``specs/rerank/spec.md``), three
scenarios:

* **S1 enabled without backend** -- rerank enabled with an endpoint and no
  ``backend`` -> llama.cpp / Jina wire format at the configured
  ``/v1/rerank``;
* **S2 explicit tei kept** -- ``backend: tei`` -> TEI wire format;
* **S3 disabled unchanged** -- rerank not enabled -> no rerank request, recall
  output identical to before.

Contract lines used: ``rerank-http-v1.md`` §1.3 (default llama.cpp, the same
on library constructor, Mapping/notes adapter, ``memfw notes search`` and
``memfw-notes-mcp``), §1.4 (``backend`` only ``llama.cpp``/``tei``; case,
whitespace, empty and non-strings rejected; ``--rerank-backend``), §1.5 (old
``api_format`` / ``--rerank-format``: alone it selects, disagreeing with
``backend`` it is refused), §1.6 (endpoint URL used verbatim), §2.1–§2.3 (exact
body fields, ``top_n`` == batch size, no mixed fields), §7.1, §7.2, §7.10 (at
least one success case proves the order changed).

Every test names its scenario in the name prefix (``test_s1_`` / ``test_s2_``
/ ``test_s3_``); the ``backend`` boundary tests belong to S1/S2 because the
requirement that ``backend`` selects the wire format is what they pin.

Black box: the public surface was learnt from ``dir()``,
``inspect.signature`` and ``--help`` only; no implementation source was read.
All data is synthetic and lives in ``tmp_path``; the services are loopback
fakes; nothing is downloaded.
"""

from __future__ import annotations

from typing import Any

import pytest
from _rrdefault_helpers import (
    QUERY_WORD,
    FakeRerankService,
    assert_jina_requests,
    assert_tei_requests,
    backend_default,
    expected_by_weight,
    http_reranker_cls,
    ids,
    index_notes,
    make_candidates,
    make_hits,
    mcp_search_payload,
    proc_text,
    provider_cls,
    require_api_format_param,
    require_attr,
    require_backend_param,
    require_cli_option,
    require_mcp_option,
    rerank_module,
    result_paths,
    run_cli,
    run_mcp,
    search_args,
    sent_documents,
    weight_of,
)

QUERY = "a made-up rerank query"

#: §1.4: everything except ``llama.cpp`` / ``tei`` (and "not given") is refused.
BAD_BACKENDS_PY: list[Any] = [
    "",
    "   ",
    " tei",
    "tei ",
    "llama.cpp\n",
    "TEI",
    "Tei",
    "Llama.cpp",
    "LLAMA.CPP",
    "llamacpp",
    "llama_cpp",
    "jina",
    "unknown-backend",
    1,
    0,
    True,
    False,
    1.5,
    ["tei"],
    b"tei",
]

#: The same boundary on the command line (strings only: argv cannot carry a
#: non-string; "1" / "true" stand in for the non-string cases).
BAD_BACKENDS_ARGV = [
    "",
    "   ",
    " tei",
    "TEI",
    "Llama.cpp",
    "llamacpp",
    "jina",
    "unknown-backend",
    "1",
    "true",
]

#: §1.5: (backend, api_format) pairs that disagree.
CONFLICTS = [("tei", "jina"), ("llama.cpp", "tei")]
#: §1.5: pairs that agree, with the wire format they must produce.
AGREEING = [("llama.cpp", "jina", "jina"), ("tei", "tei", "tei")]


def _expect_order_changed(
    result_ids: list[Any], input_ids: list[Any], expected: list[Any], where: str
) -> None:
    assert result_ids == expected, (
        f"重排结果不是按假服务分数从高到低（契约 §4.2）：\n实际 {result_ids}\n"
        f"期望 {expected}\n请求：\n{where}"
    )
    assert result_ids != input_ids, (
        f"顺序没有变化（契约 §7.10 要求至少一条成功用例证明顺序真的变了）：{result_ids}"
    )


# ===========================================================================
# S1 -- enabled without backend -> llama.cpp / Jina at /v1/rerank
# ===========================================================================


def test_s1_library_default_is_jina_at_the_configured_v1_rerank(
    jina_service: FakeRerankService,
) -> None:
    """S1, library constructor (§1.3, §1.6, §2.1.4, §2.3, §7.2, §7.10).

    ``HttpReranker(endpoint, model=...)`` with no ``backend`` and no
    ``api_format``; five candidates, ``batch_size=2``: three Jina requests at
    exactly ``/v1/rerank`` with ``top_n`` 2, 2, 1, and the public pipeline
    really reorders.
    """
    cls = http_reranker_cls()
    require_backend_param(cls)
    api = rerank_module()
    pipeline = require_attr(api, "rerank_for_tier", why="契约 §1.2 的公开管道")
    candidates = make_candidates(5)
    reranker = cls(jina_service.url("/v1/rerank"), model="M-fake-1", batch_size=2)

    result = pipeline("balanced", QUERY, candidates, reranker=reranker)

    assert_jina_requests(
        jina_service, path="/v1/rerank", query=QUERY, batches=[2, 2, 1], model="M-fake-1"
    )
    assert sent_documents(jina_service) == [c["text"] for c in candidates], (
        f"documents 没有按输入顺序发送（契约 §2.1.2）：\n{jina_service.dump()}"
    )
    _expect_order_changed(
        ids(result), ids(candidates), expected_by_weight(candidates), jina_service.dump()
    )


def test_s1_library_default_backend_is_not_tei_in_the_signature() -> None:
    """S1, library constructor: the published default of ``backend`` (§1.3).

    The signature default must be "not given" (``None``) or ``"llama.cpp"``
    -- never ``"tei"``.  Read with ``inspect.signature`` (public metadata).
    """
    cls = http_reranker_cls()
    require_backend_param(cls)
    default = backend_default(cls)
    assert default in (None, "llama.cpp"), (
        f"HttpReranker 的 backend 默认值是 {default!r}，契约 §1.3 要求缺省为 llama.cpp"
    )


def test_s1_library_endpoint_path_is_used_verbatim(jina_service: FakeRerankService) -> None:
    """S1, §1.6: the configured URL is used as is, no path appended or rewritten.

    Two endpoints without a ``backend``: a prefixed ``/gw/x/v1/rerank`` and a
    bare ``/rerank``.  Both receive the Jina body at exactly that path -- the
    default backend is not inferred from the path.
    """
    cls = http_reranker_cls()
    require_backend_param(cls)
    candidates = make_candidates(3)

    cls(jina_service.url("/gw/x/v1/rerank"), model="M").rerank(QUERY, candidates)
    assert_jina_requests(jina_service, path="/gw/x/v1/rerank", query=QUERY, batches=[3])

    jina_service.seen.clear()
    cls(jina_service.url("/rerank"), model="M").rerank(QUERY, candidates)
    assert_jina_requests(jina_service, path="/rerank", query=QUERY, batches=[3])


@pytest.mark.parametrize("spelling", ["explicit-llama.cpp", "explicit-None"])
def test_s1_library_explicit_llama_cpp_and_none_match_the_default(
    jina_service: FakeRerankService, spelling: str
) -> None:
    """S1, §1.4: ``backend="llama.cpp"`` is accepted; explicit ``None`` == not given.

    Leo 2026-11-25 MX18-5 #1 closed the former gap: an explicit ``None`` on
    the library parameter is the same as not writing it and takes the §1.3
    default (llama.cpp / Jina) -- unconditionally, no longer derived from the
    signature default.  Other non-strings stay refused (BAD_BACKENDS_PY).
    """
    # contracts/rerank-http-v1.md §1.4, L12 (Leo 2026-11-25 MX18-5 #1):
    # 「库参数显式传 None 等同于没写，按第 3 条走默认；其他非字符串照旧拒绝」
    # before: None accepted only if the signature default is None (precondition assert);
    # after: None must construct and send the §1.3 default Jina body, whatever the signature says.
    cls = http_reranker_cls()
    require_backend_param(cls)
    value = "llama.cpp" if spelling == "explicit-llama.cpp" else None
    candidates = make_candidates(3)

    result = cls(jina_service.url("/v1/rerank"), model="M", backend=value).rerank(QUERY, candidates)

    assert_jina_requests(jina_service, path="/v1/rerank", query=QUERY, batches=[3])
    _expect_order_changed(
        ids(result), ids(candidates), expected_by_weight(candidates), jina_service.dump()
    )


def test_s1_provider_default_is_jina_at_the_configured_v1_rerank(
    jina_service: FakeRerankService,
) -> None:
    """S1, notes-layer / Mapping adapter (§1.3, §2.3, §7.10).

    ``HttpRerankerProvider(endpoint, model=...)`` with no ``backend``.
    """
    cls = provider_cls()
    require_backend_param(cls)
    hits = make_hits(3)
    provider = cls(jina_service.url("/v1/rerank"), model="M-fake-2")

    result = provider.rerank(QUERY, hits, top_k=len(hits))

    assert_jina_requests(
        jina_service, path="/v1/rerank", query=QUERY, batches=[3], model="M-fake-2"
    )
    got = [h.path for h in result]
    expected = [h.path for h in sorted(hits, key=lambda h: -weight_of(h.content))]
    _expect_order_changed(got, [h.path for h in hits], expected, jina_service.dump())


@pytest.mark.parametrize("value", ["llama.cpp", None], ids=["explicit-llama.cpp", "explicit-None"])
def test_s1_provider_explicit_llama_cpp_and_none_match_the_default(
    jina_service: FakeRerankService, value: Any
) -> None:
    """S1, §1.4 on the notes adapter: ``llama.cpp`` accepted, explicit ``None`` == not given.

    Leo 2026-11-25 MX18-5 #1: unconditional (no signature-default precondition);
    the §1.3 default must really apply, so the order must change too.
    """
    # contracts/rerank-http-v1.md §1.4, L12 (Leo 2026-11-25 MX18-5 #1):
    # 「库参数显式传 None 等同于没写，按第 3 条走默认；其他非字符串照旧拒绝」
    # before: None accepted only if the signature default is None, order not checked;
    # after: None must send the §1.3 default Jina body and the result order must change.
    cls = provider_cls()
    require_backend_param(cls)
    hits = make_hits(3)

    result = cls(jina_service.url("/v1/rerank"), model="M", backend=value).rerank(
        QUERY, hits, top_k=3
    )

    assert_jina_requests(jina_service, path="/v1/rerank", query=QUERY, batches=[3])
    got = [h.path for h in result]
    expected = [h.path for h in sorted(hits, key=lambda h: -weight_of(h.content))]
    _expect_order_changed(got, [h.path for h in hits], expected, jina_service.dump())


def test_s1_cli_default_is_jina_at_the_configured_v1_rerank(
    tmp_path: Any, jina_service: FakeRerankService
) -> None:
    """S1, ``memfw notes search`` (§1.3, §1.4, §2.3, §7.2, §7.10).

    Rerank enabled (``--rerank-endpoint`` + ``--rerank-candidates``), no
    ``--rerank-backend`` and no ``--rerank-format``.  Precondition: the CLI
    offers ``--rerank-backend`` (§1.4) -- otherwise "no backend configured"
    is not a configuration the CLI can express.
    """
    nf = index_notes(tmp_path)
    require_cli_option(nf, "--rerank-backend", why="契约 §1.4：CLI 对应参数为 --rerank-backend")
    plain = run_cli(search_args(nf), home=nf.home, cwd=nf.cwd)
    assert plain.returncode == 0, proc_text(plain)

    proc = run_cli(
        search_args(
            nf,
            "--rerank-endpoint",
            jina_service.url("/v1/rerank"),
            "--rerank-model",
            "M-fake-cli",
            "--rerank-candidates",
            "5",
        ),
        home=nf.home,
        cwd=nf.cwd,
    )
    assert proc.returncode == 0, proc_text(proc) + "\n请求：\n" + jina_service.dump()

    assert_jina_requests(
        jina_service, path="/v1/rerank", query=QUERY_WORD, batches=[3], model="M-fake-cli"
    )
    _expect_order_changed(
        result_paths(proc.stdout),
        result_paths(plain.stdout),
        ["n2.md", "n1.md", "n0.md"],
        jina_service.dump(),
    )


def test_s1_mcp_default_is_jina_at_the_configured_v1_rerank(
    tmp_path: Any, jina_service: FakeRerankService
) -> None:
    """S1, ``memfw-notes-mcp`` over stdio (§1.3, §1.4, §2.3, §7.2).

    Driven as a child process speaking newline-delimited JSON-RPC
    (``initialize`` then ``tools/call notes_search`` with
    ``rerank_candidates``).  ``--rerank-endpoint`` given, no
    ``--rerank-backend``.
    """
    nf = index_notes(tmp_path)
    require_mcp_option(nf, "--rerank-backend", why="契约 §1.4：MCP 对应参数为 --rerank-backend")

    run = run_mcp(
        nf,
        ["--rerank-endpoint", jina_service.url("/v1/rerank"), "--rerank-model", "M-fake-mcp"],
        [
            {"query": QUERY_WORD, "limit": 5},
            {"query": QUERY_WORD, "limit": 5, "rerank_candidates": 5},
        ],
    )
    assert run.proc.returncode == 0, run.text()
    plain = mcp_search_payload(run, "call-0")
    reranked = mcp_search_payload(run, "call-1")

    assert_jina_requests(
        jina_service, path="/v1/rerank", query=QUERY_WORD, batches=[3], model="M-fake-mcp"
    )
    _expect_order_changed(
        [r["path"] for r in reranked["results"]],
        [r["path"] for r in plain["results"]],
        ["n2.md", "n1.md", "n0.md"],
        jina_service.dump(),
    )


# -- §1.4 boundary: only llama.cpp / tei ---------------------------------------


def _assert_construction_refused(cls: Any, service: FakeRerankService, **kwargs: Any) -> None:
    try:
        built = cls(service.url("/v1/rerank"), model="M", **kwargs)
    except Exception as exc:  # noqa: BLE001 - any explicit refusal counts
        assert service.seen == [], f"构造被拒绝前就发了请求：\n{service.dump()}"
        assert not isinstance(exc, (KeyboardInterrupt, SystemExit))
        return
    # Not refused: show what it would actually send (CONVENTIONS §6.1).
    observed = ""
    try:
        if cls.__name__ == "HttpRerankerProvider":
            built.rerank(QUERY, make_hits(2), top_k=2)
        else:
            built.rerank(QUERY, make_candidates(2))
    except Exception as exc:  # noqa: BLE001
        observed = f"rerank() 抛出 {type(exc).__name__}"
    pytest.fail(
        f"{cls.__name__}(**{kwargs!r}) 没有在构造时被拒绝（契约 §1.4/§1.5：只接受 llama.cpp/tei，"
        f"冲突必须在构造时明确拒绝）。{observed}\n实际发出的请求：\n{service.dump()}"
    )


@pytest.mark.parametrize("value", BAD_BACKENDS_PY, ids=repr)
def test_s1_library_rejects_every_other_backend_value(
    jina_service: FakeRerankService, value: Any
) -> None:
    """S1/S2 boundary on the library constructor (§1.4, CONVENTIONS §6.1).

    Empty, whitespace, padded, case variants, unknown strings (including
    ``"jina"``, which is a wire format, not a backend) and non-strings are
    refused when the adapter is constructed, and nothing is sent.
    """
    cls = http_reranker_cls()
    require_backend_param(cls)
    _assert_construction_refused(cls, jina_service, backend=value)


@pytest.mark.parametrize("value", BAD_BACKENDS_PY, ids=repr)
def test_s1_provider_rejects_every_other_backend_value(
    jina_service: FakeRerankService, value: Any
) -> None:
    """S1/S2 boundary on the notes adapter (§1.4, CONVENTIONS §6.1)."""
    cls = provider_cls()
    require_backend_param(cls)
    _assert_construction_refused(cls, jina_service, backend=value)


@pytest.mark.parametrize("argv_value", BAD_BACKENDS_ARGV, ids=repr)
def test_s1_cli_rejects_every_other_backend_value(
    tmp_path: Any, jina_service: FakeRerankService, argv_value: str
) -> None:
    """S1/S2 boundary on ``memfw notes search --rerank-backend`` (§1.4).

    Non-zero exit, no search output, nothing sent.  Precondition: the option
    exists -- an unknown option would also exit non-zero and prove nothing.
    """
    nf = index_notes(tmp_path)
    require_cli_option(nf, "--rerank-backend", why="契约 §1.4")
    proc = run_cli(
        search_args(
            nf,
            "--rerank-endpoint",
            jina_service.url("/v1/rerank"),
            "--rerank-candidates",
            "5",
            "--rerank-backend",
            argv_value,
        ),
        home=nf.home,
        cwd=nf.cwd,
    )
    assert proc.returncode != 0, (
        f"--rerank-backend {argv_value!r} 没有被拒绝：\n{proc_text(proc)}\n请求：\n"
        f"{jina_service.dump()}"
    )
    assert b'"results"' not in proc.stdout, f"被拒绝却仍输出了检索结果：\n{proc_text(proc)}"
    assert jina_service.seen == [], f"被拒绝的配置仍发了请求：\n{jina_service.dump()}"


@pytest.mark.parametrize("argv_value", BAD_BACKENDS_ARGV, ids=repr)
def test_s1_mcp_rejects_every_other_backend_value_at_startup(
    tmp_path: Any, jina_service: FakeRerankService, argv_value: str
) -> None:
    """S1/S2 boundary on ``memfw-notes-mcp --rerank-backend`` (§1.4, §1.5 "at startup")."""
    nf = index_notes(tmp_path)
    require_mcp_option(nf, "--rerank-backend", why="契约 §1.4")
    run = run_mcp(
        nf,
        ["--rerank-endpoint", jina_service.url("/v1/rerank"), "--rerank-backend", argv_value],
        [{"query": QUERY_WORD, "limit": 5, "rerank_candidates": 5}],
    )
    assert run.proc.returncode != 0, (
        f"MCP 启动时没有拒绝 --rerank-backend {argv_value!r}：\n{run.text()}"
    )
    assert "call-0" not in run.responses, f"被拒绝的配置仍回答了 tools/call：\n{run.text()}"
    assert jina_service.seen == [], f"被拒绝的配置仍发了请求：\n{jina_service.dump()}"


# -- §1.5: the older wire-format switch ----------------------------------------


@pytest.mark.parametrize("backend,api_format", CONFLICTS)
def test_s1_library_refuses_backend_disagreeing_with_api_format(
    jina_service: FakeRerankService, backend: str, api_format: str
) -> None:
    """§1.5: ``backend`` and ``api_format`` disagree -> refused at construction."""
    cls = http_reranker_cls()
    require_backend_param(cls)
    require_api_format_param(cls)
    _assert_construction_refused(cls, jina_service, backend=backend, api_format=api_format)


@pytest.mark.parametrize("backend,api_format", CONFLICTS)
def test_s1_provider_refuses_backend_disagreeing_with_api_format(
    jina_service: FakeRerankService, backend: str, api_format: str
) -> None:
    """§1.5 on the notes adapter."""
    cls = provider_cls()
    require_backend_param(cls)
    require_api_format_param(cls)
    _assert_construction_refused(cls, jina_service, backend=backend, api_format=api_format)


@pytest.mark.parametrize("backend,api_format", CONFLICTS)
def test_s1_cli_refuses_backend_disagreeing_with_rerank_format(
    tmp_path: Any, jina_service: FakeRerankService, backend: str, api_format: str
) -> None:
    """§1.5 on the CLI: ``--rerank-backend`` vs ``--rerank-format`` disagree."""
    nf = index_notes(tmp_path)
    require_cli_option(nf, "--rerank-backend", why="契约 §1.4")
    require_cli_option(nf, "--rerank-format", why="契约 §1.5")
    proc = run_cli(
        search_args(
            nf,
            "--rerank-endpoint",
            jina_service.url("/v1/rerank"),
            "--rerank-candidates",
            "5",
            "--rerank-backend",
            backend,
            "--rerank-format",
            api_format,
        ),
        home=nf.home,
        cwd=nf.cwd,
    )
    assert proc.returncode != 0, (
        f"冲突组合 {backend}/{api_format} 没有被拒绝：\n{proc_text(proc)}\n{jina_service.dump()}"
    )
    assert jina_service.seen == [], f"冲突组合仍发了请求：\n{jina_service.dump()}"


@pytest.mark.parametrize("backend,api_format", CONFLICTS)
def test_s1_mcp_refuses_backend_disagreeing_with_rerank_format(
    tmp_path: Any, jina_service: FakeRerankService, backend: str, api_format: str
) -> None:
    """§1.5 on the MCP server: refused at startup."""
    nf = index_notes(tmp_path)
    require_mcp_option(nf, "--rerank-backend", why="契约 §1.4")
    require_mcp_option(nf, "--rerank-format", why="契约 §1.5")
    run = run_mcp(
        nf,
        [
            "--rerank-endpoint",
            jina_service.url("/v1/rerank"),
            "--rerank-backend",
            backend,
            "--rerank-format",
            api_format,
        ],
        [{"query": QUERY_WORD, "limit": 5, "rerank_candidates": 5}],
    )
    assert run.proc.returncode != 0, (
        f"MCP 启动时没有拒绝冲突组合 {backend}/{api_format}：\n{run.text()}"
    )
    assert jina_service.seen == [], f"冲突组合仍发了请求：\n{jina_service.dump()}"


def _service_for(
    fmt: str, jina: FakeRerankService, tei: FakeRerankService
) -> tuple[FakeRerankService, str]:
    return (jina, "/v1/rerank") if fmt == "jina" else (tei, "/rerank")


def _assert_wire(
    service: FakeRerankService, fmt: str, path: str, query: str, batches: list[int]
) -> None:
    if fmt == "jina":
        assert_jina_requests(service, path=path, query=query, batches=batches)
    else:
        assert_tei_requests(service, path=path, query=query, batches=batches)


@pytest.mark.parametrize("backend,api_format,fmt", AGREEING)
def test_s1_s2_library_accepts_agreeing_backend_and_api_format(
    jina_service: FakeRerankService,
    tei_service: FakeRerankService,
    backend: str,
    api_format: str,
    fmt: str,
) -> None:
    """§1.5: agreeing ``backend`` + ``api_format`` is accepted and selects that format."""
    cls = http_reranker_cls()
    require_backend_param(cls)
    require_api_format_param(cls)
    service, path = _service_for(fmt, jina_service, tei_service)
    candidates = make_candidates(3)
    result = cls(service.url(path), model="M", backend=backend, api_format=api_format).rerank(
        QUERY, candidates
    )
    _assert_wire(service, fmt, path, QUERY, [3])
    _expect_order_changed(
        ids(result), ids(candidates), expected_by_weight(candidates), service.dump()
    )


@pytest.mark.parametrize("api_format", ["jina", "tei"])
def test_s1_s2_library_api_format_alone_still_selects(
    jina_service: FakeRerankService, tei_service: FakeRerankService, api_format: str
) -> None:
    """§1.5: the older switch alone selects (``jina`` -> llama.cpp, ``tei`` -> tei)."""
    cls = http_reranker_cls()
    require_backend_param(cls)
    require_api_format_param(cls)
    service, path = _service_for(api_format, jina_service, tei_service)
    cls(service.url(path), model="M", api_format=api_format).rerank(QUERY, make_candidates(3))
    _assert_wire(service, api_format, path, QUERY, [3])


@pytest.mark.parametrize("backend,api_format,fmt", AGREEING)
def test_s1_s2_provider_accepts_agreeing_backend_and_api_format(
    jina_service: FakeRerankService,
    tei_service: FakeRerankService,
    backend: str,
    api_format: str,
    fmt: str,
) -> None:
    """§1.5 on the notes adapter."""
    cls = provider_cls()
    require_backend_param(cls)
    require_api_format_param(cls)
    service, path = _service_for(fmt, jina_service, tei_service)
    cls(service.url(path), model="M", backend=backend, api_format=api_format).rerank(
        QUERY, make_hits(3), top_k=3
    )
    _assert_wire(service, fmt, path, QUERY, [3])


@pytest.mark.parametrize("backend,api_format,fmt", AGREEING)
def test_s1_s2_cli_accepts_agreeing_backend_and_rerank_format(
    tmp_path: Any,
    jina_service: FakeRerankService,
    tei_service: FakeRerankService,
    backend: str,
    api_format: str,
    fmt: str,
) -> None:
    """§1.5 on the CLI: agreeing options are accepted and select that format."""
    nf = index_notes(tmp_path)
    require_cli_option(nf, "--rerank-backend", why="契约 §1.4")
    require_cli_option(nf, "--rerank-format", why="契约 §1.5")
    service, path = _service_for(fmt, jina_service, tei_service)
    proc = run_cli(
        search_args(
            nf,
            "--rerank-endpoint",
            service.url(path),
            "--rerank-candidates",
            "5",
            "--rerank-backend",
            backend,
            "--rerank-format",
            api_format,
        ),
        home=nf.home,
        cwd=nf.cwd,
    )
    assert proc.returncode == 0, proc_text(proc) + "\n" + service.dump()
    _assert_wire(service, fmt, path, QUERY_WORD, [3])


# ===========================================================================
# S2 -- explicit tei kept
# ===========================================================================


def test_s2_library_backend_tei_sends_exactly_query_and_texts(
    tei_service: FakeRerankService,
) -> None:
    """S2, library constructor (§1.4, §2.2, §2.1.5, §7.2, §7.10).

    ``backend="tei"``: the body is exactly ``query``/``texts`` -- no
    ``top_n``, ``documents`` or ``model`` -- at exactly ``/rerank``; batches
    of 2 over five candidates; the pipeline really reorders.
    """
    cls = http_reranker_cls()
    require_backend_param(cls)
    pipeline = require_attr(rerank_module(), "rerank_for_tier", why="契约 §1.2 的公开管道")
    candidates = make_candidates(5)
    reranker = cls(tei_service.url("/rerank"), model="M", backend="tei", batch_size=2)

    result = pipeline("balanced", QUERY, candidates, reranker=reranker)

    assert_tei_requests(tei_service, path="/rerank", query=QUERY, batches=[2, 2, 1])
    assert sent_documents(tei_service) == [c["text"] for c in candidates], tei_service.dump()
    _expect_order_changed(
        ids(result), ids(candidates), expected_by_weight(candidates), tei_service.dump()
    )


def test_s2_provider_backend_tei_sends_exactly_query_and_texts(
    tei_service: FakeRerankService,
) -> None:
    """S2, notes adapter (§1.4, §2.2, §7.10)."""
    cls = provider_cls()
    require_backend_param(cls)
    hits = make_hits(3)

    result = cls(tei_service.url("/rerank"), model="M", backend="tei").rerank(QUERY, hits, top_k=3)

    assert_tei_requests(tei_service, path="/rerank", query=QUERY, batches=[3])
    got = [h.path for h in result]
    expected = [h.path for h in sorted(hits, key=lambda h: -weight_of(h.content))]
    _expect_order_changed(got, [h.path for h in hits], expected, tei_service.dump())


def test_s2_cli_rerank_backend_tei_sends_exactly_query_and_texts(
    tmp_path: Any, tei_service: FakeRerankService
) -> None:
    """S2, ``memfw notes search --rerank-backend tei`` (§1.4, §2.2, §7.2, §7.10)."""
    nf = index_notes(tmp_path)
    require_cli_option(nf, "--rerank-backend", why="契约 §1.4")
    plain = run_cli(search_args(nf), home=nf.home, cwd=nf.cwd)
    assert plain.returncode == 0, proc_text(plain)

    proc = run_cli(
        search_args(
            nf,
            "--rerank-endpoint",
            tei_service.url("/rerank"),
            "--rerank-candidates",
            "5",
            "--rerank-backend",
            "tei",
        ),
        home=nf.home,
        cwd=nf.cwd,
    )
    assert proc.returncode == 0, proc_text(proc) + "\n" + tei_service.dump()

    assert_tei_requests(tei_service, path="/rerank", query=QUERY_WORD, batches=[3])
    _expect_order_changed(
        result_paths(proc.stdout),
        result_paths(plain.stdout),
        ["n2.md", "n1.md", "n0.md"],
        tei_service.dump(),
    )


def test_s2_mcp_rerank_backend_tei_sends_exactly_query_and_texts(
    tmp_path: Any, tei_service: FakeRerankService
) -> None:
    """S2, ``memfw-notes-mcp --rerank-backend tei`` over stdio (§1.4, §2.2)."""
    nf = index_notes(tmp_path)
    require_mcp_option(nf, "--rerank-backend", why="契约 §1.4")
    run = run_mcp(
        nf,
        ["--rerank-endpoint", tei_service.url("/rerank"), "--rerank-backend", "tei"],
        [
            {"query": QUERY_WORD, "limit": 5},
            {"query": QUERY_WORD, "limit": 5, "rerank_candidates": 5},
        ],
    )
    assert run.proc.returncode == 0, run.text()
    plain = mcp_search_payload(run, "call-0")
    reranked = mcp_search_payload(run, "call-1")

    assert_tei_requests(tei_service, path="/rerank", query=QUERY_WORD, batches=[3])
    _expect_order_changed(
        [r["path"] for r in reranked["results"]],
        [r["path"] for r in plain["results"]],
        ["n2.md", "n1.md", "n0.md"],
        tei_service.dump(),
    )


# ===========================================================================
# S3 -- disabled unchanged
# ===========================================================================
#
# "Unchanged" must hold on both sides of the change, so these tests are
# expected to pass on the baseline too.  They pin that the change did not
# alter the disabled path; they cannot by themselves tell the refs apart.


@pytest.mark.parametrize("tier", ["fast", "balanced", "accurate"])
def test_s3_pipeline_without_reranker_is_the_identity_and_sends_nothing(
    jina_service: FakeRerankService, tei_service: FakeRerankService, tier: str
) -> None:
    """S3, library (§1.1, §1.2, §7.1; rerank-v1.md v1.1 §3).

    No reranker wired (``reranker=None``): the public pipeline returns the
    input unchanged and neither fake service receives anything.  Expected to
    pass on the baseline too (the disabled path must not change).
    """
    pipeline = require_attr(rerank_module(), "rerank_for_tier", why="契约 §1.2 的公开管道")
    candidates = make_candidates(5)
    snapshot = [dict(c) for c in candidates]

    result = pipeline(tier, QUERY, candidates, reranker=None)

    assert list(result) == snapshot, f"未启用 rerank 时管道改变了候选：{list(result)}"
    assert jina_service.seen == [] and tei_service.seen == [], (
        jina_service.dump() + "\n" + tei_service.dump()
    )


def test_s3_cli_without_endpoint_is_byte_identical_to_no_rerank_options(
    tmp_path: Any, jina_service: FakeRerankService
) -> None:
    """S3, ``memfw notes search`` (§1.1, §7.1).

    Rerank not enabled = no ``--rerank-endpoint``.  The other rerank options
    that exist on both refs (``--rerank-candidates``, ``--rerank-model``,
    ``--rerank-timeout``) are given anyway; stdout must be byte-identical to
    a run without any rerank option on the same ref, and nothing is sent.
    Expected to pass on the baseline too.
    """
    nf = index_notes(tmp_path)
    plain = run_cli(search_args(nf), home=nf.home, cwd=nf.cwd)
    assert plain.returncode == 0, proc_text(plain)

    with_opts = run_cli(
        search_args(
            nf, "--rerank-candidates", "5", "--rerank-model", "M-unused", "--rerank-timeout", "5"
        ),
        home=nf.home,
        cwd=nf.cwd,
    )
    assert with_opts.returncode == 0, proc_text(with_opts)

    assert with_opts.stdout == plain.stdout, (
        "未启用 rerank 时输出与不带任何 rerank 参数时不一致：\n"
        f"--- 不带 ---\n{plain.stdout.decode('utf-8', 'replace')}\n"
        f"--- 带 ---\n{with_opts.stdout.decode('utf-8', 'replace')}"
    )
    assert result_paths(plain.stdout), "对照检索没有结果，字节一致的比较没有意义"
    assert jina_service.seen == [], jina_service.dump()


def test_s3_mcp_without_endpoint_is_identical_to_no_rerank_arguments(
    tmp_path: Any, jina_service: FakeRerankService
) -> None:
    """S3, ``memfw-notes-mcp`` (§1.1, §7.1).

    Server started without ``--rerank-endpoint``; ``notes_search`` with
    ``rerank_candidates`` must answer byte-identically to the call without
    it, and nothing is sent.  Expected to pass on the baseline too.
    """
    nf = index_notes(tmp_path)
    run = run_mcp(
        nf,
        ["--rerank-model", "M-unused"],
        [
            {"query": QUERY_WORD, "limit": 5},
            {"query": QUERY_WORD, "limit": 5, "rerank_candidates": 5},
        ],
    )
    assert run.proc.returncode == 0, run.text()
    first = run.responses.get("call-0", {}).get("result")
    second = run.responses.get("call-1", {}).get("result")
    assert first is not None and second is not None, run.text()
    assert first == second, f"未启用 rerank 时 MCP 输出不一致：\n{first}\n---\n{second}"
    assert mcp_search_payload(run, "call-0")["results"], "对照检索没有结果，比较没有意义"
    assert jina_service.seen == [], jina_service.dump()
