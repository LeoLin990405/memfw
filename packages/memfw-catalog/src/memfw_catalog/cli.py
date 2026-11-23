"""Small argparse CLI for the shadow catalogue; no projection is wired."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .builder import CatalogBuilder, CatalogError, LegacyConflictError
from .store import catalog_status, export_bytes


def _common_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--vault", "--root", dest="vault", type=Path, default=Path("."))
    command.add_argument("--database", "--db", dest="database", type=Path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memfw-catalog")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    _common_arguments(build)
    build.add_argument("--notes-root", type=Path)
    build.add_argument("--edges-db", type=Path)
    build.add_argument("--related-db", type=Path)
    build.add_argument("--entities-db", type=Path)
    build.add_argument("--meta-index", type=Path)
    status = commands.add_parser("status")
    _common_arguments(status)
    export = commands.add_parser("export")
    _common_arguments(export)
    export.add_argument("--out", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    database = args.database if args.database is not None else args.vault / "catalog.sqlite3"
    try:
        if args.command == "build":
            result = CatalogBuilder(args.vault, notes_root=args.notes_root).build(
                database,
                edges_db=args.edges_db,
                related_db=args.related_db,
                entities_db=args.entities_db,
                meta_index=args.meta_index,
            )
            sys.stdout.write(json.dumps(asdict(result), ensure_ascii=False) + "\n")
        elif args.command == "status":
            sys.stdout.write(json.dumps(catalog_status(database), ensure_ascii=False) + "\n")
        else:
            raw = export_bytes(database)
            if args.out:
                args.out.write_bytes(raw)
            else:
                sys.stdout.buffer.write(raw)
        return 0
    except LegacyConflictError as exc:
        sys.stderr.write(
            json.dumps({"code": "legacy_id_conflict", "conflicts": exc.conflicts}) + "\n"
        )
        return 2
    except (CatalogError, OSError, ValueError) as exc:
        sys.stderr.write(json.dumps({"code": str(exc)}) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
