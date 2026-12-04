"""Redaction builds the Unicode table only when input needs it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_unicode_table_is_lazy_and_keeps_original_spans(tmp_path: Path) -> None:
    script = r"""
import sys
import unicodedata

category = unicodedata.category
calls = 0

def watch(char):
    global calls
    if sys._getframe(1).f_globals.get('__name__') == 'memfw.history.redact':
        calls += 1
    return category(char)

unicodedata.category = watch
from memfw.history.redact import Finding, _normalized, redact, scan

import_calls = calls
assert _normalized('ASCII line\n') == ('ASCII line\n', None)
assert scan('plain ASCII') == []
ascii_calls = calls

original = '\u200bＡ\u034fﬃ\u20e3２\u180e\u0301中\ufe0f\U000e0001\x03'
assert _normalized(original) == ('Affi2中\x03', [1, 3, 3, 3, 5, 8, 11])
first_unicode_calls = calls

original = '左 password：sy\u200bnthe\u0301tic_value 右'
normalized = '左 password:synthetic_value 右'
assert scan(original) == [
    Finding('key_value', normalized.index('password'), normalized.index(' 右')),
]
assert redact(original) == '左 password：[REDACTED:secret] 右'
reuse_calls = calls

observed = (import_calls, ascii_calls, first_unicode_calls, reuse_calls)
assert observed == (0, 0, sys.maxunicode + 1, sys.maxunicode + 1), observed
"""
    home = tmp_path / "home"
    home.mkdir()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = {
        "HOME": str(home), "PATH": os.defpath, "TMPDIR": str(scratch),
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env, text=True,
        capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
