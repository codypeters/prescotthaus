#!/usr/bin/env python3
"""Build refs.json: reference recordings by call type for the bird page.

Takes the station's species list from BirdWeather, asks xeno-canto (API v3) for
recordings of each species, and keeps a few short, clean, well-rated ones per
sound type (song, call, alarm call, flight call, other).

    XC_KEY=... python3 tools/build_refs.py --out refs.json
    XC_KEY=... python3 tools/build_refs.py --only "Spotted Towhee"   # prints, writes nothing
    python3 tools/build_refs.py --selftest                           # no network, no key

The xeno-canto key is read from the XC_KEY environment variable only. It is never
printed, logged or written to the output. API reference: https://xeno-canto.org/explore/api
Python 3 standard library only.
"""

import argparse
import datetime
import json
import math
import os
import re
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

STATION = 33206
SINCE = "2026-12-01T00:00:00-07:00"          # start of the species window (Arizona time)
STATION_LATLON = (34.54, -112.47)             # Prescott, Arizona (approximate)
BIRDWEATHER = "https://app.birdweather.com/graphql"
XC_API = "https://xeno-canto.org/api/3/recordings"
USER_AGENT = "birdstation-refs-builder/1.0 (python-urllib)"   # xeno-canto blocks requests without one

BUCKETS = ("song", "call", "alarm", "flight", "other")   # also the order of precedence
PER_BUCKET = 3
MIN_LEN, MAX_LEN = 3, 30                      # seconds
QUALITIES = ("A", "B")                        # in order of preference; nothing below B
SERVER_FILTERS = ' q:">C" len:%d-%d' % (MIN_LEN, MAX_LEN)   # A or B, 3 to 30 s; re-checked locally
PER_PAGE = 500                                # the documented maximum
MAX_PAGES = 4
DELAY = 1.0                                   # seconds between requests
TIMEOUT = 30
ATTEMPTS = 4                                  # per request, with 2 s, 4 s, 8 s between them

US = {"united states", "united states of america", "usa"}
NEAR_US = {"new mexico", "utah", "nevada", "california", "colorado"}
NEAR_MX = {"sonora", "chihuahua", "baja california", "baja california sur", "sinaloa", "durango", "coahuila"}


class LookupFailed(Exception):
    """One request could not be answered (after retries). The run may go on."""


class Fatal(Exception):
    """Nothing further can work (bad key, no species list). The run stops."""


def log(*parts):
    print(*parts, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- text helpers

def fold(text):
    """Lower case, without accents."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in text if not unicodedata.combining(c)).lower().strip()


def norm_name(name):
    """A bird's English name with case, hyphens and punctuation ironed out.

    "Woodhouse's Scrub-Jay" and "Woodhouse’s Scrub Jay" give the same result. Nothing else is
    forgiven: two names are the same bird only if their results are equal.
    """
    text = re.sub(r"['’`´]", "", fold(name))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def parse_len(value):
    """'0:12' -> 12, '4:08' -> 248, '1:02:03' -> 3723; None if unreadable."""
    try:
        seconds = 0
        for part in str(value).strip().split(":"):
            seconds = seconds * 60 + int(part)
        return seconds
    except (TypeError, ValueError):
        return None


def https_url(value):
    """The value as an https URL, or None. '//host/path' is the same address without its scheme."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("//"):
        value = "https:" + value
    return value if re.fullmatch(r"https://[^\s\"'<>]+", value) else None


def licence_label(url):
    """'https://creativecommons.org/licenses/by-nc-sa/4.0/' -> 'CC BY-NC-SA 4.0'; None if not Creative Commons."""
    m = re.match(r"^(?:https?:)?//(?:www\.)?creativecommons\.org/(licenses|publicdomain)/([a-z-]+)/(\d+(?:\.\d+)*)",
                 str(url or "").strip().lower())
    if not m:
        return None
    kind, code, version = m.groups()
    if kind == "licenses" and re.fullmatch(r"by(-nc)?(-nd|-sa)?", code):
        return "CC %s %s" % (code.upper(), version)
    if kind == "publicdomain" and code == "zero":
        return "CC0 %s" % version
    return None


def redact(text, secret):
    """The text with the key (plain or URL-encoded) blanked out."""
    text = str(text)
    for form in {secret, urllib.parse.quote(secret or "", safe=""), urllib.parse.quote_plus(secret or "")}:
        if form:
            text = text.replace(form, "***")
    return text


# ------------------------------------------------- sorting recordings into buckets

def bucket_of(sound_type):
    """Which bucket a xeno-canto 'type' string ('alarm call, call') belongs in; None if it has no type.

    A recording with several types goes in the first bucket, in BUCKETS order, that one of them fits.
    """
    tokens = [t for t in (fold(t) for t in str(sound_type or "").split(",")) if t and t not in ("?", "uncertain")]
    if not tokens:
        return None
    fits = {
        "song": lambda t: t == "song" or t.endswith(" song"),          # dawn song, flight song, ...
        "call": lambda t: t == "call",
        "alarm": lambda t: t == "alarm call",
        "flight": lambda t: t in ("flight call", "nocturnal flight call"),
        "other": lambda t: True,                                         # drumming, begging call, subsong, ...
    }
    for bucket in BUCKETS:
        if any(fits[bucket](t) for t in tokens):
            return bucket


def has_background(rec):
    also = rec.get("also")
    if isinstance(also, str):
        also = [also]
    return any(str(s).strip() for s in (also or []))


def region_tier(rec):
    """0 Arizona, 1 a neighbouring US state or northern Mexico, 2 anywhere else."""
    country = fold(rec.get("cnt"))
    parts = [fold(p) for p in str(rec.get("loc") or "").split(",")]   # 'Mount Ord, Maricopa County, Arizona'
    if country in US:
        if "arizona" in parts or parts[-1] == "az":
            return 0
        if any(p in NEAR_US for p in parts):
            return 1
        try:   # no state in the place name: within 180 km of Prescott is always inside Arizona
            lat, lon = math.radians(float(rec["lat"])), math.radians(float(rec["lon"]))
            lat0, lon0 = (math.radians(v) for v in STATION_LATLON)
            a = math.sin((lat - lat0) / 2) ** 2 + math.cos(lat) * math.cos(lat0) * math.sin((lon - lon0) / 2) ** 2
            if 2 * 6371 * math.asin(math.sqrt(a)) <= 180:
                return 0
        except (KeyError, TypeError, ValueError):
            pass
    elif country == "mexico" and any(p in NEAR_MX for p in parts):
        return 1
    return 2


def to_item(rec):
    """The refs.json entry for one xeno-canto recording, or None if it must not be used."""
    number = str(rec.get("id") or "").strip()
    quality = str(rec.get("q") or "").strip().upper()
    seconds = parse_len(rec.get("length"))
    audio = https_url(rec.get("file"))            # missing for restricted species
    licence = licence_label(rec.get("lic"))
    if not number.isdigit() or quality not in QUALITIES or audio is None or licence is None:
        return None
    if seconds is None or not MIN_LEN <= seconds <= MAX_LEN:
        return None
    if fold(rec.get("status") or "identified") != "identified" or fold(rec.get("grp") or "birds") != "birds":
        return None
    sono = rec.get("sono") if isinstance(rec.get("sono"), dict) else {}
    place = ", ".join(p for p in (str(rec.get("loc") or "").strip(), str(rec.get("cnt") or "").strip()) if p)
    return {
        "id": "XC" + number,
        "url": audio,
        "len": seconds,
        "q": quality,
        "type": ", ".join(t.strip() for t in str(rec.get("type") or "").split(",") if t.strip()),
        "rec": str(rec.get("rec") or "").strip(),
        "loc": place,
        "lic": licence,
        "page": "https://xeno-canto.org/" + number,
        "sono": next((u for u in (https_url(sono.get(k)) for k in ("med", "small", "large", "full")) if u), None),
    }


def choose(records):
    """{'song': [...], 'call': [...]} with the best few recordings per bucket; empty buckets left out."""
    ranked = {b: [] for b in BUCKETS}
    seen = set()
    for rec in records:
        bucket, item = bucket_of(rec.get("type")), to_item(rec)
        if bucket is None or item is None or item["id"] in seen:
            continue
        seen.add(item["id"])
        rank = (
            QUALITIES.index(item["q"]),                                  # A before B
            has_background(rec),                                         # nothing else singing along
            region_tier(rec),                                            # Arizona, then nearby, then anywhere
            not str(rec.get("file-name") or ".mp3").lower().endswith(".mp3"),   # small files first
            "," in item["type"],                                         # one sound type rather than a mix
            int(item["id"][2:]),                                         # steady from one run to the next
        )
        ranked[bucket].append((rank, item))
    return {b: [item for _, item in sorted(ranked[b], key=lambda pair: pair[0])[:PER_BUCKET]]
            for b in BUCKETS if ranked[b]}


# ------------------------------------------------------------ finding the right bird

def sci_query(scientific, filters=True):
    return 'sp:"%s" grp:birds' % fold(scientific).replace('"', "") + (SERVER_FILTERS if filters else "")


def en_query(english, filters=True):
    return 'en:"=%s" grp:birds' % fold(english).replace('"', "") + (SERVER_FILTERS if filters else "")


def en_variants(english):
    """The name as given, then with group-name hyphens opened up ('Scrub-Jay' -> 'Scrub Jay')."""
    return list(dict.fromkeys([english, re.sub(r"-(?=[A-Z])", " ", english)]))


def lookup_species(common, scientific, search, filters=True):
    """(types, note) for one species. `search(query)` returns xeno-canto recording objects.

    First by scientific name, keeping only recordings filed under exactly that name. If there
    are none (the two sources sometimes disagree on the scientific name), by English name,
    keeping only recordings whose English name is the same once normalised, and only if they
    all belong to one species. A near match is never accepted.
    """
    def sci_of(rec):
        return fold("%s %s" % (rec.get("gen") or "", rec.get("sp") or ""))

    mine = [r for r in search(sci_query(scientific, filters)) if sci_of(r) == fold(scientific)]
    note = ""
    if not mine:
        for name in en_variants(common):
            found = [r for r in search(en_query(name, filters)) if norm_name(r.get("en")) == norm_name(common)]
            names = sorted({sci_of(r) for r in found})
            if len(names) == 1:
                mine, note = found, "matched by English name; xeno-canto files it as %s" % names[0].capitalize()
                break
            if names:
                return {}, "English name is shared by %s: skipped" % ", ".join(names)
    return choose(mine), note


# ------------------------------------------------------------------------- network

_last_request = [0.0]
_ssl_context = [None]


def http_json(url, body=None, secret=""):
    """GET (or POST `body` as JSON) and return the parsed JSON reply. Politely: paced, with retries."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    problem = "no attempt made"
    for attempt in range(ATTEMPTS):
        time.sleep(max(0.0, _last_request[0] + DELAY - time.monotonic()) + (2 ** attempt if attempt else 0))
        _last_request[0] = time.monotonic()
        wait = 0
        try:
            request = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=TIMEOUT, context=_ssl_context[0]) as reply:
                return json.loads(reply.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read().decode("utf-8", "replace"))
                message = detail.get("message") or (detail.get("error") or {}).get("message") or ""
            except (ValueError, AttributeError):
                message = ""
            problem = redact("HTTP %s %s" % (e.code, message), secret).strip()
            if e.code in (401, 403):
                raise Fatal(problem)
            if e.code != 429 and e.code < 500:
                raise LookupFailed(problem)
            try:
                wait = min(60, int(e.headers.get("Retry-After") or 0))
            except ValueError:
                pass
        except urllib.error.URLError as e:
            bundle = "/etc/ssl/cert.pem"   # some macOS Pythons ship without a certificate bundle
            if isinstance(e.reason, ssl.SSLCertVerificationError) and _ssl_context[0] is None and os.path.exists(bundle):
                _ssl_context[0] = ssl.create_default_context(cafile=bundle)
            problem = redact("network error: %s" % e.reason, secret)
        except (TimeoutError, ConnectionError, ssl.SSLError) as e:
            problem = redact("network error: %s" % e, secret)
        except ValueError:
            problem = "reply was not JSON"
        time.sleep(wait)
    raise LookupFailed(problem)


def xc_search(query, key, fetch=http_json):
    """All recordings matching the query (up to MAX_PAGES pages of PER_PAGE)."""
    records, page = [], 1
    while True:
        url = XC_API + "?" + urllib.parse.urlencode({"query": query, "key": key, "per_page": PER_PAGE, "page": page})
        reply = fetch(url, secret=key)
        if not isinstance(reply, dict) or not isinstance(reply.get("recordings"), list):
            raise LookupFailed("unexpected reply from xeno-canto")
        records += [r for r in reply["recordings"] if isinstance(r, dict)]
        try:
            pages = int(reply.get("numPages") or 1)
        except (TypeError, ValueError):
            pages = 1
        if page >= min(pages, MAX_PAGES):
            return records
        page += 1


def station_species(fetch=http_json):
    """[(id, common name, scientific name)] for everything the station has heard since SINCE."""
    arizona = datetime.timezone(datetime.timedelta(hours=-7))            # no daylight saving
    tomorrow = (datetime.datetime.now(arizona) + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    query = ('{ station(id:%d){ topSpecies(limit:300, period:{from:"%s", to:"%sT23:59:59-07:00"})'
             '{ species{ id commonName scientificName } } } }' % (STATION, SINCE, tomorrow))
    try:
        rows = fetch(BIRDWEATHER, body={"query": query})["data"]["station"]["topSpecies"]
        found = [(str(r["species"]["id"]), r["species"]["commonName"], r["species"]["scientificName"]) for r in rows]
    except LookupFailed as e:
        raise Fatal("BirdWeather could not be reached: %s" % e)
    except (KeyError, TypeError):
        raise Fatal("BirdWeather's reply was not in the expected shape")
    if not found:
        raise Fatal("BirdWeather returned no species")
    return found


# ---------------------------------------------------------------------------- main

def build(species, search, previous=None, filters=True):
    """(species section of refs.json, names whose lookup failed)."""
    previous, result, failed = previous or {}, {}, []
    for sid, common, scientific in species:
        try:
            types, note = lookup_species(common, scientific, search, filters)
        except LookupFailed as e:
            failed.append(common)
            kept = sid in previous
            if kept:
                result[sid] = previous[sid]
            log("%s: lookup failed (%s)%s" % (common, e, "; keeping the previous entry" if kept else ""))
            continue
        summary = ", ".join("%s %d" % (b, len(types[b])) for b in BUCKETS if b in types) or "nothing suitable"
        log("%s: %s%s" % (common, summary, " (%s)" % note if note else ""))
        if types:
            result[sid] = {"name": common, "sci": scientific, "types": types}
    return dict(sorted(result.items(), key=lambda kv: (len(kv[0]), kv[0]))), failed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", help="file to write (default refs.json; with --only the default is to print)")
    parser.add_argument("--only", metavar="COMMON NAME", help="build one species only, for testing")
    parser.add_argument("--no-server-filters", action="store_true",
                        help="ask xeno-canto for every recording of a species and filter here (slower)")
    parser.add_argument("--selftest", action="store_true", help="check the sorting and matching logic; no network")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()

    key = os.environ.get("XC_KEY", "").strip()
    if not key:
        log("XC_KEY is not set: nothing written.")
        return 2
    out = args.out or (None if args.only else "refs.json")
    previous = {}
    if out and os.path.exists(out):
        try:
            with open(out, encoding="utf-8") as f:
                previous = json.load(f).get("species") or {}
        except (OSError, ValueError, AttributeError):
            previous = {}
    try:
        species = station_species()
        if args.only:
            species = [s for s in species if norm_name(s[1]) == norm_name(args.only)]
            if not species:
                raise Fatal("the station has not heard a %r" % args.only)
        log("%d species to look up" % len(species))
        result, failed = build(species, lambda q: xc_search(q, key), previous, not args.no_server_filters)
    except Fatal as e:
        log("Stopped: %s. Nothing written." % redact(e, key).rstrip(". "))
        return 1
    if len(failed) * 2 > len(species):
        log("%d of %d lookups failed: nothing written." % (len(failed), len(species)))
        return 1
    if not result:
        log("No usable recording for any species: nothing written.")
        return 1
    document = {"built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source": "xeno-canto", "species": result}
    text = json.dumps(document, ensure_ascii=False, indent=1) + "\n"
    if key in text:                                   # cannot happen; checked all the same
        log("The key turned up in the output: nothing written.")
        return 1
    if not out:
        print(text, end="")
    elif result == previous:
        log("%s is already up to date (%d species): left as it is." % (out, len(result)))
    else:
        with open(out + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(out + ".tmp", out)
        log("Wrote %s: %d species, %d recordings." % (
            out, len(result), sum(len(v) for s in result.values() for v in s["types"].values())))
    return 0


# ------------------------------------------------------------------------ self-test

def selftest():
    """Runs the logic on hand-made records shaped like the documented API reply. No network."""
    global DELAY
    DELAY, checks = 0.0, [0]

    def check(label, got, want):
        checks[0] += 1
        if got != want:
            raise AssertionError("%s: got %r, wanted %r" % (label, got, want))

    def rec(number, **changes):
        base = {   # the example recording object from https://xeno-canto.org/explore/api, shortened to 0:12
            "id": str(number), "gen": "Pipilo", "sp": "maculatus", "ssp": "", "grp": "birds",
            "status": "identified", "en": "Spotted Towhee", "rec": "A. Recordist", "cnt": "United States",
            "loc": "Mount Ord, Maricopa County, Arizona", "lat": "33.9", "lon": "-111.4", "alt": "1700",
            "type": "song", "sex": "male", "stage": "adult", "method": "field recording",
            "url": "https://xeno-canto.org/%s" % number, "file": "https://xeno-canto.org/%s/download" % number,
            "file-name": "XC%s-towhee.mp3" % number,
            "sono": {"small": "https://xeno-canto.org/sounds/spectrograms/ABC/%s/grey-small.png" % number,
                     "med": "https://xeno-canto.org/sounds/spectrograms/ABC/%s/grey-medium.png" % number,
                     "large": "https://xeno-canto.org/sounds/spectrograms/ABC/%s/colour.png" % number, "full": ""},
            "osci": {"small": "", "med": "", "large": ""},
            "lic": "https://creativecommons.org/licenses/by-nc-sa/4.0/", "q": "A", "length": "0:12",
            "time": "09:30", "date": "2021-12-23", "uploaded": "2021-12-27", "also": [], "rmk": "",
            "animal-seen": "yes", "playback-used": "no", "temp": "", "regnr": "", "auto": "unknown",
            "dvc": "", "mic": "", "smp": "44100",
        }
        base.update(changes)
        return base

    # lengths, names, licences
    for text, want in (("0:12", 12), ("4:08", 248), ("1:02:03", 3723), ("", None), (None, None), ("abc", None)):
        check("parse_len %r" % (text,), parse_len(text), want)
    check("hyphen and apostrophe", norm_name("Woodhouse's Scrub-Jay"), norm_name("woodhouse’s  scrub jay"))
    check("night heron", norm_name("Black-crowned Night-Heron"), norm_name("Black-crowned Night Heron"))
    for a, b in (("Evening Grosbeak", "Black-headed Grosbeak"), ("Common Raven", "Chihuahuan Raven"),
                 ("Gray Flycatcher", "American Grey Flycatcher"), ("Canyon Towhee", "Canyon Wren"),
                 ("Western Screech-Owl", "Eastern Screech Owl"), ("Common Loon", "Common Loons")):
        check("%s is not %s" % (a, b), norm_name(a) == norm_name(b), False)
    for url, want in (("https://creativecommons.org/licenses/by-nc-sa/4.0/", "CC BY-NC-SA 4.0"),
                      ("//creativecommons.org/licenses/by-nc-nd/2.5/", "CC BY-NC-ND 2.5"),
                      ("http://creativecommons.org/licenses/by/4.0/", "CC BY 4.0"),
                      ("https://creativecommons.org/publicdomain/zero/1.0/", "CC0 1.0"),
                      ("https://example.org/all-rights-reserved", None), ("", None), (None, None)):
        check("licence %r" % (url,), licence_label(url), want)

    # buckets: first fit in the order song, call, alarm, flight, other
    for text, want in (("song", "song"), ("call, song", "song"), ("dawn song", "song"), ("subsong", "other"),
                       ("call", "call"), ("alarm call, call", "call"), ("alarm call", "alarm"),
                       ("alarm call, flight call", "alarm"), ("flight call", "flight"),
                       ("nocturnal flight call", "flight"), ("drumming", "other"), ("begging call", "other"),
                       ("begging call, call", "call"), ("Flight Call ,  drumming", "flight"),
                       ("", None), (None, None), ("?", None)):
        check("bucket %r" % (text,), bucket_of(text), want)

    # regions
    for changes, want in (({}, 0), ({"loc": "Portal, AZ"}, 0),
                          ({"loc": "Granite Basin", "lat": "34.61", "lon": "-112.55"}, 0),
                          ({"loc": "Somewhere", "lat": "40.0", "lon": "-100.0"}, 2),
                          ({"loc": "Bosque del Apache, Socorro County, New Mexico"}, 1),
                          ({"loc": "Sierra Nevada, California"}, 1),
                          ({"loc": "Austin, Texas", "lat": "30.27", "lon": "-97.74"}, 2),
                          ({"loc": "Colorado County, Texas", "lat": "", "lon": ""}, 2),
                          ({"cnt": "Mexico", "loc": "Yécora, Sonora"}, 1), ({"cnt": "Mexico", "loc": "Oaxaca"}, 2),
                          ({"cnt": "Spain", "loc": "Arizona, Galicia"}, 2), ({"loc": None, "lat": None, "lon": None}, 2)):
        check("region %r" % (changes,), region_tier(rec(1, **changes)), want)

    # one recording -> one entry, in the promised shape
    check("entry", to_item(rec(123, type="alarm call,  call", also=[""])), {
        "id": "XC123", "url": "https://xeno-canto.org/123/download", "len": 12, "q": "A",
        "type": "alarm call, call", "rec": "A. Recordist", "loc": "Mount Ord, Maricopa County, Arizona, United States",
        "lic": "CC BY-NC-SA 4.0", "page": "https://xeno-canto.org/123",
        "sono": "https://xeno-canto.org/sounds/spectrograms/ABC/123/grey-medium.png"})
    check("scheme-less urls", to_item(rec(5, file="//xeno-canto.org/5/download", sono={"med": "//x.org/a.png"}))["url"],
          "https://xeno-canto.org/5/download")
    check("no sonogram", to_item(rec(5, sono={"small": "", "med": "", "large": "", "full": ""}))["sono"], None)
    check("http sonogram dropped", to_item(rec(5, sono={"med": "http://x.org/a.png"}))["sono"], None)
    for label, changes in (("quality C", {"q": "C"}), ("unrated", {"q": ""}), ("too short", {"length": "0:02"}),
                           ("too long", {"length": "0:31"}), ("minutes long", {"length": "4:08"}),
                           ("not CC", {"lic": "https://example.org/licence"}), ("http audio", {"file": "http://x.org/a.mp3"}),
                           ("restricted species", {"file": None, "file-name": None, "loc": None,
                                                   "_meta": {"redacted_fields": {"file": "restricted_species"}}}),
                           ("questioned", {"status": "questioned"}), ("not a bird", {"grp": "bats"}),
                           ("bad id", {"id": "x"})):
        check("refused: " + label, to_item(rec(7, **changes)), None)
    check("3 s is allowed", to_item(rec(7, length="0:03"))["len"], 3)
    check("30 s is allowed", to_item(rec(7, length="0:30"))["len"], 30)

    # choosing: A before B, then no background, then Arizona > nearby > anywhere; at most three; no empty buckets
    pool = [
        rec(10, q="B"),                                                      # Arizona, clean, but B
        rec(11, cnt="Spain", loc="Ames, Galicia"),                           # A, clean, far
        rec(12, loc="Silver City, Grant County, New Mexico"),                # A, clean, near
        rec(13),                                                             # A, clean, Arizona  <- best
        rec(14, also=["Corvus corax"]),                                      # A, Arizona, background
        rec(15, q="C"), rec(16, length="2:00"), rec(13),                     # unusable, unusable, duplicate
        rec(20, type="call", q="B"), rec(21, type="alarm call, call", q="A"),
        rec(30, type="drumming"), rec(31, type=""),
    ]
    picked = choose(pool)
    check("song order", [i["id"] for i in picked["song"]], ["XC13", "XC12", "XC11"])
    check("call order", [i["id"] for i in picked["call"]], ["XC21", "XC20"])
    check("other", [i["id"] for i in picked["other"]], ["XC30"])
    check("empty buckets left out", sorted(picked), ["call", "other", "song"])
    check("background beats B", [i["id"] for i in choose([rec(10, q="B"), rec(14, also=["Corvus corax"])])["song"]],
          ["XC14", "XC10"])
    check("mp3 before wav, pure before mixed", [i["id"] for i in choose(
        [rec(1, **{"file-name": "a.wav"}), rec(2, type="call, song"), rec(3)])["song"]], ["XC3", "XC2", "XC1"])

    # the right bird: scientific name first, English name as the fallback, never a near match
    check("sci query", sci_query("Pipilo maculatus"), 'sp:"pipilo maculatus" grp:birds q:">C" len:3-30')
    check("en query", en_query("Cooper's Hawk"), 'en:"=cooper\'s hawk" grp:birds q:">C" len:3-30')
    check("en query, unfiltered", en_query("Gadwall", False), 'en:"=gadwall" grp:birds')
    check("variants", en_variants("Black-crowned Night-Heron"), ["Black-crowned Night-Heron", "Black-crowned Night Heron"])
    check("variants, plain", en_variants("Evening Grosbeak"), ["Evening Grosbeak"])
    grosbeak = dict(gen="Hesperiphona", sp="vespertina", en="Evening Grosbeak")
    canned = {
        sci_query("Pipilo maculatus"): [rec(40), rec(41, gen="Pipilo", sp="maculatusoides", en="Spotted Towhee")],
        sci_query("Corvus corax"): [rec(42, gen="Corvus", sp="corax", en="Northern Raven", type="call")],
        en_query("Evening Grosbeak"): [rec(50, type="call", **grosbeak),
                                       rec(51, gen="Pheucticus", sp="melanocephalus", en="Black-headed Grosbeak")],
        en_query("Northern Pygmy Owl"): [rec(60, gen="Glaucidium", sp="californicum", en="Northern Pygmy Owl")],
        en_query("Canyon Towhee"): [rec(70, gen="Pipilo", sp="fuscus", en="Canyon Towhee"),
                                    rec(71, gen="Melozone", sp="fusca", en="Canyon Towhee")],
        en_query("Hermit Thrush"): [rec(80, gen="Catharus", sp="ustulatus", en="Hermit-like Thrush")],
    }
    asked = []

    def search(query):
        asked.append(query)
        return canned.get(query, [])

    types, note = lookup_species("Spotted Towhee", "Pipilo maculatus", search)
    check("sci match, look-alike name refused", ([i["id"] for i in types["song"]], note), (["XC40"], ""))
    check("no fallback needed", asked, [sci_query("Pipilo maculatus")])
    types, note = lookup_species("Common Raven", "Corvus corax", search)
    check("same scientific name, other English name", [i["id"] for i in types["call"]], ["XC42"])
    types, note = lookup_species("Evening Grosbeak", "Coccothraustes vespertinus", search)
    check("fallback by English name", ([i["id"] for i in types["call"]], sorted(types)), (["XC50"], ["call"]))
    check("fallback is noted", "Hesperiphona vespertina" in note, True)
    del asked[:]
    types, note = lookup_species("Northern Pygmy-Owl", "Glaucidium gnomax", search)
    check("hyphen variant tried", ([i["id"] for i in types["song"]], asked), (["XC60"], [
        sci_query("Glaucidium gnomax"), en_query("Northern Pygmy-Owl"), en_query("Northern Pygmy Owl")]))
    check("ambiguous English name skipped", lookup_species("Canyon Towhee", "Melozone fuscax", search)[0], {})
    check("near match refused", lookup_species("Hermit Thrush", "Catharus guttatusx", search)[0], {})
    check("unknown bird", lookup_species("Dodo", "Raphus cucullatus", search), ({}, ""))

    # a whole build: failed lookups keep their previous entry; species in a steady order; https only
    def flaky(query):
        if "corvus" in query:
            raise LookupFailed("HTTP 503")
        return search(query)

    species = [("727", "Spotted Towhee", "Pipilo maculatus"), ("75", "Common Raven", "Corvus corax"),
               ("251", "Evening Grosbeak", "Coccothraustes vespertinus"), ("9", "Dodo", "Raphus cucullatus")]
    old = {"75": {"name": "Common Raven", "sci": "Corvus corax", "types": {"call": []}}}
    result, failed = build(species, flaky, old)
    check("failures", failed, ["Common Raven"])
    check("order, empty species left out, old entry kept", list(result), ["75", "251", "727"])
    check("old entry untouched", result["75"], old["75"])
    check("entry shape", sorted(result["251"]), ["name", "sci", "types"])
    text = json.dumps({"built": "x", "source": "xeno-canto", "species": result})
    check("https only", re.findall(r'"http://[^"]*"', text), [])
    check("second build is identical", build(species, flaky, old)[0], result)

    # paging and the key
    key, urls = "s3cr3t+key/1", []

    def fetch(url, secret=""):
        urls.append(url)
        page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["page"][0])
        return {"numRecordings": "3", "numSpecies": "1", "page": page, "numPages": 2, "recordings": [rec(90 + page)]}

    check("two pages", [r["id"] for r in xc_search(sci_query("Pipilo maculatus"), key, fetch)], ["91", "92"])
    sent = urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query)
    check("endpoint", urls[0].split("?")[0], "https://xeno-canto.org/api/3/recordings")
    check("parameters", sent, {"query": ['sp:"pipilo maculatus" grp:birds q:">C" len:3-30'], "key": [key],
                               "per_page": ["500"], "page": ["1"]})
    check("key blanked in messages", redact("failed: " + urls[0] + " " + key, key).count("***"), 2)
    check("key gone from messages", key in redact(urls[0], key) or "s3cr3t" in redact(urls[0], key), False)
    try:
        xc_search("x", key, lambda url, secret="": {"error": "client_error", "message": "nope"})
        check("error reply raises", False, True)
    except LookupFailed:
        check("error reply raises", True, True)

    print("selftest: all %d checks passed" % checks[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
