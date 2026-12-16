"""On a production server the API refuses to start with a setting meant only for tests:
every rate limit off, or one of Cloudflare's published Turnstile test secrets."""
import pytest

from app import turnstile
from app.main import refuse_test_only_settings

PROD = {"APP_ENV": "production"}


@pytest.mark.parametrize("secret", sorted(turnstile.TEST_SECRETS))
def test_a_published_turnstile_test_secret_stops_a_production_start(secret):
    with pytest.raises(RuntimeError, match="published test secret"):
        refuse_test_only_settings({**PROD, "TURNSTILE_SECRET_KEY": f"  {secret} "})


def test_rate_limits_off_stops_a_production_start():
    with pytest.raises(RuntimeError, match="RATE_LIMIT_DISABLED"):
        refuse_test_only_settings({**PROD, "RATE_LIMIT_DISABLED": "1"})


@pytest.mark.parametrize("env", [
    {},
    {"APP_ENV": "development", "RATE_LIMIT_DISABLED": "1"},
    {"APP_ENV": "test", "TURNSTILE_SECRET_KEY": sorted(turnstile.TEST_SECRETS)[0]},
    {**PROD, "RATE_LIMIT_DISABLED": "0", "TURNSTILE_SECRET_KEY": "a-real-secret-from-the-dashboard"},
])
def test_other_settings_start(env):
    refuse_test_only_settings(env)
