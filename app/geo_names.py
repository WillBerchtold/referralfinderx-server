"""A typed town name -> the standard town of the geography reference (app/geo_reference.py), or not settled.

    resolve("ST LOUIS", "MO")                          -> town 2965000 (St. Louis)
    resolve("Springfield", "IL")                       -> not settled: two or more towns carry the name
    resolve("Springfield", "IL", zip5="62701")         -> the one of them holding land of the ZIP
    resolve("Springfield", "IL", county="Sangamon")    -> the one of them in that county
    resolve("Nowhere Special", "IL")                   -> none: kept as typed

Spelling rules, the same for every state (`key`): case, accents and punctuation are ignored; "St."/"St" is Saint,
"Ste." Sainte, "Mt." Mount, "Ft." Fort, "Twp" Township, and a few other postal shorthands; a leading "City of",
"Town of", "Village of", "Borough of" or "Township of", a trailing ", ST" (or the state's name), and a trailing type
word ("city", "town", "village", "borough", "township", "CDP" ...) are taken off before the name is compared.

What a name can match, in this order:

1. a name typed without a type word matches every town of the state whose name, shown name or label is that name
   with or without a type word ("Lebanon" is Lebanon borough and Lebanon Township, so it is not settled);
2. a name typed with one ("Union City", "Lebanon Township", "Columbus city", "City of Boston") matches the town
   that carries it as typed, and only when none does, the towns of the name without it;
3. only when no town matched: another name of a town (a village, a post office name, a neighborhood) the reference
   says the name alone decides (scope "name"), or, with a ZIP, one it says that ZIP decides (scope "zip"); with no
   ZIP or county, a name of scope "zip" the Postal Service gives a post office in one town only is that town
   ("New York" is the post office of Manhattan).

Two or more towns found: a ZIP keeps those holding at least 1% of the ZIP's land, a county keeps those in that
county. One left: settled. Still two or more, and exactly one of them is a city: that city ("Rochester", NY is
the city, not the town of Rochester; "Mesquite", TX the city, not the CDP). Otherwise the answer is "unsettled"
with the towns it could be; nothing else is picked for the caller. A state that is one town (DC) answers its code
or name ("DC") with that town. A ZIP whose land lies wholly outside the one town found makes the answer unsettled too (the ZIP is
the stronger evidence). Nothing found: "none", and the caller keeps the text as typed.

Reads the vendored reference only; no database, no network, never logs the text.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import cache, lru_cache

from . import geo_reference

#: A town holding less than this share of a ZIP's land is a boundary sliver, not the ZIP's town.
ZIP_MIN_SHARE = 0.01

STATE_NAMES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "DC": "district of columbia", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas",
    "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland", "MA": "massachusetts",
    "MI": "michigan", "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana",
    "NE": "nebraska", "NV": "nevada", "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico",
    "NY": "new york", "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma",
    "OR": "oregon", "PA": "pennsylvania", "RI": "rhode island", "SC": "south carolina", "SD": "south dakota",
    "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "washington",
    "WV": "west virginia", "WI": "wisconsin", "WY": "wyoming", "PR": "puerto rico",
}

# Word for word, anywhere in the name.
_WORDS = {
    "st": "saint", "ste": "sainte", "mt": "mount", "mtn": "mountain", "ft": "fort", "twp": "township",
    "hts": "heights", "spgs": "springs", "spg": "springs", "jct": "junction", "ctr": "center", "pt": "point",
    "bch": "beach", "vlg": "village", "pk": "park", "lk": "lake",
}
# Only as the first word ("N Charleston", "E Hartford"): a lone letter elsewhere is an initial.
_FIRST_WORDS = {"n": "north", "s": "south", "e": "east", "w": "west"}
_PREFIXES = ("city and county of", "city of", "town of", "village of", "borough of", "township of")
# Type words a name may carry at its end, longest first.
TYPE_WORDS = ("charter township", "city and borough", "unified government", "consolidated government",
              "metropolitan government", "metro government", "plantation", "municipality", "township",
              "borough", "village", "city", "town", "cdp", "balance")


def key(text: str) -> str:
    """The comparison form of a name: ASCII lower case, punctuation as spaces, shorthands spelled out."""
    text = unicodedata.normalize("NFKD", text or "")
    text = text.encode("ascii", "ignore").decode("ascii").casefold()
    text = text.replace("&", " and ")
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = text.split()
    out = []
    for i, w in enumerate(words):
        if i == 0 and w in _FIRST_WORDS and len(words) > 1:
            out.append(_FIRST_WORDS[w])
        else:
            out.append(_WORDS.get(w, w))
    return " ".join(out)


def bare(k: str) -> str:
    """A key without a leading "city of" and the like, and without a trailing type word ("union city" -> "union")."""
    for p in _PREFIXES:
        if k.startswith(p + " ") and len(k) > len(p) + 1:
            k = k[len(p) + 1:]
            break
    changed = True
    while changed:
        changed = False
        for t in TYPE_WORDS:
            if k.endswith(" " + t) and len(k) > len(t) + 1:
                k = k[: -len(t) - 1]
                changed = True
                break
    return k


def _strip_state(text: str, state: str | None) -> tuple[str, str | None]:
    """The text without a trailing ", ST" / " ST" / ", State Name"; and the state it named (or None)."""
    t = " ".join((text or "").split()).strip(" ,")
    m = re.search(r"[,\s]\s*([A-Za-z]{2})\.?$", t)
    if m and m.group(1).upper() in STATE_NAMES and (state is None or m.group(1).upper() == state
                                                     or "," in t[m.start():m.start() + 1]):
        return t[: m.start()].strip(" ,"), m.group(1).upper()
    low = t.casefold()
    for st, name in STATE_NAMES.items():
        if low.endswith(", " + name):
            return t[: -len(name) - 2].strip(" ,"), st
    return t, None


@dataclass(frozen=True)
class Resolution:
    """status: "town" (geoid set; place_id set when an other name decided), "unsettled" (candidates: two or more
    geoids, sorted) or "none" (nothing matched: keep the text as typed). reason: one plain sentence when not settled."""
    status: str
    geoid: str | None = None
    place_id: str | None = None
    candidates: tuple = field(default_factory=tuple)
    reason: str = ""

    @property
    def settled(self) -> bool:
        return self.status == "town"


class _StateIndex:
    def __init__(self, state: str):
        ref = geo_reference.reference()
        self.state = state
        self.exact: dict[str, set] = {}
        self.loose: dict[str, set] = {}
        self.places: dict[str, list] = {}
        self.county_of: dict[str, str] = {}
        for t in ref.towns.values():
            if t["state"] != state:
                continue
            g = t["geoid"]
            self.county_of[g] = t["county_id"]
            for text in (t["name"], t["display"], t["label"], f"{t['name']} {t['kind']}",
                         f"{t['display']} {t['kind']}", *_official_parts(t["name"])):
                k = key(text)
                if k:
                    self.exact.setdefault(k, set()).add(g)
                    self.loose.setdefault(bare(k), set()).add(g)
        for p in ref.places.values():
            if p["state"] != state:
                continue
            for text in (p["name"], p["card"]):
                k = key(text)
                if k:
                    self.places.setdefault(k, []).append(p)
        self.counties: dict[str, set] = {}
        for c in ref.counties.values():
            if c["state"] != state:
                continue
            k = key(c["name"])
            for form in {k, bare_county(k)}:
                self.counties.setdefault(form, set()).add(c["id"])


def _official_parts(name: str) -> tuple:
    """The two names of a bracketed Census name ("El Paso de Robles (Paso Robles)"): each finds the town."""
    m = re.match(r"^(.*?)\s*\((.+)\)$", name or "")
    return (m.group(1), m.group(2)) if m else ()


def bare_county(k: str) -> str:
    for tail in (" county", " co", " parish", " borough", " census area", " planning region", " city and borough",
                 " municipality"):
        if k.endswith(tail) and len(k) > len(tail):
            return k[: -len(tail)]
    return k


@lru_cache(maxsize=64)
def _index(state: str) -> _StateIndex:
    return _StateIndex(state)


def _zip_towns(zip5: str | None) -> dict:
    if not zip5:
        return {}
    return geo_reference.reference().zip_towns.get(zip5[:5], {})


def _county_ids(ix: _StateIndex, county) -> set | None:
    if not county:
        return None
    c = str(county).strip()
    if re.fullmatch(r"\d{5}", c):
        return {c}
    k = key(c)
    return ix.counties.get(k) or ix.counties.get(bare_county(k)) or set()


def _narrow(geoids: set, ix: _StateIndex, zip5: str | None, county_ids: set | None) -> set:
    out = set(geoids)
    if county_ids is not None:
        out = {g for g in out if ix.county_of.get(g) in county_ids}
    land = _zip_towns(zip5)
    if land and len(out) > 1:
        held = {g for g in out if (land.get(g) or 0) >= ZIP_MIN_SHARE}
        if held:
            out = held
    return out


def _named(ix: _StateIndex, k: str) -> set:
    """Every town of the state the name (a `key`) can mean."""
    b = bare(k)
    if b == k:
        # No type word typed: every town whose name, without its type word, is the name ("Lebanon" is both
        # Lebanon borough and Lebanon Township).
        return ix.exact.get(k, set()) | ix.loose.get(k, set())
    # A type word typed ("Union City", "Lebanon Township", "City of Boston") is kept when it names a town.
    return set(ix.exact.get(k, set())) or (ix.exact.get(b, set()) | ix.loose.get(b, set()))


def only_town(text: str, state: str, *, zip5: str = "", county: str = "") -> str | None:
    """The GEOID of the one town of the state that carries this name, for a caller with nobody to ask; None for no
    town or several. Of several, the one in the county, when the state's list has that county, and then the one that
    holds the ZIP. A name one town carries is that town, whatever the county and the ZIP say."""
    state = (state or "").strip().upper()
    if state not in STATE_NAMES:
        return None
    ix = _index(state)
    towns = _named(ix, key(text))
    if len(towns) > 1:
        towns = _narrow(towns, ix, zip5, _county_ids(ix, county) or None)
    return next(iter(towns)) if len(towns) == 1 else None


def resolve(text: str, state: str, *, zip5: str | None = None, county: str | None = None) -> Resolution:
    """The standard town for a typed name in a state (see the module docstring)."""
    state = (state or "").strip().upper()
    stripped, named = _strip_state(text, state or None)
    if named and state and named != state:
        return Resolution("none", reason="The name ends with another state.")
    state = state or named or ""
    if state not in STATE_NAMES:
        return Resolution("none", reason="No state was given.")
    k = key(stripped)
    ix = _index(state)
    if len(ix.county_of) == 1 and (not k or k in _whole_state_forms(state)):
        # A state that is one town (DC): its code or name is that town ("DC", "Washington, D.C.").
        return Resolution("town", geoid=next(iter(ix.county_of)))
    if not k:
        return Resolution("none", reason="The name is blank.")
    county_ids = _county_ids(ix, county)
    zip5 = zip5 if zip5 and re.fullmatch(r"\d{5}", zip5[:5]) else None

    b = bare(k)
    forms = [k] if b == k else [k, b]
    hits = _named(ix, k)
    if hits:
        found = _narrow(hits, ix, zip5, county_ids)
        if len(found) == 1:
            g = next(iter(found))
            land = _zip_towns(zip5)
            if land and (land.get(g) or 0) < ZIP_MIN_SHARE and zip_state(zip5) == state:
                via = _by_place(ix, forms, zip5, county_ids)
                if via is not None:
                    return via
                return Resolution("unsettled", candidates=(g,),
                                  reason="The ZIP's land lies in another town.")
            return Resolution("town", geoid=g)
        if not found:
            return Resolution("unsettled", candidates=tuple(sorted(hits)),
                              reason="No town of that name lies in the county given.")
        city = _the_one_city(found)
        if city is not None:
            return Resolution("town", geoid=city)
        return Resolution("unsettled", candidates=tuple(sorted(found)),
                          reason="Two or more towns carry that name; a ZIP or county settles it.")

    via = _by_place(ix, forms, zip5, county_ids)
    if via is not None:
        return via
    if b != k and k.endswith(" township"):
        return Resolution("none", reason=f"No {stripped.strip()} of {state} is in the list: a township is listed "
                                         "only where people write it as their town and no place carries its name.")
    return Resolution("none", reason="No town or other name of the state carries that name.")


def _the_one_city(geoids) -> str | None:
    """The one city among towns that share a name, when the others are not cities: "Rochester" in New York is the
    city of Rochester, not the town of Rochester; "Mesquite" in Texas is the city, not the CDP. None when no city or
    two cities carry the name."""
    cities = [g for g in geoids if (geo_reference.town(g) or {}).get("kind") == "city"]
    return cities[0] if len(cities) == 1 else None


def _whole_state_forms(state: str) -> set:
    forms = {key(state), key(STATE_NAMES[state])}
    if state == "DC":
        forms |= {"d c", "washington dc", "washington d c", "washington district of columbia"}
    return forms


def _by_place(ix: _StateIndex, forms: list, zip5: str | None, county_ids: set | None) -> Resolution | None:
    rows = []
    for f in forms:
        rows.extend(ix.places.get(f, ()))
    if not rows:
        return None
    zips = geo_reference.reference().place_zips
    usable = []
    for p in rows:
        if p["scope"] == "name" or (zip5 and zip5 in zips.get(p["id"], ())):
            usable.append(p)
    if not usable and not zip5 and not county_ids:
        # Without a ZIP: when the Postal Service gives the name a post office in one town only, that town is the
        # one the name means ("New York" is the post office of Manhattan; elsewhere the name is the city's).
        posts = {p["geoid"]: p for p in rows if p["id"] in geo_reference.reference().post_offices}
        if len(posts) == 1:
            g, p = next(iter(posts.items()))
            return Resolution("town", geoid=g, place_id=p["id"])
    if not usable:
        return Resolution("unsettled", candidates=tuple(sorted({p["geoid"] for p in rows})),
                          reason="That name belongs to part of a town; its ZIP settles which.")
    by_town = {}
    for p in usable:
        by_town.setdefault(p["geoid"], p)
    keep = _narrow(set(by_town), ix, zip5, county_ids)
    if len(keep) == 1:
        g = next(iter(keep))
        return Resolution("town", geoid=g, place_id=by_town[g]["id"])
    return Resolution("unsettled", candidates=tuple(sorted(keep or by_town)),
                      reason="That name belongs to part of two or more towns; a ZIP or county settles it.")


@cache
def _shown_places(state: str) -> dict:
    """{a place shown with its town in brackets, in lower case: [its rows]} for one state."""
    out: dict = {}
    for p in geo_reference.reference().places.values():
        if p["state"] == state and p["card"].endswith(")"):
            out.setdefault(p["card"].casefold(), []).append(p)
    return out


def place_shown_as(text: str, state: str, county=None) -> dict | None:
    """The other name of a town written the way an office shows it, its town in brackets ("Jamaica Plain (Boston)").
    Two of one spelling in a state are told apart by the county; None when that does not settle it, and for a name
    alone, which says no town."""
    state = (state or "").strip().upper()
    rows = _shown_places(state).get(" ".join((text or "").split()).casefold(), [])
    if len(rows) > 1 and county:
        inside = _county_ids(_index(state), county) or set()
        rows = [p for p in rows if (geo_reference.town(p["geoid"]) or {}).get("county_id") in inside]
    return rows[0] if len(rows) == 1 else None


def zip_state(zip5: str | None) -> str | None:
    if not zip5:
        return None
    return geo_reference.reference().zip_state.get(zip5[:5])
