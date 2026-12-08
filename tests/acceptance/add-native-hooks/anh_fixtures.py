"""pytest fixtures of the ``add-native-hooks`` acceptance suite.

Kept out of ``anh_support`` (which stays pytest-free for the golden recorder)
and out of a ``conftest.py`` on purpose: two suites that both ship a plain
``conftest.py`` cannot be collected in one run under pytest's default
``prepend`` import mode.  Each test module imports what it needs::

    from anh_fixtures import harness as harness, delivered

Rules every test of the suite follows
-------------------------------------
* Up to rev8 every test of behaviour the v0.8.0 baseline did not have carried
  ``@delivered`` (a strict xfail whose reason is fixed by the task): strict on
  purpose, so that a delivery satisfying the test turned it into XPASS(strict),
  the signal for tasks.md T7 to remove the marker.  T7 was done in rev9 on the
  delivery ``a755873e``: no test carries the marker any more, and a test the
  delivery does not satisfy is a plain red (the rev9 report lists and classifies
  them).  The factory stays for a re-baselining on another commit; its
  ``raises=AssertionError`` keeps an unexpected exception (a test bug, a missing
  file) a plain failure instead of an "expected" red.
* Fixtures never run a ``memfw hook`` command: a failing command must fail
  inside the test body with a readable assertion, never error out in setup.
  Everything that talks to the product is called from the test.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import anh_support as S
import pytest

#: The strict-xfail reason of every not-yet-delivered behaviour (tasks.md T1).
NOT_DELIVERED = "add-native-hooks not delivered"


def delivered(detail: str = "") -> Any:
    """The strict xfail marker of a test whose behaviour the baseline lacks.

    ``detail`` is appended to the fixed reason for the reader of ``-rx``
    output; the reason always *starts with* the fixed text so the red-green
    gate can select on it.
    """
    reason = f"{NOT_DELIVERED}: {detail}" if detail else NOT_DELIVERED
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


_TEMPLATE: Path | None = None


def template_vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The session-wide pristine ``memfw init`` vault, made on first use.

    ``anh_support.init_template`` first compiles the venv's third-party
    bytecode (Python >= 3.12), so that happens exactly once per session and
    before any test looks at a child's stderr.
    """
    global _TEMPLATE
    if _TEMPLATE is None:
        _TEMPLATE = S.init_template(tmp_path_factory.mktemp("anh-template"))
    return _TEMPLATE


@pytest.fixture(scope="session")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A pristine ``memfw init`` vault, made once per session."""
    return template_vault(tmp_path_factory)


class Harness:
    """One test's isolated world: ``HOME``, ``XDG_STATE_HOME``, synthetic vaults.

    ``harness.home`` is the ``HOME`` of every child process (never the real
    one); ``harness.xdg_state`` is its ``XDG_STATE_HOME``; ``harness.state_dir``
    is where a runtime command records by default (``$XDG_STATE_HOME/memfw/hooks``).
    """

    def __init__(self, tmp_path: Path, template: Path) -> None:
        self.tmp_path = tmp_path
        self.template = template
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.xdg_state = tmp_path / "xdg-state"
        self.xdg_state.mkdir()
        self.state_dir = self.xdg_state / "memfw" / "hooks"
        #: The ``TMPDIR`` of every child process (rev9, adversarial review): a
        #: directory of the test, so that a temp file of the product is seen --
        #: the spec lets the hook commands write under ``<state-dir>`` only.
        self.tmp = tmp_path / "tmp"
        self.tmp.mkdir()
        self._vaults = 0
        self._servers: list[S.Server] = []

    # -- environment -------------------------------------------------------

    def env(self, **extra: str | None) -> dict[str, str | None]:
        """Child environment switches: the isolated state root and temp dir plus ``extra``.

        A ``None`` value removes a variable from the child's environment
        (``MEMFW_TESTING=None`` for the negative control of the test hooks).
        """
        values: dict[str, str | None] = {
            "XDG_STATE_HOME": str(self.xdg_state),
            "TMPDIR": str(self.tmp),
        }
        values.update(extra)
        return values

    # -- vaults --------------------------------------------------------------

    def vault(
        self,
        memories: Sequence[S.Memory] = (),
        *,
        extended: bool = True,
        metering: bool = False,
        usage: bool = False,
        yaml_extra: str = "",
        name: str | None = None,
    ) -> Path:
        """A synthetic vault with the ``runtime.context`` switches a scenario names.

        ``extended=False`` writes ``runtime.context.extended: false``; with
        ``metering=True`` (and ``usage=True``) context metering is on.  A
        ``yaml_extra`` block replaces the generated one when given verbatim.
        """
        self._vaults += 1
        block = yaml_extra if yaml_extra else S.context_block(
            extended=extended, metering=metering, usage=usage
        )
        return S.make_vault(
            self.tmp_path,
            name or f"vault-{self._vaults}",
            template=self.template,
            memories=memories,
            yaml_extra=block,
            home=self.home,
            cwd=self.cwd(),
            extra_env=self.env(),
        )

    def empty_vault(self, **options: Any) -> Path:
        """A synthetic vault without any memory."""
        return self.vault(**options)

    # -- the product ---------------------------------------------------------

    def cwd(self) -> Path:
        """An empty working directory for the product (made on first use)."""
        path = self.tmp_path / "cwd"
        path.mkdir(exist_ok=True)
        return path

    def run(self, *args: object, **options: Any) -> S.Proc:
        """Run ``memfw <args>`` in this harness's environment.

        ``options["env"]`` (a mapping, ``None`` removes) is merged on top of
        ``env()``; the other options are those of ``anh_support.run``.
        """
        env = options.pop("env", None)
        options["extra_env"] = self.env(**(env or {}))
        # The product never runs inside the checkout (where it could write, and
        # where the repository's own files would be in reach) but in an empty
        # directory of the test unless the test says otherwise.
        options.setdefault("cwd", self.cwd())
        return S.cli(*args, home=self.home, **options)

    def hook(
        self,
        sub: str,
        *args: object,
        env: Mapping[str, str | None] | None = None,
        stdin: str | None = None,
        pythonpath: Sequence[Path | str] = (),
        timeout: float = 60.0,
        cwd: Path | None = None,
        stdin_open: bool = False,
    ) -> S.Proc:
        """Run ``memfw hook <sub> <args>`` in this harness's environment.

        ``cwd=None`` means the harness's own empty directory (``cwd()``), not
        the checkout; ``stdin_open=True`` starts the command with an open stdin
        pipe that is never written to.
        """
        return self.run(
            "hook",
            sub,
            *args,
            env=env,
            stdin=stdin,
            pythonpath=pythonpath,
            timeout=timeout,
            cwd=cwd or self.cwd(),
            stdin_open=stdin_open,
        )

    def server(
        self,
        vault: Path,
        *,
        app: str | None = S.MARK_AGENT,
        env: Mapping[str, str | None] | None = None,
        pythonpath: Sequence[Path | str] = (),
    ) -> S.Server:
        """Spawn and initialise a ``memfw-mcp`` for ``vault``; closed at teardown.

        The returned value is ``None``-checked here: the MCP server exists on
        the baseline, so a server that does not start is an environment error,
        not an undelivered feature.
        """
        server = S.start_server(
            vault,
            home=self.home,
            app=app,
            extra_env=self.env(**(env or {})),
            pythonpath=pythonpath,
            cwd=self.cwd(),
        )
        self._servers.append(server)
        if server.initialize() is None:
            raise S.SetupError(f"memfw-mcp did not start; stderr:\n{server.stderr_text()[-3000:]}")
        return server

    # -- tripwires and doubles ----------------------------------------------

    def tripwire(self) -> tuple[list[Path], Path]:
        """``(pythonpath, log)``: in-process network / spawn tripwires for one run.

        Pass the path list as ``pythonpath=`` and ``S.tripwire_env(log)``
        inside ``env=``; read ``S.tripwire_records(log)`` afterwards.
        """
        directory = self.tmp_path / "sitecustomize-tripwire"
        S.write_sitecustomize(directory, tripwire=True)
        return [directory], self.tmp_path / "tripwire.log"

    def closing_double(self) -> tuple[list[Path], Path]:
        """``(pythonpath, report)``: the closing-response double for one run.

        Pass the path list as ``pythonpath=`` and ``S.closing_double_env(report)``
        inside ``env=``; check ``S.closing_double_report(report)`` first.
        """
        directory = self.tmp_path / "sitecustomize-double"
        S.write_sitecustomize(directory, closing_double=True)
        return [directory, S.SUITE_DIR], self.tmp_path / "closing-double.json"

    # -- the isolated world ----------------------------------------------------

    def fake_agent_settings(self) -> dict[str, dict[str, Any]]:
        """Write the synthetic agent settings (mode ``0000``) into ``HOME``.

        The three the spec names plus ``.codex/hooks.json`` (``anh_cases.AGENT_SETTINGS``).

        Returns their fingerprint for the "unchanged" comparison; the files
        cannot be read back (mode ``0000``), so the fingerprint holds size,
        mtime and mode only.
        """
        from anh_cases import AGENT_SETTINGS

        for rel, text in AGENT_SETTINGS.items():
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            path.chmod(0)
        return {rel: S.fingerprint(self.home / rel) for rel in AGENT_SETTINGS}

    def snapshot(self, *roots: Path) -> dict[str, dict[str, dict[str, Any]]]:
        """Fingerprints of ``roots``, keyed by their path text."""
        return {str(root): S.fingerprint(root) for root in roots}

    def degraded_rows(self, state_dir: Path | None = None) -> list[dict[str, Any]]:
        return S.read_degraded(state_dir or self.state_dir)

    def close_all(self) -> None:
        for server in self._servers:
            server.close()


@pytest.fixture
def harness(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Any:
    """One harness per test; its servers are closed at teardown.

    It depends on no other fixture by name, so a test module only has to
    import ``harness`` itself.
    """
    h = Harness(tmp_path, template_vault(tmp_path_factory))
    try:
        yield h
    finally:
        h.close_all()
