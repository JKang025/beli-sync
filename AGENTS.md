# Using `beli` from an agent

`beli` is a read-only command-line view of one person's Beli account: the
places they have **rated** and the places they have **bookmarked** (want to
try), with each place's details. It is on the PATH; call it from any
directory. It never changes anything on Beli.

## Orient first

```bash
beli schema
```

returns every command, option, table, column and exit code as JSON. It needs
no network and is always safe to call.

## Everyday queries

```bash
beli places --status bookmarked                       # the want-to-try list
beli places --status rated --sort rated --limit 10    # most recently rated
beli places -c RES --min-score 9 --open-only          # top restaurants, still open
beli places --city brooklyn --cuisine thai            # city also matches borough
beli places --search pizza                            # name, cuisine, neighborhood or city
beli places --near 40.7128,-74.0060 --within 1        # within 1 km, nearest first
beli place "Lucali"                                   # one place in full, incl. hours
beli stats --by cuisine                               # counts and average scores
beli sql "SELECT name, best_score FROM place_summary WHERE is_bookmarked"
beli export --format csv --out places.csv             # everything, for another tool
```

Categories: `RES` restaurants, `COF` coffee & tea, `DES` dessert, `BAR` bars,
`BAK` bakeries. With `-c`, scores and filters use only that category's
ratings.

`beli places` returns at most 50 places by default; `meta.total` says how many
matched. Use `--limit 0` for all of them.

## Reading the output

Success is one JSON object on **stdout**:

```json
{"ok": true, "command": "places", "data": [...],
 "meta": {"synced_at": "...", "snapshot_age_hours": 0.4, "synced_now": false,
          "warnings": [], "count": 10, "total": 46}}
```

Failure is one JSON object on **stderr** with a non-zero exit code:

```json
{"ok": false, "command": "place",
 "error": {"type": "ambiguous", "message": "...", "hint": "...", "details": {...}}}
```

| Exit | Meaning | What to do |
|---|---|---|
| 0 | Success | Read `data`. Check `meta.warnings`. |
| 2 | Bad arguments or bad SQL | Fix the call. `error.hint` says how. |
| 3 | No usable login | **Ask the user to run `beli auth login`.** Do not retry, and do not try to log in yourself: it needs their password. |
| 4 | Beli throttled, down or unreachable | Retry in a minute. |
| 5 | Beli's API changed | Tell the user the CLI needs updating. Do not retry. |
| 6 | No place matched, or a name matched several | For several, pick from `error.details.candidates` and repeat with its `beli_id`. |
| 1 | Anything else | Report `error.message`. |

## Freshness

Data comes from a local snapshot. Query commands refresh it from Beli
automatically when it is older than 12 hours, which takes about 5 seconds.
Pass `--refresh` when the user says they just rated or bookmarked something.

If an automatic refresh fails but an older snapshot exists, the command still
answers and explains in `meta.warnings`. Mention the snapshot's age to the
user when it matters.

## Identity

Every place has two ids:

- `beli_id`: Beli's id. Use it with `beli place`.
- `place_id`: the Google Place ID (`ChIJ...`). Use it to find the exact place
  on Google Maps. Never match by name when you have this.

A place rated in two categories, such as a cafe rated for coffee and for
pastries, is **one** place with two entries in `ratings`.

Places whose `is_closed` is true are permanently or temporarily closed.
