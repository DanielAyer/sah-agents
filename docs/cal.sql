-- cal's calendar on nidavellir (cal runs this itself on first start if it may).
-- Run by hand if its role lacks CREATE rights:  psql -d <db> -f docs/cal.sql
create schema if not exists calendar;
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
