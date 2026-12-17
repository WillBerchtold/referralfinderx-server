"""The street of an office's address as it may be sent to the U.S. Census Bureau: only what can be read as a street.

    street_of("593 Eddy St (Dr. Jane Roe)")             -> "593 Eddy St"
    street_of("Attn Dr. Jane Roe 593 Eddy St")          -> "593 Eddy St"
    street_of("593 Eddy St c/o Jane Roe Pediatrics")    -> "593 Eddy St"
    street_of("Suite 4, 100 Main St")                   -> "100 Main St"
    street_of("1234 US-1 N")                            -> "1234 US-1 N"
    street_of("1600 Broadway")                          -> "1600 Broadway"
    street_of("Jane Roe Pediatrics")                    -> ""   (nothing here reads as a street)

What is kept is built up from parts it recognizes, never by taking unwanted words out, so a word this module does
not know can only make it send less, never more. A street is read as:

  a house number ("100", "100A", "100-102", "W204N11509", optionally followed by "1/2"),
  then a direction ("N", "South" ...) if one is there,
  then either
    the name of the street (one to six words) and its type, from the closed list of street types the Postal
    Service and the Census Bureau use (`SUFFIXES`: "St", "Avenue", "Blvd", "Pkwy" ...), with any further types
    right after it ("Lake Shore Dr", "Main St Ext"),
  or a numbered route or highway ("US-1", "US Hwy 1", "State Route 9", "Route 9", "SR-9", "County Road 12",
    "I-95", "FM 1960", "NY-25"),
  then a direction if one is there ("100 Main St NW").

Everything before the house number and after that end is left out: names, "Attn", "c/o", brackets, suites, floors.
A name never crosses a comma, a bracket, a colon, a semicolon, "attn" or "c/o".

A street with no type ("1600 Broadway", "200 Esplanade") is read only when the whole line is a house number and a
single word (with directions if any), and the line holds no comma, bracket, "attn", "c/o" or title ("Dr.", "MD"):
a second word could be a person's name. A street whose type comes first ("1860 Ave Cielito NE", "919 Calle del
Corte NE", "1748 Boulevard West") is read under the same conditions, as the whole line but for a suite, floor or
building (after a comma or at its end), with at most four words of name.
"""
from __future__ import annotations

import re
from typing import Optional

from .list_import import US_STATE_CODES

# Street types: the primary names, common abbreviations and standard abbreviations of the Postal Service's list of
# street suffixes (Publication 28, appendix C1), which the Census Bureau's address ranges use. Closed: nothing is
# added from the data.
SUFFIXES = frozenset("""
ALLEE ALLEY ALLY ALY ANEX ANNEX ANNX ANX ARC ARCADE AV AVE AVEN AVENU AVENUE AVN AVNUE BAYOO BAYOU BYU BCH BEACH
BEND BND BLF BLUF BLUFF BLUFFS BLFS BOT BOTTM BOTTOM BTM BLVD BOUL BOULEVARD BOULV BR BRANCH BRNCH BRDGE BRG BRIDGE
BRK BROOK BROOKS BRKS BG BURG BGS BURGS BYP BYPA BYPAS BYPASS BYPS CAMP CMP CP CANYN CANYON CNYN CYN CAPE CPE
CAUSEWAY CAUSWA CSWY CEN CENT CENTER CENTR CENTRE CNTER CNTR CTR CENTERS CTRS CIR CIRC CIRCL CIRCLE CRCL CRCLE
CIRCLES CIRS CLF CLIFF CLFS CLIFFS CLB CLUB COMMON CMN COMMONS CMNS COR CORNER CORNERS CORS COURSE CRSE COURT CT
COURTS CTS COVE CV COVES CVS CREEK CRK CRESCENT CRES CRSENT CRSNT CREST CRST CROSSING CRSSNG XING CROSSROAD XRD
CROSSROADS XRDS CURVE CURV DALE DL DAM DM DIV DIVIDE DV DVD DR DRIV DRIVE DRV DRIVES DRS EST ESTATE ESTATES ESTS EXP
EXPR EXPRESS EXPRESSWAY EXPW EXPY EXT EXTENSION EXTN EXTNSN EXTS EXTENSIONS FALL FALLS FLS FERRY FRRY FRY FIELD FLD
FIELDS FLDS FLAT FLT FLATS FLTS FORD FRD FORDS FRDS FOREST FORESTS FRST FORG FORGE FRG FORGES FRGS FORK FRK FORKS
FRKS FORT FRT FT FREEWAY FREEWY FRWAY FRWY FWY GARDEN GARDN GRDEN GRDN GDN GARDENS GDNS GRDNS GATEWAY GATEWY GATWAY
GTWAY GTWY GLEN GLN GLENS GLNS GREEN GRN GREENS GRNS GROV GROVE GRV GROVES GRVS HARB HARBOR HARBR HBR HRBOR HARBORS
HBRS HAVEN HVN HT HTS HEIGHTS HIGHWAY HIGHWY HIWAY HIWY HWAY HWY HILL HL HILLS HLS HLLW HOLLOW HOLLOWS HOLW HOLWS
INLT INLET IS ISLAND ISLND ISLANDS ISLNDS ISS ISLE ISLES JCT JCTION JCTN JUNCTION JUNCTN JUNCTON JCTNS JCTS
JUNCTIONS KEY KY KEYS KYS KNL KNOL KNOLL KNLS KNOLLS LK LAKE LKS LAKES LAND LANDING LNDG LNDNG LANE LN LGT LIGHT
LIGHTS LGTS LF LOAF LCK LOCK LCKS LOCKS LDG LDGE LODG LODGE LOOP LOOPS MALL MNR MANOR MANORS MNRS MEADOW MDW MDWS
MEADOWS MEDOWS MEWS MILL ML MILLS MLS MISSN MSSN MSN MISSION MOTORWAY MTWY MNT MT MOUNT MNTAIN MNTN MOUNTAIN MOUNTIN
MTIN MTN MNTNS MOUNTAINS MTNS NCK NECK ORCH ORCHARD ORCHRD OVAL OVL OVERPASS OPAS PARK PRK PARKS PARKWAY PARKWY PKWAY
PKWY PKY PARKWAYS PKWYS PASS PASSAGE PSGE PATH PATHS PIKE PIKES PINE PNE PINES PNES PL PLACE PLAIN PLN PLAINS PLNS
PLAZA PLZ PLZA POINT PT POINTS PTS PORT PRT PORTS PRTS PR PRAIRIE PRR RAD RADIAL RADIEL RADL RAMP RANCH RANCHES RNCH
RNCHS RAPID RPD RAPIDS RPDS REST RST RDG RDGE RIDGE RDGS RIDGES RIV RIVER RVR RIVR RD ROAD ROADS RDS ROUTE RTE ROW
RUE RUN SHL SHOAL SHLS SHOALS SHOAR SHORE SHR SHOARS SHORES SHRS SKYWAY SKWY SPG SPNG SPRING SPRNG SPGS SPNGS SPRINGS
SPRNGS SPUR SPURS SQ SQR SQRE SQU SQUARE SQRS SQS SQUARES STA STATION STATN STN STRA STRAV STRAVEN STRAVENUE STRAVN
STRVN STRVNUE STREAM STREME STRM STREET STRT ST STR STREETS STS SMT SUMIT SUMITT SUMMIT TER TERR TERRACE THROUGHWAY
TRWY TRACE TRACES TRCE TRACK TRACKS TRAK TRK TRKS TRAFFICWAY TRFY TRAIL TRAILS TRL TRLS TRAILER TRLR TRLRS TUNEL
TUNL TUNLS TUNNEL TUNNELS TUNNL TRNPK TURNPIKE TURNPK TPKE UNDERPASS UPAS UN UNION UNIONS UNS VALLEY VALLY VLLY VLY
VALLEYS VLYS VDCT VIA VIADCT VIADUCT VIEW VW VIEWS VWS VILL VILLAG VILLAGE VILLG VILLIAGE VLG VILLAGES VLGS VILLE VL
VIS VIST VISTA VST VSTA WALK WALKS WALL WY WAY WAYS WELL WL WELLS WLS
""".split())

DIRECTIONS = frozenset("N S E W NE NW SE SW NORTH SOUTH EAST WEST NORTHEAST NORTHWEST SOUTHEAST SOUTHWEST".split())

# Words that end a street and start something else: a name or a note never crosses one.
_STOPS = frozenset({"ATTN", "ATTENTION", "C/O"})
# Titles: a line holding one is never read as a street with no type (a second word could be the person's name).
_TITLES = frozenset({"DR", "DOCTOR", "MR", "MRS", "MS", "MISS", "MX", "PROF", "MD", "DO", "PHD", "DDS", "DMD", "NP",
                     "PA", "RN", "DPM", "OD", "DC", "LCSW", "PSYD", "APRN", "FNP", "REV", "REVEREND"})
# Words that come before a street's name in some streets ("Ave Cielito", "Calle del Corte", "Boulevard West"):
# Spanish street types, and every street type above.
_PREFIX_TYPES = SUFFIXES | frozenset({"AVENIDA", "AVDA", "CALLE", "CLL", "CALLEJON", "CAMINO", "CMNO", "CAMINITO",
                                      "CARRETERA", "CARR", "PASEO", "PSO", "CALZADA"})
# A suite, unit, room or floor at the end of the line ("Suite 3", "#4", "2nd Floor").
_UNIT_END = re.compile(r"\s+(?:(?:suite|ste|unit|apt|apartment|room|rm|floor|fl|flr|bldg|building|dept|office|ofc)"
                       r"\.?\s*#?\s*[\w-]*|#\s*[\w-]+|\d+(?:st|nd|rd|th)\s+(?:floor|fl|flr)\.?)\s*$", re.I)
# A part of the line that is a unit alone: "Suite 400", "Building C", "Floor 2", "#4", "2nd Floor".
_UNIT_ONLY = re.compile(r"^(?:(?:suite|ste|unit|apt|apartment|room|rm|floor|fl|flr|bldg|building|dept|office|ofc)"
                        r"\.?\s*#?\s*[\w-]*|#\s*[\w-]+|\d+(?:st|nd|rd|th)\s+(?:floor|fl|flr)\.?)$", re.I)
MAX_PREFIX_NAME_WORDS = 4

_HOUSE = re.compile(r"^(?:[NSEW]\d+[NSEW]\d+[A-Z]?|[NSEW]?\d+[A-Z]?(?:-\d+[A-Z]?)?)$", re.I)
_FRACTION = re.compile(r"^\d/\d$")
# One token: a run of letters, digits and the marks a street name uses; brackets, commas and the like stand alone.
_TOKEN = re.compile(r"[(){}\[\],;:|@#]|c/o|[^\s(){}\[\],;:|@#]+", re.I)
# A word of a street's name: letters (or an ordinal, or a fraction), never digits alone.
_NAME = re.compile(r"^(?=.*[A-Za-z]|\d/\d$)[A-Za-z0-9'’.&/-]+$")
_PUNCT = frozenset("(){}[],;:|@#")

# Numbered routes and highways, as words after the house number (and a direction), then the number.
_ROUTE_WORDS = [
    ("US", "HWY"), ("US", "HIGHWAY"), ("US", "ROUTE"), ("US", "RTE"), ("US",), ("U.S.", "HWY"), ("U.S.", "HIGHWAY"),
    ("U.S.", "ROUTE"), ("U.S.",), ("STATE", "ROUTE"), ("STATE", "RTE"), ("STATE", "ROAD"), ("STATE", "RD"),
    ("STATE", "HIGHWAY"), ("STATE", "HWY"), ("COUNTY", "ROAD"), ("COUNTY", "RD"), ("COUNTY", "ROUTE"),
    ("COUNTY", "HIGHWAY"), ("COUNTY", "HWY"), ("CO", "RD"), ("CO", "ROAD"), ("CO", "HWY"), ("FARM", "TO", "MARKET", "ROAD"), ("FARM", "TO", "MARKET", "RD"),
    ("RANCH", "ROAD"), ("RANCH", "RD"), ("INTERSTATE",), ("INTERSTATE", "HIGHWAY"), ("ROUTE",), ("RTE",), ("RT",),
    ("HIGHWAY",), ("HWY",), ("SR",), ("CR",), ("FM",), ("RR",), ("SH",), ("I",),
]
_ROUTE_NUMBER = re.compile(r"^\d{1,4}[A-Z]?$", re.I)
# "US-1", "I-95", "SR-9", "NY-25": the route's letters and its number in one word.
_ROUTE_JOINED = re.compile(r"^([A-Z.]{1,4})-(\d{1,4}[A-Z]?)$", re.I)
_JOINED_PREFIXES = frozenset({"US", "U.S.", "I", "SR", "CR", "FM", "RR", "SH", "HWY", "RT", "RTE"}) | US_STATE_CODES

MAX_NAME_WORDS = 6


def _word(token: str) -> str:
    return token.upper().rstrip(".")


def _is_stop(token: str) -> bool:
    return token in _PUNCT or _word(token) in _STOPS or token.lower() == "c/o"


def _direction(tokens: list[str], i: int) -> int:
    """The index after a direction at `i`, or `i` when there is none."""
    return i + 1 if i < len(tokens) and _word(tokens[i]) in DIRECTIONS else i


def _route(tokens: list[str], i: int) -> Optional[int]:
    """The index after a numbered route starting at `i`, or None."""
    if i >= len(tokens):
        return None
    joined = _ROUTE_JOINED.match(tokens[i])
    if joined and joined.group(1).upper() in _JOINED_PREFIXES:
        return i + 1
    for words in sorted(_ROUTE_WORDS, key=len, reverse=True):
        end = i + len(words)
        if end < len(tokens) and all(_word(tokens[i + k]) == w.rstrip(".") for k, w in enumerate(words)) \
                and _ROUTE_NUMBER.match(tokens[end]):
            return end + 1
    return None


def _named(tokens: list[str], i: int) -> Optional[int]:
    """The index after "name words + street type(s)" starting at `i`, or None. The type is the first one after at
    least one word of the name; types right after it belong to the street too ("Lake Shore Dr", "Main St Ext")."""
    j = i
    named = False  # a word of the name that is not a title has been read ("Rev Dr Martin Luther King Jr Blvd")
    while j < len(tokens) and j - i < MAX_NAME_WORDS + 1:
        token = tokens[j]
        if _is_stop(token):
            return None
        if not _NAME.match(token):
            # A number alone is a word of the name only after a direction or before a fraction ("West 13 1/2 St").
            after_direction = j > 0 and _word(tokens[j - 1]) in DIRECTIONS
            before_fraction = j + 1 < len(tokens) and _FRACTION.match(tokens[j + 1])
            if not (token.isdigit() and (after_direction or before_fraction)):
                return None
        if named and _word(token) in SUFFIXES:
            end = j + 1
            while end < len(tokens) and _word(tokens[end]) in SUFFIXES and _NAME.match(tokens[end]):
                end += 1
            return end
        if _word(token) not in _TITLES:
            named = True
        j += 1
    return None


def _read_from(tokens: list[str], i: int) -> Optional[list[str]]:
    """The street read from a house number at `i`, as tokens, or None."""
    j = i + 1
    if j < len(tokens) and _FRACTION.match(tokens[j]):
        j += 1
    for start in dict.fromkeys((_direction(tokens, j), j)):  # with a direction first, then without
        end = _route(tokens, start)
        if end is None:
            end = _named(tokens, start)
        if end is not None:
            return tokens[i:_direction(tokens, end)]
    return None


def _one_word_street(line: str, tokens: list[str]) -> Optional[list[str]]:
    """A house number and one word ("1600 Broadway"), with directions, as the whole line; else None."""
    if any(_is_stop(t) or _word(t) in _TITLES for t in tokens) or "(" in line or "," in line:
        return None
    if not tokens or not _HOUSE.match(tokens[0]):
        return None
    rest = tokens[1:]
    while rest and _word(rest[0]) in DIRECTIONS and len(rest) > 1:
        rest = rest[1:]
    while len(rest) > 1 and _word(rest[-1]) in DIRECTIONS:
        rest = rest[:-1]
    if len(rest) == 1 and _NAME.match(rest[0]) and any(c.isalpha() for c in rest[0]):
        return tokens
    return None


def _type_first_street(line: str, tokens: list[str]) -> Optional[list[str]]:
    """A street whose type comes first ("1860 Ave Cielito NE", "919 Calle del Corte NE", "1748 Boulevard West",
    "1 Avenue of the Americas") as the whole line, but for a suite at its end; else None. Like a street with no
    type, it is read only when the line holds no bracket, "attn", "c/o" or title, and no comma but between the
    street and its suite, floor or building ("1748 Boulevard West, Building C, Suite 400")."""
    parts = [p.strip() for p in line.split(",")]
    if not parts[0] or not all(_UNIT_ONLY.match(p) for p in parts[1:]):
        return None
    line = parts[0]
    tokens = [t for t in tokens if t != ","][: len(_TOKEN.findall(line))]
    if any(_is_stop(t) or _word(t) in _TITLES for t in tokens) or "(" in line:
        return None
    tokens = _TOKEN.findall(_UNIT_END.sub("", line))
    if len(tokens) < 3 or not _HOUSE.match(tokens[0]):
        return None
    i = _direction(tokens, 1)
    if i >= len(tokens) or _word(tokens[i]) not in _PREFIX_TYPES:
        return None
    rest = tokens[i + 1:]
    while rest and _word(rest[-1]) in DIRECTIONS:
        rest = rest[:-1]
    if len(rest) > MAX_PREFIX_NAME_WORDS or not all(_NAME.match(t) for t in rest):
        return None
    if not rest and len(tokens) == i + 1:
        return None  # "100 Avenue": a type alone
    return tokens


def street_of(line: str) -> str:
    """The street that may be sent, read from the street line as typed ('' when nothing reads as a street)."""
    text = " ".join((line or "").replace("\n", " , ").split())
    if not text:
        return ""
    tokens = _TOKEN.findall(text)
    for i, token in enumerate(tokens):
        if _HOUSE.match(token):
            read = _read_from(tokens, i)
            if read:
                return " ".join(read)
    whole = _type_first_street(text, tokens) or _one_word_street(text, tokens)
    return " ".join(whole) if whole else ""


__all__ = ["DIRECTIONS", "SUFFIXES", "street_of"]
