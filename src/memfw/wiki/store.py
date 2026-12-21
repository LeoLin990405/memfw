"""Wiki entries as Markdown files under ``<vault>/wiki/``, plus a derived index.

The ``.md`` files are the authority. Writable readers rebuild
``.derived/index.sqlite3`` whenever it is missing or its fingerprint no longer
matches. Read-only readers use a matching index when available and otherwise
fall back to the Markdown files without writing anything.
"""

from __future__ import annotations

import builtins
import hashlib
import os
import re
import sqlite3
import tempfile
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml

WIKI_DIR: Final = "wiki"
STATUSES: Final[tuple[str, ...]] = ("staged", "checked", "approved")
ENTRY_ID_RE: Final = re.compile(r"^w-[0-9a-f]{16}$")
_MAX_FILE_BYTES: Final = 64 * 1024


@dataclass(frozen=True, slots=True)
class WikiEntry:
    id: str
    status: str
    title: str
    text: str
    privacy: str
    source_id: str
    source_hash: str
    tenant: str = ""
    failures: tuple[str, ...] = field(default_factory=tuple)

    def render(self) -> str:
        front: dict[str, Any] = {
            "id": self.id,
            "status": self.status,
            "title": self.title,
            "privacy": self.privacy,
            "tenant": self.tenant,
            "source_id": self.source_id,
            "source_hash": self.source_hash,
            "failures": list(self.failures),
        }
        header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=100).strip()
        return f"---\n{header}\n---\n\n{self.text.rstrip()}\n"

    @staticmethod
    def parse(raw: str) -> WikiEntry | None:
        """The entry in ``raw``, or ``None`` when it is not a well-formed entry."""

        if not raw.startswith("---\n"):
            return None
        head, sep, body = raw[4:].partition("\n---\n")
        if not sep:
            return None
        try:
            front = yaml.safe_load(head)
        except yaml.YAMLError:
            return None
        if not isinstance(front, dict):
            return None
        entry_id = front.get("id")
        status = front.get("status")
        if not isinstance(entry_id, str) or ENTRY_ID_RE.fullmatch(entry_id) is None:
            return None
        if status not in STATUSES:
            return None
        values: dict[str, str] = {}
        for key in ("title", "privacy", "source_id", "source_hash"):
            value = front.get(key)
            if not isinstance(value, str):
                return None
            values[key] = value
        tenant = front.get("tenant", "")
        failures = front.get("failures") or []
        if not isinstance(tenant, str) or not isinstance(failures, list):
            return None
        return WikiEntry(
            id=entry_id,
            status=status,
            text=body.strip(),
            tenant=tenant,
            failures=tuple(str(item) for item in failures),
            **values,
        )


class WikiStore:
    """Read and write the entry files of one vault."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser()
        self.dir = self.root / WIKI_DIR
        self.index_path = self.dir / ".derived" / "index.sqlite3"

    def _path(self, entry_id: str) -> Path:
        if ENTRY_ID_RE.fullmatch(entry_id) is None:
            raise ValueError("bad wiki entry id")
        return self.dir / f"{entry_id}.md"

    def get(self, entry_id: str) -> WikiEntry | None:
        if self.dir.is_symlink():
            return None
        try:
            path = self._path(entry_id)
            if path.is_symlink() or path.stat().st_size > _MAX_FILE_BYTES:
                return None
            return WikiEntry.parse(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None

    def list(self, status: str | None = None) -> list[WikiEntry]:
        if self.dir.is_symlink() or not self.dir.is_dir():
            return []
        found: list[WikiEntry] = []
        for path in sorted(self.dir.glob("w-*.md")):
            entry = self.get(path.stem)
            if entry is not None and (status is None or entry.status == status):
                found.append(entry)
        return found

    def put(self, entry: WikiEntry) -> None:
        """Write one entry atomically and durably.

        Temp file in the same directory, fsync, rename, then fsync the directory,
        so a crash leaves the old entry or the whole new one, never an empty
        file under the new name. No lock: the rename is atomic, so concurrent
        writers cannot tear a file (the last complete write wins), and ``check``,
        ``approve`` and every reader re-verify the source, so a lost update only
        ever fails closed.
        """

        if self.dir.is_symlink():
            raise OSError("refusing symlinked wiki directory")
        path = self._path(entry.id)
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".tmp-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(entry.render())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self._sync_dir()

    def _sync_dir(self) -> None:
        # Best effort: some platforms cannot open or sync a directory.
        try:
            fd = os.open(self.dir, os.O_RDONLY)
        except OSError:
            return
        try:
            with suppress(OSError):
                os.fsync(fd)
        finally:
            os.close(fd)

    # --- derived index -------------------------------------------------------------

    def _fingerprint(self) -> str:
        digest = hashlib.sha256()
        if not self.dir.is_symlink() and self.dir.is_dir():
            for path in sorted(self.dir.glob("w-*.md")):
                if path.is_symlink():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                digest.update(f"{path.name}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
        return digest.hexdigest()

    def rebuild_index(self) -> int:
        """Drop and rebuild the index from the approved files; returns the row count."""

        if self.dir.is_symlink() or self.index_path.parent.is_symlink():
            raise OSError("refusing symlinked wiki directory")
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.index_path.unlink(missing_ok=True)
        approved = self.list("approved")
        with sqlite3.connect(self.index_path) as db:
            db.execute("create table meta(key text primary key, value text)")
            db.execute(
                "create table entries(id text primary key, source_id text, tenant text,"
                " privacy text, source_hash text, title text, text text)"
            )
            db.executemany(
                "insert into entries values(?,?,?,?,?,?,?)",
                [
                    (e.id, e.source_id, e.tenant, e.privacy, e.source_hash, e.title, e.text)
                    for e in approved
                ],
            )
            db.execute("insert into meta values('fingerprint', ?)", (self._fingerprint(),))
        return len(approved)

    def ensure_index(self) -> None:
        try:
            with sqlite3.connect(self.index_path) as db:
                row = db.execute("select value from meta where key='fingerprint'").fetchone()
            if row is not None and row[0] == self._fingerprint():
                return
        except sqlite3.Error:
            pass
        self.rebuild_index()

    def _approved_rows(self) -> builtins.list[tuple[str, str, str, str, str, str, str]]:
        return [
            (entry.id, entry.source_id, entry.tenant, entry.privacy, entry.source_hash,
             entry.title, entry.text)
            for entry in self.list("approved")
        ]

    def index_rows(
        self, *, readonly: bool = False
    ) -> builtins.list[tuple[str, str, str, str, str, str, str]]:
        """Index rows, optionally without creating or updating derived state."""

        if readonly:
            try:
                if (
                    self.dir.is_symlink()
                    or self.index_path.parent.is_symlink()
                    or self.index_path.is_symlink()
                    or not self.index_path.is_file()
                ):
                    return self._approved_rows()
                uri = f"{self.index_path.absolute().as_uri()}?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    row = db.execute(
                        "select value from meta where key='fingerprint'"
                    ).fetchone()
                    if row is None or row[0] != self._fingerprint():
                        return self._approved_rows()
                    rows = db.execute(
                        "select id, source_id, tenant, privacy, source_hash, title, text"
                        " from entries order by id"
                    ).fetchall()
            except (OSError, sqlite3.Error, ValueError):
                return self._approved_rows()
            return [
                (str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]), str(r[5]), str(r[6]))
                for r in rows
            ]

        self.ensure_index()
        with sqlite3.connect(self.index_path) as db:
            rows = db.execute(
                "select id, source_id, tenant, privacy, source_hash, title, text from entries"
                " order by id"
            ).fetchall()
        return [
            (str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]), str(r[5]), str(r[6]))
            for r in rows
        ]
