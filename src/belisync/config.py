"""Transport-level constants for Beli's unofficial backend.

Everything here was established from community reverse engineering, not from
documentation. Two independent efforts (ProjectBarks/beli-api, built from
observed app traffic, and jcjc-dev/beli-mcp, built from the Android app) agree
on the host split and the auth shape, which is why these values are treated as
settled rather than guessed. They can still change without notice.
"""

from __future__ import annotations

from typing import Final

# Beli runs on Google Cloud Run behind four hosts. Only two matter for reads:
# auth lives on ONBOARD, every other read lives on API. Sending an auth call to
# the API host (or vice versa) yields a 404, so the split is load-bearing.
ONBOARD_HOST: Final = "https://backoffice-service-onboarding-t57o3dxfca-nn.a.run.app"
API_HOST: Final = "https://backoffice-service-t57o3dxfca-nn.a.run.app"

# The backend rejects anything that does not look like a browser with
# 403 {"detail": "You do not have permission..."}. An Origin header must be
# present, and since late November 2026 the ONBOARD host also checks its value:
# "http://localhost" passes, while "https://localhost", a missing Origin and
# other origins get 403 (checked 2026-11-23). The API host accepts either.
# Trailing slashes on paths are mandatory.
REQUIRED_ORIGIN: Final = "http://localhost"
BROWSER_USER_AGENT: Final = (
    "Mozilla/5.0 (Linux; Android 16; SM-S928U) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/149.0.7827.91 Mobile Safari/537.36"
)

# The API throttles bursts. 350ms between requests is the spacing the community
# SDKs settled on; we keep a little more headroom since none of our work is
# latency-sensitive.
MIN_REQUEST_SPACING_SECONDS: Final = 0.4

# Ranking categories are opaque three-letter codes. `category` is a required
# query parameter on /api/get-ranking/, and there is no endpoint that lists
# them, so the set is hardcoded from observed traffic.
CATEGORY_LABELS: Final[dict[str, str]] = {
    "RES": "Restaurants",
    "COF": "Coffee & tea",
    "DES": "Dessert",
    "BAR": "Bars",
    "BAK": "Bakeries",
}

# Access tokens last 20 minutes; refresh tokens last 7 days and are NOT rotated
# on use, so one stored refresh token stays valid for its whole lifetime.
ACCESS_TOKEN_TTL_SECONDS: Final = 20 * 60
REFRESH_SAFETY_MARGIN_SECONDS: Final = 60
