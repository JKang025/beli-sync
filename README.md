# beli

A read-only CLI over your own [Beli](https://beliapp.com) data: the places you
have rated and bookmarked, with each place's details. Built for agents to call
with no setup. Every command prints JSON, state lives in one fixed folder, the
data refreshes itself, and an expired session renews from the macOS Keychain.

Beli has no public API. This uses its undocumented backend, as mapped by
community reverse engineering and then verified live
([docs/beli-endpoints.md](docs/beli-endpoints.md)). It never writes to Beli.

Writing to Google Maps is out of scope: a separate web agent does that, using
the Google Place IDs this CLI returns.

## Setup, once

```bash
uv tool install --editable /Users/jkang/repos/mobile-agent
beli auth login
```

`beli auth login` asks for your Beli email (or `+1…` phone) and password,
stores the password in the macOS Keychain, and runs a first sync. It can also
take `BELI_EMAIL` / `BELI_PHONE` / `BELI_PASSWORD` from the environment or a
`.env` in the current directory.

After that, `beli` works from any directory, for you or an agent.

## Use

```bash
beli schema                                   # what an agent should read first
beli places --status bookmarked
beli places -c RES --city brooklyn --min-score 9 --open-only
beli places --near 40.7128,-74.0060 --within 1
beli place "Lucali"
beli stats --by cuisine
beli sql "SELECT name, best_score FROM place_summary ORDER BY best_score DESC LIMIT 10"
beli export --format csv --out places.csv
beli status                                   # login and snapshot state, no network
```

[AGENTS.md](AGENTS.md) is the guide for agents: recipes, the output envelope,
and what each exit code means.

## How it works

```
beli <query>
  └─ snapshot older than 12h, or missing?
       └─ sync: ~10 requests to Beli (rankings + bookmarks × 5 categories)
            └─ session: stored token → refresh, or Keychain password → login
            └─ build a fresh SQLite file, swap it in atomically
  └─ answer from the local SQLite snapshot (read-only)
```

- **Local snapshot.** Beli can't filter your own data, so every question would
  otherwise refetch everything. One sync of about 10 requests costs ~5 seconds,
  then every query is instant and makes no requests. That's also kinder to an
  unofficial API than an agent firing one request per question.
- **Rebuilt, never migrated.** Each sync writes a complete new database and
  renames it over the old one. Readers never see a half-written file,
  deletions on Beli disappear locally, and a schema change just rebuilds.
- **One sync at a time.** Several agent calls can arrive at once. A file lock
  makes the first one sync and the rest find a fresh snapshot.
- **Stale beats nothing.** If an automatic sync fails but a snapshot exists,
  the command answers from it and says so in `meta.warnings`.
- **Read-only SQL.** `beli sql` opens the snapshot read-only twice over (a
  `mode=ro` URI and `query_only`), and adds a `distance_km()` function.

State, in `~/.local/share/beli/` (or `$BELI_HOME`):

| File | Holds |
|---|---|
| `tokens.json` | session tokens, `0600` |
| `account.json` | which email/phone to log in with (not secret) |
| `beli.db` | the snapshot, `0600` |
| `sync.lock` | held during a sync |

The password is only ever in the Keychain, under service `beli-cli`.

## Data

The database holds 620 places, 575 ratings and 46 bookmarks for the account
it was built against. Every place carries a Google Place ID. See
`beli schema` for every column. Highlights:

- **places**: name, Google `place_id`, status/`is_closed`, city, neighborhood,
  coordinates, cuisines, price, website, phone, opening hours, distinctions
  (awards and list placements).
- **ratings**: category, score, rank within category, when rated, last visit.
- **bookmarks**: category, when bookmarked.

Not available: notes (the endpoint returns nothing for this account) and
per-visit dates (empty on Beli's side; `last_visited` is the latest one).

## Development

```bash
uv sync
uv run pytest
```

Tests never touch the network, your real Keychain, your state folder, or
this repo's `.env`. `tests/conftest.py` isolates all four.

## Caveats

- **Unofficial.** Beli can change its API without notice. When it does,
  commands exit with code 5 and a message naming what changed.
- **ToS gray area.** Your own credentials against undocumented endpoints.
  Fine for personal use; not a basis for a product.
- **The session renews weekly** from the Keychain password. If you change your
  Beli password, run `beli auth login` again.
