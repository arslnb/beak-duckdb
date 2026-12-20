"""Ask a question or browse a trusted local DuckDB file read-only."""

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs

import duckdb

from . import _planner, run
from .browser import preview
from .catalog import catalog
from .compare import MODES, Comparison, encode
from .general.algebra import ident
from .jev import MODEL, JevError
from .openai_sql import MODEL as OPENAI_MODEL
from .query import restrict

STATIC = Path(__file__).parent / "static"
MIMES = {
    ".css": "text/css",
    ".js": "text/javascript",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
}
ASSETS = {"/" + f.name: f for f in STATIC.iterdir() if f.suffix in MIMES and f.is_file()}


def _json(content):
    return json.dumps(content, default=encode, allow_nan=False).encode()


def make_handler(con, planner, database, comparison, *, category_index=False):
    query_lock = Lock()
    info = catalog(con, planner.schema, database) | {
        "model": MODEL,
        "openai_model": OPENAI_MODEL,
        "openai_configured": comparison.llm.client.configured,
        "configured": planner.client.configured,
        "category_index": category_index,
        "category_menu": planner.category_menu,
        "today": planner.today,
        "version": duckdb.__version__,
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def local_request(self):
            port = self.server.server_port
            host = self.headers.get("Host")
            return (
                host in {f"localhost:{port}", f"127.0.0.1:{port}"}
                and self.headers.get("Origin") in {None, f"http://{host}"}
                and self.headers.get("Sec-Fetch-Site") in {None, "same-origin", "none"}
            )

        def log_request(self, code="-", size="-"):
            # Preview URLs can contain values from the user's database.
            pass

        def send(self, content, mime="application/json", code=200):
            if not isinstance(content, bytes):
                content = _json(content)
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if not self.local_request():
                return self.send_error(403)
            path, _, query = self.path.partition("?")
            if path == "/catalog":
                return self.send(info)
            if path == "/preview":
                try:
                    params = parse_qs(
                        query, keep_blank_values=True, strict_parsing=True, max_num_fields=5
                    )
                    with query_lock:
                        page = preview(con, planner.schema, params)
                    return self.send(page)
                except (ValueError, TypeError, OverflowError, duckdb.Error):
                    return self.send({"message": "Unable to preview that selection."}, code=400)
            if path == "/":
                page = (STATIC / "index.html").read_bytes()
                page = page.replace(
                    b"<!-- workspace -->", (STATIC / "workspace.html").read_bytes(), 1
                )
                return self.send(page, "text/html; charset=utf-8")
            if asset := ASSETS.get(path):
                return self.send(asset.read_bytes(), MIMES[asset.suffix])
            return self.send_error(404)

        def publish(self, event):
            self.wfile.write(_json(event) + b"\n")
            self.wfile.flush()

        def do_POST(self):
            if (
                not self.local_request()
                or self.path != "/ask"
                or self.headers.get_content_type() != "application/json"
            ):
                return self.send_error(403)
            streaming = False
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    return self.send_error(413)
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise TypeError
                mode = data.get("mode", "jev")
                if mode not in MODES or type(data.get("stream", False)) is not bool:
                    raise ValueError
                streaming = data.get("stream", False)
                if streaming:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                result = comparison.ask(
                    data.get("question"),
                    data.get("choices"),
                    query_lock=query_lock,
                    mode=mode,
                    emit=self.publish if streaming else None,
                )
            except (BrokenPipeError, ConnectionResetError):
                return
            except (ValueError, TypeError, RecursionError, OverflowError, duckdb.Error):
                result = {"status": "error", "message": "Check the request and data types."}
                if not streaming:
                    return self.send(result, code=400)
            if streaming:
                return self.publish({"type": "done", "result": result})
            self.send(result)

    return Handler


def _arguments(argv):
    parser = argparse.ArgumentParser(
        prog="beak",
        description=__doc__,
        epilog="Questions, schema metadata, choices and candidate SQL may reach the selected providers.",
    )
    parser.add_argument(
        "question", nargs="?", help="Print one report as JSON. Omit to serve the playground."
    )
    parser.add_argument(
        "--db", type=Path, help="Existing DuckDB file. Omit to start an empty playground."
    )
    parser.add_argument("--schema", help="Use a specific schema in that database.")
    parser.add_argument(
        "--mode", choices=MODES, default="jev", help="Mode for a single question (default jev)."
    )
    parser.add_argument("--port", type=int, default=7474, help="Loopback playground port.")
    parser.add_argument(
        "--plan-only", action="store_true", help="Return the Jev plan without executing it."
    )
    parser.add_argument(
        "--choose", action="append", default=[], metavar="KEY=VALUE", help="Answer a clarification."
    )
    parser.add_argument(
        "--category-index",
        action="store_true",
        help="Sample text labels locally. Matching labels may reach Jev in SQL.",
    )
    parser.add_argument(
        "--category-menu",
        action="store_true",
        help="Allow Jev to see alternative labels from the local index.",
    )
    args = parser.parse_args(argv)
    if args.db is not None and not args.db.is_file():
        parser.error("Expected an existing DuckDB file.")
    if not args.db and (args.question is not None or args.schema or args.category_index):
        parser.error("Supply --db /path/to/data.duckdb.")
    if args.category_menu and not args.category_index:
        parser.error("--category-menu requires --category-index.")
    if not 0 <= args.port <= 65535:
        parser.error("Port must be between 0 and 65535.")
    if args.question is None and (args.plan_only or args.choose or args.mode != "jev"):
        parser.error("Supply a question to use --plan-only, --choose or --mode.")
    if args.plan_only and args.mode != "jev":
        parser.error("--plan-only is available for Jev.")
    if any("=" not in pair for pair in args.choose):
        parser.error("Supply --choose KEY=VALUE.")
    return args


def main(argv=None):
    args = _arguments(argv)
    try:
        with duckdb.connect(
            str(args.db.resolve()) if args.db else ":memory:",
            read_only=bool(args.db),
            config={
                "threads": 2,
                "enable_external_access": False,
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
            },
        ) as con:
            if args.schema:
                con.execute("SET schema = ?", [ident(args.schema)])
            restrict(con)
            planner = _planner(
                con, category_index=args.category_index, category_menu=args.category_menu
            )
            comparison = Comparison(con, planner)
            if args.question is not None:
                choices = dict(pair.split("=", 1) for pair in args.choose)
                if args.plan_only:
                    result = run(con, planner, args.question, choices, plan_only=True)
                    result["usage"] = planner.client.usage
                else:
                    result = comparison.ask(args.question, choices, mode=args.mode)
                print(json.dumps(result, default=encode, allow_nan=False, indent=2))
                ok = result["status"] == "ok" or result.get("openai", {}).get("status") == "ok"
                return 0 if ok else 1

            handler = make_handler(
                con, planner, args.db, comparison, category_index=args.category_index
            )
            with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
                if not planner.schema.tables:
                    print(
                        "No visible tables. Start Beak with --db /path/to/data.duckdb and optionally --schema NAME."
                    )
                elif not planner.client.configured:
                    print("Set TYPESAFE_API_KEY and restart Beak to use Jev.")
                print(f"Beak is running at http://127.0.0.1:{server.server_port}", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
        return 0
    except (JevError, ValueError, OSError, duckdb.Error) as error:
        print(f"beak: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
