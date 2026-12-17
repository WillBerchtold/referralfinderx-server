"""One computer and one phone per person, and the server-side end of a clinic session.

Every clinic request passes `check` (from
app/auth.py `get_current_user`, after the account is found usable). A session is the sign-in service's
`session_id`, which a token refresh keeps; `user_sessions` holds one row per session.

- A session not seen before is recorded on its first full sign-in request (`auth._full_sign_in`: the second
  factor done, or an account not asked for one). A password alone never records one, so it can never sign
  the real person out.
- Recording it ends every older live session of the same kind for that person ("older": the token's own
  sign-in time, which a refresh cannot move; ties by first seen). The new session itself is ended when an
  already-recorded one is newer.
- An ended session is refused 401 {code: signed_in_elsewhere, device: <kind>}, refreshed or not.

Not limited (nothing recorded): accounts with an expiry date, and tokens without a session id. An organization whose `session_limit` is off records sessions but ends none.

The device kind is read here from the user agent, never from a value the app sends. Only a network prefix
(IPv4 /16, IPv6 /32) and a short browser label are stored. Recording runs on its own short transaction, like
the first-sign-in stamp, never committing the request's session.

Server-side session end (OWASP ASVS level 2, session management): a clinic session also ends on the server,
whatever the browser does, and answers 401 {code, message} with a sentence the app shows as it is:
- `signed_out`: POST /me/sign-out ended it (`sign_out`); a session never recorded gets an ended row then.
- `time_limit`: more than `CLINIC_SESSION_MAX_HOURS` (12) since the password sign-in, however active. Read from
  the token's own sign-in time, which a refresh or a later code cannot move, so it holds for every clinic token
  with a sign-in time, recorded or not.
- `idle`: no API request for `CLINIC_SESSION_IDLE_MINUTES` (60), read from the row's `last_seen_at` (kept to the
  minute, `SEEN_EVERY`). Applies to recorded sessions: accounts with an expiry date are not recorded (their own
  expiry and the 12 hours still apply). A request marked `X-RFX-Background: 1` (the app's own once-a-minute
  `/notifications` poll) is not activity: it is checked like any request but never moves `last_seen_at`, so an
  open tab nobody touches still ends after 60 minutes. Because `last_seen_at` is written at most once a
  `SEEN_EVERY`, the last request may be up to that much later than it says: the idle refusal waits for
  `idle_limit() + SEEN_EVERY` since the write, so it never fires before 60 minutes (at most a minute after).
A session whose request carries `request.state.microsoft_mfa` True (a Microsoft sign-in that included Microsoft's
own second step) is idle after `CLINIC_SESSION_MICROSOFT_IDLE_MINUTES` (240) instead;
every other session keeps the 60 minutes, and the 12 hours hold for all. The mark is worked out again on every
request from the sign-in service's identity record (never the token's own claims), and the idle sentence names the
limit that applied.
A time-limit or idle refusal also ends the live row with that reason, so the row shows it ended and a refresh
of the session cannot bring it back.

With the clinic's own identity system (AUTH_PROVIDER=oidc) a session is the token's `sid` and `auth_time` together
(app/auth_provider/oidc.py), so an ended row stays ended for good: a renewal keeps both, and only a new sign-in at
the identity system (a new `auth_time`; the web app asks for one with `prompt=login` after an ended answer) is a new
session. Its 12 hours count from the row's start (when this API first saw it), never from `auth_time`, which single
sign-on can carry for days; the caller passes no token time for it.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import and_, delete, insert, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from . import client_ip
from .models import Organization, User, UserSession

logger = logging.getLogger(__name__)

PHONE = "phone"
COMPUTER = "computer"
SIGNED_IN_ELSEWHERE = "signed_in_elsewhere"
SIGNED_OUT = "signed_out"
IDLE = "idle"
TIME_LIMIT = "time_limit"
# Every word `ck_user_sessions_end_reason` takes (app/models.py).
END_REASONS = (SIGNED_IN_ELSEWHERE, SIGNED_OUT, IDLE, TIME_LIMIT)


def _positive_int_setting(name: str, default: int) -> int:
    """A whole number above zero from the environment; anything else (unset, blank, zero, negative, not a number)
    is the default, so a typo can never switch a limit off."""
    raw = (os.environ.get(name) or "").strip()
    try:
        value = int(raw)
    except ValueError:
        if raw:
            logger.warning("%s is not a whole number; using %d", name, default)
        return default
    if value <= 0:
        logger.warning("%s must be above zero; using %d", name, default)
        return default
    return value


# A clinic sign-in ends 12 hours after the password, however active, or after 60 minutes untouched (the
# defaults). Read once at start; the sign-in service's project setting (Auth -> Sessions) should match.
CLINIC_SESSION_MAX_HOURS = _positive_int_setting("CLINIC_SESSION_MAX_HOURS", 12)
CLINIC_SESSION_IDLE_MINUTES = _positive_int_setting("CLINIC_SESSION_IDLE_MINUTES", 60)
# 4 hours untouched for a Microsoft sign-in with Microsoft's second step.
CLINIC_SESSION_MICROSOFT_IDLE_MINUTES = _positive_int_setting("CLINIC_SESSION_MICROSOFT_IDLE_MINUTES", 240)


def max_age() -> timedelta:
    return timedelta(hours=CLINIC_SESSION_MAX_HOURS)


def _idle_minutes(microsoft: bool) -> int:
    return CLINIC_SESSION_MICROSOFT_IDLE_MINUTES if microsoft else CLINIC_SESSION_IDLE_MINUTES


def idle_limit(microsoft: bool = False) -> timedelta:
    return timedelta(minutes=_idle_minutes(microsoft))


def _count(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def _minutes_in_words(n: int) -> str:
    """60 stays "60 minutes"; a longer whole number of hours reads as hours ("4 hours")."""
    return _count(n // 60, "hour") if n > 60 and n % 60 == 0 else _count(n, "minute")


# The sentences a refusal carries. Plain words the app shows as they are; never a token, claim or table name.
SIGNED_OUT_MESSAGE = "You signed out of this session. Please sign in again."


def idle_message(microsoft: bool = False) -> str:
    return f"You were signed out after {_minutes_in_words(_idle_minutes(microsoft))} without activity. " \
           "Please sign in again."


def time_limit_message() -> str:
    return f"You were signed out after {_count(CLINIC_SESSION_MAX_HOURS, 'hour')}. Please sign in again."


_MESSAGES = {SIGNED_OUT: lambda: SIGNED_OUT_MESSAGE, IDLE: idle_message, TIME_LIMIT: time_limit_message}
# Live rows nobody has used are deleted this long after, on the person's next recording. Ended rows are kept far
# longer (KEEP_ENDED_FOR): the API cannot end a session at the sign-in service, so a deleted ended row would let that
# session count as new again. The ended browser's own local sign-out also ends it there.
KEEP_FOR = timedelta(days=30)
KEEP_ENDED_FOR = timedelta(days=400)
# `last_seen_at` is written at most this often per session, by one conditional UPDATE (a page's parallel first
# requests must not each take a second connection to write the same row). A minute, so the idle limit is read to
# within a minute of the last request.
SEEN_EVERY = timedelta(minutes=1)

# A phone: an iPhone or iPod, Android with "Mobile" (Android tablets leave it out), Windows Phone, or the
# generic "Mobi" token browsers use for phones. An iPad says "iPad" (or poses as a Mac): a computer.
_PHONE_UA = re.compile(r"iPhone|iPod|Windows Phone|Android.*Mobile|Mobi", re.IGNORECASE)
_TABLET_UA = re.compile(r"iPad|Tablet", re.IGNORECASE)
_BROWSERS = (("Edge", r"Edg/|EdgA/|EdgiOS/"), ("Firefox", r"Firefox/|FxiOS/"), ("Chrome", r"Chrome/|CriOS/"),
             ("Safari", r"Safari/"))
_SYSTEMS = (("iPhone", r"iPhone|iPod"), ("iPad", r"iPad"), ("Android", r"Android"), ("Windows", r"Windows"),
            ("Mac", r"Macintosh|Mac OS X"), ("ChromeOS", r"CrOS"), ("Linux", r"Linux"))
_MAX_UA_CHARS = 512


def device_kind(user_agent: str | None) -> str:
    ua = (user_agent or "")[:_MAX_UA_CHARS]
    return PHONE if _PHONE_UA.search(ua) and not _TABLET_UA.search(ua) else COMPUTER


def browser_label(user_agent: str | None) -> str:
    """"Chrome on Windows": the browser and the system only, never the version or the whole string."""
    ua = (user_agent or "")[:_MAX_UA_CHARS]
    browser = next((name for name, pattern in _BROWSERS if re.search(pattern, ua)), None)
    system = next((name for name, pattern in _SYSTEMS if re.search(pattern, ua)), None)
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or "Unknown browser"


def network_prefix(addr: str | None) -> str:
    """The network a request came from, never the address: IPv4 /16, IPv6 /32 ("" when unknown)."""
    try:
        ip = ipaddress.ip_address((addr or "").strip())
    except ValueError:
        return ""
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ipaddress.ip_network(f"{ip}/{16 if ip.version == 4 else 32}", strict=False))


def _limited(user: User) -> bool:
    return user.expires_at is None


def _aware(ts: datetime | None) -> datetime | None:
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


def _refuse(kind: str) -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, {"code": SIGNED_IN_ELSEWHERE, "device": kind})


def _ended(reason: str, microsoft: bool = False) -> HTTPException:
    """The 401 for a session ended by sign-out or a limit: a code the app can branch on and the sentence to show."""
    message = idle_message(microsoft) if reason == IDLE else _MESSAGES[reason]()
    return HTTPException(status.HTTP_401_UNAUTHORIZED, {"code": reason, "message": message})


def _microsoft_mfa(request) -> bool:
    """app/auth.py's mark for this request: Microsoft's own second step, for this sign-in (never set otherwise)."""
    return getattr(getattr(request, "state", None), "microsoft_mfa", False) is True


def _headers(request) -> dict:
    return getattr(request, "headers", None) or {}


# The header the web app puts on its background polls (GET /notifications once a minute): not a person's activity.
BACKGROUND_HEADER = "x-rfx-background"


def _background(request) -> bool:
    return (_headers(request).get(BACKGROUND_HEADER) or "").strip() == "1"


def _address(request) -> str:
    try:
        return client_ip.client_address(request)
    except Exception:  # noqa: BLE001 -- a request with no client or headers (direct calls) has no address
        return ""


def check(db, request, user: User, session_id: str | None, signed_in_at: datetime | None,
          full_sign_in, *, password_signed_in_at: datetime | None = None) -> None:
    """`signed_in_at` is when the sign-in was finished: the second-factor time, else the password time (a
    laptop that typed its password first but finished its code last is the newer sign-in).
    `password_signed_in_at` is the token's password sign-in time (the earliest `amr`), where the 12 hours start."""
    _check(db, request, user, session_id, signed_in_at, full_sign_in, password_signed_in_at)


def _end_live(db, session_id: str, reason: str, now: datetime) -> None:
    """End a still-live row with `reason` (its own short transaction; a failed write changes no answer)."""
    t = UserSession.__table__
    _write(db, lambda conn: conn.execute(
        update(t).where(t.c.session_id == session_id, t.c.ended_at.is_(None)).values(ended_at=now, end_reason=reason)))


def _check(db, request, user: User, session_id: str | None, signed_in_at: datetime | None,
           full_sign_in, password_signed_in_at: datetime | None = None) -> None:
    """Refuse an ended, too old or idle session; record a new one (and end the older ones of its kind).
    `full_sign_in` is a no-argument callable (auth's `_full_sign_in`), asked only when the session is new."""
    now = datetime.now(timezone.utc)
    too_old = password_signed_in_at is not None and now - _aware(password_signed_in_at) > max_age()
    if not session_id:
        if too_old:
            _mark_refused(request)
            raise _ended(TIME_LIMIT)
        return
    # Read for every clinic account (not only the limited ones): a signed-out row ends any session.
    row = db.execute(select(UserSession.user_id, UserSession.device_kind, UserSession.ended_at,
                            UserSession.end_reason, UserSession.last_seen_at, UserSession.signed_in_at)
                     .where(UserSession.session_id == session_id)).first()
    if row is not None:
        # The recorded sign-in time counts as well: a token whose own sign-in time moves with each refresh (an
        # OpenID Connect access token's `iat`) still ends 12 hours after the session was first recorded. Never
        # earlier than the token's own time for a Supabase session (its row holds that time or a later one).
        too_old = too_old or now - _aware(row.signed_in_at) > max_age()
        if row.user_id != user.id:
            _mark_refused(request)
            raise _refuse(row.device_kind)
        microsoft = _microsoft_mfa(request)
        if row.ended_at is not None:
            _mark_refused(request)
            if row.end_reason in _MESSAGES:
                raise _ended(row.end_reason, microsoft)
            raise _refuse(row.device_kind)
        # The 12 hours first (however active), then the idle limit; either ends the live row with its reason.
        # Idle only once it is certain: the last request can be up to SEEN_EVERY after the stored write.
        idle = now - _aware(row.last_seen_at) > idle_limit(microsoft) + SEEN_EVERY
        reason = TIME_LIMIT if too_old else IDLE if idle else None
        if reason is not None:
            _end_live(db, session_id, reason, now)
            _mark_refused(request)
            raise _ended(reason, microsoft)
        # A background poll is checked above but is not activity: it never moves the idle clock.
        if not _background(request) and now - _aware(row.last_seen_at) >= SEEN_EVERY:
            t = UserSession.__table__
            _write(db, lambda conn: conn.execute(
                update(t).where(t.c.session_id == session_id, t.c.last_seen_at < now - SEEN_EVERY)
                .values(last_seen_at=now)))
        return
    if too_old:
        _mark_refused(request)
        raise _ended(TIME_LIMIT)
    if not _limited(user) or not full_sign_in():
        return
    ua = _headers(request).get("user-agent")
    kind = device_kind(ua)
    ended_self = _record(db, user, session_id, kind, signed_in_at or now, now,
                         network_prefix(_address(request)), browser_label(ua))
    if ended_self:
        _mark_refused(request)
        raise _refuse(kind)


def _mark_refused(request) -> None:
    """Not a probe: app/main.py's failed-auth counter skips a request marked here. Every
    ended-session refusal (elsewhere, signed out, idle, 12 hours) is a person, not somebody trying tokens."""
    state = getattr(request, "state", None)
    if state is not None:
        state.signed_in_elsewhere = True


def _write(db, work):
    """Run `work(conn)` on its own short transaction (never the request's). A failed write is logged by its
    class only and the request goes on."""
    try:
        with db.get_bind().begin() as conn:
            return work(conn)
    except Exception as exc:  # noqa: BLE001
        logger.warning("session record not written (%s)", type(exc).__name__)
        return None


def _record(db, user: User, session_id: str, kind: str, signed_in_at: datetime, now: datetime,
            network: str, browser: str) -> bool:
    """Insert the session, end the older live ones of its kind, delete rows past KEEP_FOR. True when the new
    session is itself the older one and was ended."""
    t = UserSession.__table__

    def work(conn) -> bool:
        if conn.dialect.name == "postgresql":
            # One person's recordings one at a time: two first requests of two sessions at once
            # would otherwise each miss the other's uncommitted row, and both would stay live.
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"user_sessions:{user.id}"})
        try:
            with conn.begin_nested():
                conn.execute(insert(t).values(
                    session_id=session_id, user_id=user.id, org_id=user.org_id, device_kind=kind,
                    signed_in_at=signed_in_at, first_seen_at=now, last_seen_at=now, network=network,
                    browser=browser))
        except IntegrityError:
            pass  # a parallel first request recorded it; the ordering below decides the same way
        limit_on = conn.execute(select(Organization.__table__.c.session_limit)
                                .where(Organization.__table__.c.id == user.org_id)).scalar()
        ended_self = False
        if limit_on is not False:
            live = conn.execute(
                select(t.c.session_id).where(t.c.user_id == user.id, t.c.device_kind == kind, t.c.ended_at.is_(None))
                .order_by(t.c.signed_in_at.desc(), t.c.first_seen_at.desc(), t.c.session_id.desc())).scalars().all()
            older = live[1:]
            if older:
                conn.execute(update(t).where(t.c.session_id.in_(older), t.c.ended_at.is_(None))
                             .values(ended_at=now, end_reason=SIGNED_IN_ELSEWHERE))
                ended_self = session_id in older
        conn.execute(delete(t).where(t.c.user_id == user.id, or_(
            and_(t.c.ended_at.is_not(None), t.c.ended_at < now - KEEP_ENDED_FOR),
            and_(t.c.ended_at.is_(None), t.c.last_seen_at < now - KEEP_FOR))))
        return ended_self

    return bool(_write(db, work))


def sign_out(db, request, user: User, session_id: str) -> bool:
    """POST /me/sign-out: end the caller's own session on the server (`signed_out`). A live row is ended; a session
    never recorded (an account with an expiry date, a password not yet followed by its code) gets an ended row, so its
    token is refused all the same. True once the session is ended (already ended counts); False when the write
    failed, so the route never reports a sign-out that did not happen."""
    t = UserSession.__table__
    now = datetime.now(timezone.utc)
    ua = _headers(request).get("user-agent")

    def work(conn) -> bool:
        ended = conn.execute(update(t).where(t.c.session_id == session_id, t.c.user_id == user.id,
                                             t.c.ended_at.is_(None))
                             .values(ended_at=now, end_reason=SIGNED_OUT)).rowcount
        if ended:
            return True
        owner = conn.execute(select(t.c.user_id).where(t.c.session_id == session_id)).scalar()
        if owner is not None:
            return owner == user.id  # already ended
        conn.execute(insert(t).values(
            session_id=session_id, user_id=user.id, org_id=user.org_id, device_kind=device_kind(ua),
            signed_in_at=now, first_seen_at=now, last_seen_at=now, network=network_prefix(_address(request)),
            browser=browser_label(ua), ended_at=now, end_reason=SIGNED_OUT))
        return True

    return _write(db, work) is True


def sign_out_everywhere(db, user: User) -> bool:
    """POST /me/sign-out-everywhere: end every live session of the account (`signed_out`). The route's cut-off
    already refuses older tokens; ending the rows also refuses a token inside the cut-off's leeway. True when the
    write went through."""
    t = UserSession.__table__
    now = datetime.now(timezone.utc)

    def work(conn) -> bool:
        conn.execute(update(t).where(t.c.user_id == user.id, t.c.ended_at.is_(None))
                     .values(ended_at=now, end_reason=SIGNED_OUT))
        return True

    return _write(db, work) is True
