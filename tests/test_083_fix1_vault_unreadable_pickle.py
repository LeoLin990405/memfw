"""0.8.3-a fix round 1, M-d (delerr audit M-3): ``VaultUnreadableError`` survives pickle/copy.

``OSError`` pickles and copies itself as ``type(e)(*e.args)``; a constructor that
takes no argument made both raise ``TypeError`` (a process pool would hang on
such a result). The public shape stays as it was: ``str(e)`` and ``e.args`` are
``vault_unreadable`` and there is no filename, so no path can ride along.
"""

from __future__ import annotations

import copy
import pickle

import pytest

from memfw.storage.transactions import VaultUnreadableError


def _assert_shape(error: BaseException) -> None:
    assert type(error) is VaultUnreadableError
    assert isinstance(error, OSError)
    assert str(error) == "vault_unreadable"
    assert error.args == ("vault_unreadable",)
    assert error.filename is None  # type: ignore[attr-defined]
    assert error.errno is None  # type: ignore[attr-defined]


def test_default_construction_keeps_its_shape() -> None:
    _assert_shape(VaultUnreadableError())


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
def test_pickle_round_trip(protocol: int) -> None:
    restored = pickle.loads(pickle.dumps(VaultUnreadableError(), protocol=protocol))

    _assert_shape(restored)


@pytest.mark.parametrize("duplicate", [copy.copy, copy.deepcopy], ids=["copy", "deepcopy"])
def test_copy_keeps_the_shape(duplicate: object) -> None:
    assert callable(duplicate)
    _assert_shape(duplicate(VaultUnreadableError()))


def test_raised_error_pickles_without_its_context() -> None:
    try:
        try:
            raise PermissionError(13, "Permission denied", "/synthetic/vault/memories/m.md")
        except PermissionError:
            raise VaultUnreadableError() from None
    except VaultUnreadableError as error:
        restored = pickle.loads(pickle.dumps(error))

    _assert_shape(restored)
    assert "/synthetic" not in repr(restored)
