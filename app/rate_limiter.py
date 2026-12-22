"""The per-process request limiter, and the probe signals it watches.

In-memory, per-process request throttle -- adequate for a single API
instance; a distributed limiter (Redis, etc.) would be the right call at a
scale where that stops being true. Keyed by the client's address
(app/client_ip.py: the connection's peer, or the hop your own proxies
recorded) so one account or one script can't hammer the API unbounded even
with a valid session.

ONE WORKER PROCESS: every count below lives in this process's memory, so the
server must run as a single uvicorn worker, one instance (the shipped image and
./setup do; docs/hosting.md, "One worker process"). With two or more workers
each keeps its own tables, so every limit is multiplied by the number of
workers and a probe's refusals are split between them.

app/main.py makes one `RateLimiter` at import (`RateLimiter.from_environ`) and
wraps `RateLimiter.dispatch` as its `rate_limit` middleware.
"""
import hashlib
import ipaddress
import logging
import os
import re
import time
from collections import OrderedDict, deque

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import alerts, auth_provider, client_ip

# The name these lines have always carried, so a log filter on it keeps matching.
logger = logging.getLogger("app.main")

WINDOW_S = 60
MAX_REQUESTS = 120

# A handful of routes cost far more than an average request, so the global
# budget is the wrong ceiling for them: 120 calls a minute is unremarkable for
# /offices, and a denial-of-service for a route that can occupy a CPU for half a
# minute. These get a second, much smaller bucket of their own, checked in
# addition to the global one. Same window, so the sweep below stays correct.
#
# /offices/similar is the measured worst case -- see the note in
# routers/offices.py, which clocks a 50KB probe at about 36 seconds. /logs/export
# streams up to 50,000 rows and defaults to all of history.
EXPENSIVE_ROUTES = {
    "/offices/similar": 10,
    "/logs/export": 5,
    # The clinic's whole list, read and written out in one call.
    "/list-export": 5,
    # Not expensive -- abuse-sensitive. The one pre-auth route that answers a
    # question about accounts (see sign_in_address in app/main.py); a small bucket
    # bounds how fast anyone can ask it.
    "/sign-in-address": 15,
    # Self-service password reset (routers/forgot_password.py): public,
    # mail-sending, and a question about accounts. The smallest bucket of
    # all; the route adds a per-account cooldown and a daily cap of its own.
    "/auth/forgot-password": 5,
}

# Templated keys of EXPENSIVE_ROUTES, matched by shape (one path segment
# per placeholder, no slash inside it).
_TEMPLATED_LIMITS = tuple(
    (re.compile("^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(key)) + "$"), key)
    for key in EXPENSIVE_ROUTES if "{" in key
)


def limit_path(path: str) -> str:
    """The key a path is limited under: itself, or the template of an
    expensive route it matches."""
    if path in EXPENSIVE_ROUTES:
        return path
    for pattern, key in _TEMPLATED_LIMITS:
        if pattern.match(path):
            return key
    return path

# --- Who a request is counted against ----------------------------------------
#
# A clinic's staff share one office address. Counted by address alone, a
# hundred signed-in people would share one person's 120 a minute. Several kinds
# of key live in the one `request_log` table, each with its own number (one key
# can hold only one number, which is why they are separate keys):
#
#   addr:<address>  at 120 -- no bearer
#   bad:<address>   at 120 -- a bearer that failed the check (kept apart from
#                   addr:, which the public sign-in lookup also spends, so
#                   laptops waking with expired tokens do not use up the
#                   lookup's allowance)
#   user:<sub>      at 120 -- a verified bearer; does NOT spend addr:
#   ceil:<address>  at the ceiling below -- a bearer the limiter has not seen
#                   verified is charged BEFORE it is looked at; a bearer it has
#                   (the cache below) is charged only once its own user:
#                   budget admits it, so a runaway tab's refusals are its own
#                   and cannot spend the whole office's ceiling
#
# The public routes below never look at a bearer at all: one shared
# per-address bucket, today's numbers, whoever is signed in. They answer
# questions about accounts and send mail on our behalf, so a per-person copy of
# their budget would multiply exactly what the small buckets exist to bound.
PUBLIC_ROUTES = frozenset({
    "/sign-in-address",
    "/auth/forgot-password"})


def env_limit(name: str, default: int) -> int:
    """A limit from the environment: at least 1, and the default when the
    variable is unset, empty or not a whole number -- a typo in the dashboard
    must not stop the API from starting, nor turn a cap off."""
    try:
        return max(1, int(os.environ.get(name, "").strip()))
    except ValueError:
        return default


# Ceiling on distinct clients tracked at once. Reached only under a spoofing
# attempt or a genuine traffic spike; either way the dict must not grow without
# bound in a 512MB instance. A bearer-carrying request makes two keys (ceil: and
# bad: or user:), so a spray of bad bearers fills it at about 10,000 addresses
# rather than 20,000.
MAX_TRACKED_CLIENTS = 20_000
SWEEP_INTERVAL_S = 30.0

# An IPv6 address is keyed by its /64 (client_ip.limit_key), and one source can hold a
# whole /48 -- 65,536 /64s -- so on its own it could keep every slot above full and have every new client refused.
# The keys whose address falls in one IPv6 /48 may hold at most this share of the table; past it, only that
# prefix's new keys are refused. IPv4 and non-address keys (user:, office:) are not grouped.
V6_GROUP_PREFIX = 48
MAX_KEYS_PER_V6_GROUP = MAX_TRACKED_CLIENTS // 20


def v6_group(key: str) -> str | None:
    """The IPv6 /48 a limiter key's address falls in, or None (IPv4, a subject, an office, unparsable)."""
    kind, _, rest = key.partition(":")
    if not rest or kind not in ("addr", "ceil", "bad"):
        return None
    try:
        net = ipaddress.ip_network(rest.split("\x00", 1)[0], strict=False)
    except ValueError:
        return None
    if net.version != 6:
        return None
    return str(net.supernet(new_prefix=V6_GROUP_PREFIX)) if net.prefixlen > V6_GROUP_PREFIX else str(net)


def client_key(request) -> str:
    """The client's address, as app/client_ip.py reads it.

    Never text the caller wrote: with no proxies configured it is the
    connection's peer address, and behind them the hop our own outermost proxy
    recorded, counted from the right of X-Forwarded-For. A caller-written
    value would buy a fresh rate-limit bucket per request and a `request_log`
    entry per made-up value. CF-Connecting-IP replaces the hop only when the
    hop is inside TRUSTED_PROXY_RANGES.
    """
    return client_ip.client_address(request) or "unknown"


# --- Probing signals ---------------------------------------------------------
#
# Two things this layer can see that no route can, and that are worth a Master
# account's attention:
#
# 1. The limiter refusing a *new* client because its table is full. That is the
#    saturation path in `over_limit`, and it means either a genuine traffic
#    spike or somebody spraying addresses to exhaust a 512MB instance's memory.
# 2. One client key accruing refused requests. A person with an expired token
#    gets one or two before the client refreshes; twenty in five minutes is
#    somebody trying tokens.
#
# What this is NOT, and the distinction matters: these are not failed password
# attempts. Passwords live at Supabase and a wrong one never reaches this
# process at all -- see the module docstring in app/alerts.py. These are
# requests arriving with a missing, invalid, expired or revoked token.
#
# The counters are in-process and approximate, exactly like the rate limiter
# above and for the same reason: one API instance. They are also gated on the
# same `enabled` switch, because that flag means "this process is
# not doing per-client accounting" -- one test process sharing one table would
# make both features meaningless and this one would write real notifications
# while doing it.

# How far back a burst is counted. Long enough that a slow probe still adds up,
# short enough that yesterday's expired session does not.
PROBE_WINDOW_S = 300

# Refused requests from one client key inside that window before Master is told.
# Sized against the noisiest legitimate case: a browser left open on a revoked
# session polls /notifications once a minute and re-fails a handful of calls per
# poll, which stays well under this. A probe clears it in seconds.
PROBE_AUTH_FAILURE_THRESHOLD = 20

# Silence for one alert key after it fires. A sustained probe would otherwise
# cross the threshold on every single request and fill Master's inbox with the
# same sentence -- an alert channel nobody can read is an alert channel nobody
# reads. An hour keeps a day-long probe to 24 messages while still saying
# clearly that it is still going.
PROBE_ALERT_COOLDOWN_S = 3600

# Same ceiling reasoning as MAX_TRACKED_CLIENTS: these dicts are keyed by a
# value a client can influence, so they must not grow without bound.
MAX_TRACKED_PROBE_CLIENTS = 5_000

# Ceiling on how much of a client key is repeated back in an alert. The key
# goes into a logged payload, so it is bounded whatever it holds.
MAX_ALERT_CLIENT_CHARS = 64

# The two event names these alerts carry. Prefixed `probe.` so they are visibly
# not ADMIN_EVENT_TYPES: nothing here is an action somebody took, so none of it
# belongs in the audit trail, which records actors.
PROBE_AUTH_FAILURES = "probe.auth_failures"
PROBE_LIMITER_SATURATED = "probe.limiter_saturated"


def counts_as_auth_failure(request, response) -> bool:
    """Whether this refusal is the kind a probe produces.

    401 and 403 both count -- a bad token is a 401, an account that does not
    exist for a valid token is a 403, and a probe produces whichever the server
    happens to answer.

    The one 403 excluded is `mfa_required`, which app/auth.py marks on the
    request. That refusal means a signed-in person has not finished signing in,
    which is the ordinary state of every account on the day enforcement is
    switched on. Counting it would alert Master about the rollout.
    """
    if response.status_code not in (401, 403):
        return False
    # A session a newer sign-in ended (401 `signed_in_elsewhere`) is a person, not a probe.
    if getattr(request.state, "signed_in_elsewhere", False):
        return False
    return not getattr(request.state, "mfa_challenge", False)


def probe_alert_details(address: str) -> dict:
    """The details of one auth-failure probe alert. An IPv6 source is counted by its /64: its network
    address stands for it here."""
    return {"client": address[:MAX_ALERT_CLIENT_CHARS], "window_minutes": max(1, PROBE_WINDOW_S // 60),
            "threshold": PROBE_AUTH_FAILURE_THRESHOLD}


async def send_probe_alert(event_type: str, summary: str, details: dict) -> None:
    """Write one probe alert without ever affecting the request that found it.

    Two layers of protection, both deliberate.
    `alert_owners_out_of_band` swallows and logs its own failures, and this
    swallows anything that escapes it anyway. The counters here fire on refused
    requests, which is precisely when the system is already under stress; an
    alert that turns a clean 401 into a 500 would make the incident worse and
    hide the refusal that mattered.

    Run in a thread because it is a synchronous database write and this is the
    event loop. Throttled to at most one per alert key per cooldown, so the cost
    is a handful of writes an hour at worst.
    """
    try:
        await run_in_threadpool(
            alerts.alert_owners_out_of_band, event_type, summary, details)
    except Exception:
        logger.exception("Could not send the %s alert", event_type)


def bearer_token(request) -> str | None:
    """The bearer token a request carries, read the way app/auth.py reads it.
    None when there is no `Authorization: Bearer ...` header."""
    authorization = request.headers.get("authorization")
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization.split(" ", 1)[1]


def token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


async def limiter_claims(token: str) -> dict | None:
    """The token's verified claims, or None to count the request by address.

    The same verifier the routes use (no second implementation), with its
    refusal log switched off: the route checks a refused token again and logs
    it there, so one refusal is one line. Run in the thread pool, because the
    JWKS cache can hold its lock across a fetch of up to 10 s
    (app/auth_provider/supabase.py JWKS_FETCH_TIMEOUT_SECONDS) and on the event loop that would stall
    every request on this worker.

    Every failure falls back to the address. The verifier raises
    HTTPException(401) rather than returning one, and an HTTPException raised
    in this middleware would reach Starlette's server-error layer as a 500;
    anything else unexpected is caught too, because the limiter must never be
    the thing that fails a request -- the route runs the same check and
    surfaces the real error. Never keyed on an unverified claim.
    """
    provider = auth_provider.current()
    if not provider.verifies_tokens:
        return None  # no verifier configured (local dev): nothing to trust
    try:
        claims = await run_in_threadpool(provider.verify_token, token, log_refusal=False)
    except HTTPException:
        return None
    except Exception:  # noqa: BLE001 -- see the docstring
        logger.debug("The limiter could not check a token; counted by address", exc_info=True)
        return None
    subject = claims.get("sub") if isinstance(claims, dict) else None
    if not isinstance(subject, str) or not subject:
        return None
    return claims


class RateLimiter:
    """The limiter's settings and tables for one API process."""

    def __init__(self, *, enabled: bool, address_ceiling: int, heavy_route_office_caps: dict[str, int],
                 token_cache_size: int):
        # Opt-out for the test suite only: one process/one TestClient means every
        # test would otherwise share a single request budget. Never set outside tests.
        self.enabled = enabled
        # The outer ceiling per address (see `from_environ`).
        self.address_ceiling = address_ceiling
        self.heavy_route_office_caps = heavy_route_office_caps
        self.token_cache_size = token_cache_size
        self.max_tracked_clients = MAX_TRACKED_CLIENTS
        self.max_keys_per_v6_group = MAX_KEYS_PER_V6_GROUP
        self.request_log: dict[str, deque] = {}
        self.v6_group_keys: dict[str, int] = {}  # {IPv6 /48: keys of request_log inside it}
        self.last_sweep = 0.0
        # Tokens the limiter has already verified, so it can tell a
        # known caller from a stranger without checking the signature again: SHA-256
        # of the token -> (sub, exp). Kept until the token's own expiry and never
        # longer, bounded in size (oldest out first), and only ever written after a
        # successful check -- never keyed on an unverified claim. It decides whose
        # budget a request spends and nothing else: the route still verifies the
        # token itself, so a cached entry can never let a request in that the
        # verifier would refuse. ~10,000 entries is a few MB.
        self.verified_tokens: OrderedDict[bytes, tuple[str, float]] = OrderedDict()
        self.wall_clock = time.time  # the clock `exp` is measured on; tests move it
        self.auth_failures: dict[str, deque] = {}
        self.probe_alerted_at: dict[str, float] = {}

    @classmethod
    def from_environ(cls) -> "RateLimiter":
        """The limiter as this process's environment sets it."""
        return cls(
            enabled=os.environ.get("RATE_LIMIT_DISABLED") != "1",
            # The outer ceiling per address. It is both the office-wide cap on signed-in
            # traffic and the attempt key that bounds token checking: a flood of bad
            # bearers buys at most this many checks a minute. 5,500 is set from a load
            # test: 100 staff at the app's real request rate peaked at ~1,800 a minute, so
            # 3x that, rounded. Pick a new number when the real peak comes within a third
            # of it.
            address_ceiling=env_limit("RATE_LIMIT_ADDRESS_CEILING", 5500),
            # The heavy routes (the EXPENSIVE_ROUTES that are not public): a verified person
            # keeps today's allowance from EXPENSIVE_ROUTES AND the office as a whole is
            # capped, so a hundred staff cannot multiply a CPU-bound route by a hundred.
            # Set from a load test: similar stays 30 (90 a minute held the burst), and the
            # export drops to 2 -- even 5 a minute from one Master overloaded the server
            # at 1 CPU, while at 2 no export timed out. Each is settable without a deploy
            # of new code.
            heavy_route_office_caps={
                "/offices/similar": env_limit("RATE_LIMIT_OFFICE_CAP_SIMILAR", 30),
                "/logs/export": env_limit("RATE_LIMIT_OFFICE_CAP_LOGS_EXPORT", 2),
                # The same shape of work as the log's export: the same cap, with no setting of its own.
                "/list-export": 2,
            },
            token_cache_size=env_limit("RATE_LIMIT_TOKEN_CACHE_SIZE", 10_000),
        )

    # --- the request table ---------------------------------------------------

    def sweep(self, now: float) -> None:
        """Drop buckets with nothing left inside the window.

        Without this, entries pruned of expired timestamps would stay once empty,
        so the number of keys would be bounded only by the number of distinct
        client addresses ever seen -- which, with a spoofable key, is unbounded.
        """
        stale = [key for key, log in self.request_log.items()
                 if not log or now - log[-1] > WINDOW_S]
        for key in stale:
            del self.request_log[key]
        self.v6_group_keys.clear()  # recounted from what is left, so the per-prefix share never drifts
        for key in self.request_log:
            group = v6_group(key)
            if group is not None:
                self.v6_group_keys[group] = self.v6_group_keys.get(group, 0) + 1

    def over_limit(self, key: str, limit: int, now: float) -> bool:
        """Whether `key` has already used its allowance in the current window.

        Records the request when it does not. Returns True to mean "refuse this",
        including the saturation case where no new key can be admitted at all.
        """
        log = self.request_log.get(key)
        if log is None:
            # Still over the ceiling after a sweep means every tracked client is
            # active. Refuse the new key rather than admit it: growing the table is
            # the failure this limiter exists to prevent, and a 429 is the honest
            # answer to "the server is saturated".
            if len(self.request_log) >= self.max_tracked_clients:
                return True
            if not self.request_log:
                self.v6_group_keys.clear()
            group = v6_group(key)
            if group is not None:
                if self.v6_group_keys.get(group, 0) >= self.max_keys_per_v6_group:
                    return True  # code audit F9: this /48 has its share; the table stays open for everyone else
                self.v6_group_keys[group] = self.v6_group_keys.get(group, 0) + 1
            log = self.request_log[key] = deque()

        while log and now - log[0] > WINDOW_S:
            log.popleft()
        if len(log) >= limit:
            return True
        log.append(now)
        return False

    def spent(self, key: str, limit: int, now: float) -> bool:
        """Whether `key` has no allowance left, without recording anything."""
        log = self.request_log.get(key)
        if log is None:
            return False
        while log and now - log[0] > WINDOW_S:
            log.popleft()
        return len(log) >= limit

    def would_saturate(self, key: str) -> bool:
        """Whether admitting `key` is the case `over_limit` refuses outright.

        Read before the call, because `over_limit` answers True for an ordinary
        over-budget client and for a saturated table alike, and only the second one
        is worth telling anybody about.
        """
        return key not in self.request_log and len(self.request_log) >= self.max_tracked_clients

    async def refused(self, key: str, limit: int, now: float) -> bool:
        """`over_limit`, plus the saturation alert when the reason is a full
        table rather than this key's own budget. Every key kind counts toward that
        table's ceiling."""
        saturated = self.would_saturate(key)
        if self.over_limit(key, limit, now):
            if saturated:
                await self.report_saturation(now)
            return True
        return False

    # --- the probe counters --------------------------------------------------

    def sweep_auth_failures(self, now: float) -> None:
        """Drop client keys with nothing left inside the probe window."""
        stale = [key for key, log in self.auth_failures.items()
                 if not log or now - log[-1] > PROBE_WINDOW_S]
        for key in stale:
            del self.auth_failures[key]

    def record_auth_failure(self, key: str, now: float) -> bool:
        """Count one refusal against `key`. True when it has crossed the threshold.

        Returns False rather than raising when the table is full: the point of this
        counter is to notice a probe, and failing a legitimate request because we
        could not find room to count somebody else's would be a worse outcome than
        missing the alert.
        """
        log = self.auth_failures.get(key)
        if log is None:
            if len(self.auth_failures) >= MAX_TRACKED_PROBE_CLIENTS:
                self.sweep_auth_failures(now)
            if len(self.auth_failures) >= MAX_TRACKED_PROBE_CLIENTS:
                return False
            log = self.auth_failures[key] = deque()

        while log and now - log[0] > PROBE_WINDOW_S:
            log.popleft()
        log.append(now)
        return len(log) >= PROBE_AUTH_FAILURE_THRESHOLD

    def probe_throttled(self, alert_key: str, now: float) -> bool:
        """Whether `alert_key` already alerted inside the cooldown.

        Records the alert when it did not, so this both answers the question and
        starts the next cooldown -- the two cannot drift apart that way.
        """
        expired = [k for k, at in self.probe_alerted_at.items()
                   if now - at >= PROBE_ALERT_COOLDOWN_S]
        for key in expired:
            del self.probe_alerted_at[key]

        if alert_key in self.probe_alerted_at:
            return True
        if len(self.probe_alerted_at) >= MAX_TRACKED_PROBE_CLIENTS:
            # Full of live cooldowns. Staying quiet is the safe direction: the
            # alternative is evicting somebody else's cooldown and re-alerting.
            return True
        self.probe_alerted_at[alert_key] = now
        return False

    async def report_saturation(self, now: float) -> None:
        """Tell Master the limiter is refusing new clients, at most once a cooldown.

        One alert key for the whole table rather than one per refused client: the
        table being full is a single fact about this process, and keying it by the
        client that happened to arrive next would send one alert per new address --
        which, when the cause is address spraying, is the flood the throttle exists
        to prevent.
        """
        if self.probe_throttled(PROBE_LIMITER_SATURATED, now):
            return
        await send_probe_alert(
            PROBE_LIMITER_SATURATED,
            f"The request limiter is tracking its maximum of {self.max_tracked_clients:,} "
            "clients and is refusing new ones. Either traffic is unusually high or "
            "somebody is sending many different addresses.",
            {"tracked_clients": self.max_tracked_clients},
        )

    # --- the token cache -----------------------------------------------------

    def cached_subject(self, token: str) -> str | None:
        """The subject of a token this limiter verified earlier and that has not
        yet expired; None for a stranger."""
        digest = token_digest(token)
        entry = self.verified_tokens.get(digest)
        if entry is None:
            return None
        subject, expires_at = entry
        if expires_at <= self.wall_clock():
            del self.verified_tokens[digest]
            return None
        return subject

    def remember_token(self, token: str, claims: dict) -> None:
        """Cache a token that just passed the check, until its own `exp`."""
        expires_at = claims.get("exp")
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            return
        now = self.wall_clock()
        if expires_at <= now:
            return
        if len(self.verified_tokens) >= self.token_cache_size:
            for digest in [d for d, (_s, exp) in self.verified_tokens.items() if exp <= now]:
                del self.verified_tokens[digest]
            while len(self.verified_tokens) >= self.token_cache_size:
                self.verified_tokens.popitem(last=False)
        self.verified_tokens[token_digest(token)] = (claims["sub"], float(expires_at))

    # --- the middleware ------------------------------------------------------

    async def dispatch(self, request, call_next):
        """Throttle per client, and watch what the throttling turns up.

        Two jobs in one middleware because they share a client key and a switch.
        The limiter decides whether to serve the request; the probe counters read
        what came back and, on a burst of refusals from one client or a limiter
        table at its ceiling, alert Master once per cooldown. Neither counter can
        fail a request -- see `send_probe_alert`.

        Who is counted (see PUBLIC_ROUTES and the key list above): path first; an unknown bearer
        spends `ceil:<address>` before it is checked; a verified bearer spends
        `user:<sub>` (and, on a heavy route, the person's and the office's own
        buckets), and a bearer already known verified spends the ceiling only
        when its own budget admits it; a failed bearer spends `bad:<address>`;
        no bearer spends `addr:<address>`.
        """
        if not self.enabled or request.url.path == "/health":
            return await call_next(request)

        # Preflights are the browser asking permission, not the application doing
        # work, and CORSMiddleware answers them without ever reaching a route.
        # Counting them halved the real ceiling for anyone editing records: every
        # JSON write sends Content-Type: application/json, which forces a preflight,
        # so a documented 120/minute was closer to 60 in practice.
        if request.method == "OPTIONS":
            return await call_next(request)

        # An IPv6 address counts by its /64 (client_ip.limit_key).
        address = client_ip.limit_key(client_key(request))
        path = limit_path(request.url.path)
        now = time.monotonic()

        if now - self.last_sweep > SWEEP_INTERVAL_S or len(self.request_log) > self.max_tracked_clients:
            self.sweep(now)
            self.last_sweep = now

        # Path first: a public route never looks at a bearer (see PUBLIC_ROUTES).
        bearer = None if path in PUBLIC_ROUTES else bearer_token(request)
        ceiling = f"ceil:{address}"

        subject = None
        known = False
        if bearer is not None:
            subject = self.cached_subject(bearer)
            known = subject is not None
            if known:
                # A token already verified: no check, and the ceiling is charged
                # only after the person's own budget admits the request (below),
                # so a runaway tab's refusals cost the office nothing. A spent
                # ceiling still refuses it, without recording anything.
                if self.spent(ceiling, self.address_ceiling, now):
                    return JSONResponse({"detail": "Too many requests"}, status_code=429)
            else:
                # A stranger: the outer ceiling, charged before any token work, so
                # a spent ceiling is a 429 that costs no signature check at all.
                if await self.refused(ceiling, self.address_ceiling, now):
                    return JSONResponse({"detail": "Too many requests"}, status_code=429)
                claims = await limiter_claims(bearer)
                if claims is not None:
                    subject = claims["sub"]
                    self.remember_token(bearer, claims)
                    # Verified once: auth's get_current_user reads these back for
                    # this same token instead of checking it a second time
                    # (the provider's `claims_for`). A cached token is not stashed: the route
                    # checks it itself, so each request is still one check.
                    request.state.verified_token = (bearer, claims)

        if subject is not None:
            if await self.refused(f"user:{subject}", MAX_REQUESTS, now):
                return JSONResponse({"detail": "Too many requests"}, status_code=429)
            office_cap = self.heavy_route_office_caps.get(path)
            # The person's own allowance first, so one person past theirs does
            # not also spend the office's (nor, for a known token, the ceiling).
            if office_cap is not None and await self.refused(
                    f"user:{subject}\x00{path}", EXPENSIVE_ROUTES[path], now):
                return JSONResponse(
                    {"detail": "Too many requests for this endpoint"}, status_code=429)
            if known and await self.refused(ceiling, self.address_ceiling, now):
                return JSONResponse({"detail": "Too many requests"}, status_code=429)
            if office_cap is not None and await self.refused(
                    f"office:{address}\x00{path}", office_cap, now):
                return JSONResponse(
                    {"detail": "Too many requests for this endpoint"}, status_code=429)
        else:
            # No bearer spends addr:; a bearer that failed the check spends bad:,
            # its own 120, so expired tokens on wake cannot
            # use up the allowance the public sign-in lookup shares with every
            # anonymous request. Both stay bounded per address.
            general = f"addr:{address}" if bearer is None else f"bad:{address}"
            if await self.refused(general, MAX_REQUESTS, now):
                return JSONResponse({"detail": "Too many requests"}, status_code=429)
            expensive_limit = EXPENSIVE_ROUTES.get(path)
            if expensive_limit is not None:
                # Namespaced by path so the two budgets are independent -- spending
                # the small one must not lock the client out of the rest of the API.
                if await self.refused(f"addr:{address}\x00{path}", expensive_limit, now):
                    return JSONResponse(
                        {"detail": "Too many requests for this endpoint"}, status_code=429)

        response = await call_next(request)

        # After the response, because the status code is the signal. Nothing here
        # can change what goes back to the caller. Keyed by address, whoever was
        # signed in: a probe is a source trying tokens.
        if counts_as_auth_failure(request, response):
            if self.record_auth_failure(address, now) and not self.probe_throttled(f"auth:{address}", now):
                details = probe_alert_details(address)
                await send_probe_alert(
                    PROBE_AUTH_FAILURES,
                    f"{PROBE_AUTH_FAILURE_THRESHOLD} or more requests from {details['client']} were "
                    f"refused for missing or invalid sign-in in the last {details['window_minutes']} minutes.",
                    details,
                )

        return response
