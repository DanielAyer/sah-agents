"""The agents' Postgres: one login role per agent, all in the group role "agents".

The apply helper (root) renders two things and installs them:

  roles.sql   run as postgres in the agents' cluster: creates the group role and the
              "agents" database if missing; for each enabled agent, a login role that is a
              member of "agents" and switches to it on login (ALTER ROLE ... SET role), so
              everything any agent creates is owned by "agents" and open to every agent;
              agents no longer enabled lose their login (their roles and data stay).
  .pgpass     the service user's password file: one random password per agent for the
              agents' cluster; lines for other servers (e.g. nidavellir) are kept as they are.

Restricted databases (owned by one agent, granted to named others) are an fu.
"""

from __future__ import annotations

import secrets
from pathlib import Path

GROUP = "agents"          # the group role, and the shared database
CONNECTION = "agents"     # [db.connections] entry for the agents' cluster
PGPASS = "/var/lib/sah-agents/.pgpass"


def cluster_endpoint(cfg: dict) -> tuple[str, int]:
    from psycopg.conninfo import conninfo_to_dict
    d = conninfo_to_dict(cfg["db"]["connections"][CONNECTION])
    return d.get("host") or "127.0.0.1", int(d.get("port") or 5432)


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _ident(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


def read_pgpass(path: str | Path) -> list[str]:
    p = Path(path)
    return p.read_text().splitlines() if p.exists() else []


def render(cfg: dict, agents: list[str], pgpass_lines: list[str]) -> tuple[str, str]:
    """(roles.sql, new .pgpass text). Keeps existing passwords; makes new ones as needed."""
    host, port = cluster_endpoint(cfg)
    ours = f"{host}:{port}:*:"
    existing = {}
    others = []
    for line in pgpass_lines:
        if line.startswith(ours):
            user, _, pw = line[len(ours):].partition(":")
            existing[user] = pw
        elif line.strip():
            others.append(line)
    passwords = {a: existing.get(a) or secrets.token_urlsafe(24) for a in agents}

    sql = [
        "\\set ON_ERROR_STOP on",
        f"SELECT 'CREATE ROLE {GROUP} NOLOGIN' WHERE NOT EXISTS "
        f"(SELECT FROM pg_roles WHERE rolname = {_lit(GROUP)})\\gexec",
        f"ALTER ROLE {GROUP} NOLOGIN CREATEDB;",
    ]
    for a in agents:
        sql += [
            f"SELECT format('CREATE ROLE %I', {_lit(a)}) WHERE NOT EXISTS "
            f"(SELECT FROM pg_roles WHERE rolname = {_lit(a)})\\gexec",
            f"ALTER ROLE {_ident(a)} LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB PASSWORD {_lit(passwords[a])};",
            f"GRANT {GROUP} TO {_ident(a)};",
            f"ALTER ROLE {_ident(a)} SET role = {_lit(GROUP)};",
        ]
    keep = "ARRAY[" + ", ".join(_lit(a) for a in agents) + "]::text[]" if agents else "ARRAY[]::text[]"
    sql += [
        f"SELECT 'CREATE DATABASE {GROUP} OWNER {GROUP}' WHERE NOT EXISTS "
        f"(SELECT FROM pg_database WHERE datname = {_lit(GROUP)})\\gexec",
        "DO $$ DECLARE r text; BEGIN",
        "  FOR r IN SELECT m.rolname FROM pg_auth_members am",
        "           JOIN pg_roles m ON m.oid = am.member JOIN pg_roles g ON g.oid = am.roleid",
        f"           WHERE g.rolname = {_lit(GROUP)} AND NOT (m.rolname = ANY ({keep})) LOOP",
        "    EXECUTE format('ALTER ROLE %I NOLOGIN', r);",
        "  END LOOP;",
        "END $$;",
    ]
    pgpass = others + [f"{ours}{a}:{passwords[a]}" for a in agents]
    return "\n".join(sql) + "\n", "\n".join(pgpass) + "\n"
