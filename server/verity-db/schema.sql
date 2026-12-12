-- Verity rip database: checksums of ripped DVD / Blu-ray titles, so rips can be checked
-- against other people's rips of the same disc (AccurateRip, but for video).
-- Nothing personal is stored: a disc is its TheDiscDB content hash, a title its playlist /
-- title number and segment map, and a submitter a salted hash of a random install id.

CREATE TABLE IF NOT EXISTS streams (
  disc_hash   TEXT NOT NULL,          -- TheDiscDB content hash (32 hex)
  title_key   TEXT NOT NULL,          -- e.g. "00800.mpls|262" or "01|1-30"
  stream_hash TEXT NOT NULL,          -- SHA-256 of the stream's packets (64 hex)
  type        TEXT NOT NULL,          -- video | audio | subtitle
  codec       TEXT NOT NULL DEFAULT '',
  lang        TEXT NOT NULL DEFAULT '',
  duration    REAL NOT NULL DEFAULT 0,
  first_seen  INTEGER NOT NULL,
  PRIMARY KEY (disc_hash, title_key, stream_hash)
);

CREATE TABLE IF NOT EXISTS votes (
  disc_hash   TEXT NOT NULL,
  title_key   TEXT NOT NULL,
  stream_hash TEXT NOT NULL,
  submitter   TEXT NOT NULL,          -- SHA-256(server salt + install id)
  backend     TEXT NOT NULL DEFAULT '',
  created     INTEGER NOT NULL,
  PRIMARY KEY (disc_hash, title_key, stream_hash, submitter)
);

CREATE INDEX IF NOT EXISTS votes_disc ON votes (disc_hash);
