"""dbbuilder: create databases and tables, and import CSV files from the inbox.

Settings:
    targets   database connections the agent may build on (names from
              [db.connections]); the agent asks which one when it isn't clear.

The connections should log in as a role that may create databases but isn't a
superuser (CREATEDB, not SUPERUSER): it then owns what it creates and can't
touch anything else. Point each connection at a maintenance database such as
"postgres"; the pack connects to the databases it creates by name.

Everything that changes something runs in two steps: the tool first returns the
plan ("ask the user to confirm ..."), and acts only when called again with
confirmed=true after the user says yes. Schema files may only create things
(tables, indexes, schemas, types, sequences, comments, ALTER TABLE ... ADD);
nothing is ever dropped or deleted.
"""

from __future__ import annotations

import csv
import functools
import io
import re
from pathlib import Path

from langchain_core.tools import tool

from . import Pack

IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
ALLOWED = re.compile(r"^\s*(create\s+(table|unique\s+index|index|schema|type|sequence)\b"
                     r"|alter\s+table\s+\S+\s+add\b|comment\s+on\b)", re.I)
PREVIEW_CHARS = 1500


def split_sql(text: str) -> list[str]:
    """Statements separated by ';' outside quotes and comments (enough for schema files)."""
    out, buf, quote, i = [], [], None, 0
    while i < len(text):
        c = text[i]
        if quote:
            buf.append(c)
            if c == quote:
                quote = None
        elif c in ("'", '"'):
            quote = c
            buf.append(c)
        elif text.startswith("--", i):
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
            continue
        elif c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
        else:
            buf.append(c)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        out.append(stmt)
    return out


class DbBuilder(Pack):
    name = "dbbuilder"
    description = "Create databases and tables; import CSV files from the inbox. Confirms first."
    settings = {"targets": ("connections", "database connections it may build on")}

    def connections(self, s: dict) -> list[str]:
        return list(s.get("targets", []))

    def tools(self, agent, s: dict) -> list:
        cfg = agent.ctx.cfg
        targets = list(s.get("targets", []))
        inbox = Path(cfg["service"]["inbox"])

        def dsn(target: str, database: str | None = None) -> str:
            from psycopg.conninfo import make_conninfo
            if target not in targets:
                raise ValueError(f"unknown target '{target}' (have: {', '.join(targets) or 'none'})")
            base = cfg["db"]["connections"].get(target, "")
            if not base:
                raise ValueError(f"connection '{target}' isn't configured")
            return make_conninfo(base, dbname=database) if database else base

        def connect(target: str, database: str | None = None):
            import psycopg
            return psycopg.connect(dsn(target, database), connect_timeout=5, autocommit=True)

        def ident(kind: str, value: str) -> str:
            if not IDENT.match(value or ""):
                raise ValueError(f"{kind} name must be lowercase letters, digits and _ (got {value!r})")
            return value

        def inbox_file(name: str) -> Path:
            p = (inbox / Path(name).name)
            if not p.is_file():
                raise ValueError(f"no file '{name}' in the inbox")
            return p

        def guard(fn):
            """Turn errors into short answers the model can read back to the user."""
            @functools.wraps(fn)
            def wrapped(*a, **k):
                try:
                    return fn(*a, **k)
                except ValueError as exc:
                    return f"Can't: {exc}"
                except Exception as exc:  # noqa: BLE001
                    return f"Failed: {str(exc).strip().splitlines()[0]}"
            return wrapped

        @tool
        @guard
        def list_targets() -> str:
            """The database servers you may build on. Ask the user which one if it isn't clear."""
            return "Targets: " + (", ".join(targets) or "none configured") + "."

        @tool
        @guard
        def list_databases(target: str) -> str:
            """Databases on a target that you can connect to; ones the agents made are marked (agents')."""
            with connect(target) as c:
                rows = c.execute(
                    "select datname, pg_get_userbyid(datdba) = current_user from pg_database "
                    "where not datistemplate and has_database_privilege(datname, 'CONNECT') "
                    "order by datname").fetchall()
            return "; ".join(f"{n}{' (agents' + chr(39) + ')' if mine else ''}" for n, mine in rows) or "None."

        @tool
        @guard
        def create_database(target: str, name: str, confirmed: bool = False) -> str:
            """Create a database. Call with confirmed=false first to get the plan; call again
            with confirmed=true only after the user says yes."""
            from psycopg import sql
            ident("database", name)
            dsn(target)
            if not confirmed:
                return f"Ask the user to confirm: create database {name} on {target}."
            with connect(target) as c:
                c.execute(sql.SQL("create database {}").format(sql.Identifier(name)))
            return f"Created database {name} on {target}."

        @tool
        @guard
        def list_inbox() -> str:
            """Files the user has put in the inbox (CSV data, schema files)."""
            if not inbox.is_dir():
                return "The inbox doesn't exist."
            files = sorted(p for p in inbox.iterdir() if p.is_file())
            return "; ".join(f"{p.name} ({p.stat().st_size} bytes)" for p in files) or "The inbox is empty."

        @tool
        @guard
        def preview_file(file: str, lines: int = 6) -> str:
            """The first lines of an inbox file (a CSV header and rows, or a schema file)."""
            p = inbox_file(file)
            with p.open(encoding="utf-8", errors="replace") as f:
                head = "".join(f.readline() for _ in range(max(1, min(lines, 40))))
            return head[:PREVIEW_CHARS]

        @tool
        @guard
        def create_tables(target: str, database: str, schema_file: str, confirmed: bool = False) -> str:
            """Run a schema file from the inbox in a database: only statements that create
            things are allowed. Call with confirmed=false for the plan, true after a yes."""
            ident("database", database)
            dsn(target)
            stmts = split_sql(inbox_file(schema_file).read_text(encoding="utf-8"))
            bad = [s.split("\n")[0][:80] for s in stmts if not ALLOWED.match(s)]
            if bad:
                return ("Can't: the schema file may only create things; refused: " + "; ".join(bad))
            if not stmts:
                return "Can't: the schema file has no statements."
            if not confirmed:
                summary = "; ".join(" ".join(s.split())[:70] for s in stmts)
                return (f"Ask the user to confirm: in {database} on {target}, run "
                        f"{len(stmts)} statement(s): {summary}")
            import psycopg
            with psycopg.connect(dsn(target, database), connect_timeout=5) as c:   # one transaction
                for s in stmts:
                    c.execute(s)
            return f"Ran {len(stmts)} statement(s) in {database} on {target}."

        @tool
        @guard
        def import_csv(target: str, database: str, table: str, file: str, confirmed: bool = False) -> str:
            """Import a CSV file from the inbox into an existing table (its first row names the
            columns). Call with confirmed=false for the plan, true after a yes."""
            from psycopg import sql
            ident("database", database)
            ident("table", table)
            dsn(target)
            p = inbox_file(file)
            with p.open(newline="", encoding="utf-8") as f:
                reader = csv.reader(f)
                header = next(reader, [])
                rows = sum(1 for _ in reader)
            cols = [h.strip() for h in header]
            for col in cols:
                ident("column", col)
            if not confirmed:
                return (f"Ask the user to confirm: import {rows} row(s) from {p.name} into "
                        f"{database}.{table} ({', '.join(cols)}) on {target}.")
            import psycopg
            with psycopg.connect(dsn(target, database), connect_timeout=5) as c:
                with c.cursor() as cur:
                    stmt = sql.SQL("copy {} ({}) from stdin with (format csv, header true)").format(
                        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, cols)))
                    with cur.copy(stmt) as copy, p.open("rb") as f:
                        while chunk := f.read(65536):
                            copy.write(chunk)
                    done = cur.rowcount
            return f"Imported {done} row(s) into {database}.{table} on {target}."

        @tool
        @guard
        def describe(target: str, database: str) -> str:
            """Tables and columns in a database, with approximate row counts."""
            ident("database", database)
            with connect(target, database) as c:
                rows = c.execute(
                    "select c.table_schema, c.table_name, string_agg(c.column_name || ' ' || c.data_type, ', ' "
                    "order by c.ordinal_position) from information_schema.columns c "
                    "where c.table_schema not in ('pg_catalog', 'information_schema') "
                    "group by 1, 2 order by 1, 2").fetchall()
            if not rows:
                return f"{database} has no tables."
            out = io.StringIO()
            for schema, table, cols in rows:
                name = table if schema == "public" else f"{schema}.{table}"
                out.write(f"{name}: {cols}. ")
            return out.getvalue().strip()

        return [list_targets, list_databases, create_database, list_inbox, preview_file,
                create_tables, import_csv, describe]
