"""Black-box acceptance test for M15 ``recall-fixes-v1`` — indicator 4.

Indicator 4 lives on **another branch**: the write-gate shadow mode is
implemented on ``gemini/memory-write`` (``3692af6e`` M3, ``863a2ded..15fc0f9a``
M9 wiring, ``0d82b5c7`` M14 signer audit) and ``src/memfw/meta/`` does not
exist on ``gemini/recall-fixes`` at all.  That is why this indicator has its
own test file: it is run against a different ref than the other three.

Contracts
---------

* ``recall-fixes-v1.md`` §3 item 2 (lines 111-114): the write-norm checks and
  the non-blocking shadow gate are **already implemented by M3/M9**; this
  round only verifies and cites the evidence, it does not re-implement them.
* ``write-gate-wiring-v1.md`` — the real contract for this behaviour:
  * §1 (lines 14-29): the three modes ``off`` / ``shadow`` / ``enforce``, the
    strictness order ``off (0) < shadow (1) < enforce (2)``, the default
    ``off``, the tighten-only resolution ``max(vault, env, arg)`` and the
    fail-closed behaviour on an unknown mode string.
  * §1 table line 21: in ``shadow`` mode the gate runs in full, a zero-content
    ``memory-write-shadow/1`` event is appended best-effort, and it **does not
    block and does not quarantine — ``allowed=True`` always**.
  * §2.2 (line 48): the six wired entry paths
    ``("remember", "propose", "import", "candidates", "dream",
    "conversation-links")``.
  * §3 (lines 61-87): the shadow log lives outside the vault at
    ``~/.local/share/memfw/write-gate/<vault_key>/shadow.jsonl`` with a ``0700``
    directory and a ``0600`` file, and each line is a single JSON object with
    ``schema`` ``memory-write-shadow/1`` and **zero body, zero title, zero
    secret plaintext, zero local private path**.

Which test covers which contract line
-------------------------------------

* **:16** — the three modes and their strictness order.
  -> ``test_indicator4_write_gate_modes_and_rank_are_contract_values``
* **:24-27** — the tighten-only resolution ``max(vault, env, arg)``.
  -> ``test_indicator4_shadow_mode_is_resolved_from_vault_yaml``
  -> ``test_indicator4_write_gate_mode_resolution_is_tighten_only``
* **:29** — an unknown mode string fails closed.
  -> ``test_indicator4_unknown_write_gate_mode_fails_closed``
* **:21** — shadow records, it does not block: ``allowed=True`` always.
  -> ``test_indicator4_shadow_mode_does_not_block_the_write``
* **:21 vs :22** — the same input is acted on in ``enforce`` mode.
  -> ``test_indicator4_enforce_mode_acts_on_the_same_violation``
* **:64-87** — the zero-content ``memory-write-shadow/1`` log.
  -> ``test_indicator4_shadow_mode_writes_zero_content_shadow_jsonl``
* **:48** — the six wired entry paths.
  -> ``test_indicator4_shadow_mode_covers_all_six_wired_entry_paths``
* **recall-fixes-v1.md:111-114** — the M3/M9/M14 evidence this round cites.
  -> this module's docstring, plus the tests above

Clauses this suite cannot test, and why
----------------------------------------

* **The six real entry paths end to end** (§2.2, table lines 52-57).  Driving
  ``remember`` / ``propose`` / ``import`` / ``candidates`` / ``dream`` /
  ``conversation-links`` for real needs a staged vault, an index, a quota and
  (for ``propose``/``import``) a human-signed approval ticket; that is the
  subject of ``tests/test_memory_write_v1.py`` and
  ``tests/test_m9_write_gate_wiring.py`` on the same branch, which this
  contract cites as the evidence.  What is tested here is the *gate's* own
  behaviour for each of the six entry path names — the same six names the
  wiring declares — and that in ``shadow`` mode none of them blocks.
* **The human-review authority chain** (§4) is out of scope for indicator 4.
* **``enforce`` mode's hard rejection** is only probed with the violation that
  is reachable without a secret scanner fixture; the contract's own unit tests
  cover the rest.

Contract vs. implementation deviations (observed at ``0d82b5c7``)
------------------------------------------------------------------

1. **Mode resolution is tighten-only, so an explicit ``mode="off"`` argument
   cannot switch a ``shadow`` vault back to ``off``.**  That is exactly what
   ``write-gate-wiring-v1.md`` lines 24-27 require
   (``max(vault_mode, env_mode, arg_mode)``), so it is a documented behaviour
   rather than a deviation — but it surprised the task briefing, which
   described the ``mode`` argument as an override.  The test asserts the
   contract's rule, not the briefing's.
2. **A plain ``check_write()`` in ``shadow`` mode does not create
   ``shadow.jsonl`` at the *default* location** unless the home directory is
   redirected.  The default location is ``~/.local/share/memfw/...``
   (``write-gate-wiring-v1.md`` line 64), i.e. outside the vault and outside
   the test's reach.  The test therefore redirects ``HOME`` into the pytest
   temporary directory, which is also how it avoids touching the real home
   directory of the machine running the suite.
3. **``stage_write`` lives in ``memfw.meta.staging``, not in
   ``memfw.meta.wiring``** (the briefing listed it under ``wiring``); it is
   re-exported by ``memfw.meta``.  It is not needed here.
4. **``vault_key`` lives in ``memfw.core.local_data``** and is only re-exported
   into ``memfw.meta.wiring`` by an import (it is not in that module's
   ``__all__``).  The test reads the ``vault_key`` field of the shadow record
   instead of calling the helper.
5. **``enforce`` mode with a *quarantine* violation returns
   ``allowed=True`` together with ``quarantined=True``** (the write is staged
   into the quarantine area, not refused).  Only a *rejection* raises
   ``WriteGateRejectedError``.  The test asserts the observable difference
   between the two modes for the same input (``quarantined``), not
   ``allowed``.
6. **The bare word ``off`` in ``vault.yaml`` raises ``ValueError``.**  YAML 1.1
   coerces ``off`` to the boolean ``False``, and the mode parser rejects
   booleans, so ``runtime.write_gate.mode: off`` fails closed instead of
   resolving to ``off``.  The quoted form ``mode: "off"`` and the "no
   ``vault.yaml``" default both resolve to ``off`` correctly.  Contract line 16
   names ``off`` as one of the three fixed modes, so this is a deviation of
   the *implementation* (M3/M9 scope, already merged), not of the contract.
   This suite therefore asserts the default and the quoted form and does not
   turn the bare-word behaviour into a requirement; the finding is reported
   to the suite owner instead.

Module-level imports are deliberately limited to the standard library and
``pytest``: everything that touches the code under test is imported *inside* a
test function or a helper body, so that a ref which does not ship the write
gate fails the individual test cleanly instead of breaking collection of the
whole module.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Helpers.  Every one of them imports the code under test lazily.
# ---------------------------------------------------------------------------

#: The body used to trigger the gate's write-norm checks.  It has no title and
#: no frontmatter, so the server-rendered ``# title`` rule and the
#: ``missing_fields`` rule fire, and the source app is not a known server
#: (``unknown_source_app``).
_BODY = "some body without a title"

#: The environment variables that can steer the gate.  They are removed from
#: the environment for the duration of every test so that the result does not
#: depend on the machine running the suite.
_ENV_KEYS = (
    "MEMFW_WRITE_GATE_MODE",
    "FLEET_MEMORY_APP",
    "MEMFW_APP",
    "FLEET_MEMORY_TEST_MODE",
)


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Remove the gate's environment switches and redirect ``HOME``.

    ``HOME`` is redirected so that the default shadow-log location
    (``~/.local/share/memfw/write-gate/...``) lands inside the pytest
    temporary directory.  The real home directory of the machine running the
    suite is never read or written.
    """
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _vault(tmp_path: Path, name: str = "vault", mode: str | None = "shadow") -> Path:
    """A throwaway vault whose ``vault.yaml`` selects ``mode``."""
    vault = tmp_path / name
    vault.mkdir(parents=True, exist_ok=True)
    if mode is not None:
        (vault / "vault.yaml").write_text(
            f"runtime:\n  write_gate:\n    mode: {mode}\n", encoding="utf-8"
        )
    return vault


def _shadow_hook(vault: Path, *, mode: str = "shadow"):
    """The default hook for ``vault``, built with a known environment.

    ``resolve_default_write_gate_hook`` returns the registered default hook.
    The environment is passed explicitly (``environ={}``) so that the source
    app is ``unknown`` and the result does not depend on the machine.
    """
    from memfw.meta.wiring import MetaWriteGateHook

    return MetaWriteGateHook(vault, mode=mode, environ={})


# ---------------------------------------------------------------------------
# Indicator 4 — the write gate records, it does not block.
# ---------------------------------------------------------------------------


def test_indicator4_write_gate_modes_and_rank_are_contract_values():
    """write-gate-wiring-v1.md:16 — three modes and their strictness order."""
    from memfw.ports.write_gate import (
        WRITE_GATE_ENV,
        WRITE_GATE_MODE_RANK,
        WRITE_GATE_MODES,
    )

    assert set(WRITE_GATE_MODES) == {"off", "shadow", "enforce"}
    assert WRITE_GATE_MODE_RANK == {"off": 0, "shadow": 1, "enforce": 2}
    assert WRITE_GATE_ENV == "MEMFW_WRITE_GATE_MODE"


def test_indicator4_shadow_mode_is_resolved_from_vault_yaml(tmp_path: Path):
    """write-gate-wiring-v1.md:16, 25 — the mode comes from ``vault.yaml``.

    The default is ``off`` (contract line 16), so a vault without a
    ``runtime.write_gate`` block resolves to ``off``.

    Note: the bare word ``off`` in ``vault.yaml`` is a YAML 1.1 boolean and
    the gate's parser rejects it with a ``ValueError``; the *quoted* form
    ``"off"`` is accepted.  That is a pre-existing M3/M9 quirk (see the
    deviation list in the module docstring) and is deliberately not turned
    into a requirement here -- only the three legal mode *values* are
    asserted.
    """
    from memfw.meta.wiring import resolve_write_gate_mode
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    vault = _vault(tmp_path, mode="shadow")
    assert detect_configured_write_gate_mode(vault, environ={}) == "shadow"
    assert resolve_write_gate_mode(vault, environ={}) == "shadow"

    enforce_vault = _vault(tmp_path, name="vault-enforce", mode="enforce")
    assert detect_configured_write_gate_mode(enforce_vault, environ={}) == "enforce"
    assert resolve_write_gate_mode(enforce_vault, environ={}) == "enforce"

    # no vault.yaml at all -> the default is "off"
    empty_vault = _vault(tmp_path, name="vault-empty", mode=None)
    assert detect_configured_write_gate_mode(empty_vault, environ={}) == "off"
    assert resolve_write_gate_mode(empty_vault, environ={}) == "off"

    # the three legal mode values are accepted
    off_vault = _vault(tmp_path, name="vault-off", mode='"off"')
    assert detect_configured_write_gate_mode(off_vault, environ={}) == "off"
    assert resolve_write_gate_mode(off_vault, environ={}) == "off"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "write-gate-wiring-v1.md:16 names 'off' as one of the three fixed modes, so the "
        "bare word 'off' has to resolve to the mode 'off'.  The implementation instead "
        "lets YAML 1.1 coerce the bare word to the boolean False, and the mode parser "
        "rejects booleans, so it raises ValueError.  That is an implementation "
        "deviation in the already-merged M3/M9 scope; it is recorded here as an explicit "
        "expectation instead of being left out of the suite.  strict=True on purpose: "
        "once the implementation resolves the bare word, this test will XPASS(strict) "
        "and fail, which forces the deviation to be closed instead of rotting silently."
    ),
)
def test_indicator4_the_bare_word_off_resolves_to_the_off_mode(tmp_path: Path):
    """write-gate-wiring-v1.md:16 — the bare word ``off`` is one of the three modes."""
    from memfw.meta.wiring import resolve_write_gate_mode
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    vault = _vault(tmp_path, name="vault-bare-off", mode="off")
    assert detect_configured_write_gate_mode(vault, environ={}) == "off"
    assert resolve_write_gate_mode(vault, environ={}) == "off"


def test_indicator4_write_gate_mode_resolution_is_tighten_only(tmp_path: Path):
    """write-gate-wiring-v1.md:24-27 — ``max(vault, env, arg)``, never looser."""
    from memfw.meta.wiring import resolve_write_gate_mode
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    shadow_vault = _vault(tmp_path, name="vault-shadow", mode="shadow")
    enforce_vault = _vault(tmp_path, name="vault-enforce", mode="enforce")

    # the environment may only tighten
    assert (
        detect_configured_write_gate_mode(
            shadow_vault, environ={"MEMFW_WRITE_GATE_MODE": "enforce"}
        )
        == "enforce"
    )
    # ... never loosen
    assert (
        detect_configured_write_gate_mode(
            enforce_vault, environ={"MEMFW_WRITE_GATE_MODE": "off"}
        )
        == "enforce"
    )
    assert (
        detect_configured_write_gate_mode(
            shadow_vault, environ={"MEMFW_WRITE_GATE_MODE": "off"}
        )
        == "shadow"
    )
    # the same holds for the wiring-level resolver
    assert resolve_write_gate_mode(enforce_vault, environ={"MEMFW_WRITE_GATE_MODE": "off"}) == (
        "enforce"
    )


def test_indicator4_unknown_write_gate_mode_fails_closed(tmp_path: Path):
    """write-gate-wiring-v1.md:29 — an unknown mode string is refused."""
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    vault = _vault(tmp_path, name="vault-bogus", mode="strict")
    with pytest.raises(ValueError):
        detect_configured_write_gate_mode(vault, environ={})

    with pytest.raises(ValueError):
        detect_configured_write_gate_mode(None, mode="1", environ={})


def test_indicator4_shadow_mode_does_not_block_the_write(tmp_path: Path):
    """write-gate-wiring-v1.md:21 — shadow records, it does not block.

    The observable contract is the ``WriteGateOutcome`` flag set: in ``shadow``
    mode the write is allowed, it is neither rejected nor quarantined, and the
    ``would_*`` flags plus the lint flags say what *would* have happened.
    """
    from memfw.ports.write_gate import WriteGateOutcome

    vault = _vault(tmp_path, mode="shadow")
    hook = _shadow_hook(vault)

    outcome = hook.check_write(
        vault,
        entry_path="remember",
        content=_BODY,
        title=None,
        privacy=None,
    )

    assert isinstance(outcome, WriteGateOutcome)
    assert outcome.mode == "shadow"
    # never blocks, never quarantines
    assert outcome.allowed is True
    assert outcome.rejected is False
    assert outcome.quarantined is False
    # ... but it says what it would have done
    assert outcome.would_quarantine is True
    assert outcome.lint_flags == ("missing_title", "missing_fields")
    assert outcome.reason == "unknown_source_app"
    assert "unknown_source_app" in outcome.quarantine_reasons

    # the default hook (the one the runtime wires in) behaves the same way
    from memfw.ports.write_gate import resolve_default_write_gate_hook

    default_hook = resolve_default_write_gate_hook(vault)
    assert default_hook is not None
    default_outcome = default_hook.check_write(
        vault,
        entry_path="remember",
        content=_BODY,
        title=None,
        privacy=None,
    )
    assert default_outcome.mode == "shadow"
    assert default_outcome.allowed is True
    assert default_outcome.rejected is False
    assert default_outcome.quarantined is False
    assert default_outcome.would_quarantine is True


def test_indicator4_enforce_mode_acts_on_the_same_violation(tmp_path: Path):
    """write-gate-wiring-v1.md:21-22 — the same input is acted on in enforce.

    This is the contrast that makes the shadow assertion meaningful: the
    violation is real, ``shadow`` simply does not act on it, while ``enforce``
    reports it as ``quarantined``.
    """
    vault = _vault(tmp_path, mode="enforce")
    hook = _shadow_hook(vault, mode="enforce")

    outcome = hook.check_write(
        vault,
        entry_path="remember",
        content=_BODY,
        title=None,
        privacy=None,
    )

    assert outcome.mode == "enforce"
    assert outcome.quarantined is True
    assert outcome.would_quarantine is True
    assert outcome.lint_flags == ("missing_title", "missing_fields")
    assert outcome.reason == "unknown_source_app"


def test_indicator4_shadow_mode_writes_zero_content_shadow_jsonl(tmp_path: Path):
    """write-gate-wiring-v1.md:64-87 — the ``memory-write-shadow/1`` log.

    The log is appended by the shadow path of the gate.  ``HOME`` is redirected
    into the temporary directory by the ``_isolated_environment`` fixture, so
    the default location never touches the real home directory.
    """
    from memfw.meta.wiring import shadow_log_path

    vault = _vault(tmp_path, mode="shadow")
    hook = _shadow_hook(vault)

    outcome = hook.check_write(
        vault,
        entry_path="remember",
        content=_BODY,
        title=None,
        privacy=None,
    )
    assert outcome.allowed is True

    log_path = shadow_log_path(vault)
    assert log_path.exists(), "shadow mode must append a shadow event"
    assert log_path.name == "shadow.jsonl"
    # private location: 0700 directory, 0600 file (contract line 64)
    assert log_path.stat().st_mode & 0o777 == 0o600
    assert log_path.parent.stat().st_mode & 0o777 == 0o700

    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])

    assert record["schema"] == "memory-write-shadow/1"
    assert record["mode"] == "shadow"
    assert record["entry_path"] == "remember"
    assert record["would_quarantine"] is True
    assert record["lint_flags"] == ["missing_title", "missing_fields"]
    assert record["quarantine_reasons"] == ["unknown_source_app"]
    assert record["content_sha256"].startswith("sha256:")

    # zero body, zero title, zero secret plaintext, zero local private path
    raw = lines[0]
    assert _BODY not in raw
    assert "title" not in record
    assert str(vault) not in raw


def test_indicator4_shadow_mode_covers_all_six_wired_entry_paths(tmp_path: Path):
    """write-gate-wiring-v1.md:48 — the six wired entry paths.

    Every one of them must be accepted without blocking in ``shadow`` mode.
    """
    from memfw.meta.wiring import WIRED_ENTRY_PATHS

    assert WIRED_ENTRY_PATHS == (
        "remember",
        "propose",
        "import",
        "candidates",
        "dream",
        "conversation-links",
    )

    vault = _vault(tmp_path, mode="shadow")
    hook = _shadow_hook(vault)

    for entry_path in WIRED_ENTRY_PATHS:
        outcome = hook.check_write(
            vault,
            entry_path=entry_path,
            content=_BODY,
            title=None,
            privacy=None,
        )
        assert outcome.mode == "shadow", entry_path
        assert outcome.allowed is True, entry_path
        assert outcome.rejected is False, entry_path
        assert outcome.quarantined is False, entry_path
        assert outcome.lint_flags == ("missing_title", "missing_fields"), entry_path
