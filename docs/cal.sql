-- cal's calendar and to-do lists on nidavellir. cal creates the table itself on first start; it only
-- needs to own its schema. If the schema doesn't exist and cal may not create it, run
-- this as an admin and then: ALTER SCHEMA calendar OWNER TO cal;
create schema calendar;

create table if not exists calendar.events (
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
create index if not exists events_starts_at on calendar.events (starts_at);

create table if not exists calendar.tasks (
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
create index if not exists tasks_open on calendar.tasks (list, done_at, position);
