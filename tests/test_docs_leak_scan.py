"""Public-repository leak scanner for tracked text files.

Scans every text file listed by ``git ls-files`` (falling back to a filtered
workspace walk when git is unavailable) for patterns that must not leak into a
public repository:

1. User home-directory prefixes and macOS private temp root paths.
2. Conductor worktree directory markers.
3. Tailscale MagicDNS domain suffixes.
4. RFC 1918 private and CGNAT IPv4 addresses.
5. Secret token prefixes, PEM key headers, and auth-header bearer prefixes.

Known intentional occurrences (test fixtures, redaction rules, historical
scratch reports, and pre-existing hits pending triage) are recorded in
``tests/docs_leak_allowlist.json`` without repeating sensitive literals, bound
by ``(path, line, rule, sha256_prefix)`` and a required non-empty ``reason``.
The allowlist can only shrink: stale or modified entries fail the test.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST_PATH = ROOT / "tests" / "docs_leak_allowlist.json"
HEAD_BYTES = 8192
SHA256_PREFIX_RE = re.compile(r"^[0-9a-f]{12}$")
IPV4_CANDIDATE_RE = re.compile(
    r"(?<!\d)(?<!\d\.)(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\d)(?!\.\d)"
)

#: Non-text binary file extensions skipped before UTF-8 decoding.
BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".tiff",
        ".pdf",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".zst",
        ".7z",
        ".whl",
        ".egg",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".bin",
        ".dat",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".mov",
        ".avi",
    }
)

#: Skipped when walking the tree without git (mirrors ``test_no_conflict_markers.py``).
WALK_SKIP = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
        ".codegraph",
        "build",
        "dist",
        "htmlcov",
        "localdata",
        "logs",
        "data",
        "datasets",
        "private",
        "vault",
        "vaults",
        "models",
        "model_cache",
        "pilot-vault",
        "pilot_vault",
        "memfw-data",
        "memories",
    }
)


def _join(*parts: str) -> str:
    return "".join(parts)


# Patterns are assembled from fragments so this file never triggers its own rules.
_HOME_USERS = _join("/", "Users", "/")
_HOME_LINUX = _join("/", "home", "/")
_WIN_USERS = _join(r"[A-Za-z]:\\{1,2}", "Users", r"\\{1,2}")
_PRIV_TMP = _join("/", "private", "/", "tmp")
_WT_MARKER = _join("conductor", "-", "wt")
_TS_SUFFIX = _join(r"\.", "ts", r"\.", "net")
_SK_PREFIX = _join("sk", "-")
_GHP_PREFIX = _join("ghp", "_")
_PRIV_KEY_MARKER = _join("PRIVATE", " ", "KEY")
_BEARER_MARKER = _join("Bearer", " ")

REGEX_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "home_path",
        re.compile(rf"(?:(?<![A-Za-z0-9_.])(?:{_HOME_USERS}|{_HOME_LINUX})|{_WIN_USERS})"),
    ),
    ("private_tmp", re.compile(rf"(?<![A-Za-z0-9_.]){_PRIV_TMP}(?![A-Za-z0-9_-])")),
    ("worktree_prefix", re.compile(_WT_MARKER, re.IGNORECASE)),
    ("tailnet_domain", re.compile(rf"{_TS_SUFFIX}(?![A-Za-z0-9-])", re.IGNORECASE)),
    ("secret_sk", re.compile(rf"(?<![A-Za-z_-]){_SK_PREFIX}")),
    ("secret_ghp", re.compile(rf"(?<![A-Za-z0-9_]){_GHP_PREFIX}")),
    ("secret_private_key", re.compile(rf"\b{_PRIV_KEY_MARKER}\b")),
    ("secret_bearer", re.compile(rf"\b{_BEARER_MARKER}")),
)

PRIVATE_IPV4_RULE = "private_ipv4"
RULE_IDS: frozenset[str] = frozenset(name for name, _ in REGEX_RULES) | {PRIVATE_IPV4_RULE}


@dataclass(frozen=True, slots=True)
class Finding:
    """Single rule match on one line of a scanned text file."""

    path: str
    line: int
    rule: str
    sha256_prefix: str

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.path, self.line, self.rule)


@dataclass(frozen=True, slots=True)
class AllowlistEntry:
    """Redacted allowlist record bound to a line by ``sha256_prefix``."""

    path: str
    line: int
    rule: str
    sha256_prefix: str
    reason: str

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.path, self.line, self.rule)


def _walk(root: Path) -> Iterator[Path]:
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = [name for name in sorted(subdirs) if name not in WALK_SKIP]
        for name in sorted(files):
            yield Path(directory) / name


def tracked_files(root: Path) -> list[Path]:
    """Return ``git ls-files`` under ``root``, or walk ``root`` when git is unavailable."""

    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return sorted(_walk(root))
    names = [name for name in result.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
    if not names:
        return sorted(_walk(root))
    return [root / name for name in names]


def read_text_file(path: Path) -> str | None:
    """Return decoded UTF-8 text, or ``None`` for symlinks, binaries, or unreadable files."""

    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.suffix.lower() in BINARY_EXTENSIONS:
            return None
        with path.open("rb") as handle:
            head = handle.read(HEAD_BYTES)
            if b"\0" in head:
                return None
            rest = handle.read()
        data = head + rest
        if b"\0" in data:
            return None
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def line_sha256_prefix(line: str) -> str:
    """Return the 12-hex-char SHA-256 prefix of ``line.strip()``."""

    return hashlib.sha256(line.strip().encode("utf-8")).hexdigest()[:12]


def _is_private_or_cgnat_octets(octets: Sequence[int]) -> bool:
    if len(octets) != 4 or any(octet < 0 or octet > 255 for octet in octets):
        return False
    first, second, _, _ = octets
    return (
        first == 10
        or (first == 172 and 16 <= second <= 31)
        or (first == 192 and second == 168)
        or (first == 100 and 64 <= second <= 127)
    )


def has_private_ipv4(line: str) -> bool:
    """Return True if ``line`` contains an RFC 1918 or CGNAT IPv4 literal."""

    for match in IPV4_CANDIDATE_RE.finditer(line):
        octets = [int(group) for group in match.groups()]
        if _is_private_or_cgnat_octets(octets):
            return True
    return False


def detect_line_rules(line: str) -> tuple[str, ...]:
    """Return all rule IDs triggered by ``line`` in deterministic order."""

    matched = [rule for rule, pattern in REGEX_RULES if pattern.search(line)]
    if has_private_ipv4(line):
        matched.append(PRIVATE_IPV4_RULE)
    return tuple(matched)


def scan_paths(paths: Iterable[Path], root: Path) -> list[Finding]:
    """Scan all readable text files in ``paths`` and return findings."""

    findings: list[Finding] = []
    for path in paths:
        text = read_text_file(path)
        if text is None:
            continue
        rel_path = path.relative_to(root).as_posix()
        for line_number, raw_line in enumerate(text.split("\n"), start=1):
            line = raw_line.rstrip("\r")
            rules = detect_line_rules(line)
            if not rules:
                continue
            digest = line_sha256_prefix(line)
            for rule in rules:
                findings.append(
                    Finding(
                        path=rel_path,
                        line=line_number,
                        rule=rule,
                        sha256_prefix=digest,
                    )
                )
    return findings


def load_allowlist(path: Path) -> list[AllowlistEntry]:
    """Load and strictly validate ``tests/docs_leak_allowlist.json``."""

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw.keys()) != {"version", "entries"}:
        raise ValueError("allowlist root must be an object with exact keys {'version', 'entries'}")
    if raw["version"] != 1 or isinstance(raw["version"], bool):
        raise ValueError("allowlist version must be integer 1")
    raw_entries = raw["entries"]
    if not isinstance(raw_entries, list):
        raise ValueError("allowlist 'entries' must be a list")

    expected_keys = {"path", "line", "rule", "sha256_prefix", "reason"}
    entries: list[AllowlistEntry] = []
    seen_keys: set[tuple[str, int, str]] = set()
    for idx, item in enumerate(raw_entries):
        if not isinstance(item, dict) or set(item.keys()) != expected_keys:
            raise ValueError(f"entry {idx} must have exact keys {sorted(expected_keys)}")
        rel_path = item["path"]
        line_num = item["line"]
        rule = item["rule"]
        sha_prefix = item["sha256_prefix"]
        reason = item["reason"]

        if (
            not isinstance(rel_path, str)
            or not rel_path
            or rel_path.startswith("/")
            or "\\" in rel_path
            or ".." in rel_path.split("/")
        ):
            raise ValueError(f"entry {idx} has invalid relative POSIX path: {rel_path!r}")
        if isinstance(line_num, bool) or not isinstance(line_num, int) or line_num < 1:
            raise ValueError(f"entry {idx} has invalid line number: {line_num!r}")
        if not isinstance(rule, str) or rule not in RULE_IDS:
            raise ValueError(f"entry {idx} has unknown rule: {rule!r}")
        if not isinstance(sha_prefix, str) or not SHA256_PREFIX_RE.match(sha_prefix):
            raise ValueError(f"entry {idx} has invalid sha256_prefix: {sha_prefix!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"entry {idx} must include a non-empty reason")
        if detect_line_rules(reason) or detect_line_rules(rel_path):
            raise ValueError(f"entry {idx} reason/path triggers leak rules itself")

        entry = AllowlistEntry(
            path=rel_path,
            line=line_num,
            rule=rule,
            sha256_prefix=sha_prefix,
            reason=reason,
        )
        if entry.key in seen_keys:
            raise ValueError(f"duplicate allowlist entry key: {entry.key}")
        seen_keys.add(entry.key)
        entries.append(entry)
    return entries


def evaluate_findings(
    findings: Sequence[Finding],
    entries: Sequence[AllowlistEntry],
) -> tuple[list[Finding], list[AllowlistEntry], list[tuple[Finding, AllowlistEntry]]]:
    """Compare scanner findings against allowlist entries.

    Returns ``(unallowlisted, stale_entries, hash_mismatches)``.
    """

    by_key = {entry.key: entry for entry in entries}
    matched_keys: set[tuple[str, int, str]] = set()
    unallowlisted: list[Finding] = []
    hash_mismatches: list[tuple[Finding, AllowlistEntry]] = []

    for finding in findings:
        entry = by_key.get(finding.key)
        if entry is None:
            unallowlisted.append(finding)
            continue
        matched_keys.add(finding.key)
        if finding.sha256_prefix != entry.sha256_prefix:
            hash_mismatches.append((finding, entry))

    stale_entries = [entry for entry in entries if entry.key not in matched_keys]
    return unallowlisted, stale_entries, hash_mismatches


# --- Repository checks -------------------------------------------------------


def test_allowlist_schema_and_reasons_are_valid() -> None:
    entries = load_allowlist(ALLOWLIST_PATH)
    keys = [entry.key for entry in entries]
    assert keys == sorted(keys), "keep docs_leak_allowlist.json sorted by (path, line, rule)"


def test_self_and_allowlist_have_zero_hits() -> None:
    self_findings = scan_paths([Path(__file__), ALLOWLIST_PATH], ROOT)
    assert self_findings == [], f"scanner or allowlist triggered own rules: {self_findings}"


def test_tracked_files_have_no_unallowlisted_leaks_and_no_stale_allowlist() -> None:
    files = tracked_files(ROOT)
    assert files, "no tracked files found to scan"
    findings = scan_paths(files, ROOT)
    entries = load_allowlist(ALLOWLIST_PATH)
    unallowlisted, stale_entries, hash_mismatches = evaluate_findings(findings, entries)

    problems: list[str] = []
    if unallowlisted:
        sample = ", ".join(
            f"{item.path}:{item.line} [{item.rule}] ({item.sha256_prefix})"
            for item in unallowlisted[:20]
        )
        problems.append(f"{len(unallowlisted)} unallowlisted leak hit(s): {sample}")
    if hash_mismatches:
        sample = ", ".join(
            f"{finding.path}:{finding.line} [{finding.rule}] "
            f"(got {finding.sha256_prefix}, expected {entry.sha256_prefix})"
            for finding, entry in hash_mismatches[:20]
        )
        problems.append(f"{len(hash_mismatches)} allowlist sha256 mismatch(es): {sample}")
    if stale_entries:
        sample = ", ".join(
            f"{entry.path}:{entry.line} [{entry.rule}]" for entry in stale_entries[:20]
        )
        problems.append(
            f"{len(stale_entries)} stale allowlist entry(ies) — remove fixed hits: {sample}"
        )
    assert not problems, "\n".join(problems)


# --- Synthetic unit tests ----------------------------------------------------


def _dot(*octets: int) -> str:
    return ".".join(str(part) for part in octets)


def test_detects_synthetic_home_and_tmp_paths(tmp_path: Path) -> None:
    doc = tmp_path / "paths.md"
    lines = [
        _join("mac=", _HOME_USERS, "alice-synthetic/notes"),
        _join("linux=", _HOME_LINUX, "bob-synthetic/work"),
        _join('DEFAULT="${VAR:-', _HOME_USERS, 'carol-synthetic/repo}"'),
        _join("win=C:\\", "Users", "\\dana-synthetic\\docs"),
        _join("tmp=", _PRIV_TMP, "/memfw-scratch"),
        # Benign subpaths must not match:
        _join("ok=Library/Application Support/kimi-code", _HOME_LINUX, "sessions"),
        _join("ok=https://example.test", _HOME_LINUX, "index.html"),
    ]
    doc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    findings = scan_paths([doc], tmp_path)
    assert [(item.line, item.rule) for item in findings] == [
        (1, "home_path"),
        (2, "home_path"),
        (3, "home_path"),
        (4, "home_path"),
        (5, "private_tmp"),
    ]


def test_detects_synthetic_worktree_and_tailnet_markers(tmp_path: Path) -> None:
    doc = tmp_path / "infra.md"
    wt_a = _join("/", "tmp", "/", "conductor", "-", "wt", "/", "proj")
    wt_b = _join("worktree/", "conductor", "-", "wt", "-01")
    ts_a = _join("https://box-01.example-tailnet.", "ts", ".", "net:8443/api")
    ts_b = _join("host.", "ts", ".", "net.")
    not_ts = _join("host.", "ts", ".", "network")
    doc.write_text("\n".join([wt_a, wt_b, ts_a, ts_b, not_ts]) + "\n", encoding="utf-8")

    findings = scan_paths([doc], tmp_path)
    assert [(item.line, item.rule) for item in findings] == [
        (1, "worktree_prefix"),
        (2, "worktree_prefix"),
        (3, "tailnet_domain"),
        (4, "tailnet_domain"),
    ]


def test_detects_private_and_cgnat_ipv4_while_ignoring_public_loopback_and_versions(
    tmp_path: Path,
) -> None:
    doc = tmp_path / "net.md"
    caught_ips = [
        _dot(10, 0, 0, 1),
        _dot(10, 255, 255, 254),
        _dot(172, 16, 0, 1),
        _dot(172, 31, 255, 254),
        _dot(192, 168, 1, 42),
        _dot(100, 64, 0, 1),
        _dot(100, 127, 255, 254),
        f"http://[::ffff:{_dot(10, 1, 2, 3)}]:8080/mcp",
    ]
    ignored_strings = [
        f"dns {_dot(8, 8, 8, 8)}",
        f"loop {_dot(127, 0, 0, 1)}",
        f"doc {_dot(192, 0, 2, 10)}",
        f"outside172 {_dot(172, 15, 255, 254)} {_dot(172, 32, 0, 1)}",
        f"outside100 {_dot(100, 63, 255, 254)} {_dot(100, 128, 0, 1)}",
        f"invalid {_dot(256, 10, 0, 1)} {_dot(10, 300, 0, 1)}",
        f"semver {10}.{0}.{1} v{172}.{16}.{1} rel {192}.{168}.{1}",
        f"oid {_dot(10, 0, 0, 1)}.2",
    ]
    doc.write_text("\n".join(caught_ips + ignored_strings) + "\n", encoding="utf-8")

    findings = scan_paths([doc], tmp_path)
    assert [(item.line, item.rule) for item in findings] == [
        (idx, PRIVATE_IPV4_RULE) for idx in range(1, len(caught_ips) + 1)
    ]


def test_detects_synthetic_secret_markers_without_false_positives(tmp_path: Path) -> None:
    doc = tmp_path / "secrets.txt"
    caught_lines = [
        _join("key=", _SK_PREFIX, "synthetic-0000111122223333"),
        _join("tok=", _GHP_PREFIX, "synthetic00001111222233334444"),
        _join("-----BEGIN RSA ", _PRIV_KEY_MARKER, "-----"),
        _join("Authorization: ", _BEARER_MARKER, "synthetic-token-value"),
    ]
    ignored_lines = [
        "cli --task-id 123 --disk-migration ok",
        "var my_" + _GHP_PREFIX + "flag = True",
        "prose about a private key or private keyword",
        "prose about bearer token without title-case prefix",
    ]
    doc.write_text("\n".join(caught_lines + ignored_lines) + "\n", encoding="utf-8")

    findings = scan_paths([doc], tmp_path)
    assert [(item.line, item.rule) for item in findings] == [
        (1, "secret_sk"),
        (2, "secret_ghp"),
        (3, "secret_private_key"),
        (4, "secret_bearer"),
    ]


def test_scan_skips_binary_nul_non_utf8_and_symlinks(tmp_path: Path) -> None:
    leak_line = _join("tok=", _SK_PREFIX, "synthetic-9999")
    nul_head = tmp_path / "head_nul.txt"
    nul_head.write_bytes(b"\0" + leak_line.encode("utf-8"))

    nul_tail = tmp_path / "tail_nul.txt"
    nul_tail.write_bytes(b"a" * (HEAD_BYTES + 16) + b"\0" + leak_line.encode("utf-8"))

    pdf_blob = tmp_path / "doc.pdf"
    pdf_blob.write_text(leak_line + "\n", encoding="utf-8")

    bad_utf8 = tmp_path / "bad.bin"
    bad_utf8.write_bytes(b"\xff\xfe" + leak_line.encode("utf-8"))

    real_text = tmp_path / "real.md"
    real_text.write_text(leak_line + "\n", encoding="utf-8")

    link_text = tmp_path / "alias.md"
    link_text.symlink_to(real_text)

    findings = scan_paths(
        [nul_head, nul_tail, pdf_blob, bad_utf8, link_text, real_text],
        tmp_path,
    )
    assert [(item.path, item.line, item.rule) for item in findings] == [
        ("real.md", 1, "secret_sk")
    ]


def test_tracked_files_falls_back_to_walk_without_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "docs").mkdir()
    kept = tmp_path / "docs" / "guide.md"
    kept.write_text("clean\n", encoding="utf-8")
    for skipped in (".venv", "vault", "data", ".git"):
        (tmp_path / skipped).mkdir()
        (tmp_path / skipped / "ignored.md").write_text(_WT_MARKER, encoding="utf-8")

    def no_git(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", no_git)
    assert tracked_files(tmp_path) == [kept]


def test_tracked_files_falls_back_when_git_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = tmp_path / "note.md"
    kept.write_text("ok\n", encoding="utf-8")

    def empty(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", empty)
    assert tracked_files(tmp_path) == [kept]


def test_allowlist_evaluation_catches_stale_mismatched_and_invalid_entries(
    tmp_path: Path,
) -> None:
    doc = tmp_path / "doc.md"
    line_one = _join("endpoint=https://svc.example.", "ts", ".", "net")
    doc.write_text(line_one + "\n", encoding="utf-8")

    findings = scan_paths([doc], tmp_path)
    assert len(findings) == 1
    good_digest = findings[0].sha256_prefix

    allow_file = tmp_path / "allow.json"
    allow_file.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {
                        "path": "doc.md",
                        "line": 1,
                        "rule": "tailnet_domain",
                        "sha256_prefix": good_digest,
                        "reason": "synthetic unit test fixture",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    entries = load_allowlist(allow_file)
    assert evaluate_findings(findings, entries) == ([], [], [])

    # Hash mismatch if line changes while keeping same rule & line number.
    doc.write_text(line_one + "/v2\n", encoding="utf-8")
    changed_findings = scan_paths([doc], tmp_path)
    unallowlisted, stale, mismatches = evaluate_findings(changed_findings, entries)
    assert unallowlisted == []
    assert stale == []
    assert len(mismatches) == 1

    # Stale entry if hit is fixed.
    doc.write_text("endpoint=https://svc.example.test\n", encoding="utf-8")
    fixed_findings = scan_paths([doc], tmp_path)
    unallowlisted, stale, mismatches = evaluate_findings(fixed_findings, entries)
    assert unallowlisted == []
    assert stale == entries
    assert mismatches == []

    # Invalid allowlist schemas fail validation.
    def entry(
        rule: str = "tailnet_domain",
        digest: str = good_digest,
        reason: str = "ok",
    ) -> dict[str, object]:
        return {
            "path": "a.md",
            "line": 1,
            "rule": rule,
            "sha256_prefix": digest,
            "reason": reason,
        }

    for bad_payload in (
        {"version": 1, "entries": [entry(reason="   ")]},
        {"version": 1, "entries": [entry(rule="unknown_rule")]},
        {"version": 1, "entries": [entry(digest="bad")]},
        {"version": 1, "entries": [entry(reason="ok"), entry(reason="dup")]},
    ):
        allow_file.write_text(json.dumps(bad_payload), encoding="utf-8")
        with pytest.raises(ValueError):
            load_allowlist(allow_file)
