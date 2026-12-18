"""cal: scheduler and personal assistant: your calendar and your to-do lists.

Both live in Postgres on nidavellir ([cal].db names the connection), in
<schema>.events and <schema>.tasks. cal creates them on start if they're missing
(it owns its schema; otherwise run docs/cal.sql there yourself).

    "cal, lunch with Sam next Tuesday at noon"   -> add_event
    "what's on Friday?"                           -> list_events
    "move the dentist to 4"                       -> find_events, update_event
    "cancel lunch"                                -> asks you first, then delete_event
    "add milk to my groceries list"               -> add_task (lists are made as needed)
    "what's on my to-do list?"                    -> list_tasks
    "done with milk" / "move taxes to the top"    -> complete_task / move_task

Times are stored as timestamptz and spoken in guide.timezone (or the system's).
Every turn cal is shown the next [cal].strip_days dates with their weekdays, so
"next Tuesday" lands on the right date even on a small model.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, tzinfo

from langchain_core.tools import tool

from .base import LLMAgent

log = logging.getLogger("sah_agents.cal")

ROLE = (
    "Your role: scheduler and personal assistant. You keep the user's calendar and to-do "
    "lists with your tools: add, list, find, update and delete events; add, list, "
    "complete, reorder, update and delete tasks. Tasks go on a named list (the 'to-do' "
    "list unless the user names another, like 'groceries'); a new list is made just by "
    "adding a task to it. Use the dates listed below to turn words like 'tomorrow' or "
    "'next Tuesday' into exact dates; if the day or time is unclear, ask. Before deleting "
    "anything, read it back and get a yes. Say times like '3 PM Tuesday'."
)
DEFAULT_LIST = "to-do"

# Kept separate: CREATE SCHEMA needs the right to create schemas in the database, which
# cal doesn't have when its schema was made for it (the recommended setup). Postgres
# checks that right before IF NOT EXISTS, so cal only runs it when the schema is missing.
SCHEMA_CREATE = "create schema {schema}"
TABLE_SQL = """
create table if not exists {schema}.events (
    id          bigint generated always as identity primary key,
    title       text        not null,
    starts_at   timestamptz not null,
    ends_at     timestamptz,
    all_day     boolean     not null default false,
    location    text        not null default '',
    notes       text        not null default '',
    created_by  text        not null default '',
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now()
);
create index if not exists events_starts_at on {schema}.events (starts_at);
create table if not exists {schema}.tasks (
    id          bigint generated always as identity primary key,
    list        text        not null default 'to-do',
    title       text        not null,
    notes       text        not null default '',
    due_at      timestamptz,
    due_all_day boolean     not null default false,
    position    integer     not null default 0,
    done_at     timestamptz,
    created_by  text        not null default '',
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now()
);
create index if not exists tasks_open on {schema}.tasks (list, done_at, position);
"""
SCHEMA_SQL = SCHEMA_CREATE + ";\n" + TABLE_SQL          # the whole thing, for docs/cal.sql


def local_tz(cfg: dict) -> tzinfo:
    tz = cfg["guide"]["timezone"]
    if tz:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz)
    return datetime.now().astimezone().tzinfo


def parse_when(text: str, tz: tzinfo) -> datetime:
    """ISO date or datetime -> aware datetime in tz ('2026-12-08' = midnight)."""
    dt = datetime.fromisoformat(text.strip())
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def day_range(start_date: str, end_date: str, tz: tzinfo) -> tuple[datetime, datetime]:
    """Whole days: midnight of start_date to midnight after end_date (inclusive)."""
    first = date.fromisoformat(start_date.strip()[:10])
    last = date.fromisoformat((end_date or start_date).strip()[:10])
    return (datetime.combine(first, time(), tz),
            datetime.combine(last + timedelta(days=1), time(), tz))


def spoken(dt: datetime, tz: tzinfo, all_day: bool = False) -> str:
    dt = dt.astimezone(tz)
    day = dt.strftime("%a %b %-d")
    if all_day:
        return f"{day}, all day"
    clock = dt.strftime("%-I:%M %p").replace(":00", "")
    return f"{day}, {clock}"


class CalendarDB:
    def __init__(self, pool, schema: str) -> None:
        if not schema.isidentifier():
            raise ValueError(f"bad schema name {schema!r}")
        self.pool, self.t = pool, f"{schema}.events"
        self.tasks_t = f"{schema}.tasks"
        self.schema = schema

    def setup(self) -> None:
        with self.pool.connection() as conn:
            exists = conn.execute("select 1 from pg_namespace where nspname = %s",
                                  (self.schema,)).fetchone()
            if not exists:
                conn.execute(SCHEMA_CREATE.format(schema=self.schema))
            for stmt in TABLE_SQL.format(schema=self.schema).split(";"):
                if stmt.strip():
                    conn.execute(stmt)      # one at a time: the pool prepares statements

    def add(self, title, starts_at, ends_at=None, all_day=False, location="", notes="",
            created_by="") -> dict:
        with self.pool.connection() as conn:
            return conn.execute(
                f"insert into {self.t} (title, starts_at, ends_at, all_day, location, notes,"
                f" created_by) values (%s,%s,%s,%s,%s,%s,%s) returning *",
                (title, starts_at, ends_at, all_day, location, notes, created_by)).fetchone()

    def between(self, start, end) -> list[dict]:
        with self.pool.connection() as conn:
            return conn.execute(
                f"select * from {self.t} where starts_at < %s and coalesce(ends_at, starts_at) >= %s"
                f" order by starts_at", (end, start)).fetchall()

    def find(self, query, start=None, end=None) -> list[dict]:
        sql = f"select * from {self.t} where (title ilike %s or notes ilike %s or location ilike %s)"
        args = [f"%{query}%"] * 3
        if start is not None:
            sql += " and starts_at >= %s"
            args.append(start)
        if end is not None:
            sql += " and starts_at < %s"
            args.append(end)
        with self.pool.connection() as conn:
            return conn.execute(sql + " order by starts_at limit 20", args).fetchall()

    def get(self, event_id: int) -> dict | None:
        with self.pool.connection() as conn:
            return conn.execute(f"select * from {self.t} where id = %s", (event_id,)).fetchone()

    def update(self, event_id: int, **fields) -> dict | None:
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields:
            return self.get(event_id)
        sets = ", ".join(f"{k} = %s" for k in fields) + ", updated_at = now()"
        with self.pool.connection() as conn:
            return conn.execute(f"update {self.t} set {sets} where id = %s returning *",
                                (*fields.values(), event_id)).fetchone()

    def delete(self, event_id: int) -> bool:
        with self.pool.connection() as conn:
            return conn.execute(f"delete from {self.t} where id = %s", (event_id,)).rowcount == 1

    # --- to-do lists -----------------------------------------------------------------------
    def add_task(self, title, list_name=DEFAULT_LIST, due_at=None, due_all_day=False, notes="",
                 created_by="") -> dict:
        with self.pool.connection() as conn:
            return conn.execute(
                f"insert into {self.tasks_t} (list, title, notes, due_at, due_all_day, position,"
                f" created_by) values (%s, %s, %s, %s, %s, (select coalesce(max(position), 0) + 1"
                f" from {self.tasks_t} where list = %s and done_at is null), %s) returning *",
                (list_name, title, notes, due_at, due_all_day, list_name, created_by)).fetchone()

    def tasks(self, list_name: str = "", include_done: bool = False) -> list[dict]:
        sql = f"select * from {self.tasks_t} where true"
        args: list = []
        if list_name:
            sql += " and list = %s"
            args.append(list_name)
        if not include_done:
            sql += " and done_at is null"
        sql += " order by list, done_at nulls first, position, id"
        with self.pool.connection() as conn:
            return conn.execute(sql, args).fetchall()

    def task_lists(self) -> list[dict]:
        with self.pool.connection() as conn:
            return conn.execute(
                f"select list, count(*) filter (where done_at is null) as open,"
                f" count(*) filter (where done_at is not null) as done"
                f" from {self.tasks_t} group by list order by list").fetchall()

    def get_task(self, task_id: int) -> dict | None:
        with self.pool.connection() as conn:
            return conn.execute(f"select * from {self.tasks_t} where id = %s", (task_id,)).fetchone()

    def update_task(self, task_id: int, **fields) -> dict | None:
        if not fields:
            return self.get_task(task_id)
        sets = ", ".join(f"{k} = %s" for k in fields) + ", updated_at = now()"
        with self.pool.connection() as conn:
            return conn.execute(f"update {self.tasks_t} set {sets} where id = %s returning *",
                                (*fields.values(), task_id)).fetchone()

    def move_task(self, task_id: int, position: int) -> dict | None:
        """Put an open task at POSITION (1 = top) of its list; renumbers the list."""
        cur = self.get_task(task_id)
        if cur is None:
            return None
        ids = [t["id"] for t in self.tasks(cur["list"]) if t["id"] != task_id]
        ids.insert(max(0, min(position - 1, len(ids))), task_id)
        with self.pool.connection() as conn:
            for i, tid in enumerate(ids, 1):
                conn.execute(f"update {self.tasks_t} set position = %s where id = %s", (i, tid))
        return self.get_task(task_id)

    def delete_task(self, task_id: int) -> bool:
        with self.pool.connection() as conn:
            return conn.execute(f"delete from {self.tasks_t} where id = %s", (task_id,)).rowcount == 1


class Cal(LLMAgent):
    name = "cal"
    description = "Scheduler and personal assistant: your calendar and to-do lists (on nidavellir)."
    ROLE = ROLE

    def __init__(self, ctx, model=None, db: CalendarDB | None = None) -> None:
        ccfg = ctx.cfg["cal"]
        self.tz = local_tz(ctx.cfg)
        self.strip_days = int(ccfg["strip_days"])
        self.db = db or CalendarDB(ctx.db(ccfg["db"]), ccfg["schema"])
        self.history = int(ccfg["history"])
        super().__init__(ctx, model)

    def start(self) -> None:
        try:
            self.db.setup()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"cal couldn't set up {self.db.t} ({exc}). If its role can't "
                               f"create tables there, run docs/cal.sql on that database "
                               f"yourself.") from exc
        log.info("calendar ready in %s, to-do lists in %s", self.db.t, self.db.tasks_t)

    def context(self) -> str:
        today = datetime.now(self.tz).date()
        days = [today + timedelta(days=i) for i in range(self.strip_days)]
        names = ", ".join(f"{d:%a} {d.isoformat()}" + (" (today)" if i == 0 else "")
                          for i, d in enumerate(days))
        return f"Upcoming dates: {names}."

    def line(self, e: dict) -> str:
        when = spoken(e["starts_at"], self.tz, e["all_day"])
        if e["ends_at"] and not e["all_day"]:
            when += " to " + e["ends_at"].astimezone(self.tz).strftime("%-I:%M %p").replace(":00", "")
        extra = f", at {e['location']}" if e["location"] else ""
        return f"[{e['id']}] {e['title']}: {when}{extra}"

    def task_line(self, t: dict) -> str:
        due = f", due {spoken(t['due_at'], self.tz, t['due_all_day'])}" if t["due_at"] else ""
        done = ", done" if t["done_at"] else ""
        notes = f" ({t['notes']})" if t["notes"] else ""
        return f"[{t['id']}] {t['title']}{notes}{due}{done}"

    def tools(self) -> list:
        tz, db = self.tz, self.db

        def due_value(due: str) -> tuple[datetime | None, bool]:
            """ISO date (all day) or date-time -> (due_at, due_all_day)."""
            if not due:
                return None, False
            return parse_when(due, tz), len(due.strip()) <= 10

        @tool
        def add_event(title: str, start: str, end: str = "", all_day: bool = False,
                      location: str = "", notes: str = "") -> str:
            """Add an event. start/end are ISO local times like 2026-12-08T12:00
            (or a date like 2026-12-08 with all_day=true). end is optional."""
            s = parse_when(start, tz)
            e = parse_when(end, tz) if end else None
            if e and e <= s:
                return "The end is before the start. Ask the user to check the times."
            ev = db.add(title, s, e, all_day, location, notes, created_by="cal")
            return f"Added {self.line(ev)}"

        @tool
        def list_events(start_date: str, end_date: str = "") -> str:
            """List events from start_date through end_date (ISO dates, end inclusive;
            end_date defaults to start_date)."""
            start, end = day_range(start_date, end_date, tz)
            evs = db.between(start, end)
            return "; ".join(self.line(e) for e in evs) if evs else "Nothing scheduled."

        @tool
        def find_events(query: str, start_date: str = "", end_date: str = "") -> str:
            """Find events whose title, notes or location contain the query, optionally
            within ISO dates."""
            s = day_range(start_date, "", tz)[0] if start_date else None
            e = day_range(end_date, "", tz)[1] if end_date else None
            evs = db.find(query, s, e)
            return "; ".join(self.line(x) for x in evs) if evs else "No matching events."

        @tool
        def update_event(event_id: int, title: str = "", start: str = "", end: str = "",
                         location: str = "", notes: str = "") -> str:
            """Change an event (id from list or find). Only the fields given change."""
            cur = db.get(event_id)
            if cur is None:
                return f"No event {event_id}."
            s = parse_when(start, tz) if start else None
            e = parse_when(end, tz) if end else None
            if s and not e and cur["ends_at"]:
                e = s + (cur["ends_at"] - cur["starts_at"])      # keep the duration
            ev = db.update(event_id, title=title or None, starts_at=s, ends_at=e,
                           location=location or None, notes=notes or None)
            return f"Updated {self.line(ev)}"

        @tool
        def delete_event(event_id: int, confirmed: bool = False) -> str:
            """Delete an event. Call first with confirmed=false to read it back; only
            call with confirmed=true after the user has said yes."""
            cur = db.get(event_id)
            if cur is None:
                return f"No event {event_id}."
            if not confirmed:
                return f"Ask the user to confirm deleting {self.line(cur)}"
            db.delete(event_id)
            return f"Deleted {cur['title']}."

        @tool
        def add_task(title: str, list_name: str = DEFAULT_LIST, due: str = "", notes: str = "") -> str:
            """Add a task to a to-do list (made if it doesn't exist yet). list_name: the list,
            like 'groceries'; default 'to-do'. due: optional ISO date or local date-time."""
            due_at, all_day = due_value(due)
            name = (list_name or DEFAULT_LIST).strip().lower()
            t = db.add_task(title, name, due_at, all_day, notes, created_by="cal")
            return f"Added to {name}: {self.task_line(t)}"

        @tool
        def list_tasks(list_name: str = "", include_done: bool = False) -> str:
            """The open tasks on one list (list_name), or on every list if it's empty, in
            order. include_done=true adds finished ones."""
            tasks = db.tasks(list_name.strip().lower(), include_done)
            if not tasks:
                return f"No tasks on {list_name}." if list_name else "No open tasks."
            out, current = [], None
            for t in tasks:
                if t["list"] != current:
                    current = t["list"]
                    out.append(f"{current}:")
                out.append(self.task_line(t))
            return " ".join(out)

        @tool
        def list_task_lists() -> str:
            """The to-do lists, with how many tasks are open and done on each."""
            lists = db.task_lists()
            if not lists:
                return "No lists yet."
            return "; ".join(f"{r['list']}: {r['open']} open, {r['done']} done" for r in lists)

        @tool
        def complete_task(task_id: int) -> str:
            """Mark a task done (id from list_tasks)."""
            t = db.update_task(task_id, done_at=datetime.now(tz))
            return f"Done: {t['title']}." if t else f"No task {task_id}."

        @tool
        def reopen_task(task_id: int) -> str:
            """Undo 'done' on a task."""
            t = db.update_task(task_id, done_at=None)
            return f"Reopened: {self.task_line(t)}" if t else f"No task {task_id}."

        @tool
        def update_task(task_id: int, title: str = "", list_name: str = "", due: str = "",
                        clear_due: bool = False, notes: str = "") -> str:
            """Change a task: title, move it to another list, set or clear its due date, or
            notes. Only the fields given change."""
            if db.get_task(task_id) is None:
                return f"No task {task_id}."
            fields: dict = {}
            if title:
                fields["title"] = title
            if list_name:
                fields["list"] = list_name.strip().lower()
            if notes:
                fields["notes"] = notes
            if clear_due:
                fields["due_at"], fields["due_all_day"] = None, False
            elif due:
                fields["due_at"], fields["due_all_day"] = due_value(due)
            t = db.update_task(task_id, **fields)
            return f"Updated: {self.task_line(t)}"

        @tool
        def move_task(task_id: int, position: int) -> str:
            """Reorder: put a task at this position on its list (1 = top)."""
            t = db.move_task(task_id, position)
            return f"Moved {t['title']} to position {position} on {t['list']}." if t else f"No task {task_id}."

        @tool
        def delete_task(task_id: int, confirmed: bool = False) -> str:
            """Delete a task. Call first with confirmed=false to read it back; only call with
            confirmed=true after the user has said yes."""
            t = db.get_task(task_id)
            if t is None:
                return f"No task {task_id}."
            if not confirmed:
                return f"Ask the user to confirm deleting {self.task_line(t)} from {t['list']}"
            db.delete_task(task_id)
            return f"Deleted {t['title']}."

        return [add_event, list_events, find_events, update_event, delete_event,
                add_task, list_tasks, list_task_lists, complete_task, reopen_task, update_task,
                move_task, delete_task]
