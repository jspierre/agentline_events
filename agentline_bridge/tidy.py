"""Tidying what people type (John, 2026-12-28, v0.33.0): "al turner" -> "Al Turner".

Only text that is all lower case or all capitals is changed: "DeShawn", "McDonald" or "eBay" was typed on purpose.
The CRM shows what changed and offers "Keep what I typed" (contacts.keep_typed), which switches this off for that
contact. Every function returns its input when there is nothing to do.
"""
from __future__ import annotations

import re

ROMAN = {"ii", "iii", "iv", "vi", "vii"}
COMPANY_UPPER = {"llc", "llp", "lp", "pllc", "pc", "usa", "us", "hvac", "dba", "bbq", "atm", "tv", "rv", "ups", "usps",
                 "ibm", "heb", "cpa", "md", "dds"}
COMPANY_SMALL = {"of", "and", "the", "for", "at", "in", "on", "by", "a", "an", "to", "de", "del", "la"}
DIRECTIONS = {"n", "s", "e", "w", "ne", "nw", "se", "sw"}
ROAD_UPPER = {"fm", "rr", "ih", "us", "sh", "cr", "po"}
STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY",
    "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND",
    "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY"}
US = {None, "", "us", "usa", "u.s.", "u.s.a.", "united states", "united states of america"}

TITLES = {"mr": "Mr.", "mrs": "Mrs.", "ms": "Ms.", "miss": "Miss", "dr": "Dr.", "prof": "Prof.", "rev": "Rev.",
          "fr": "Fr.", "sr": None}
SUFFIXES = {"jr": "Jr.", "sr": "Sr.", "ii": "II", "iii": "III", "iv": "IV", "md": "MD", "phd": "PhD", "esq": "Esq."}
COMPANY_WORDS = {"llc", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "llp", "pllc", "lp",
                 "shop", "store", "services", "service", "supply", "of", "and", "&", "the", "bank", "clinic", "church",
                 "restaurant", "hotel", "group", "associates", "office", "center", "school", "plumbing", "electric",
                 "roofing", "construction", "woodworks", "woodcraft", "auto", "repair", "salon", "studio"}


def _one_case(s: str) -> bool:
    return any(ch.isalpha() for ch in s) and (s == s.lower() or s == s.upper())


def _cap(word: str) -> str:
    """One word: o'brien -> O'Brien, mcdonald -> McDonald, smith-jones -> Smith-Jones."""
    def piece(p):
        low = p.lower()
        m = re.match(r"^([a-z])(['\u2019])([a-z].*)$", low)
        if m and m.group(1) in "odl":
            return m.group(1).upper() + m.group(2) + m.group(3)[0].upper() + m.group(3)[1:]
        if re.match(r"^mc[a-z]{3,}$", low):
            return "Mc" + low[2].upper() + low[3:]
        for i, ch in enumerate(low):              # the first letter, past any "(" or quote
            if ch.isalpha():
                return low[:i] + ch.upper() + low[i + 1:]
        return low
    return "-".join(piece(p) for p in word.split("-"))


def name(s: str | None) -> str | None:
    if not s:
        return s
    s = " ".join(s.split())
    if not _one_case(s) or "@" in s:
        return s
    out = []
    for w in s.split():
        bare = w.lower().strip(".,")
        if w.isupper() and len(bare) == 2 and (bare[1] == "j" or not re.search(r"[aeiouy]", bare)):
            out.append(w)                          # initials: TJ, AJ, CR
        elif bare in ROMAN:
            out.append(w.upper())
        else:
            out.append(_cap(w))
    return " ".join(out)


def company(s: str | None) -> str | None:
    if not s:
        return s
    s = " ".join(s.split())
    if not _one_case(s) or (s.isupper() and " " not in s and len(s) <= 5):   # IBM, HEB
        return s
    out = []
    for i, w in enumerate(s.split()):
        bare = w.lower().strip(".,")
        if bare in COMPANY_UPPER:
            out.append(w.upper())
        elif i and bare in COMPANY_SMALL:
            out.append(w.lower())
        elif w.isupper() and 1 < len(bare) <= 4 and not re.search(r"[aeiouy]", bare):
            out.append(w)
        else:
            out.append(_cap(w))
    return " ".join(out)


def street(s: str | None) -> str | None:
    if not s:
        return s
    s = "\n".join(" ".join(line.split()) for line in s.split("\n")).strip()
    if not _one_case(s):
        return s

    def word(w):
        bare = w.lower().strip(".,")
        if bare in DIRECTIONS or bare in ROAD_UPPER:
            return w.upper()
        if re.match(r"^\d+(st|nd|rd|th)$", bare):
            return w.lower()
        if re.match(r"^#?\d+[a-z]$", bare) or re.match(r"^[a-z]\d+$", bare):  # 4b, b12
            return w.upper()
        return _cap(w)
    return "\n".join(" ".join(word(w) for w in line.split(" ")) for line in s.split("\n"))


def address(a: dict) -> dict:
    out = dict(a, street=street(a.get("street")), city=name(a.get("city")))
    country = (a.get("country") or "").strip().lower()
    region = (a.get("region") or "").strip()
    if country in US:
        if region.lower() in STATES:
            out["region"] = STATES[region.lower()]
        elif len(region) == 2 and region.upper() in STATES.values():
            out["region"] = region.upper()
        z = re.sub(r"[\s-]", "", a.get("postal_code") or "")
        if re.fullmatch(r"\d{9}", z):
            out["postal_code"] = f"{z[:5]}-{z[5:]}"
    elif _one_case(region) and len(region) > 3:
        out["region"] = name(region)
    if len(country) > 3 and _one_case(a["country"].strip()):
        out["country"] = company(a["country"])
    return out


# --- splitting one name into its parts -----------------------------------------------------------------------

def title(s: str | None) -> str | None:
    """Mr, mr. -> Mr.; anything else is kept as typed."""
    s = " ".join((s or "").split())
    return TITLES.get(s.lower().rstrip("."), s) or s or None


def suffix(s: str | None) -> str | None:
    s = " ".join((s or "").split())
    return SUFFIXES.get(s.lower().replace(".", ""), s) or None


def looks_like_number(s: str) -> bool:
    return bool(re.fullmatch(r"[+()\d\s.-]+", s or ""))


def looks_like_company(s: str) -> bool:
    words = [w.strip(".,").lower() for w in (s or "").split()]
    return len(words) > 1 and any(w in COMPANY_WORDS for w in words)


def split(full: str) -> dict:
    """{title, first_name, last_name, suffix} from one name. A guess: the CRM asks the owner to check it."""
    out = {"title": None, "first_name": None, "last_name": None, "suffix": None}
    if not full or looks_like_number(full):
        return out
    if full.count(",") == 1:                      # "Turner, Al" but not "Al Turner, Jr."
        last, first = (p.strip() for p in full.split(","))
        if first and first.lower().replace(".", "") not in SUFFIXES:
            full = f"{first} {last}"
    words = full.replace(",", " ").split()
    if len(words) > 1 and TITLES.get(words[0].lower().rstrip(".")):
        out["title"] = TITLES[words.pop(0).lower().rstrip(".")]
    if len(words) > 1 and words[-1].lower().replace(".", "") in SUFFIXES:
        out["suffix"] = SUFFIXES[words.pop().lower().replace(".", "")]
    if out["title"] and len(words) == 1:           # "Mr. Turner", but "Miss Tina" is a first name
        out["first_name" if out["title"] == "Miss" else "last_name"] = words[0]
        return out
    out["first_name"] = words[0]
    out["last_name"] = " ".join(words[1:]) or None
    return out


def join(first: str | None, last: str | None, suffix_: str | None = None) -> str:
    return " ".join(p for p in (first, last, suffix_) if p)
