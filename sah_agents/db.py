"""Databases: the LangGraph store and checkpointer, plus named Postgres connections.

Two layers, kept apart:

  store + checkpointer   LangGraph's own tables on the [db].store connection
                         (local Postgres on the laptop by default).
                           checkpointer: each agent's conversation threads (siloed by thread id)
                           store:        long-term data in namespaces, see AgentContext
  named connections      plain psycopg pools for your own tables, e.g. the
                         Postgres on nidavellir: ctx.db("nidavellir")
"""

from __future__ import annotations

import threading

_pools: dict[str, object] = {}
_lock = threading.Lock()


def dsn(cfg: dict, name: str) -> str:
    conns = cfg["db"]["connections"]
    if name not in conns:
        raise KeyError(f"no connection named '{name}' in [db.connections]")
    if not conns[name]:
        raise RuntimeError(f"[db.connections].{name} is empty: "
                           f"sah-agents config set db.connections.{name} postgresql://...")
    return conns[name]


def pool(cfg: dict, name: str):
    """A shared connection pool for a named connection (opened on first use)."""
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    with _lock:
        p = _pools.get(name)
        if p is None:
            p = ConnectionPool(dsn(cfg, name), min_size=1, max_size=4, open=True, kwargs={
                "autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
            try:
                p.wait(timeout=10)       # fail fast instead of retrying in the background
            except Exception as exc:  # noqa: BLE001
                p.close()
                raise RuntimeError(f"database '{name}' is not reachable "
                                   f"(sah-agents check for details): {exc}") from exc
            _pools[name] = p
        return p


def open_memory(cfg: dict):
    """(store, checkpointer) for the agents, set up and ready."""
    name = cfg["db"]["store"]
    if name == "memory":
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.store.memory import InMemoryStore
        return InMemoryStore(), InMemorySaver()
    from langgraph.checkpoint.postgres import PostgresSaver
    from langgraph.store.postgres import PostgresStore

    p = pool(cfg, name)
    store, saver = PostgresStore(p), PostgresSaver(p)
    store.setup()      # creates or migrates LangGraph's tables; safe to repeat
    saver.setup()
    return store, saver


def check(cfg: dict) -> list[tuple[str, bool, str]]:
    """Try every configured connection: [(name, ok, detail)]."""
    import psycopg

    results = []
    for name, uri in cfg["db"]["connections"].items():
        if not uri:
            results.append((name, False, "not configured"))
            continue
        try:
            with psycopg.connect(uri, connect_timeout=5) as conn:
                version = conn.execute("show server_version").fetchone()[0]
            results.append((name, True, f"PostgreSQL {version}"))
        except Exception as exc:  # noqa: BLE001
            results.append((name, False, str(exc).strip().splitlines()[0]))
    return results


def close_all() -> None:
    with _lock:
        for p in _pools.values():
            p.close()
        _pools.clear()
