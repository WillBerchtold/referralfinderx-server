"""
Prints every route the application serves and the authorization dependency that
guards it, derived from the live FastAPI app rather than by reading the source.

A black-box security review cannot see whether the server enforces access
control. Hand-written route tables answer that badly -- they are a snapshot of
what someone believed on the day, and they rot silently the moment a route is
added. Walking `app.routes` and resolving each
endpoint's real dependency tree cannot drift: if a route ships without a guard,
this prints it as MISSING GUARD whether or not anyone remembered to update a doc.

Run it to regenerate the table in tests/route_table.txt, or any time a router changes:

    python tools/route_audit.py            # grouped table
    python tools/route_audit.py --check    # exit 1 if any route lacks a guard

`--check` is the CI-friendly form. UNAUTHENTICATED_ALLOWLIST below is the set of
routes deliberately served without authentication; anything else unguarded is a
failure, so the allow-list is the one place that decision is recorded.
"""
import os
import sys
from pathlib import Path

# Run as `python tools/<name>.py`: the repository root, which holds the `app` package, goes on the path.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Routes intentionally reachable without a token, and why.
UNAUTHENTICATED_ALLOWLIST = {
    ("GET", "/health"): "Liveness probe. Returns {'status': 'ok'} and nothing else.",
    ("POST", "/sign-in-address"):
        "Pre-auth resolution for the sign-in form: it runs before the person "
        "holds a token, so no auth dependency can guard it. Identifier in, one "
        "fixed shape out -- a stored sign-in address for a known contact email, "
        "else null, never any of the input. Dedicated rate bucket in main.py.",
    ("POST", "/auth/forgot-password"):
        "Self-service password reset: identifier and Turnstile token in, one fixed "
        "202 sentence out whatever the account's state, with every account lookup "
        "and send done after the response. A recovery link goes only to an "
        "eligible account's own contact email. Dedicated rate bucket in main.py; "
        "per-account cooldown, per-account and daily caps in routers/forgot_password.py.",
}

# FastAPI's own generated routes, not ours. They are absent in production anyway
# (docs_url/openapi_url are None unless ENABLE_API_DOCS=1) but would otherwise
# show up here as unguarded and obscure the real answer.
_FRAMEWORK_MODULES = {"applications"}


def _endpoint_routes(routes):
    """Flatten the route tree.

    Included routers are wrapped rather than spliced in, so a plain iteration
    over `app.routes` sees only the top-level routes and misses the rest.
    """
    found = []
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            found.extend(_endpoint_routes(included.routes))
        elif hasattr(route, "methods"):
            found.append(route)
    return found


def _dependency_calls(dependencies):
    """Every callable in a route's dependency tree, depth-first.

    Recursive because the guard is rarely a direct dependency of the endpoint:
    `require_role(...)` depends on `get_current_user`, which depends on the
    session and the header. A shallow read finds the wrong thing or nothing.
    """
    calls = []
    for dependency in dependencies:
        calls.append(dependency.call)
        calls.extend(_dependency_calls(dependency.dependencies))
    return calls


def _guard_for(route) -> str:
    # Checked strongest-first, because the dependencies nest: require_role
    # depends on require_verified_user, which depends on get_current_user. A
    # walk that stopped at the first match it recognized would report every
    # route as `get_current_user` and make the whole table useless.

    calls = _dependency_calls(route.dependant.dependencies)
    names = [getattr(call, "__qualname__", "") for call in calls]

    for call, name in zip(calls, names):
        if "require_role" in name:
            # require_role returns a closure; the minimum role it was built with
            # is the first free variable. Reported explicitly because "guarded"
            # is not the interesting fact -- "guarded at what level" is.
            try:
                return f"require_role({call.__closure__[0].cell_contents.value})"
            except (AttributeError, IndexError, TypeError):
                return "require_role(?)"
    if any("require_provider_identity" in n for n in names):
        # A full token check with no account lookup (POST /auth/oidc/link).
        return "require_provider_identity"
    if any("require_verified_user" in n for n in names):
        return "require_verified_user"
    if any("get_current_user" in n for n in names):
        return "get_current_user"
    return ""


def collect():
    from app.main import app

    rows = []
    for route in _endpoint_routes(app.routes):
        module = route.endpoint.__module__.rsplit(".", 1)[-1]
        if module in _FRAMEWORK_MODULES:
            continue
        methods = sorted(m for m in route.methods if m not in ("HEAD", "OPTIONS"))
        for method in methods:
            rows.append((module, route.path, method, route.endpoint.__name__, _guard_for(route)))
    return sorted(rows)


def main() -> int:
    rows = collect()
    check_only = "--check" in sys.argv

    unguarded = [
        (module, path, method, fn)
        for module, path, method, fn, guard in rows
        if not guard and (method, path) not in UNAUTHENTICATED_ALLOWLIST
    ]

    if not check_only:
        current = None
        for module, path, method, fn, guard in rows:
            if module != current:
                print(f"\n--- {module} ---")
                current = module
            label = guard or "UNAUTHENTICATED"
            print(f"{method:6} {path:42} {fn:26} {label}")

        print(f"\n{len(rows)} routes.")
        for (method, path), why in sorted(UNAUTHENTICATED_ALLOWLIST.items()):
            print(f"Unauthenticated by design: {method} {path} -- {why}")

    if unguarded:
        print(f"\nMISSING GUARD on {len(unguarded)} route(s):", file=sys.stderr)
        for module, path, method, fn in unguarded:
            print(f"  {method} {path}  ({module}.{fn})", file=sys.stderr)
        return 1

    if check_only:
        print(f"All {len(rows)} routes carry an authorization dependency "
              f"(plus {len(UNAUTHENTICATED_ALLOWLIST)} allow-listed).")
    return 0


if __name__ == "__main__":
    from tempfile import TemporaryDirectory

    # Inspect a fresh schema independently of any deployment settings.
    with TemporaryDirectory() as folder:
        os.environ.update(DATABASE_URL=f"sqlite:///{Path(folder) / 'routes.db'}",
                          AUTH_PROVIDER="dev", AUTH_DEV_MODE="1", APP_ENV="development",
                          RATE_LIMIT_DISABLED="1")
        for key in ("MASTER_READ_URL", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_JWT_SECRET"):
            os.environ.pop(key, None)
        from app import db, migrations

        try:
            migrations.upgrade(db.engine)
            raise SystemExit(main())
        finally:
            db.engine.dispose()
