# belisync

Reads a [Beli](https://beliapp.com) account through its unofficial API and
exports rated places as a stable JSON artifact.

Scope is Beli extraction only. Writing to Google Maps is handled by a separate
web agent that consumes `data/beli_ranked.json`; nothing here talks to Google.

Beli has no public API. Everything here comes from community reverse
engineering, cross-checked against two independent efforts that agree on the
host split and the auth shape:
[ProjectBarks/beli-api](https://github.com/ProjectBarks/beli-api) (from
observed app traffic, MIT, OpenAPI 3.1, 140 operations) and
[jcjc-dev/beli-mcp](https://github.com/jcjc-dev/beli-mcp) (from the Android
app). A third, [clementou/restaurants](https://github.com/clementou/restaurants),
is a working Python implementation of the same read path.

This package is **read-only**. It never ranks, bookmarks, follows or posts.

## Quick start

```bash
uv sync
cp .env.example .env
```

Put one identifier and your password in `.env` (gitignored). Beli is app-only,
so there is no session token to borrow — these are real account credentials.
The password is used once to mint tokens and is never written to disk.

```
BELI_EMAIL=you@example.com     # or BELI_PHONE=+14155551234
BELI_PASSWORD=...
```

### If password login is rejected

`detail='No active account found with the given credentials'` is Django
SimpleJWT's generic failure — it means the same thing for a wrong password and
for an unrecognised identifier, so it does not tell you which. Try in order:

1. **Phone, in E.164.** Two of the three reference implementations report that
   phone is the only identifier Beli's login serializer honours
   (`beli-mcp`'s schema rejects email outright). Malformed numbers are caught
   locally so they cost no login attempt.
2. **A refresh token captured from the app.** Beli onboards by phone and SMS
   code, so an account may simply have no password grant — correct credentials
   would still be rejected. Capture one instead:

   - run the Beli app through [mitmproxy](https://mitmproxy.org) (an Android
     emulator started with `-writable-system` so the CA can be installed as a
     *system* certificate — apps targeting API 24+ do not trust user CAs),
   - sign in and find `POST /api/token/` in the flow list,
   - copy `refresh` from the response body into `BELI_REFRESH_TOKEN` in `.env`.

   It is valid for 7 days and works identically to a minted one. Beli's client
   is a Capacitor webview, so its traffic is plain JSON with no certificate
   pinning observed.

Beli throttles repeated logins, so wait between attempts rather than looping.

Then run the one-shot confirmation script:

```bash
uv run python run_verify.py
```

It loads `.env`, logs in, calls every endpoint the pipeline depends on, prints
a report, and writes `data/beli_ranked.json` plus raw responses to `data/raw/`
for schema inspection. After the first run, `.beli-tokens.json` holds a refresh
token good for ~7 days, so later runs never touch the password.

The same thing is available as subcommands, which also read `.env`:

```bash
uv run belisync login    # mint tokens
uv run belisync verify   # confirm the contract + coverage report
uv run belisync pull     # export only, no report
```

## The confirmed contract

| Concern | Finding |
|---|---|
| Auth host | `backoffice-service-onboarding-t57o3dxfca-nn.a.run.app` |
| Read host | `backoffice-service-t57o3dxfca-nn.a.run.app` |
| Auth | SimpleJWT. `POST /api/token/` with `{email\|phone_no, password}` → `{access, refresh}`. No app secret. **Email login confirmed live**, despite `beli-mcp` claiming phone-only. |
| Access token | 20 minutes, `Authorization: Bearer <access>` |
| Refresh token | 7 days, **not rotated** — one login covers a week of unattended runs |
| Account UUID | the access token's `user_id` claim, so no profile call is needed |
| Mandatory headers | `Origin` (value unvalidated) **and** a browser-like `User-Agent`. Omit either → `403`. |
| Trailing slashes | mandatory on every path |
| Throttle | space requests ~400ms apart; rapid repeated logins are throttled |
| Rankings | `GET /api/get-ranking/?user=<uuid>&category=<code>`; `category` required |
| Categories | `RES`, `COF`, `DES`, `BAR`, `BAK` — no endpoint lists them |
| Bookmarks | `GET /api/get-bookmark/` — **broken live**: bare GET → `400 No identifier`, `?user=<uuid>` → `405`. Both references document it as parameterless. Treated as non-fatal. |
| Pagination | `/api/get-ranking/` returns `{results}` alone, everything inlined — **395 rows in one response, live**, no `count` or `next`. The full DRF envelope is still handled in case it appears. |
| Known flaky | `/api/followers/` and `/api/average-score/` 503 intermittently |

### Live verification (2026-11-08)

Against a real account with 575 ratings across all five categories:

- **575/575 carry a Google Place ID** (`place_id`, all `ChIJ…`-shaped), and
  575/575 carry valid coordinates. Beli resolves the Google identity upstream,
  so a consumer needs no place matching at all.
- 574 unique places — one venue is rated under two categories (`BAK` + `COF`).
  Consumers keying by place should dedupe on `google_place_id`.
- Business `status` includes `CLOSED_PERMANENTLY` (31) and
  `CLOSED_TEMPORARILY` (4); consumers may want to filter or flag these.
- `visit_dates` is empty on every row; notes are not part of the ranking
  payload (Beli stores them in a separate field table).

## Layout

```
run_verify.py          one-shot confirmation script (reads .env)
src/belisync/
  config.py      hosts, mandatory headers, category codes, token TTLs
  errors.py      auth / forbidden / throttled / contract-changed
  env.py         .env loading; real environment takes precedence
  transport.py   throttled httpx client, header injection, status→error mapping
  auth.py        TokenPair, JWT claim read, 0600 atomic token storage
  models.py      Beli-shaped models (tolerant) → RankedPlace (closed contract)
  client.py      token lifecycle, pagination, normalization
  verification.py  endpoint sweep, coverage report, artifact writing
  cli.py         login / verify / pull
```

`Business` and `RankingEntry` mirror Beli's wire format and keep unknown extra
fields, so a schema change shows up in the raw dumps instead of vanishing.
`RankedPlace` is the opposite — a closed shape later stages depend on. The
boundary between their shape and ours is deliberately one hop.

## Caveats

- **Unofficial.** Endpoints can change without notice. A failed run usually
  means Beli changed something, not that your account is wrong.
- **ToS gray area.** Your own credentials against undocumented endpoints.
  Fine for personal use; not a basis for a product.
- `data/` holds your full rating history and is gitignored. Raw dumps are
  written `0700`.
- `.env` and `.beli-tokens.json` are gitignored; the token file is written
  `0600` and replaced atomically.

## Tests

```bash
uv run pytest
```

46 tests, no network. They cover the status-to-error mapping, the
refresh-and-retry-once path, both pagination envelopes, the short-read guard,
refusal to follow an off-host pagination URL, `.env` precedence, and an
end-to-end run of `run_verify.py` against a mocked backend.
