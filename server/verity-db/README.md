# Verity rip database server

AccurateRip for DVD and Blu-ray rips. Verity sends the SHA-256 of every stream in a
finished title (video, each audio track, each subtitle track). The server tells it how
many *other* people got the same checksums for the same disc and title.

The server is a Cloudflare Worker with a D1 (SQLite) database. Cloudflare's free plan is
more than enough: 100,000 requests and 5 GB of storage a day.

## What gets stored

| Field | Example |
|---|---|
| Disc | TheDiscDB content hash, `0EE7B64BEC16DD1240245B4B7BE4A0F6` |
| Title | playlist or title number plus segment map, `00763.mpls\|262` |
| Stream | type, codec, language, and the SHA-256 of its packets |
| Submitter | SHA-256 of a secret salt plus Verity's random install id |

No file names, paths, IP addresses or account details are stored.

## Deploy (once)

You need Node.js (`sudo dnf install nodejs`) and a Cloudflare account. Run these from this
folder (`server/verity-db`):

```bash
npx wrangler login                          # opens the browser to sign in to Cloudflare
npx wrangler d1 create verity-db            # prints a database_id
#   paste that id into wrangler.toml in place of REPLACE_WITH_DATABASE_ID
npx wrangler d1 execute verity-db --remote --file schema.sql
openssl rand -hex 32 | npx wrangler secret put SALT
npx wrangler deploy                         # prints https://verity-db.<you>.workers.dev
```

Check the server is up: `curl https://verity-db.<you>.workers.dev/health` should print
`{"ok":true}`.

Then, in Verity, open **Options → Verity rip database**, paste that URL as the **Server**,
and tick **Share checksums of my good rips** if you want to contribute. To make the URL
the default for everyone, set `veritydb_url` in `verity/config.py` before the next release.

Don't change the `SALT` secret after people have started submitting. If you do, everyone's
earlier submissions will look like they came from someone else.

The public server runs at **https://verity-db.williammaitland.net** (the custom domain is
set in `wrangler.toml`). Verity 1.6.3 and later move settings that still use the old
`verity-db.wildos-world.workers.dev` address to it automatically.

## API

```
GET  /v1/discs/<content hash>?me=<install id>
     → {"disc_hash": "...", "titles": {"00763.mpls|262": {"duration": 3486.1,
         "streams": {"<sha256>": {"type": "video", "codec": "h264", "lang": "", "count": 3}}}}}
       Count is the number of different installs, not counting the caller.

POST /v1/submissions
     {"install": "<random id>", "disc_hash": "...",
      "titles": [{"key": "00763.mpls|262", "duration": 3486.1, "backend": "MakeMKV",
                  "streams": [{"type": "video", "codec": "h264", "lang": "", "hash": "<sha256>"}]}]}
```

## Tests

```bash
node --test test/            # Node 22+, uses an in-memory SQLite in place of D1
npx wrangler dev             # local server with a local D1, on http://localhost:8787
```

## Limits

Like AccurateRip, the database trusts its submitters. Someone determined could submit
made-up checksums under many install ids. Two things limit the damage:

- A database match only clears doubts that come from read errors. Wrong lengths and failed
  decode checks still mark the title Suspicious.
- A fake checksum can't make a bad rip look good. It would have to equal that bad rip's own
  checksum.

If spam ever becomes a problem, add Cloudflare's rate limiting rule for `/v1/submissions`
(dashboard → Security → WAF → Rate limiting rules).
