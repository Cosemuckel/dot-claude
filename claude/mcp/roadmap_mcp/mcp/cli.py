"""Command-line interface for the legacy ROADMAP.md importer and the JSON and Markdown exporters (M5, WP5).

Standard library only. This module parses arguments, opens the store, and calls the importer, interchange, and
exporter. It holds no roadmap rules and writes no SQL. Every failure is reported on stderr with a nonzero exit code;
nothing is swallowed, and a failed import leaves the store unchanged because the underlying load is one transaction.

Commands (run from any directory):

    cli.py [--db PATH] import [ROADMAP_MD]     load the legacy ROADMAP.md (default: nearest ROADMAP.md above this
                                               module, or the file named by ROADMAP_MD_PATH)
    cli.py [--db PATH] export-json [-o FILE]   write the canonical JSON document (default: stdout)
    cli.py [--db PATH] import-json FILE        load a canonical JSON document; FILE '-' reads stdin
    cli.py [--db PATH] export-md [-o FILE]     write the legacy-layout Markdown (default: stdout)

--db overrides the store path (default: the store module's STORE_PATH, which ROADMAP_MCP_DB overrides). Every command migrates the store to the
supported schema before it runs, which is a no-op for a database already at that version.

Exit codes:
    0  success
    1  input rejected: malformed legacy ROADMAP.md, invalid interchange document, or non-UTF-8 input
    2  usage error (reported by argparse)
    3  store error (StoreError); the message carries its JSON error code
    4  file I/O error (missing file, unreadable path, unwritable output)
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

# store.py, engine.py, importer.py, interchange.py, and exporter.py sit beside this module and are not a package;
# the same path setup as the other M5 modules.
_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

from exporter import export_markdown  # noqa: E402
from importer import LegacyParseError, load_legacy_roadmap, read_legacy_roadmap  # noqa: E402
from interchange import InterchangeError, export_json, import_json  # noqa: E402
from roadmap_paths import RoadmapNotFoundError, find_roadmap_md  # noqa: E402
from store import StoreError, connect, migrate  # noqa: E402

EXIT_OK: Final = 0
EXIT_INPUT: Final = 1
EXIT_STORE: Final = 3
EXIT_IO: Final = 4

Handler = Callable[[argparse.Namespace], int]


@contextmanager
def _open_store(db: Path | None) -> Iterator[sqlite3.Connection]:
    # connect() does not migrate; migrate() brings the schema to the supported version under the write lock.
    conn = connect(db)
    try:
        migrate(conn)
        yield conn
    finally:
        conn.close()


def _write_output(output: Path | None, text: str) -> None:
    if output is None:
        # Bytes, not sys.stdout text: the canonical form is LF-only on every platform.
        sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.buffer.flush()
        return
    output.write_text(text, encoding="utf-8", newline="\n")


def _cmd_import(args: argparse.Namespace) -> int:
    # Resolved here, not at import time, so a missing ROADMAP.md fails this command only.
    source: Path = args.roadmap if args.roadmap is not None else find_roadmap_md(Path(__file__).resolve().parent)
    roadmap = read_legacy_roadmap(source)
    with _open_store(args.db) as conn:
        revision = load_legacy_roadmap(conn, roadmap)
    print(
        f"imported {len(roadmap.milestones)} milestones and {len(roadmap.wps)} WPs "
        f"from {source} at revision {revision}"
    )
    return EXIT_OK


def _cmd_export_json(args: argparse.Namespace) -> int:
    with _open_store(args.db) as conn:
        text = export_json(conn)
    _write_output(args.output, text)
    return EXIT_OK


def _cmd_import_json(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    with _open_store(args.db) as conn:
        revision = import_json(conn, text)
    print(f"imported JSON document into the store at revision {revision}")
    return EXIT_OK


def _cmd_export_md(args: argparse.Namespace) -> int:
    with _open_store(args.db) as conn:
        text = export_markdown(conn)
    _write_output(args.output, text)
    return EXIT_OK


def _db_option(default: object) -> argparse.ArgumentParser:
    # The top-level parser sets the real default. Subcommands use SUPPRESS so that a --db given before the
    # command is not overwritten by the subparser default when the subparser namespace is merged in.
    option = argparse.ArgumentParser(add_help=False)
    option.add_argument(
        "--db", type=Path, default=default, help="store database path (default: the store's STORE_PATH)"
    )
    return option


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py", description="Roadmap MCP import and export.", parents=[_db_option(None)]
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    common = _db_option(argparse.SUPPRESS)

    imp = sub.add_parser("import", parents=[common], help="load the legacy ROADMAP.md into an empty store")
    imp.add_argument(
        "roadmap", nargs="?", type=Path, default=None, help="legacy ROADMAP.md path (default: nearest ROADMAP.md above this module)"
    )
    imp.set_defaults(handler=_cmd_import)

    exp_json = sub.add_parser("export-json", parents=[common], help="write the canonical JSON document")
    exp_json.add_argument("-o", "--output", type=Path, default=None, help="output file (default: stdout)")
    exp_json.set_defaults(handler=_cmd_export_json)

    imp_json = sub.add_parser(
        "import-json", parents=[common], help="load a canonical JSON document into an empty store"
    )
    imp_json.add_argument("file", help="JSON document path, or '-' for stdin")
    imp_json.set_defaults(handler=_cmd_import_json)

    exp_md = sub.add_parser("export-md", parents=[common], help="render the store in the legacy ROADMAP.md layout")
    exp_md.add_argument("-o", "--output", type=Path, default=None, help="output file (default: stdout)")
    exp_md.set_defaults(handler=_cmd_export_md)

    return parser


def _fail(command: str, exit_code: int, message: str) -> int:
    print(f"error: {command}: {message}", file=sys.stderr)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    handler: Handler = args.handler
    command: str = args.command
    try:
        return handler(args)
    except LegacyParseError as exc:
        return _fail(command, EXIT_INPUT, f"legacy ROADMAP.md is malformed: {exc}")
    except InterchangeError as exc:
        return _fail(command, EXIT_INPUT, f"invalid JSON document: {exc}")
    except UnicodeDecodeError as exc:
        return _fail(command, EXIT_INPUT, f"input is not valid UTF-8: {exc}")
    except StoreError as exc:
        retry = " (retryable)" if exc.retryable else ""
        return _fail(command, EXIT_STORE, f"{exc.code}{retry}: {exc}")
    except RoadmapNotFoundError as exc:
        return _fail(command, EXIT_IO, str(exc))
    except OSError as exc:
        target = exc.filename if exc.filename is not None else "stream"
        return _fail(command, EXIT_IO, f"cannot access {target}: {exc.strerror or exc}")


if __name__ == "__main__":
    raise SystemExit(main())
