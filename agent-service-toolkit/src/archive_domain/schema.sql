PRAGMA foreign_keys = ON;

CREATE TABLE persons (
    person_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    birth_date TEXT NOT NULL,
    former_name TEXT
);

CREATE TABLE sources (
    source_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    content TEXT NOT NULL
);

-- event_id identifies an experience; version_id identifies one revision of it.
CREATE TABLE events (
    version_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    person_id TEXT NOT NULL REFERENCES persons(person_id),
    event_type TEXT NOT NULL CHECK(event_type IN ('education', 'employment')),
    organization TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    end_status TEXT NOT NULL CHECK(end_status IN ('ended', 'ongoing', 'unknown')),
    recorded_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version >= 1),
    is_latest INTEGER NOT NULL CHECK(is_latest IN (0, 1)),
    source_id TEXT REFERENCES sources(source_id),
    UNIQUE(event_id, version),
    CHECK((end_status = 'ended' AND valid_to IS NOT NULL AND valid_to > valid_from)
       OR (end_status IN ('ongoing', 'unknown') AND valid_to IS NULL))
);

CREATE UNIQUE INDEX one_latest_version_per_event
ON events(event_id) WHERE is_latest = 1;

CREATE INDEX events_by_person_time
ON events(person_id, valid_from);

CREATE TABLE revisions (
    change_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    old_version_id TEXT NOT NULL REFERENCES events(version_id),
    new_version_id TEXT NOT NULL REFERENCES events(version_id),
    changed_at TEXT NOT NULL,
    operator TEXT NOT NULL,
    reason TEXT NOT NULL,
    source_id TEXT REFERENCES sources(source_id),
    CHECK(old_version_id <> new_version_id)
);
