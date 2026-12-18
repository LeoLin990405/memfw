"""SystemOne shadow: rules decide, the model only writes an outside log."""

from __future__ import annotations

import http.client
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from eval.dreams.polarity_eval import (
    binned_ece,
    calibrate,
    decision_probability,
    wilson_interval,
    zero_flip,
)
from eval.scoring.stats import wilson_interval as canonical_wilson
from memfw.core.repository import Repository
from memfw.dream.run import DreamOptions, run_dream
from memfw.dream.systemone_judge import (
    DEFAULT_ENDPOINT,
    SHADOW_JUDGE_SPEC,
    ShadowCallError,
    ShadowLogError,
    SystemOneShadow,
    parse_choice,
)
from memfw.dream.verify import classify
from memfw.history import TranscriptIndex, default_db, sources_from_config
from memfw.runtime.dreams import run_interface_dream

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
TOKEN = "SECRET-BODY-TOKEN-polarity-shadow-9f3a"
MEMORY = "The greenhouse humidity sensor is calibrated to 41 percent."
EVIDENCE = "the greenhouse humidity sensor is calibrated to 41 percent"
REF = "logs:0123456789abcdef@0"


def _line(**fields: Any) -> str:
    return json.dumps(fields) + "\n"


def _set_meta(repository: Repository, memory_id: str, **fields: Any) -> None:
    path = repository.root / "memories" / f"{memory_id}.md"
    _, raw, body = path.read_text(encoding="utf-8").split("---\n", 2)
    meta = yaml.safe_load(raw)
    meta.update(fields)
    dumped = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).rstrip()
    path.write_text(f"---\n{dumped}\n---\n{body}", encoding="utf-8")


def _vault(tmp_path: Path) -> Path:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "s1.jsonl").write_text(
        _line(
            session_id="s1",
            ts="2026-01-01T10:00:00Z",
            text=f"{EVIDENCE} {TOKEN}",
        ),
        encoding="utf-8",
    )
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    repository.add("Humidity sensor", f"{MEMORY} {TOKEN}", memory_id="m-humidity")
    _set_meta(repository, "m-humidity", about=["concept:sensor:humidity"])
    config = repository.read_config()
    config["history_sources"] = {"logs": str(logs)}
    config["dream_judge"] = SHADOW_JUDGE_SPEC
    repository.configure(config)
    TranscriptIndex(default_db(root), sources_from_config(config)).refresh()
    return root


def _candidates(result: Any) -> str:
    payload = [candidate.as_dict() for candidate in result.candidates]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _choice(choice: str, probs: dict[str, float]) -> bytes:
    return json.dumps(
        {
            "echo": TOKEN,
            "answers": {
                "polarity": {"type": "choice", "choice": choice, "probabilities": probs}
            },
        }
    ).encode("utf-8")


def _contradict(endpoint: str, payload: dict[str, Any], timeout: float) -> bytes:
    del endpoint, payload, timeout
    return _choice("contradict", {"support": 0.05, "contradict": 0.9, "neutral": 0.05})


def _adapter(
    tmp_path: Path,
    vault: Path,
    transport: Any,
    *,
    endpoint: str = DEFAULT_ENDPOINT,
    min_confidence: float = 0.5,
) -> SystemOneShadow:
    return SystemOneShadow(
        endpoint=endpoint,
        log_path=tmp_path / "outside" / "shadow.jsonl",
        vault=vault,
        transport=transport,
        min_confidence=min_confidence,
    )


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _assert_quiet(path: Path, vault: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert TOKEN not in text
    assert MEMORY not in text
    assert EVIDENCE not in text
    assert str(vault) not in text
    assert DEFAULT_ENDPOINT not in text
    assert "echo" not in text
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600
    assert not path.is_symlink()
    assert not path.resolve().is_relative_to(vault.resolve())
    for row in _rows(path):
        assert set(row) == {
            "memory_id",
            "evidence_ref",
            "rule_polarity",
            "model_polarity",
            "probs",
            "abstained",
            "latency_ms",
            "reason_code",
        }
        assert set(row["probs"]) == {"support", "contradict", "neutral"}


def test_default_judge_is_none(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    result = run_dream(root, now=NOW, dry_run=True)
    assert result.report["authority"] is False
    assert result.report["judge"].startswith("none")
    assert result.report["model_tokens"] == 0
    assert result.staged is None
    assert "systemone_shadow" not in result.report
    assert not (tmp_path / "outside" / "shadow.jsonl").exists()


def test_shadow_candidates_match_rules_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    calls: list[dict[str, Any]] = []

    def transport(endpoint: str, payload: dict[str, Any], timeout: float) -> bytes:
        calls.append(payload)
        return _contradict(endpoint, payload, timeout)

    monkeypatch.setattr("memfw.dream.systemone_judge._post", transport)
    plain = run_dream(root, now=NOW, dry_run=True)
    shadowed = run_dream(
        root,
        now=NOW,
        dry_run=True,
        options=DreamOptions(
            systemone_shadow=True,
            shadow_log=tmp_path / "outside" / "shadow.jsonl",
            systemone_min_confidence=0.5,
        ),
    )
    assert calls, "shadow mode did not call SystemOne"
    assert _candidates(shadowed) == _candidates(plain)
    assert shadowed.report["authority"] is False
    assert shadowed.staged is None
    assert shadowed.report["judge"].startswith("none")
    assert shadowed.report["model_tokens"] == 0
    assert shadowed.report["systemone_shadow"]["authority"] is False
    assert shadowed.report["systemone_shadow"]["mode"] == "shadow"
    humidity = next(
        item for item in shadowed.candidates if item.memory_ids == ["m-humidity"]
    )
    assert humidity.action == "confirm"
    assert humidity.evidence[0].polarity == "support"
    log = tmp_path / "outside" / "shadow.jsonl"
    _assert_quiet(log, root)
    row = _rows(log)[0]
    assert row["memory_id"] == "m-humidity"
    assert row["rule_polarity"] == "support"
    assert row["model_polarity"] == "contradict"
    assert row["abstained"] is False
    assert row["reason_code"] == "ok"


def test_shadow_spec_does_not_load_an_authority_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    monkeypatch.setattr("memfw.dream.systemone_judge._post", _contradict)
    plain = run_dream(root, now=NOW, dry_run=True)
    shadowed = run_dream(
        root,
        now=NOW,
        dry_run=True,
        options=DreamOptions(
            judge=SHADOW_JUDGE_SPEC,
            shadow_log=tmp_path / "spec-log" / "shadow.jsonl",
        ),
    )
    assert _candidates(shadowed) == _candidates(plain)
    assert shadowed.report["judge"].startswith("none")
    assert shadowed.report["authority"] is False


def test_timeout_malformed_nonfinite_and_abstain_fall_back(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    rule, _values = classify(f"Humidity sensor\n{MEMORY} {TOKEN}", f"{EVIDENCE} {TOKEN}")
    assert rule == "support"

    def timeout(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        raise TimeoutError("timed out")

    adapter = _adapter(tmp_path, root, timeout)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    assert _rows(adapter.log_path)[0]["reason_code"] == "timeout"
    assert _rows(adapter.log_path)[0]["abstained"] is True
    assert _rows(adapter.log_path)[0]["model_polarity"] is None
    _assert_quiet(adapter.log_path, root)

    def malformed(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        return b'{"choice": "contradict", "echo": "' + TOKEN.encode() + b'"}'

    adapter = _adapter(tmp_path / "bad", root, malformed)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    assert _rows(adapter.log_path)[0]["reason_code"] == "malformed_json"
    assert _rows(adapter.log_path)[0]["abstained"] is True
    _assert_quiet(adapter.log_path, root)

    def non_finite(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        return (
            '{"choice":"support","probabilities":'
            '{"support":NaN,"contradict":0.0,"neutral":0.0}}'
        ).encode()

    adapter = _adapter(tmp_path / "nan", root, non_finite)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    assert _rows(adapter.log_path)[0]["reason_code"] == "non_finite_prob"
    assert _rows(adapter.log_path)[0]["probs"] == {
        "support": None,
        "contradict": None,
        "neutral": None,
    }

    def low(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        return _choice("contradict", {"support": 0.33, "contradict": 0.34, "neutral": 0.33})

    adapter = _adapter(tmp_path / "low", root, low, min_confidence=0.5)
    assert (
        adapter.decide(
            MEMORY + " " + TOKEN,
            EVIDENCE + " " + TOKEN,
            memory_id="m1",
            evidence_ref=REF,
        )
        == rule
    )
    row = _rows(adapter.log_path)[0]
    assert row["reason_code"] == "low_confidence"
    assert row["abstained"] is True
    assert row["model_polarity"] == "contradict"
    assert row["rule_polarity"] == "support"
    _assert_quiet(adapter.log_path, root)
    with pytest.raises(ShadowCallError):
        parse_choice(b"not-json")


def test_non_finite_probability_above_one_abstains(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    rule, _values = classify(MEMORY, EVIDENCE)

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        return _choice("support", {"support": 1.5, "contradict": 0.0, "neutral": 0.0})

    adapter = _adapter(tmp_path, root, transport)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    assert _rows(adapter.log_path)[0]["reason_code"] == "non_finite_prob"
    assert _rows(adapter.log_path)[0]["abstained"] is True


def test_unknown_choice_abstains_to_rules(tmp_path: Path) -> None:
    root = _vault(tmp_path)

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        return json.dumps(
            {
                "choice": "__unknown__",
                "probabilities": {
                    "support": 0.2,
                    "contradict": 0.2,
                    "neutral": 0.2,
                    "__unknown__": 0.4,
                },
            }
        ).encode()

    adapter = _adapter(tmp_path, root, transport)
    rule, _values = classify(MEMORY, EVIDENCE)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    row = _rows(adapter.log_path)[0]
    assert row["reason_code"] == "unknown_choice"
    assert row["abstained"] is True
    assert row["model_polarity"] is None
    assert TOKEN not in adapter.log_path.read_text(encoding="utf-8")


def test_remote_endpoint_is_not_called(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    called: list[str] = []

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del payload, limit
        called.append(endpoint)
        return _contradict(endpoint, {}, 1.0)

    adapter = _adapter(tmp_path, root, transport, endpoint="http://example.com/v1/systemone")
    rule, _values = classify(MEMORY, EVIDENCE)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    assert called == []
    assert _rows(adapter.log_path)[0]["reason_code"] == "endpoint_refused"


def test_shadow_log_rejects_symlink_and_vault_path(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    called: list[int] = []

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        called.append(1)
        return _contradict("", {}, 1.0)

    real = tmp_path / "real.jsonl"
    real.write_text("seed\n", encoding="utf-8")
    link = tmp_path / "link.jsonl"
    link.symlink_to(real)
    adapter = SystemOneShadow(
        endpoint=DEFAULT_ENDPOINT, log_path=link, vault=root, transport=transport
    )
    with pytest.raises(ShadowLogError) as caught:
        adapter.decide(MEMORY + TOKEN, EVIDENCE + TOKEN, memory_id="m-humidity", evidence_ref=REF)
    assert caught.value.code == "symlink_refused"
    assert real.read_text(encoding="utf-8") == "seed\n"
    assert TOKEN not in real.read_text(encoding="utf-8")
    assert called == []

    inside = SystemOneShadow(
        endpoint=DEFAULT_ENDPOINT,
        log_path=root / "shadow.jsonl",
        vault=root,
        transport=transport,
    )
    with pytest.raises(ShadowLogError) as inside_error:
        inside.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF)
    assert inside_error.value.code == "bad_shadow_log"
    assert not (root / "shadow.jsonl").exists()
    assert called == []


def test_mcp_dream_run_never_loads_the_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_SYSTEMONE_SHADOW", "1")
    monkeypatch.setenv("MEMFW_SYSTEMONE_ENDPOINT", DEFAULT_ENDPOINT)
    monkeypatch.setenv("MEMFW_SYSTEMONE_SHADOW_LOG", str(tmp_path / "mcp.jsonl"))

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        raise AssertionError("MCP dream_run loaded SystemOne")

    monkeypatch.setattr("memfw.dream.systemone_judge._post", transport)
    result = run_interface_dream(
        Repository(root),
        now=NOW,
        dry_run=True,
        tenant="",
        focus="",
        all_memories=False,
        limit=200,
        max_sessions=20,
        source="",
        since="",
        until="",
        stale_days=180,
        min_events=2,
    )
    assert result["authority"] is False
    assert result["report"]["judge"].startswith("none")
    assert result["report"]["config_judge_ignored"] is True
    assert "systemone_shadow" not in result["report"]
    assert not (tmp_path / "mcp.jsonl").exists()


def test_missing_shadow_log_does_not_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _vault(tmp_path)

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        raise AssertionError("called without a log path")

    monkeypatch.setattr("memfw.dream.systemone_judge._post", transport)
    with pytest.raises(ValueError, match="shadow log"):
        run_dream(root, now=NOW, dry_run=True, options=DreamOptions(systemone_shadow=True))


def test_polarity_eval_bins_families_separately_and_gates_flips() -> None:
    lower, upper = wilson_interval(0, 10)
    assert lower == 0.0
    assert 0.0 < upper < 1.0
    assert wilson_interval(10, 10) == canonical_wilson(10, 10)
    assert wilson_interval(5, 10) == canonical_wilson(5, 10)
    with pytest.raises(ValueError):
        wilson_interval(0, 0)
    with pytest.raises(ValueError):
        wilson_interval(True, 1)  # type: ignore[arg-type]

    perfect = binned_ece([0.95, 0.95], [True, True])
    assert perfect["ece"] == pytest.approx(0.05)
    wrong = binned_ece([0.95], [False])
    assert wrong["ece"] == pytest.approx(0.95)
    assert wrong["bins"][9]["n"] == 1
    assert binned_ece([], [])["ece"] is None

    assert decision_probability("nemotron", {"yes": 0.4, "unknown": 0.2}) == pytest.approx(0.4)
    assert decision_probability(
        "LemonDecider", {"true": 0.4, "unknown": 0.2}
    ) == pytest.approx(0.5)
    assert decision_probability(
        "lemon", {"true": 0.4, "__unknown__": 0.2}
    ) == pytest.approx(0.5)
    with pytest.raises(ValueError):
        decision_probability("nemotron", {"yes": float("nan")})
    with pytest.raises(ValueError):
        decision_probability("other", {"yes": 1})

    report = calibrate(
        [
            {
                "family": "nemotron",
                "split": "dev",
                "probs": {"yes": 0.9},
                "correct": True,
            },
            {
                "family": "LemonDecider",
                "split": "dev",
                "probs": {"true": 0.9, "unknown": 0.0},
                "correct": False,
            },
            {
                "family": "nemotron",
                "split": "held-out",
                "probs": {"yes": 0.1},
                "correct": False,
            },
        ]
    )
    assert set(report["families"]) == {"nemotron", "lemondecider"}
    assert report["families"]["nemotron"]["n"] == 1
    assert report["families"]["nemotron"]["confidence"] == "P(yes)"
    assert report["families"]["nemotron"]["ece"] == pytest.approx(0.1)
    assert report["families"]["lemondecider"]["confidence"] == "P(true)+0.5*P(unknown)"
    assert report["families"]["lemondecider"]["ece"] == pytest.approx(0.9)
    assert report["families"]["nemotron"]["ece"] != report["families"]["lemondecider"]["ece"]
    with pytest.raises(ValueError):
        calibrate([], split="held-out")

    clean = zero_flip(
        [
            {"id": "kept", "gold": "support", "rule": "support", "model": "support"},
            {"id": "empty", "gold": None, "rule": "support", "model": "contradict"},
            {
                "id": "abstain",
                "gold": "support",
                "rule": "support",
                "model": "contradict",
                "abstained": True,
            },
            {"id": "blank", "gold": "", "rule": "support", "model": "contradict"},
        ]
    )
    assert clean["pass"] is True
    assert clean["applicable"] == 2
    assert clean["support_to_contradict"] == []
    flipped = zero_flip(
        [
            {
                "id": "bad",
                "gold": "support",
                "rule": "support",
                "model": "contradict",
                "abstained": False,
            }
        ]
    )
    assert flipped["pass"] is False
    assert flipped["flips"] == ["bad"]
    assert flipped["support_to_contradict"] == ["bad"]


def test_log_file_mode_is_owner_read_write(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    previous = os.umask(0o022)
    try:
        adapter = _adapter(tmp_path, root, _contradict)
        adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(adapter.log_path.stat().st_mode) == 0o600


def test_incomplete_read_abstains_without_keeping_the_body(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    partial = f'{{"echo":"{TOKEN}"}}'.encode()

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        raise http.client.IncompleteRead(partial)

    adapter = _adapter(tmp_path, root, transport)
    rule, _values = classify(MEMORY, EVIDENCE)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    row = _rows(adapter.log_path)[0]
    assert row["reason_code"] == "http_error"
    assert row["abstained"] is True
    assert row["model_polarity"] is None
    _assert_quiet(adapter.log_path, root)


def test_ancestor_symlink_is_refused_before_the_call(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    called: list[int] = []

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        called.append(1)
        return _contradict("", {}, 1.0)

    real = tmp_path / "real-dir"
    (real / "nested").mkdir(parents=True)
    link = tmp_path / "link-dir"
    link.symlink_to(real, target_is_directory=True)
    adapter = SystemOneShadow(
        endpoint=DEFAULT_ENDPOINT,
        log_path=link / "nested" / "shadow.jsonl",
        vault=root,
        transport=transport,
    )
    with pytest.raises(ShadowLogError) as caught:
        adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF)
    assert caught.value.code == "symlink_refused"
    assert called == []
    assert not (real / "nested" / "shadow.jsonl").exists()


def test_tied_argmax_wrong_type_and_quoted_body(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    tied = _choice(
        "contradict",
        {"support": 0.5, "contradict": 0.5, "neutral": 0.0},
    )

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        return tied

    adapter = _adapter(tmp_path / "tie", root, transport)
    rule, _values = classify(MEMORY, EVIDENCE)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    assert _rows(adapter.log_path)[0]["reason_code"] == "ok"
    assert _rows(adapter.log_path)[0]["model_polarity"] == "contradict"

    with pytest.raises(ShadowCallError) as bad_type:
        parse_choice(
            b'{"choice":"support","probabilities":'
            b'{"support":true,"contradict":0,"neutral":0}}'
        )
    assert bad_type.value.code == "malformed_json"
    with pytest.raises(ShadowCallError) as stray:
        parse_choice(
            b'{"answers":{"note":{"type":"choice","choice":"support",'
            b'"probabilities":{"support":1,"contradict":0,"neutral":0}}}}'
        )
    assert stray.value.code == "malformed_json"

    quoted = 'The "sensor" reading stays calibrated'
    leak = SystemOneShadow(
        endpoint=DEFAULT_ENDPOINT,
        log_path=tmp_path / "leak" / "shadow.jsonl",
        vault=root,
        transport=transport,
    )
    with pytest.raises(ShadowLogError) as leaked:
        leak.decide(quoted, EVIDENCE, memory_id=quoted, evidence_ref=REF)
    assert leaked.value.code == "body_leak"
    assert not leak.log_path.exists()


def _malformed_cases() -> list[tuple[str, bytes, str]]:
    huge_prob = b"9" * 400  # fits json's digit cap, overflows float()
    long_int = b"9" * 5000  # over CPython's int-string conversion cap
    deep = b"[" * 7000 + b"]" * 7000
    deep_in_probs = (
        b'{"choice":"support","probabilities":{"support":' + deep + b',"contradict":0,"neutral":0}}'
    )
    return [
        (
            "huge_int_probability",
            b'{"choice":"support","probabilities":{"support":'
            + huge_prob
            + b',"contradict":0,"neutral":0}}',
            "non_finite_prob",
        ),
        (
            "huge_negative_int_probability",
            b'{"choice":"support","probabilities":{"support":-'
            + huge_prob
            + b',"contradict":0,"neutral":0}}',
            "non_finite_prob",
        ),
        (
            "overlong_int_digits",
            b'{"choice":"support","probabilities":{"support":'
            + long_int
            + b',"contradict":0,"neutral":0}}',
            "malformed_json",
        ),
        ("deeply_nested_array", deep, "malformed_json"),
        ("deeply_nested_object_value", deep_in_probs, "malformed_json"),
        (
            "deeply_nested_objects",
            b'{"a":' * 7000 + b"1" + b"}" * 7000,
            "malformed_json",
        ),
    ]


@pytest.mark.parametrize(("name", "body", "code"), _malformed_cases())
def test_parse_choice_normalises_pathological_numbers_and_nesting(
    name: str, body: bytes, code: str
) -> None:
    del name
    with pytest.raises(ShadowCallError) as caught:
        parse_choice(body)
    assert caught.value.code == code
    # Must be exactly the shadow error, not a leaked OverflowError / RecursionError.
    assert type(caught.value) is ShadowCallError


def test_parse_choice_rejects_non_bytes_body() -> None:
    with pytest.raises(ShadowCallError) as caught:
        parse_choice("not bytes")  # type: ignore[arg-type]
    assert caught.value.code == "malformed_json"


@pytest.mark.parametrize(("name", "body", "code"), _malformed_cases())
def test_decide_and_observe_abstain_on_pathological_response(
    tmp_path: Path, name: str, body: bytes, code: str
) -> None:
    del name
    root = _vault(tmp_path)
    rule, _values = classify(MEMORY, EVIDENCE)

    def transport(endpoint: str, payload: dict[str, Any], limit: float) -> bytes:
        del endpoint, payload, limit
        return body

    adapter = _adapter(tmp_path, root, transport)
    assert adapter.decide(MEMORY, EVIDENCE, memory_id="m-humidity", evidence_ref=REF) == rule
    assert (
        adapter.observe(
            memory_id="m-humidity",
            evidence_ref=REF,
            memory_text=MEMORY,
            evidence_text=EVIDENCE,
            rule_polarity=rule,
        )
        == rule
    )
    rows = _rows(adapter.log_path)
    assert len(rows) == 2
    for row in rows:
        assert row["reason_code"] == code
        assert row["abstained"] is True
        assert row["model_polarity"] is None
        assert row["rule_polarity"] == rule
        assert row["probs"] == {"support": None, "contradict": None, "neutral": None}
    _assert_quiet(adapter.log_path, root)


@pytest.mark.parametrize("field", ["systemone_timeout", "systemone_min_confidence"])
@pytest.mark.parametrize("value", [True, False])
def test_from_options_rejects_bool_before_float(
    tmp_path: Path, field: str, value: bool
) -> None:
    class Options:
        shadow_log = tmp_path / "outside" / "shadow.jsonl"
        systemone_endpoint = None
        systemone_timeout = 5.0
        systemone_min_confidence = 0.5

    options = Options()
    setattr(options, field, value)
    with pytest.raises(ValueError) as caught:
        SystemOneShadow.from_options(options, _vault(tmp_path))
    assert str(caught.value) == field


@pytest.mark.parametrize("field", ["systemone_timeout", "systemone_min_confidence"])
@pytest.mark.parametrize("value", ["abc", None, 10**400])
def test_from_options_rejects_unconvertible_numbers(
    tmp_path: Path, field: str, value: Any
) -> None:
    class Options:
        shadow_log = tmp_path / "outside" / "shadow.jsonl"
        systemone_endpoint = None
        systemone_timeout = 5.0
        systemone_min_confidence = 0.5

    options = Options()
    setattr(options, field, value)
    with pytest.raises(ValueError) as caught:
        SystemOneShadow.from_options(options, _vault(tmp_path))
    assert str(caught.value) == field


def test_from_options_accepts_plain_numbers(tmp_path: Path) -> None:
    class Options:
        shadow_log = tmp_path / "outside" / "shadow.jsonl"
        systemone_endpoint = None
        systemone_timeout = 3
        systemone_min_confidence = 0.75

    adapter = SystemOneShadow.from_options(Options(), _vault(tmp_path))
    assert adapter.timeout == 3.0
    assert adapter.min_confidence == 0.75


@pytest.mark.parametrize(
    "z",
    [-1.96, 0.0, -0.0, float("nan"), float("inf"), float("-inf"), True, False, "1.96", None],
)
def test_wilson_interval_rejects_bad_z(z: Any) -> None:
    with pytest.raises(ValueError):
        wilson_interval(5, 10, z=z)


def test_wilson_interval_accepts_int_z_and_rejects_overflow() -> None:
    assert wilson_interval(5, 10, z=2) == canonical_wilson(5, 10, z=2.0)
    with pytest.raises(ValueError):
        wilson_interval(5, 10, z=10**400)
    with pytest.raises(ValueError):
        wilson_interval(5, 10**400)


def test_polarity_eval_huge_int_probability_is_value_error() -> None:
    with pytest.raises(ValueError):
        decision_probability("nemotron", {"yes": 10**400})
    with pytest.raises(ValueError):
        decision_probability("lemondecider", {"true": 10**400, "unknown": 0.0})
    with pytest.raises(ValueError):
        binned_ece([10**400], [True])
