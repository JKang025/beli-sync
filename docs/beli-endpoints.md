# Beli endpoints: live-verified status

Probed read-only against a real account on 2026-11-09, recording response
shapes only. This supersedes the community references wherever they disagree.
`{uuid}` is the account UUID from the access token's `user_id` claim.

**2026-11-23:** the ONBOARD host started checking the `Origin` value. Only
`http://localhost` passes; `https://localhost` (the previous value), a missing
Origin, `https://beliapp.com` and `capacitor://localhost` all get
`403 "You do not have permission to perform this action."`. The API host still
accepts both `http://` and `https://localhost`.

## Used by the CLI

| Endpoint | Status | Shape |
|---|---|---|
| `POST {ONBOARD}/api/token/` | ✅ | `{email\|phone_no, password}` → `{access, refresh}`. **Email works**, contrary to `beli-mcp`. |
| `POST {ONBOARD}/api/token/refresh/` | ✅ | `{refresh}` → `{access}`; refresh not rotated, 7-day absolute lifetime |
| `GET {API}/api/get-ranking/?user={uuid}&category={code}` | ✅ | `{results: [...]}`, everything inline, no `count`/`next` (395 rows in one response) |
| `GET {API}/api/get-bookmark/?user={uuid}&category={code}` | ✅ | `{"<Category Display Name>": [...]}` — **not** a `results` envelope. Both parameters required: bare → `400 No identifier`, `user` alone → `405`. |

Ranking row: `id, category, score, value, created_dt, latest_visit_date, visit_dates, user, business`.

- `score` is the 0–10 rating shown in the app. `value` (0.5–3.0) is Beli's
  internal ranking value and sorts identically to `score` in every category.
- `created_dt` is when the rating was made; `latest_visit_date` (`YYYY-MM-DD`)
  is always present and differs from the rating date for about half of rows.
- `visit_dates` is empty on every row.

Bookmark item: `id, category, start_dt, user, business` — `start_dt` is when
the place was bookmarked.

Category display names in the bookmark envelope differ from the ranking
labels: `RES` Restaurants, `COF` Coffee & Tea, `DES` Ice Cream & Dessert,
`BAR` Bars, `BAK` Bakeries.

`business` (identical in rankings and bookmarks): `id, place_id, name, status,
city, country, borough, neighborhood, lat, lng, tz, cuisines, price,
price_key, website, phone_number, quick_link, default_category,
external_place_key, businesshours_set, businessdistinction_set,
has_cover_photo, has_delivery_links, has_no_show_fee, has_res_links,
reservation_venue_id`.

- `place_id` is a Google Place ID (`ChIJ…`) on 100% of 575 ratings and 46 bookmarks.
- `businesshours_set`: list of `{open_day, open_time, close_day, close_time}`;
  day numbering is unverified.
- `businessdistinction_set`: awards/lists, each with `display_name`,
  `distinction_type`, `year`, `start_dt`, `end_dt` plus display styling.
- `status`: `OPERATIONAL`, `CLOSED_PERMANENTLY`, `CLOSED_TEMPORARILY`,
  `PENDING_BASIC`, or empty.

## Probed and not used

| Endpoint | Result | Why not used |
|---|---|---|
| `GET /api/business/?id=` | 200 | Adds only `hours_now` over the ranking payload; not worth one request per place |
| `GET /api/visit-dates-on-business/{uuid}/{id}/` | 200, `{visit_dates: []}` | Empty; `latest_visit_date` already covers it |
| `GET /api/user-business-photos/?user=` | 200, empty | No photos on this account, or wrong parameter |
| `GET /api/user-business-labels/?user=` | 200, empty | Same |
| `GET /api/datauserbusinesstext-sparse/?user=&field__name=NOTES` | 200, `count: 0` | Either no notes exist or the filter is wrong; `?user=` alone is also 0. Unresolved. |

## Never call

Not every GET is safe here:

- `/api/mark-read/{uuid}/` marks notifications as read.
- `/api/business/?place_id=` and `/api/user-business-photo/` are get-or-create.
- `/api/current-city/{uuid}/{coords}/` may update the account's current city.
- `/api/stripe-payment-methods/` returns saved payment methods.
