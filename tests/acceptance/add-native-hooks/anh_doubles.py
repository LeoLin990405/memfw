"""Test double of the ``add-native-hooks`` acceptance suite.

**This module is imported by the product process** (through ``PYTHONPATH``
and a ``sitecustomize.py`` written by ``anh_support.write_sitecustomize``),
never by the tests themselves except for the self-check of the suite.  It
uses the standard library and one public name only.

What it is for
--------------
The scenario "不认识的键被忽略" (Requirement ``closing 输出回写建议清单``) needs a
closing response in which a suggestion carries an extra key ``node_id``.  The
hook command assembles the response in its own process, so the double has to
live in that process.

The public contract it relies on (spec ``extend-memory-context``, Requirement
``回写生成器登记表``): ``memfw.context.writeback`` publicly exposes the
read-only registry ``WRITEBACK_GENERATORS`` (generator name -> generator);
``free`` always applies and is registered last; a generator may add keys of
its own to a suggestion (for example ``node_id``) and clients ignore them.

How it works
------------
``install_closing_probe`` wraps the registered ``free`` generator in a proxy
that delegates every attribute access (and ``__call__``) to the real object
and adds ``node_id: "n-1"`` to every suggestion mapping it returns.  The proxy
is registered under the *same* name ``free`` (so ``writeback.generator`` stays
``free``) in an overlay of the registry -- every other name is still looked up
in the original registry, so a generator registered later is not lost -- and
every module that bound the original registry object by name is re-bound to
the overlay.

What the double saw is reported, not assumed
--------------------------------------------
A test must be able to tell "the extra key was in the response and the product
ignored it" from "the product never went through the wrapped generator" or
"the generator answered with objects the double could not tag".  So the probe
counts: the calls made on it, the suggestions it tagged, the value types it
could not tag, and the errors it ran into.  The report is written when the
probe is installed and rewritten when the process exits (``atexit``); the
test reads it through ``anh_support.closing_double_report`` and checks it with
``assert_double_exercised``.

Two fields tell the reports apart and say *what* was tagged:

* ``exit_report`` is only in the rewrite at process exit.  The install-time
  report already carries the counters, all zero, so without the marker "zero
  calls" may simply mean the process did not end through ``atexit`` (a hard
  timeout that leaves with ``os._exit``) and says nothing about the product.
* ``tagged_suggestions`` lists the ``kind`` and ``tool`` of every mapping the
  probe added its key to (the two mandatory name-like fields of a suggestion,
  spec ``extend-memory-context``).  A count alone cannot tell the suggestions
  from any other dicts the generator happened to return.

An optional rewrite of the hint (the escaping rule of the closing output)
-------------------------------------------------------------------------
The ``free`` generator's hints are fixed single-line English text, so nothing
in a plain run ever carries a ``<!--`` or a control character into the closing
output.  When the product process's environment carries ``HINT_ENV`` (a
non-empty text), the probe also replaces the ``hint`` of every suggestion it
tags with that text -- ``kind``, ``tool`` and ``evidence`` stay as the
generator gave them -- and the report says so (``hint_mode`` /
``hint_rewritten_count``).  The variable is read here, in the product process,
so ``anh_support.write_sitecustomize`` needs no change; ``clean_env`` never
inherits an ``ANH_*`` variable, so it reaches only the children a test hands
it to.  How a hint that contains a newline is rendered is not in the spec:
the text is meant to be one line.

What it does not do
-------------------
The response-level key ``writeback.extra: 1`` of the same scenario cannot be
injected through the registry (the outer structure is built by closing, not
by a generator); see the QUESTION in the suite README.  On the baseline there
is no ``memfw.context.writeback`` (it arrives with ``extend-memory-context``):
the report says ``installed: false`` and nothing else is touched.
"""

from __future__ import annotations

import atexit
import json
import os
import sys
from collections.abc import Iterator, Mapping
from typing import Any

REGISTRY_MODULE = "memfw.context.writeback"
REGISTRY_NAME = "WRITEBACK_GENERATORS"
FREE_GENERATOR = "free"
EXTRA_KEY = "node_id"
EXTRA_VALUE = "n-1"
#: The suite-side switch of the hint rewrite: its value is the text every
#: tagged suggestion's ``hint`` is replaced with (empty or absent: off).
HINT_ENV = "ANH_CLOSING_DOUBLE_HINT"
#: The same for ``text`` (规划方裁定 Q30: multi-line ``hint`` / ``text`` rendering): its value
#: is the text every tagged suggestion's ``text`` is set to (empty or absent: off).
TEXT_ENV = "ANH_CLOSING_DOUBLE_TEXT"


def _note(value: Any) -> str | None:
    """A JSON-safe note of a ``kind`` / ``tool`` value: the string, else its type name."""
    if value is None or isinstance(value, str):
        return value
    return f"<{type(value).__name__}>"


class _Overlay(Mapping):
    """A read-only view of the registry in which ``free`` is the probe.

    Every other name is looked up in the original registry at access time, so
    the overlay never hides a generator the product registers later.
    """

    __slots__ = ("_registry", "_probe")

    def __init__(self, registry: Mapping[str, Any], probe: ClosingProbe) -> None:
        self._registry = registry
        self._probe = probe

    def __getitem__(self, name: str) -> Any:
        if name == FREE_GENERATOR:
            return self._probe
        return self._registry[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._registry)

    def __len__(self) -> int:
        return len(self._registry)


class ClosingProbe:
    """Delegates everything to the real ``free`` generator; tags its suggestions.

    With ``hint_text`` the ``hint`` of every tagged suggestion is replaced by it
    (``None``: hints are left as the generator gave them).
    """

    __slots__ = (
        "_real",
        "calls",
        "tagged",
        "unexpected",
        "returns",
        "errors",
        "_tagged",
        "_hint_text",
        "hint_rewritten",
        "_text_text",
        "text_rewritten",
    )

    def __init__(
        self, real: Any, *, hint_text: str | None = None, text_text: str | None = None
    ) -> None:
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "calls", [])
        object.__setattr__(self, "tagged", 0)
        object.__setattr__(self, "unexpected", [])
        object.__setattr__(self, "returns", [])
        object.__setattr__(self, "errors", [])
        object.__setattr__(self, "_tagged", [])
        object.__setattr__(self, "_hint_text", hint_text or None)
        object.__setattr__(self, "hint_rewritten", 0)
        object.__setattr__(self, "_text_text", text_text or None)
        object.__setattr__(self, "text_rewritten", 0)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._via("__call__", *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._real, name)
        if not callable(attr):
            return attr

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            return self._via(name, *args, **kwargs)

        return wrapped

    def _via(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(name)
        try:
            return self._tag(getattr(self._real, name)(*args, **kwargs), where=name)
        except Exception as exc:  # noqa: BLE001 - reported, and the product's error path is its own
            self.errors.append(f"{name}: {type(exc).__name__}: {exc}"[:300])
            raise

    def _tag(self, value: Any, *, where: str) -> Any:
        """``value`` with the extra key on every suggestion mapping it carries.

        Only containers are inspected (a list / tuple of suggestions, a dict
        holding ``suggestions``, a single suggestion mapping); a scalar answer
        such as the ``bool`` of an "applies" query is returned untouched and
        merely noted, so that it does not count as an object the double could
        not tag.
        """
        if isinstance(value, list):
            return [self._tag_item(item, where=where) for item in value]
        if isinstance(value, tuple):
            return tuple(self._tag_item(item, where=where) for item in value)
        if isinstance(value, dict):
            if isinstance(value.get("suggestions"), (list, tuple)):
                out = dict(value)
                out["suggestions"] = self._tag(value["suggestions"], where=where)
                return out
            return self._tag_item(value, where=where)
        self.returns.append(f"{where}: {type(value).__name__}")
        return value

    def _tag_item(self, item: Any, *, where: str) -> Any:
        if isinstance(item, dict):
            self.tagged += 1
            self._tagged.append({"kind": _note(item.get("kind")), "tool": _note(item.get("tool"))})
            tagged = dict(item, **{EXTRA_KEY: EXTRA_VALUE})
            if self._hint_text is not None:
                tagged["hint"] = self._hint_text
                self.hint_rewritten += 1
            if self._text_text is not None:
                tagged["text"] = self._text_text
                self.text_rewritten += 1
            return tagged
        self.unexpected.append({"where": where, "type": type(item).__name__})
        return item

    def report(self) -> dict[str, Any]:
        return {
            "calls": list(self.calls),
            "tagged_count": self.tagged,
            "tagged_suggestions": [dict(entry) for entry in self._tagged],
            "hint_mode": self._hint_text is not None,
            "hint_rewritten_count": self.hint_rewritten,
            "text_mode": self._text_text is not None,
            "text_rewritten_count": self.text_rewritten,
            "unexpected_types": list(self.unexpected),
            "scalar_returns": list(self.returns),
            "errors": list(self.errors),
        }


def install_closing_probe(report_path: str, *, hint_text: str | None = None) -> dict[str, Any]:
    """Install the probe; write what happened to ``report_path`` and return it.

    ``hint_text`` turns the hint rewrite on; not given, the product process's
    ``HINT_ENV`` variable is read instead (empty or absent: off).
    """
    if hint_text is None:
        hint_text = os.environ.get(HINT_ENV) or None
    text_text = os.environ.get(TEXT_ENV) or None
    report: dict[str, Any] = {"installed": False, "module": REGISTRY_MODULE}
    probe: ClosingProbe | None = None

    def write(*, at_exit: bool = False) -> dict[str, Any]:
        if at_exit:
            # Only the rewrite at process exit carries this: a report without
            # it is the install-time one, whose counters are all zero whatever
            # the product did.
            report["exit_report"] = True
        if probe is not None:
            report.update(probe.report())
        with open(report_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(report, ensure_ascii=False))
        return report

    try:
        module = __import__(REGISTRY_MODULE, fromlist=["__name__"])
        registry = getattr(module, REGISTRY_NAME, None)
        report["registry_type"] = type(registry).__name__
        report["generators"] = list(registry) if registry is not None else None
        if registry is None or FREE_GENERATOR not in registry:
            report["error"] = f"{REGISTRY_NAME} has no {FREE_GENERATOR!r} generator"
        else:
            probe = ClosingProbe(
                registry[FREE_GENERATOR], hint_text=hint_text, text_text=text_text
            )
            overlay = _Overlay(registry, probe)
            rebound = []
            for name, loaded in list(sys.modules.items()):
                if loaded is not None and getattr(loaded, REGISTRY_NAME, None) is registry:
                    setattr(loaded, REGISTRY_NAME, overlay)
                    rebound.append(name)
            report["installed"] = True
            report["rebound_modules"] = sorted(set(rebound))
    except Exception as exc:  # noqa: BLE001 - reported to the test through the file
        report["error"] = f"{type(exc).__name__}: {exc}"[:500]
    written = write()

    def write_at_exit() -> None:  # the counts exist only once the product ran
        write(at_exit=True)

    atexit.register(write_at_exit)
    return written
