#!/usr/bin/env python3
"""The kit's own engine: the Google Maps scraper's HTTP API and web UI, on this machine only.

    python3 engine/serve.py               # port from SCRAPER_PORT (environment, then .env), default 8080
    python3 engine/serve.py --port 8190

Normally started by `python3 scripts/engine.py start`, or by `docker compose up -d` (the Dockerfile). It speaks the API of the engine the kit used
before (POST/GET/DELETE /api/v1/jobs, /api/v1/jobs/{id}/download, the same job body and "Status"
values), so scripts/scrape.py, the skill and the slash commands work unchanged; jobs also carry Error
and Progress, resume after a restart, and download as CSV or JSON. It listens on
127.0.0.1 (and ::1) only, or on 0.0.0.0 inside the Docker image, where Docker publishes the port on
the host's 127.0.0.1 only. Either way it refuses a foreign Host (DNS rebinding, 421) or Origin (cross-site
posts, 403); with SCRAPER_API_KEY set it also wants that X-API-Key (401). No telemetry: it talks to
Google Maps, for email or socials jobs to the businesses' own websites, and for verify_emails jobs
to Google's public DNS (dns.google), nothing else.
Standard library only.
"""
import argparse, csv, gzip, hmac, html, io, json, os, re, secrets, signal, socket, socketserver, sqlite3, sys, threading, unicodedata, zlib
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser, jobs, outreach  # noqa: E402

for _stream in (sys.stdout, sys.stderr):  # ✓ and accented names on a Windows cp1252 console
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

VERSION = "2.5.2"
MARK = f"gmskit-engine/{VERSION}"  # X-Engine header: tells scripts/engine.py this engine from others
REPO = "https://github.com/Mahanaicoach/google-maps-scraper-kit"
# The web UI's sponsor box: the browser reads this static file from GitHub (cached a day, no
# tracking), so the sponsors it lists change without anyone updating their copy of the kit.
SPONSORS = "https://raw.githubusercontent.com/Mahanaicoach/google-maps-scraper-kit/master/assets/sponsors/sponsors.json"
# The web UI's update notice: the browser asks GitHub for the kit's latest release once a day (a
# public JSON endpoint, nothing about the user in the request) and shows a line when it is newer
# than this copy. Nothing updates itself: the line says to run scripts/update.sh.
RELEASES = "https://api.github.com/repos/Mahanaicoach/google-maps-scraper-kit/releases/latest"
# The web UI's What and Where boxes offer only these, so nobody searches for a business type or a
# place that does not exist: presets/business-types.json (hand-picked; add a niche there) and
# presets/cities.tsv.gz (GeoNames cities1000, CC BY 4.0: name, region, country code, lat, lon, biggest first).
# What also offers Google Business Profile's category names (4,053, US English) from
# lobstrio/google-business-categories, pinned to one commit. The browser loads that list from GitHub,
# like the sponsor box; the kit ships no copy, because that repository has no licence file.
CATEGORIES = ("https://raw.githubusercontent.com/lobstrio/google-business-categories/"
              "4ee1c4788d07c812a32986177c2a51c28957062f/data/google-business-categories.txt")
PRESETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")


def load_types(folder=None):
    """The What list; [] with one warning when the file is missing or broken, so the API and the scripts
    still work (only the web UI's What box is empty)."""
    try:
        with open(os.path.join(folder or PRESETS, "business-types.json"), encoding="utf-8") as f:
            types = json.load(f)
        if not isinstance(types, list) or not all(isinstance(t, str) for t in types):
            raise ValueError("not a list of names")
        return types
    except (OSError, ValueError) as e:
        print(f"presets/business-types.json unusable ({e.__class__.__name__}): the What box will be empty", file=sys.stderr)
        return []


def load_sectors(folder=None):
    """Optional sector grouping for the What box; {} when missing or broken."""
    try:
        with open(os.path.join(folder or PRESETS, "business-sectors.json"), encoding="utf-8") as f:
            sectors = json.load(f)
        if not isinstance(sectors, dict) or not all(
            isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) for x in v)
            for k, v in sectors.items()
        ):
            raise ValueError("not a sector map")
        return sectors
    except (OSError, ValueError):
        return {}


TYPES = load_types()
TYPES_JS = json.dumps(TYPES).replace("</", "<\\/")  # the What list, inlined in the page script
SECTORS = load_sectors()
SECTORS_JS = json.dumps(SECTORS).replace("</", "<\\/")
_cities, _cities_lock = None, threading.Lock()
ENV_KEYS = ("SCRAPER_PORT", "SCRAPER_API_KEY", "SCRAPER_HEADLESS")
MAX_BODY = 1 << 20
MAX_MEDIA_BODY = 20 << 20
LOCAL = r"(localhost|127\.0\.0\.1|\[::1\])"
HOST_OK = re.compile(rf"^{LOCAL}(:\d{{1,5}})?$", re.I)
ORIGIN_OK = re.compile(rf"^https?://{LOCAL}(:\d{{1,5}})?$", re.I)
JOB_PATH = re.compile(r"^/api/v1/jobs/([0-9a-f-]{36})(/download|/leads)?$")
JOB_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_log_lock = threading.Lock()
_REPLIED = object()  # body() answered the request itself (a bad body)


def file_name(job, jid):
    """"bakery-in-portland-or-c063a815": the job's search, then the start of its id; the web UI names
    its downloads the same way (fileName in PAGE)."""
    s = unicodedata.normalize("NFKD", (job or {}).get("Name") or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return (re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60] or "results") + "-" + jid[:8]


FOLD = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ı": "i", "ß": "ss", "æ": "ae", "œ": "oe", "þ": "th"})
FOLD_AR = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})
_ar_cities = None
_ar_cities_dir = None


def ar_cities():
    """Arabic city aliases mapped to GeoNames label + coordinates."""
    global _ar_cities, _ar_cities_dir
    with _cities_lock:
        if _ar_cities is None or _ar_cities_dir != PRESETS:
            _ar_cities_dir = PRESETS
            try:
                with open(os.path.join(PRESETS, "arabic-cities.json"), encoding="utf-8") as f:
                    raw = json.load(f)
                _ar_cities = [
                    ([fold(k).translate(FOLD_AR) for k in item.get("keywords", []) if k], item)
                    for item in raw if isinstance(item, dict) and item.get("label")
                ]
            except (OSError, ValueError):
                _ar_cities = []
    return _ar_cities


def fold(s):
    """"sao paulo sp br" for "São Paulo, SP, BR": accents dropped (also ł, ø, ı...), lower case, punctuation
    as single spaces."""
    s = "".join(c for c in unicodedata.normalize("NFKD", s.lower().translate(FOLD)) if not unicodedata.combining(c))
    return " ".join(re.sub(r"[\W_]+", " ", s).split())


def cities():
    """Every city as one "folded label<TAB>label<TAB>lat<TAB>lon<TAB>country" line, biggest first. Read on the
    first lookup, then kept (about 35 MB)."""
    global _cities
    with _cities_lock:
        if _cities is None:
            rows = []
            try:
                with gzip.open(os.path.join(PRESETS, "cities.tsv.gz"), "rt", encoding="utf-8") as f:
                    for line in f:
                        name, admin, cc, lat, lon = line.rstrip("\n").split("\t")
                        label = ", ".join([name] + ([admin] if admin and admin != name else []) + [cc])
                        rows.append("\t".join((fold(label), label, lat, lon, cc)))
            except (OSError, EOFError, ValueError, zlib.error) as e:  # missing, truncated, corrupt or odd file: what was read, once
                log(f"presets/cities.tsv.gz unusable after {len(rows)} cities ({e.__class__.__name__})")
            _cities = rows
    return _cities


def find_cities(q, limit=20):
    """The biggest cities whose "name, region, country" starts with q (plus Arabic city aliases);
    with no q, the biggest in the US."""
    raw, q, out = q.strip(), fold(q), []
    if raw and not q:  # punctuation only: nothing can start with it
        return out
    seen = set()
    if q:
        qa = q.translate(FOLD_AR)
        starts, contains = [], []
        for keys, item in ar_cities():
            if any(k.startswith(qa) for k in keys):
                starts.append(item)
            elif any(qa in k for k in keys):
                contains.append(item)
        for item in starts + contains:
            if item["label"] in seen:
                continue
            seen.add(item["label"])
            out.append({
                "display": f"{item['ar']} ({item['label']})",
                "label": item["label"],
                "lat": item["lat"],
                "lon": item["lon"],
                "country": item["country"],
            })
            if len(out) == limit:
                return out
    for row in cities():  # ponytail: a linear scan, about 30 ms; a prefix index if lookups ever lag
        if row.startswith(q) if q else row.endswith("\tUS"):
            _, label, lat, lon, cc = row.split("\t")
            if label in seen:
                continue
            seen.add(label)
            out.append({"label": label, "lat": lat, "lon": lon, "country": cc})
            if len(out) == limit:
                break
    return out


def log(msg):
    """One line on stderr with a UTC timestamp and its offset. Counts only, never scraped values.
    A log that cannot be written (full disk, closed stderr) is dropped, never raised."""
    with _log_lock:
        try:
            print(f"{jobs.utc_now()} {msg}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass


def env_value(v):
    """A .env value: quotes stripped, a trailing " # comment" dropped unless it sits inside the quotes
    (then docker compose keeps it too). Same rule as scripts/scrape.py."""
    v = v.strip()
    if v[:1] in ("\"", "'") and v[0] in v[1:]:
        return v[1:v.index(v[0], 1)]
    return v.split(" #", 1)[0].strip()


def read_env():
    """SCRAPER_PORT, SCRAPER_API_KEY and SCRAPER_HEADLESS: the environment wins, then the kit's .env (last line wins,
    as in docker compose and scripts/scrape.py)."""
    found = {}
    try:
        with open(os.path.join(browser.KIT, ".env"), encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                k, sep, v = line.strip().removeprefix("export ").partition("=")
                if sep and k.strip() in ENV_KEYS:
                    found[k.strip()] = env_value(v)
    except OSError:
        pass
    return {k: os.environ.get(k, found.get(k, "")) for k in ENV_KEYS}


JOB_PROPS = {
    "name": {"type": "string", "description": "any label"},
    "keywords": {"type": "array", "items": {"type": "string"}, "description": "searches, run one after another"},
    "lang": {"type": "string", "description": "2-letter interface language, e.g. en (category names, hours text)"},
    "country": {"type": "string", "description": "2-letter country Google ranks and formats results for, e.g. us "
                                                 "(default: the country of this machine's IP)"},
    "lat": {"type": "string", "description": "the map's centre, e.g. \"30.2672\"; send lat and lon both, or neither "
                                             "(then Google places the search by the keyword, e.g. \"cafes in Austin TX\")"},
    "lon": {"type": "string", "description": "e.g. \"-97.7431\""},
    "max_time": {"type": "integer", "description": "seconds"},
    "depth": {"type": "integer", "description": "result batches per keyword, about 20 places each (default 1)"},
    "zoom": {"type": "integer", "description": "map zoom 1-21 (default 15)"},
    "email": {"type": "boolean", "description": "visit each website's homepage for emails"},
    "verify_emails": {"type": "boolean", "description": "with email: check each address's domain over DNS (dns.google), "
                                                       "drop domains that do not exist, add email_host"},
    "browser_sites": {"type": "boolean", "description": "optional Playwright retry when HTTP finds no email or social links; adds website_fetch_status"},
    "socials": {"type": "boolean", "description": "visit each website's homepage for Instagram, Facebook, LinkedIn, "
                                                 "TikTok, YouTube and X links"},
    "tech": {"type": "boolean", "description": "detect ad pixels (Meta, Google Ads, TikTok), analytics, CMS, mobile support and score leads 0-100"},
    "reviews_max": {"type": "integer", "description": "0-5 reviews per place from its panel, one page load per place (headless supported)"},
    "proxies": {"type": "array", "items": {"type": "string"},
                "description": "http(s)://[user:pass@]host:port or socks5://host:port; one per keyword in turn, "
                               "and the next one when Google refuses a keyword"},
    "radius": {"type": "integer", "description": "accepted, not used"},
    "fast_mode": {"type": "boolean", "description": "accepted, not used"},
}
OPENAPI = {
    "openapi": "3.0.3",
    "info": {"title": "Google Maps Scraper Kit engine", "version": VERSION,
             "description": "Local only. Create a job, poll its Status until ok or failed (Progress says how far "
                            "it is), download the CSV or JSON. A job the engine was stopped in the middle of "
                            f"resumes from its last finished keyword on the next start. Source and docs: {REPO}"},
    "paths": {
        "/api/v1/jobs": {
            "get": {"summary": "List jobs, newest first (null when there are none)"},
            "post": {"summary": "Create a job; returns 201 {\"id\": \"<uuid>\"}, or 422 {\"code\", \"message\"}",
                     "requestBody": {"content": {"application/json": {"schema": {
                         "type": "object", "required": ["name", "keywords", "lang", "max_time"],
                         "properties": JOB_PROPS}}}}}},
        "/api/v1/jobs/{id}": {
            "get": {"summary": "One job: ID, Name, Date, Status (pending, working, ok, failed), Data (proxy "
                               "passwords masked), Error, Progress (keywords_done, keywords_total, places, percent, "
                               "stage: queued, search, reviews, websites or done)"},
            "delete": {"summary": "Delete a job and its results (stops it if it is running)"}},
        "/api/v1/jobs/{id}/download": {"get": {"summary": "The job's CSV, the rows so far while it works; "
                                                          "?format=leads for the 8 lead fields and socials with junk "
                                                          "emails dropped, as scripts/scrape.py writes them; "
                                                          "?format=json for a JSON array of the same rows"}},
        "/api/v1/cities": {"get": {"summary": "Up to 20 cities for the web UI's Where box, each {label, lat, lon, "
                                              "country}: ?q=aus gives the biggest whose \"name, region, country\" "
                                              "starts with it, no q the biggest US cities (GeoNames, CC BY 4.0)"}},
        "/api/openapi.json": {"get": {"summary": "This description as OpenAPI JSON (the page at /api/docs shows it)"}},
    },
}


def docs_page(nonce):
    """/api/docs: OPENAPI as a plain HTML page (no scripts, nothing loaded from elsewhere)."""
    e = html.escape
    out = [f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
           "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"><title>Engine API</title>"
           f"<style nonce=\"{nonce}\">:root {{ color-scheme: light dark; }} body {{ margin: 0 auto; max-width: 960px; "
           "padding: 16px; font: 15px/1.45 system-ui, -apple-system, Segoe UI, sans-serif; }} code {{ font-size: .95em; }} "
           "table {{ width: 100%; border-collapse: collapse; }} th, td {{ text-align: left; vertical-align: top; "
           "padding: 4px 6px; border-bottom: 1px solid #8884; }} .m {{ font-weight: 600; }}</style></head><body>",
           f"<h1>{e(OPENAPI['info']['title'])} {e(VERSION)}</h1><p>{e(OPENAPI['info']['description'])}</p>",
           "<p><a href=\"/\">Web UI</a> · <a href=\"/api/openapi.json\">OpenAPI JSON</a> · "
           "With SCRAPER_API_KEY set, send it as an <code>X-API-Key</code> header.</p>"]
    for path, ops in OPENAPI["paths"].items():
        for method, op in ops.items():
            out.append(f"<h2><span class=\"m\">{e(method.upper())}</span> <code>{e(path)}</code></h2><p>{e(op['summary'])}</p>")
            schema = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
            if schema:
                out.append("<table><tr><th>Field</th><th>Type</th><th>Required</th><th>Meaning</th></tr>")
                for name, prop in schema["properties"].items():
                    out.append(f"<tr><td><code>{e(name)}</code></td><td>{e(prop['type'])}</td>"
                               f"<td>{'yes' if name in schema['required'] else ''}</td>"
                               f"<td>{e(prop.get('description', ''))}</td></tr>")
                out.append("</table>")
    out.append("</body></html>")
    return "".join(out)


PAGE = """<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>أداة استخراج خرائط جوجل | Google Maps Scraper Kit</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 24 24%27%3E%3Cpath fill=%27%2310b981%27 d=%27M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z%27/%3E%3C/svg%3E">
<style nonce="{nonce}">
:root {{
  color-scheme: light dark;
  --paper: #f4f7f5;
  --sheet: #ffffff;
  --sheet-2: #eef3f0;
  --ink: #0f1714;
  --soft: #526059;
  --muted: #76857e;
  --rule: rgba(15, 23, 20, .10);
  --rule-strong: rgba(15, 23, 20, .18);
  --go: #059669;
  --go-2: #10b981;
  --go-ink: #ffffff;
  --ring: rgba(5, 150, 105, .32);
  --bad: #dc2626;
  --tag: #d97706;
  --alt: #2563eb;
  --star: #eab308;
  --heart: #ec4899;
  --glow: radial-gradient(ellipse 85% 42% at 50% -8%, rgba(16, 185, 129, .14), transparent 70%);
  --shadow-card: 0 1px 2px rgba(15, 23, 20, .04), 0 10px 28px -8px rgba(15, 23, 20, .07);
  --shadow-pop: 0 16px 40px -8px rgba(15, 23, 20, .18);
  --sans: "Segoe UI", Tahoma, ui-sans-serif, system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --paper: #090c0b;
    --sheet: #111614;
    --sheet-2: #171e1b;
    --ink: #eef3f0;
    --soft: #9aa8a1;
    --muted: #687770;
    --rule: rgba(238, 243, 240, .08);
    --rule-strong: rgba(238, 243, 240, .16);
    --go: #10b981;
    --go-2: #34d399;
    --go-ink: #042117;
    --ring: rgba(16, 185, 129, .38);
    --bad: #f87171;
    --tag: #fbbf24;
    --alt: #60a5fa;
    --star: #facc15;
    --heart: #f472b6;
    --glow: radial-gradient(ellipse 85% 42% at 50% -8%, rgba(16, 185, 129, .16), transparent 70%);
    --shadow-card: 0 1px 0 rgba(255, 255, 255, .04) inset, 0 14px 36px -12px rgba(0, 0, 0, .55);
    --shadow-pop: 0 20px 48px -10px rgba(0, 0, 0, .65);
  }}
}}
:root[data-theme="dark"] {{
  color-scheme: dark;
  --paper: #090c0b;
  --sheet: #111614;
  --sheet-2: #171e1b;
  --ink: #eef3f0;
  --soft: #9aa8a1;
  --muted: #687770;
  --rule: rgba(238, 243, 240, .08);
  --rule-strong: rgba(238, 243, 240, .16);
  --go: #10b981;
  --go-2: #34d399;
  --go-ink: #042117;
  --ring: rgba(16, 185, 129, .38);
  --bad: #f87171;
  --tag: #fbbf24;
  --alt: #60a5fa;
  --star: #facc15;
  --heart: #f472b6;
  --glow: radial-gradient(ellipse 85% 42% at 50% -8%, rgba(16, 185, 129, .16), transparent 70%);
  --shadow-card: 0 1px 0 rgba(255, 255, 255, .04) inset, 0 14px 36px -12px rgba(0, 0, 0, .55);
  --shadow-pop: 0 20px 48px -10px rgba(0, 0, 0, .65);
}}
:root[data-theme="light"] {{
  color-scheme: light;
}}
* {{ box-sizing: border-box; }}
html {{ -webkit-font-smoothing: antialiased; }}
body {{
  margin: 0;
  min-height: 100vh;
  background: var(--glow), var(--paper);
  background-repeat: no-repeat;
  color: var(--ink);
  font: 15px/1.6 var(--sans);
}}
main {{
  max-width: 960px;
  margin: 0 auto;
  padding: 22px 20px 72px;
  display: grid;
  gap: 20px;
}}
a {{ color: inherit; text-underline-offset: 3px; }}
a:hover {{ color: var(--go); }}
.mono {{ font-family: var(--mono); font-size: .84em; direction: ltr; unicode-bidi: isolate; }}
.soft {{ color: var(--soft); font-size: .875rem; }}
.sr {{ position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }}
[hidden] {{ display: none !important; }}

/* Header */
.top {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  padding: 6px 2px 12px;
  border-bottom: 1px solid var(--rule);
}}
.brand {{ display: flex; align-items: center; gap: 12px; min-width: 0; }}
.brand-mark {{
  flex: none;
  width: 40px;
  height: 40px;
  border-radius: 12px;
  display: grid;
  place-items: center;
  color: #fff;
  background: linear-gradient(135deg, var(--go) 0%, #0d9488 100%);
  box-shadow: 0 6px 18px -4px rgba(16, 185, 129, .45);
}}
.brand-text {{ display: grid; gap: 2px; }}
.brand-row {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
h1 {{ margin: 0; font: 700 1.28rem/1.25 var(--sans); letter-spacing: -.01em; }}
.ver-pill {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 9px;
  border-radius: 999px;
  background: var(--sheet);
  border: 1px solid var(--rule);
  color: var(--soft);
  font: 500 .75rem/1.4 var(--mono);
  direction: ltr;
}}
.live-dot {{
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--go);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--go) 22%, transparent);
}}
.brand-sub {{ margin: 0; font-size: .85rem; color: var(--soft); }}
.dev-credit {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 13px;
  border-radius: 999px;
  background: var(--sheet);
  border: 1px solid var(--rule);
  color: var(--soft);
  font-size: .84rem;
  font-weight: 500;
}}
.dev-credit b {{ color: var(--go); font-weight: 700; direction: ltr; unicode-bidi: isolate; }}
.top nav {{ display: none; }}

/* Update notice */
.update {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  padding: 11px 16px;
  border: 1px solid color-mix(in srgb, var(--go) 35%, var(--rule));
  border-radius: 12px;
  background: color-mix(in srgb, var(--go) 8%, var(--sheet));
  font-size: .88rem;
}}
.update code {{
  padding: 2px 6px;
  border-radius: 6px;
  background: var(--sheet-2);
  font: .82rem var(--mono);
  direction: ltr;
  unicode-bidi: isolate;
}}

/* Cards & Sections */
section {{ padding: 0; }}
.card {{
  background: var(--sheet);
  border: 1px solid var(--rule);
  border-radius: 18px;
  padding: 22px;
  box-shadow: var(--shadow-card);
}}
.hero-card {{
  border-color: color-mix(in srgb, var(--go) 22%, var(--rule));
}}
.sec-head {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  margin-bottom: 18px;
}}
.sec-title {{ display: grid; gap: 3px; }}
h2 {{ margin: 0; font: 700 1.15rem/1.3 var(--sans); }}
.sec-sub {{ margin: 0; color: var(--soft); font-size: .88rem; }}

/* Search inputs */
form {{ display: grid; gap: 16px; }}
.ww {{ display: grid; gap: 14px; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); }}
.pick {{ display: grid; gap: 7px; align-content: start; min-width: 0; }}
.pick > label {{ font-size: .88rem; font-weight: 600; color: var(--soft); }}
.box {{ position: relative; min-width: 0; }}
.search {{
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 48px;
  padding: 6px 14px;
  background: var(--sheet-2);
  border: 1.5px solid var(--rule-strong);
  border-radius: 12px;
  overflow: hidden;
  transition: border-color .15s, background-color .15s, box-shadow .15s;
}}
.search:hover {{ border-color: color-mix(in srgb, var(--go) 45%, var(--rule-strong)); }}
.search:focus-within {{
  background: var(--sheet);
  border-color: var(--go);
  box-shadow: 0 0 0 4px var(--ring);
}}
.search svg {{ flex: none; color: var(--go); }}
.search svg.sel-chev {{ color: var(--soft); margin-inline-start: auto; pointer-events: none; transition: color .15s, transform .15s; }}
.search:hover svg.sel-chev, .search:focus-within svg.sel-chev {{ color: var(--go); }}
.search input, .search select {{
  flex: 1;
  min-width: 0;
  min-height: 34px;
  padding: 0;
  border: 0;
  outline: 0;
  background: transparent;
  font: inherit;
  font-size: .96rem;
  color: var(--ink);
  direction: auto;
}}
.search select {{
  appearance: none;
  -webkit-appearance: none;
  width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;
}}
.search select option {{ background: var(--sheet); color: var(--ink); }}
.search input:focus, .search select:focus {{ border: 0; outline: 0; box-shadow: none; background: transparent; }}
.search input::placeholder {{ color: var(--muted); }}
.opts {{
  position: absolute;
  z-index: 20;
  left: 0;
  right: 0;
  top: calc(100% + 6px);
  max-height: 280px;
  overflow-y: auto;
  margin: 0;
  padding: 6px;
  list-style: none;
  background: var(--sheet);
  border: 1px solid var(--rule-strong);
  border-radius: 12px;
  box-shadow: var(--shadow-pop);
  text-align: start;
}}
#where-opts {{ direction: auto; text-align: start; }}
.opts li {{
  padding: 9px 12px;
  border-radius: 8px;
  cursor: pointer;
  font-size: .92rem;
  transition: background-color .1s;
}}
.opts li:hover, .opts li[aria-selected=true] {{
  background: color-mix(in srgb, var(--go) 15%, var(--sheet));
  color: var(--ink);
}}
.tags {{ display: flex; flex-wrap: wrap; gap: 7px; margin-top: 2px; }}
.tags:empty {{ display: none; }}
.tag {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 32px;
  padding: 4px 12px;
  border: 1px solid color-mix(in srgb, var(--go) 55%, transparent);
  border-radius: 999px;
  background: color-mix(in srgb, var(--go) 12%, var(--sheet));
  color: var(--ink);
  font-size: .84rem;
  font-weight: 600;
  cursor: pointer;
  direction: auto;
  transition: background-color .15s, border-color .15s, transform .12s;
}}
.tag:hover {{
  background: color-mix(in srgb, var(--bad) 14%, var(--sheet));
  border-color: color-mix(in srgb, var(--bad) 55%, transparent);
  transform: translateY(-1px);
}}
.hint {{ margin: -4px 0 0; font-size: .84rem; color: var(--soft); }}

/* Generic inputs */
label {{ display: grid; gap: 6px; font-size: .88rem; font-weight: 600; color: var(--ink); }}
input {{
  font: inherit;
  font-weight: 400;
  min-height: 42px;
  width: 100%;
  padding: 8px 12px;
  color: var(--ink);
  background: var(--sheet-2);
  border: 1px solid var(--rule-strong);
  border-radius: 10px;
  transition: border-color .15s, box-shadow .15s, background-color .15s;
}}
input:hover {{ border-color: var(--soft); }}
input:focus {{ outline: none; background: var(--sheet); border-color: var(--go); box-shadow: 0 0 0 3px var(--ring); }}
input[type=number], #lang, #country, #key {{ font-family: var(--mono); font-size: .92rem; direction: ltr; text-align: left; }}
textarea {{ font: inherit; }}

/* Collect toggles */
.collect {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  margin: 0;
  padding: 12px 14px;
  border: 1px solid var(--rule);
  border-radius: 12px;
  background: var(--sheet-2);
}}
.collect legend {{
  float: inline-start;
  margin-inline-end: 4px;
  padding-inline-end: 6px;
  font-size: .84rem;
  font-weight: 700;
  color: var(--soft);
}}
.collect-choice {{ display: flex; align-items: center; gap: 6px; }}
.chip {{
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 38px;
  padding: 6px 13px;
  font-size: .88rem;
  font-weight: 500;
  border: 1px solid var(--rule-strong);
  border-radius: 999px;
  background: var(--sheet);
  cursor: pointer;
  transition: border-color .15s, background-color .15s, box-shadow .15s;
}}
.chip:hover {{ border-color: var(--soft); }}
.chip:has(input:checked) {{
  border-color: var(--go);
  background: color-mix(in srgb, var(--go) 12%, var(--sheet));
  box-shadow: 0 0 0 1px color-mix(in srgb, var(--go) 28%, transparent);
}}
.chip input {{ width: 16px; height: 16px; min-height: 0; margin: 0; accent-color: var(--go); cursor: pointer; box-shadow: none; }}
.chip svg {{ color: var(--go); flex: none; }}
button.info-button {{
  width: 30px;
  min-height: 30px;
  padding: 0;
  border-radius: 50%;
  font-size: .82rem;
  font-weight: 700;
  color: var(--soft);
  background: var(--sheet);
  border: 1px solid var(--rule-strong);
}}
button.info-button:hover {{ color: var(--ink); border-color: var(--go); }}
.info-note[popover] {{
  width: min(360px, calc(100vw - 40px));
  padding: 18px 20px;
  border: 1px solid var(--rule-strong);
  border-radius: 14px;
  background: var(--sheet);
  color: var(--ink);
  line-height: 1.6;
  box-shadow: var(--shadow-pop);
}}
.info-note p {{ margin: 8px 0 0; font-size: .9rem; color: var(--soft); }}

/* Accordion sections */
.accordions {{ display: grid; gap: 8px; }}
details {{
  border: 1px solid var(--rule);
  border-radius: 12px;
  background: color-mix(in srgb, var(--sheet-2) 60%, var(--sheet));
  overflow: hidden;
  transition: border-color .15s;
}}
details[open] {{ border-color: var(--rule-strong); background: var(--sheet); }}
summary {{
  list-style: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 46px;
  padding: 0 16px;
  font-size: .92rem;
  font-weight: 600;
  cursor: pointer;
  user-select: none;
}}
summary::-webkit-details-marker {{ display: none; }}
summary .chev {{
  flex: none;
  color: var(--soft);
  transition: transform .18s ease, color .15s;
}}
details[open] summary .chev {{ transform: rotate(180deg); color: var(--go); }}
summary:hover {{ color: var(--go); }}
.body {{
  display: grid;
  gap: 14px;
  align-items: start;
  grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
  padding: 4px 16px 16px;
  border-top: 1px solid var(--rule);
}}
.body .soft {{ font-weight: 400; font-size: .82rem; }}
.wide {{ grid-column: 1 / -1; }}
.body .chip {{ border-radius: 10px; font-weight: 500; }}
.body textarea {{
  min-height: 84px;
  padding: 10px 12px;
  color: var(--ink);
  background: var(--sheet-2);
  border: 1px solid var(--rule-strong);
  border-radius: 10px;
  font: .88rem/1.5 var(--mono);
  direction: ltr;
  text-align: left;
  resize: vertical;
}}
.body textarea:focus {{ outline: none; background: var(--sheet); border-color: var(--go); box-shadow: 0 0 0 3px var(--ring); }}

/* Buttons & CTA */
.go {{ display: flex; flex-wrap: wrap; align-items: center; gap: 12px 16px; padding-top: 4px; }}
button {{
  font: inherit;
  min-height: 36px;
  padding: 7px 13px;
  color: var(--ink);
  background: var(--sheet-2);
  border: 1px solid var(--rule-strong);
  border-radius: 9px;
  font-size: .84rem;
  font-weight: 600;
  cursor: pointer;
  transition: border-color .15s, background-color .15s, filter .15s, transform .12s;
}}
button:hover {{ border-color: var(--ink); background: var(--sheet); }}
button.primary {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 46px;
  padding: 10px 24px;
  color: var(--go-ink);
  background: linear-gradient(135deg, var(--go) 0%, var(--go-2) 100%);
  border: 0;
  border-radius: 12px;
  font-size: .95rem;
  font-weight: 700;
  box-shadow: 0 8px 22px -6px rgba(16, 185, 129, .55);
}}
button.primary:hover {{ filter: brightness(1.06); transform: translateY(-1px); }}
button.primary:active {{ transform: translateY(0); }}
button:disabled {{ opacity: .6; cursor: progress; transform: none !important; }}
:focus-visible {{ outline: 3px solid var(--ring); outline-offset: 2px; }}
#msg {{ margin: 0; min-height: 1.4em; font-size: .9rem; font-weight: 500; }}
#msg.ok {{ color: var(--go); }}
#msg.bad {{ color: var(--bad); }}

/* Jobs stats & table */
.stats {{ display: flex; flex-wrap: wrap; gap: 8px; }}
.stat-pill {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  background: var(--sheet-2);
  border: 1px solid var(--rule);
  font: 600 .8rem/1.3 var(--sans);
  color: var(--soft);
  font-variant-numeric: tabular-nums;
}}
.stat-pill b {{ color: var(--ink); font-family: var(--mono); font-weight: 700; }}
.scroll {{ overflow-x: auto; border: 1px solid var(--rule); border-radius: 12px; background: var(--sheet); }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ padding: 13px 14px; text-align: start; vertical-align: middle; border-bottom: 1px solid var(--rule); }}
tr:last-child td {{ border-bottom: 0; }}
th {{
  background: var(--sheet-2);
  color: var(--soft);
  font: 700 .78rem/1.3 var(--sans);
}}
tbody tr {{ transition: background-color .12s; }}
tbody tr:hover {{ background: color-mix(in srgb, var(--sheet-2) 65%, transparent); }}
.job-name {{ font-weight: 600; color: var(--ink); direction: auto; }}
td.when {{ font-family: var(--mono); font-size: .8rem; color: var(--soft); white-space: nowrap; font-variant-numeric: tabular-nums; direction: ltr; text-align: start; }}
.state {{
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: .8rem;
  font-weight: 700;
  background: var(--sheet-2);
  border: 1px solid var(--rule);
}}
.state::before {{ content: ""; flex: none; width: 7px; height: 7px; border-radius: 50%; background: var(--soft); }}
.state.ok {{ color: var(--go); background: color-mix(in srgb, var(--go) 12%, transparent); border-color: color-mix(in srgb, var(--go) 30%, transparent); }}
.state.ok::before {{ background: var(--go); }}
.state.failed {{ color: var(--bad); background: color-mix(in srgb, var(--bad) 12%, transparent); border-color: color-mix(in srgb, var(--bad) 30%, transparent); }}
.state.failed::before {{ background: var(--bad); }}
.state.working {{ color: var(--tag); background: color-mix(in srgb, var(--tag) 12%, transparent); border-color: color-mix(in srgb, var(--tag) 32%, transparent); }}
.state.working::before {{ background: var(--tag); animation: pulse 1.4s ease-in-out infinite; }}
@keyframes pulse {{ 0%, 100% {{ opacity: 1; transform: scale(1); }} 50% {{ opacity: .45; transform: scale(.8); }} }}
.count {{ margin-top: 5px; font-size: .8rem; color: var(--soft); font-variant-numeric: tabular-nums; }}
.prog-wrap {{ display: flex; align-items: center; gap: 8px; margin-top: 6px; max-width: 220px; }}
progress {{
  display: block;
  flex: 1;
  width: 100%;
  height: 7px;
  border: 0;
  border-radius: 999px;
  overflow: hidden;
  accent-color: var(--go);
  background: var(--sheet-2);
}}
progress::-webkit-progress-bar {{ background: var(--sheet-2); border-radius: 999px; }}
progress::-webkit-progress-value {{ background: linear-gradient(90deg, var(--go), var(--go-2)); border-radius: 999px; }}
.pct {{ font: 600 .75rem/1 var(--mono); color: var(--go); font-variant-numeric: tabular-nums; direction: ltr; }}
.note {{ margin-top: 4px; color: var(--bad); font-size: .8rem; line-height: 1.4; direction: auto; }}
.row {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.btn-dl {{
  background: color-mix(in srgb, var(--go) 12%, var(--sheet));
  border-color: color-mix(in srgb, var(--go) 42%, var(--rule));
  color: var(--go);
}}
.btn-dl:hover {{
  background: var(--go);
  border-color: var(--go);
  color: var(--go-ink);
}}
.btn-del:hover {{
  color: var(--bad);
  border-color: color-mix(in srgb, var(--bad) 55%, transparent);
  background: color-mix(in srgb, var(--bad) 10%, var(--sheet));
}}
.empty-cell {{ text-align: center; padding: 34px 16px; color: var(--soft); }}
.empty-box {{ display: grid; justify-items: center; gap: 8px; }}
.empty-box svg {{ color: var(--muted); opacity: .8; }}

/* AI Outreach panel */
.btn-ai {{
  background: color-mix(in srgb, var(--tag) 14%, var(--sheet));
  border-color: color-mix(in srgb, var(--tag) 45%, var(--rule));
  color: var(--tag);
}}
.btn-ai:hover {{
  background: var(--tag);
  border-color: var(--tag);
  color: var(--go-ink);
}}
.outreach-grid {{
  display: grid;
  gap: 12px;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  margin-bottom: 14px;
}}
.outreach-field {{ display: grid; gap: 6px; align-content: start; min-width: 0; }}
.outreach-field > label {{ font-size: .84rem; font-weight: 600; color: var(--soft); }}
.outreach-field input, .outreach-field select, .outreach-field textarea {{
  width: 100%;
  box-sizing: border-box;
  padding: 9px 12px;
  color: var(--ink);
  background: var(--sheet-2);
  border: 1.5px solid var(--rule-strong);
  border-radius: 10px;
  font: inherit;
  font-size: .9rem;
}}
.outreach-field select option {{ background: var(--sheet); color: var(--ink); }}
.outreach-field textarea {{ min-height: 76px; resize: vertical; line-height: 1.5; }}
.outreach-field input:focus, .outreach-field select:focus, .outreach-field textarea:focus {{
  outline: none;
  background: var(--sheet);
  border-color: var(--go);
  box-shadow: 0 0 0 3px var(--ring);
}}
.outreach-wide {{ grid-column: 1 / -1; }}
.filter-bar {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 14px 0 12px; align-items: center; }}
.filter-btn {{
  padding: 5px 12px;
  min-height: 32px;
  border-radius: 999px;
  font-size: .82rem;
}}
.filter-btn.active {{
  background: color-mix(in srgb, var(--go) 16%, var(--sheet));
  border-color: var(--go);
  color: var(--go);
}}
.msg-edit {{ display: grid; gap: 6px; min-width: 240px; }}
.msg-edit input, .msg-edit textarea {{
  width: 100%;
  box-sizing: border-box;
  padding: 6px 9px;
  color: var(--ink);
  background: var(--sheet-2);
  border: 1px solid var(--rule-strong);
  border-radius: 8px;
  font: inherit;
  font-size: .84rem;
}}
.msg-edit textarea {{ min-height: 68px; resize: vertical; line-height: 1.45; }}
.btn-wa {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  min-height: 34px;
  padding: 6px 11px;
  border-radius: 9px;
  font-size: .8rem;
  font-weight: 700;
  text-decoration: none;
  color: #fff;
  background: #16a34a;
  border: 1px solid #15803d;
  white-space: nowrap;
}}
.btn-wa:hover {{ filter: brightness(1.08); }}
.mini-meta {{ font-size: .78rem; color: var(--soft); margin-top: 4px; direction: auto; }}
.mini-meta.ltr-num {{ direction: ltr; unicode-bidi: isolate; text-align: start; }}
.mini-badge {{
  display: inline-block;
  margin-top: 4px;
  padding: 2px 7px;
  border-radius: 999px;
  font-size: .74rem;
  font-weight: 600;
  background: var(--sheet-2);
  border: 1px solid var(--rule);
  color: var(--soft);
}}
.mini-badge.ok {{ color: var(--go); border-color: color-mix(in srgb, var(--go) 35%, transparent); }}
.mini-badge.bad {{ color: var(--bad); border-color: color-mix(in srgb, var(--bad) 35%, transparent); }}
.send-grid {{
  display: grid;
  gap: 14px;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  margin-top: 16px;
}}
.gmail-box {{
  padding: 16px;
  border-radius: 14px;
  background: color-mix(in srgb, var(--sheet-2) 65%, var(--sheet));
  border: 1px solid var(--rule);
}}
.gmail-box h3 {{ margin: 0 0 10px; font-size: 1rem; }}
.outreach-actions {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 10px; }}
.ltr-input {{ direction: ltr; text-align: left; }}
.img-strip {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 6px; }}
.img-pill {{
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 5px 10px 5px 6px;
  border-radius: 10px;
  background: var(--sheet-2);
  border: 1px solid var(--rule-strong);
  font-size: .8rem;
}}
.img-thumb {{ width: 34px; height: 34px; object-fit: cover; border-radius: 6px; }}
.img-rm {{
  min-height: 24px;
  padding: 2px 7px;
  border-radius: 6px;
  font-size: .78rem;
  color: var(--bad);
}}

@media (max-width: 640px) {{
  main {{ padding: 14px 12px 56px; gap: 14px; }}
  .card {{ padding: 16px; border-radius: 14px; }}
  button.primary {{ width: 100%; }}
  thead {{ display: none; }}
  tr, td {{ display: block; }}
  tr {{ padding: 12px 14px; border-bottom: 1px solid var(--rule); }}
  td {{ padding: 3px 0; border: 0; }}
  td.when {{ font-size: .78rem; }}
  td .row {{ margin-top: 8px; }}
}}
@media (prefers-reduced-motion: reduce) {{ * {{ transition: none !important; animation: none !important; }} }}
</style></head><body><main>
<header class="top">
  <div class="brand">
    <div class="brand-mark" aria-hidden="true">
      <svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z"/></svg>
    </div>
    <div class="brand-text">
      <div class="brand-row">
        <h1>أداة استخراج بيانات خرائط جوجل</h1>
        <span class="ver-pill"><span class="live-dot" aria-hidden="true"></span>v{version}</span>
      </div>
      <p class="brand-sub">محرك محلي لاستخراج بيانات الأعمال والعملاء المحتملين &middot; مجاني وبدون مفتاح API</p>
    </div>
  </div>
  <div class="dev-credit">من تطوير <b>ilyas fekhar</b></div>
</header>
<div class="update" id="update" role="status" hidden><b>يتوفر إصدار جديد v<span id="up-v"></span></b> (الإصدار الحالي v{version}).
  <a id="up-link" href="{repo}/releases/latest" target="_blank" rel="noopener">عرض التغييرات</a> &middot;
  للتحديث استخدم <code>bash scripts/update.sh</code> أو <code>docker compose up -d --build</code> في Docker.</div>
<section class="card hero-card" aria-labelledby="h-new">
  <div class="sec-head">
    <div class="sec-title">
      <h2 id="h-new">بحث جديد</h2>
      <p class="sec-sub">اختر القطاع ثم نوع النشاط التجاري والمدينة المستهدفة لبدء استخراج البيانات محلياً.</p>
    </div>
  </div>
<form id="f">
  <div class="ww">
    <div class="pick"><label for="sector">القطاع (اضغط للاختيار)</label><div class="box">
      <div class="search"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
        <select id="sector" aria-label="القطاع"><option value="">اختر القطاع — الكل</option></select>
        <svg class="sel-chev" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"
          stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></div></div></div>
    <div class="pick"><label for="what">نوع النشاط التجاري (What)</label><div class="box">
      <div class="search"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>
        <input id="what" role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="what-opts"
          autocomplete="off" placeholder="مثال: أطباء أسنان، مطاعم، مقاهي..."></div>
      <ul class="opts" id="what-opts" role="listbox" aria-label="أنواع الأنشطة" hidden></ul></div>
      <div class="row tags" id="whats"></div></div>
    <div class="pick"><label for="where">المدينة / الموقع (Where)</label><div class="box">
      <div class="search"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 21s-7-6.2-7-11.5a7 7 0 0 1 14 0C19 14.8 12 21 12 21z"/>
        <circle cx="12" cy="9.5" r="2.5"/></svg>
        <input id="where" role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="where-opts"
          autocomplete="off" placeholder="مثال: الجزائر، وهران، دبي، Austin..."></div>
      <ul class="opts" id="where-opts" role="listbox" aria-label="المدن" hidden></ul></div>
      <div class="row tags" id="wheres"></div></div>
  </div>
  <p class="hint">اختر القطاع لتصفية الأنشطة (أو ابحث في جميع القطاعات)، ثم اختر من القوائم المنسدلة. يمكنك إضافة أكثر من نشاط ومدينة.</p>
  <fieldset class="collect"><legend>البيانات المطلوبة</legend>
    <label class="chip"><input type="checkbox" id="email" checked><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/></svg>البريد الإلكتروني</label>
    <div class="collect-choice">
      <label class="chip"><input type="checkbox" id="socials" checked><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="M8.6 13.5l6.8 4M15.4 6.5l-6.8 4"/></svg>حسابات التواصل</label>
      <button type="button" class="info-button" popovertarget="socials-help"
        aria-label="معلومات حول استخراج حسابات التواصل وسرعة الفحص"
        title="يبحث عن روابط التواصل الاجتماعي في مواقع الشركات. قد يبطئ الفحص قليلاً."><span aria-hidden="true">؟</span></button>
    </div>
    <div class="collect-choice">
      <label class="chip"><input type="checkbox" id="tech"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg>كشف الإعلانات والتقنيات</label>
      <button type="button" class="info-button" popovertarget="tech-help"
        aria-label="معلومات حول كشف الإعلانات والتقنيات"
        title="يفحص وجود بيكسل الإعلانات ونوع الموقع ونقاط الجاهزية (0-100)."><span aria-hidden="true">؟</span></button>
    </div>
    <div class="collect-choice">
      <label class="chip"><input type="checkbox" id="browser-sites"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/></svg>تشغيل المواقع بالمتصفح (Playwright)</label>
      <button type="button" class="info-button" popovertarget="browser-help"
        aria-label="معلومات حول معالجة المواقع بالمتصفح"
        title="يعيد محاولة فتح المواقع بالمتصفح إذا لم يجد بريداً أو حسابات تواصل. فعّله عند الحاجة فقط."><span aria-hidden="true">؟</span></button>
    </div>
    <div id="tech-help" class="info-note" popover role="note" aria-label="كشف الإعلانات والتقنيات">
      <strong>كشف الإعلانات والتقنيات (intent_score)</strong>
      <p>يفحص موقع كل شركة (من الصفحة المحملة مسبقاً دون إبطاء إضافي) لمعرفة وجود بيكسل Meta وGoogle Ads وTikTok وGoogle Analytics، ونوع المنصة (WordPress / Shopify / Wix...) والتوافق مع الجوال.</p>
      <p>يحسب لكل نشاط نقاط جاهزية من 0 إلى 100 ويرتب ملف النتائج من الأكثر إنفاقاً على الإعلانات أولاً.</p>
    </div>
    <div id="socials-help" class="info-note" popover role="note" aria-label="جمع حسابات التواصل الاجتماعي">
      <strong>حسابات التواصل الاجتماعي</strong>
      <p>يستخرج روابط Instagram وFacebook وLinkedIn وTikTok وYouTube وX من الموقع الإلكتروني لكل نشاط تجاري.</p>
      <p>قد يستغرق فحص المواقع وقتاً إضافياً مقارنة بجمع بيانات الخرائط فقط، مع إعادة استخدام الصفحات التي تم جلبها للبريد الإلكتروني.</p>
      <p>أوقف هذا الخيار إذا لم تكن بحاجة إلى حسابات التواصل.</p>
    </div>
    <div id="browser-help" class="info-note" popover role="note" aria-label="معالجة المواقع بالمتصفح">
      <strong>معالجة المواقع بالمتصفح</strong>
      <p>يعيد فتح المواقع عبر المتصفح عندما لا يعثر الفحص السريع على بريد إلكتروني أو روابط تواصل.</p>
      <p>هذا الخيار يبطئ العملية (بحد أقصى 30 ثانية للمحاولات في كل مهمة). اتركه غير مفعّل لأسرع أداء.</p>
    </div>
  </fieldset>
  <div class="accordions">
    <details><summary><span>الموقع واللغة</span><svg class="chev" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></summary><div class="body">
      <p class="wide soft">تتمركز الخريطة تلقائياً على المدينة المختارة لكل مهمة.</p>
      <label for="zoom">مستوى التكبير (Zoom)<input id="zoom" type="number" min="1" max="21" value="15"></label>
      <label for="lang">اللغة<input id="lang" value="en" maxlength="2" pattern="[A-Za-z]{{2}}"></label>
      <label for="country"><span>الدولة <span class="soft">اختياري</span></span><input id="country" maxlength="2" pattern="[A-Za-z]{{2}}" placeholder="تلقائي"></label>
    </div></details>
    <details><summary><span>خيارات متقدمة</span><svg class="chev" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></summary><div class="body">
      <label for="depth">العمق (Depth)<input id="depth" type="number" min="1" max="1000" value="5">
        <span class="soft">حوالي 20 مكاناً لكل درجة.</span></label>
      <label for="max_time">الحد الزمني (بالثواني)<input id="max_time" type="number" min="1" max="86400" value="600"></label>
      <label for="reviews">التقييمات لكل مكان<input id="reviews" type="number" min="0" max="5" value="0">
        <span class="soft">من 0 إلى 5؛ يضيف 2-4 ثوانٍ لكل مكان.</span></label>
      <label class="chip wide"><input type="checkbox" id="verify"> التحقق من نطاق البريد الإلكتروني (MX record) وحذف النطاقات غير الموجودة</label>
    </div></details>
    <details><summary><span>البروكسي (Proxies)</span><svg class="chev" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></summary><div class="body">
      <label class="wide" for="proxies">بروكسي واحد في كل سطر
        <textarea id="proxies" rows="3" autocomplete="off" placeholder="مثال: http://user:pass@proxy.example.com:8000"></textarea>
        <span class="soft">يدعم http:// و https:// مع أو بدون user:pass؛ و socks5:// بدون تسجيل دخول. يتم التناوب بينها تلقائياً وتُخفى كلمات المرور بـ ***.</span></label>
    </div></details>
  </div>
  <div class="go"><button class="primary" id="go"><svg width="17" height="17" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg><span id="go-label">بدء الاستخراج</span></button><p id="msg" role="status" aria-live="polite"></p></div>
  <label id="keybox" for="key" hidden>مفتاح API (SCRAPER_API_KEY)<input id="key" type="password" autocomplete="off"></label>
</form></section>
<section class="card" aria-labelledby="h-jobs">
  <div class="sec-head">
    <div class="sec-title">
      <h2 id="h-jobs">المهام</h2>
      <p class="sec-sub">متابعة مباشرة للمهام وتصدير النتائج بصيغة CSV و JSON.</p>
    </div>
    <div class="stats" id="stats" aria-live="polite">
      <span class="stat-pill"><b id="stat-total">0</b> مهام</span>
      <span class="stat-pill"><b id="stat-active">0</b> نشطة</span>
      <span class="stat-pill"><b id="stat-places">0</b> أماكن</span>
    </div>
  </div>
<div class="scroll"><table><thead><tr><th>البحث</th><th>تاريخ الإنشاء</th><th>الحالة</th><th>النتائج</th></tr></thead>
<tbody id="jobs"></tbody></table></div></section>
<section class="card" id="outreach-card" aria-labelledby="h-outreach" hidden>
  <div class="sec-head">
    <div class="sec-title">
      <h2 id="h-outreach">التواصل الذكي (AI Outreach)</h2>
      <p class="sec-sub" id="or-sub">توليد رسائل مخصصة بالذكاء الاصطناعي + إرسال آمن عبر واتساب وGmail.</p>
    </div>
    <div class="stats">
      <span class="stat-pill"><b id="or-total">0</b> عميل</span>
      <span class="stat-pill"><b id="or-wa-cnt">0</b> واتساب</span>
      <span class="stat-pill"><b id="or-em-cnt">0</b> بريد إلكتروني</span>
      <button type="button" id="or-close">إغلاق</button>
    </div>
  </div>
  <div class="outreach-grid">
    <div class="outreach-field">
      <label for="or-provider">محرك الذكاء الاصطناعي</label>
      <select id="or-provider">
        <option value="template">قالب ذكي تلقائي (بدون مفتاح)</option>
        <option value="gemini">Google Gemini</option>
        <option value="openai">OpenAI / متوافق</option>
        <option value="ollama">Ollama (محلي مجاني)</option>
      </select>
    </div>
    <div class="outreach-field" id="or-key-wrap" hidden>
      <label for="or-ai-key">مفتاح AI API (لا يُحفظ على القرص)</label>
      <input id="or-ai-key" class="ltr-input" type="password" autocomplete="off" placeholder="AIza... أو sk-...">
    </div>
    <div class="outreach-field" id="or-model-wrap" hidden>
      <label for="or-model">الموديل</label>
      <input id="or-model" class="ltr-input" placeholder="gemini-2.5-flash">
    </div>
    <div class="outreach-field">
      <label for="or-lang">لغة / أسلوب الرسالة</label>
      <select id="or-lang">
        <option value="ar">العربية الفصحى</option>
        <option value="dz">الدارجة الجزائرية</option>
        <option value="fr">الفرنسية</option>
        <option value="en">الإنجليزية</option>
      </select>
    </div>
    <div class="outreach-field outreach-wide">
      <label for="or-offer">وصف خدمتك أو رسالتك الأساسية</label>
      <textarea id="or-offer" placeholder="مثال: نساعد الأنشطة التجارية على إنشاء موقع احترافي وإطلاق إعلانات ممولة لجلب عملاء جدد يومياً."></textarea>
    </div>
    <div class="outreach-field outreach-wide">
      <label for="or-images">إرفاق صور / بروشور مع الرسالة (اختياري — حتى 5 صور، تُرسل تلقائياً في Gmail وواتساب التلقائي)</label>
      <input id="or-images" type="file" accept="image/png,image/jpeg,image/webp,image/gif" multiple>
      <div class="img-strip" id="or-img-list"></div>
    </div>
  </div>
  <div class="outreach-actions">
    <button type="button" class="primary" id="or-gen">توليد رسائل مخصصة للعملاء</button>
    <p id="or-gen-msg" role="status" aria-live="polite"></p>
  </div>
  <div class="filter-bar">
    <button type="button" class="filter-btn active" data-orfilter="all">الكل</button>
    <button type="button" class="filter-btn" data-orfilter="whatsapp">لديهم واتساب</button>
    <button type="button" class="filter-btn" data-orfilter="email">لديهم بريد إلكتروني</button>
    <button type="button" class="filter-btn" data-orfilter="nosite">بدون موقع إلكتروني</button>
    <label class="chip"><input type="checkbox" id="or-sel-all" checked> تحديد الكل (المعروض)</label>
    <span class="stat-pill"><b id="or-sel-wa">0</b> واتساب محدد</span>
    <span class="stat-pill"><b id="or-sel-em">0</b> بريد محدد</span>
  </div>
  <div class="scroll">
    <table>
      <thead><tr><th>تحديد</th><th>النشاط التجاري</th><th>بيانات التواصل</th><th>الرسالة المخصصة (قابلة للتعديل)</th><th>واتساب والحالة</th></tr></thead>
      <tbody id="or-leads"></tbody>
    </table>
  </div>
  <div class="send-grid">
    <div class="gmail-box">
      <h3>إرسال تلقائي متدرج عبر واتساب (WhatsApp Web)</h3>
      <div class="outreach-actions" style="margin-top:0;margin-bottom:10px;">
        <button type="button" id="or-wa-conn">ربط WhatsApp Web (فتح نافذة QR)</button>
        <button type="button" id="or-wa-close" hidden>إغلاق نافذة واتساب</button>
        <span class="mini-badge" id="or-wa-state">غير متصل</span>
      </div>
      <div class="outreach-grid">
        <div class="outreach-field">
          <label for="or-wa-delay">الفاصل بين الرسائل (ثوانٍ)</label>
          <input id="or-wa-delay" type="number" min="25" max="600" value="45">
        </div>
        <div class="outreach-field">
          <label for="or-wa-limit">الحد الأقصى للجلسة</label>
          <input id="or-wa-limit" type="number" min="1" max="50" value="20">
        </div>
      </div>
      <label class="chip"><input type="checkbox" id="or-wa-skip" checked> تخطي من تمت مراسلته مسبقاً (حماية من الحظر)</label>
      <div class="outreach-actions">
        <button type="button" class="primary" id="or-wa-send">بدء الإرسال التلقائي عبر واتساب</button>
        <button type="button" class="btn-del" id="or-wa-stop" hidden>إيقاف الإرسال</button>
        <p id="or-wa-msg" role="status" aria-live="polite"></p>
      </div>
      <div class="prog-wrap" id="or-wa-prog-wrap" hidden>
        <progress id="or-wa-prog" max="100" value="0"></progress>
        <span class="pct" id="or-wa-pct">0%</span>
      </div>
    </div>
    <div class="gmail-box">
      <h3>إرسال تلقائي متدرج عبر Gmail (بضوابط حماية الحساب)</h3>
      <div class="outreach-grid">
        <div class="outreach-field">
          <label for="or-gmail">بريد Gmail المرسل</label>
          <input id="or-gmail" class="ltr-input" type="email" autocomplete="off" placeholder="example@gmail.com">
        </div>
        <div class="outreach-field">
          <label for="or-pass">كلمة مرور التطبيقات (App Password)</label>
          <input id="or-pass" class="ltr-input" type="password" autocomplete="off" placeholder="xxxx xxxx xxxx xxxx">
        </div>
        <div class="outreach-field">
          <label for="or-delay">الفاصل بين الرسائل (ثوانٍ)</label>
          <input id="or-delay" type="number" min="5" max="300" value="15">
        </div>
        <div class="outreach-field">
          <label for="or-limit">الحد الأقصى للحملة</label>
          <input id="or-limit" type="number" min="1" max="100" value="25">
        </div>
      </div>
      <label class="chip"><input type="checkbox" id="or-skip-sent" checked> تخطي العملاء الذين تمت مراسلتهم مسبقاً (منع التكرار)</label>
      <div class="outreach-actions">
        <button type="button" class="primary" id="or-send">بدء الإرسال التلقائي عبر Gmail</button>
        <button type="button" class="btn-del" id="or-stop" hidden>إيقاف الإرسال</button>
        <p id="or-send-msg" role="status" aria-live="polite"></p>
      </div>
      <div class="prog-wrap" id="or-prog-wrap" hidden>
        <progress id="or-prog" max="100" value="0"></progress>
        <span class="pct" id="or-pct">0%</span>
      </div>
    </div>
  </div>
</section>
</main>
<script nonce="{nonce}">
const $ = id => document.getElementById(id);
let key = ''; try {{ key = localStorage.getItem('gmskit-key') || ''; }} catch (e) {{}}
$('key').value = key;
$('key').addEventListener('change', () => {{ key = $('key').value; try {{ localStorage.setItem('gmskit-key', key); }} catch (e) {{}} load(); }});
function api(method, path, body) {{
  const h = {{}}; if (key) h['X-API-Key'] = key; if (body) h['Content-Type'] = 'application/json';
  return fetch(path, {{method, headers: h, body: body ? JSON.stringify(body) : undefined}}).then(r => {{
    if (r.status === 401) {{ $('keybox').hidden = false; throw new Error('يتطلب المحرك مفتاح API: يرجى إدخاله في الحقل أدناه.'); }}
    return r;
  }});
}}
function say(t, kind) {{ $('msg').textContent = t; $('msg').className = kind || ''; }}
function cell(tr, text, cls) {{ const td = document.createElement('td'); td.textContent = text; if (cls) td.className = cls; tr.appendChild(td); return td; }}
function button(td, label, fn, cls) {{ const b = document.createElement('button'); b.type = 'button'; if (cls) b.className = cls; b.textContent = label; b.addEventListener('click', fn); td.appendChild(b); }}
async function download(j, fmt) {{
  const r = await api('GET', '/api/v1/jobs/' + j.ID + '/download' + (fmt === 'csv' ? '' : '?format=' + fmt));
  if (!r.ok) return say('لا توجد نتائج متاحة لهذه المهمة بعد.', 'bad');
  const a = document.createElement('a'); a.href = URL.createObjectURL(await r.blob());
  a.download = fileName(j) + (fmt === 'leads' ? '-leads.csv' : fmt === 'xlsx' ? '-leads.xlsx' : '.' + fmt); document.body.appendChild(a); a.click(); a.remove();
}}
function fileName(j) {{  // "bakery-in-portland-or-c063a815": after the search, plus the job id's start
  const s = (j.Name || '').normalize('NFKD').replace(/[\\u0300-\\u036f]/g, '').toLowerCase()
    .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
  return (s || 'results') + '-' + j.ID.slice(0, 8);
}}
const LABEL = {{pending: 'قيد الانتظار', working: 'قيد التنفيذ', ok: 'مكتمل', failed: 'فشل'}};
function progress(j) {{
  const p = j.Progress || {{}}, name = LABEL[j.Status] || j.Status;
  if (j.Status === 'pending') return p.keywords_done ? name + ' (سيُستأنف عند الكلمة ' + (p.keywords_done + 1) + ')' : name;
  if (j.Status !== 'working') return name + (p.places ? ' · ' + p.places + ' مكان' : '');
  const stage = {{search: 'الكلمة ' + Math.min(p.keywords_done + 1, p.keywords_total) + ' من ' + p.keywords_total,
    reviews: 'قراءة التقييمات' + (p.reviews_total ? ' ' + p.reviews_done + ' من ' + p.reviews_total : ''),
    websites: 'فحص المواقع الإلكترونية'}}[p.stage] || p.stage || '';
  return name + ' · ' + stage + ' · ' + (p.places || 0) + ' مكان';
}}
async function remove(j) {{
  if (!confirm('هل تريد حذف هذه المهمة وجميع نتائجها؟')) return;
  const r = await api('DELETE', '/api/v1/jobs/' + j.ID); say(r.ok ? 'تم الحذف.' : 'تعذر حذف المهمة.', r.ok ? 'ok' : 'bad'); load();
}}
async function load() {{
  try {{
    const list = await (await api('GET', '/api/v1/jobs')).json() || [];
    let activeCount = 0, totalPlaces = 0;
    for (const j of list) {{
      if (j.Status === 'pending' || j.Status === 'working') activeCount++;
      totalPlaces += ((j.Progress || {{}}).places || 0);
    }}
    $('stat-total').textContent = list.length;
    $('stat-active').textContent = activeCount;
    $('stat-places').textContent = totalPlaces;
    const tb = $('jobs'); tb.replaceChildren();
    for (const j of list) {{
      const tr = document.createElement('tr');
      const name = cell(tr, j.Name, 'job-name'); if (j.Error) {{ const s = document.createElement('div'); s.className = 'note'; s.textContent = j.Error; name.appendChild(s); }}
      const when = new Date(j.Date);  // shown in this computer's time zone
      cell(tr, isNaN(when) ? j.Date : when.toLocaleString([], {{dateStyle: 'medium', timeStyle: 'short'}}), 'when');
      const st = cell(tr, ''), s = document.createElement('div');
      const [word, ...more] = progress(j).split(' · ');
      s.className = 'state ' + j.Status; s.textContent = word; st.appendChild(s);
      if (more.length) {{ const c = document.createElement('div'); c.className = 'count'; c.textContent = more.join(' · '); st.appendChild(c); }}
      if (j.Status === 'working') {{
        const pctVal = Math.round((j.Progress || {{}}).percent || 0);
        const wrap = document.createElement('div'); wrap.className = 'prog-wrap';
        const bar = document.createElement('progress'); bar.max = 100; bar.value = pctVal;
        bar.setAttribute('aria-label', 'نسبة التقدم ' + j.Name);
        const pct = document.createElement('span'); pct.className = 'pct'; pct.textContent = pctVal + '%';
        wrap.append(bar, pct); st.appendChild(wrap);
      }}
      const act = cell(tr, ''), row = document.createElement('div'); row.className = 'row'; act.appendChild(row);
      if (j.Status !== 'pending' || (j.Progress || {{}}).places) {{
        button(row, 'تواصل AI', () => openOutreach(j), 'btn-ai');
        button(row, 'Excel (.xlsx)', () => download(j, 'xlsx'), 'btn-dl'); button(row, 'CSV العملاء', () => download(j, 'leads')); button(row, 'CSV الكامل', () => download(j, 'csv')); button(row, 'JSON', () => download(j, 'json'));
      }}
      button(row, 'حذف', () => remove(j), 'btn-del');
      tb.appendChild(tr);
    }}
    if (!list.length) {{
      const tr = document.createElement('tr'), td = document.createElement('td');
      td.colSpan = 4; td.className = 'empty-cell';
      const box = document.createElement('div'); box.className = 'empty-box';
      const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      icon.setAttribute('width', '28'); icon.setAttribute('height', '28'); icon.setAttribute('viewBox', '0 0 24 24');
      icon.setAttribute('fill', 'none'); icon.setAttribute('stroke', 'currentColor'); icon.setAttribute('stroke-width', '1.6');
      icon.setAttribute('aria-hidden', 'true');
      const p1 = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      p1.setAttribute('d', 'M12 21s-7-6.2-7-11.5a7 7 0 0 1 14 0C19 14.8 12 21 12 21z');
      const c1 = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
      c1.setAttribute('cx', '12'); c1.setAttribute('cy', '9.5'); c1.setAttribute('r', '2.5');
      icon.append(p1, c1);
      const txt = document.createElement('span'); txt.textContent = 'لا توجد مهام بعد. اختر نوع النشاط والمدينة أعلاه لبدء الاستخراج.';
      box.append(icon, txt); td.appendChild(box); tr.appendChild(td); tb.appendChild(tr);
    }}
  }} catch (e) {{ say(e.message, 'bad'); }}
}}
const TYPES = {types};
const SECTORS = {sectors};
const whats = [], wheres = [];  // picked business types, picked cities {{label, lat, lon, country}}
(function () {{
  const sel = $('sector');
  if (!sel || !SECTORS || typeof SECTORS !== 'object') return;
  sel.options[0].textContent = 'اختر القطاع — الكل (' + TYPES.length + ')';
  for (const name of Object.keys(SECTORS)) {{
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name + ' (' + SECTORS[name].length + ')';
    sel.appendChild(opt);
  }}
  sel.addEventListener('change', () => {{
    $('what').value = '';
    $('what').placeholder = sel.value ? 'ابحث داخل قطاع: ' + sel.value + '...' : 'مثال: أطباء أسنان، مطاعم، مقاهي...';
    $('what').focus();
  }});
}})();
function tags(box, list) {{  // each pick is a button; pressing it removes the pick
  box.replaceChildren();
  list.forEach((v, i) => {{
    const b = document.createElement('button'), text = v.display || v.label || v; b.type = 'button'; b.className = 'tag';
    b.textContent = text + ' ×'; b.setAttribute('aria-label', 'إزالة ' + text);
    b.addEventListener('click', () => {{ list.splice(i, 1); tags(box, list); }}); box.appendChild(b);
  }});
}}
function combo(input, box, source, choose) {{  // a box that takes only picks from its own list: arrows move, Enter or a click picks
  let items = [], active = -1, stale = false;
  function show(list) {{
    items = list; active = list.length ? 0 : -1; stale = false; box.replaceChildren();
    list.forEach((it, i) => {{
      const li = document.createElement('li'); li.id = box.id + '-' + i; li.setAttribute('role', 'option'); li.textContent = it.display || it.label;
      li.addEventListener('mousedown', ev => {{ ev.preventDefault(); pick(i); }}); box.appendChild(li);
    }});
    mark(); box.hidden = !list.length; input.setAttribute('aria-expanded', String(!box.hidden));
  }}
  function mark() {{
    [...box.children].forEach((li, i) => li.setAttribute('aria-selected', String(i === active)));
    if (active < 0) return input.removeAttribute('aria-activedescendant');
    input.setAttribute('aria-activedescendant', box.id + '-' + active); box.children[active].scrollIntoView({{block: 'nearest'}});
  }}
  function pick(i) {{ choose(items[i]); input.value = ''; say('', ''); source('', show); }}
  input.addEventListener('input', () => {{  // the list shown belongs to the old text until the source answers
    items = []; active = -1; stale = true; mark(); if ($('msg').className === 'bad') say('', ''); source(input.value.trim(), show); }});
  input.addEventListener('focus', () => source(input.value.trim(), show));
  input.addEventListener('blur', () => show([]));
  input.addEventListener('keydown', ev => {{
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {{
      ev.preventDefault(); if (!items.length) return;
      active = (active + (ev.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length; mark();
    }} else if (ev.key === 'Enter') {{  // never submits the form
      ev.preventDefault();
      if (active >= 0) pick(active);
      else if (input.value.trim() && !stale) say('"' + input.value.trim() + '" غير موجود في القائمة. اكتب بضعة أحرف ثم اختر من القائمة.', 'bad');
    }} else if (ev.key === 'Escape') show([]);
  }});
}}
combo($('what'), $('what-opts'), (q, show) => {{  // names in selected sector (or all) that start with q first
  q = q.toLowerCase();
  const sec = $('sector') ? $('sector').value : '';
  const pool = (sec && Array.isArray(SECTORS[sec])) ? SECTORS[sec] : TYPES;
  const hit = pool.filter(t => t.toLowerCase().includes(q)), first = hit.filter(t => t.toLowerCase().startsWith(q));
  show(first.concat(hit.filter(t => !first.includes(t))).slice(0, 100).map(t => ({{label: t}})));
}}, t => {{ if (!whats.includes(t.label)) whats.push(t.label); tags($('whats'), whats); }});
let timer = 0;
combo($('where'), $('where-opts'), (q, show) => {{  // the biggest cities that start with q; nothing typed, the biggest US ones
  clearTimeout(timer);
  timer = setTimeout(async () => {{
    try {{
      const r = await api('GET', '/api/v1/cities?q=' + encodeURIComponent(q)); if (!r.ok) return;
      const found = await r.json();
      if (q === $('where').value.trim() && document.activeElement === $('where')) show(found);  // else a newer lookup is coming
    }} catch (e) {{ say(e.message, 'bad'); }}
  }}, 120);
}}, c => {{ if (!wheres.some(w => w.label === c.label)) wheres.push(c); tags($('wheres'), wheres); }});
$('f').addEventListener('submit', async ev => {{
  ev.preventDefault();
  for (const box of [$('what'), $('where')]) if (box.value.trim()) {{ box.focus();
    return say('لم يتم اختيار "' + box.value.trim() + '" بعد. اختره من القائمة أو أفرغ الحقل.', 'bad'); }}
  if (!whats.length || !wheres.length) {{ (whats.length ? $('where') : $('what')).focus();
    return say('يرجى اختيار نوع نشاط واحد ومدينة واحدة على الأقل من القوائم.', 'bad'); }}
  const proxies = $('proxies').value.split('\\n').map(s => s.trim()).filter(Boolean);
  const go = $('go'), gl = $('go-label'); go.disabled = true; gl.textContent = 'جاري البدء…';
  let started = 0;
  try {{
    for (const c of wheres) {{  // one job per city, its map centred on that city
      const keywords = whats.map(w => w + ' in ' + c.label);
      const body = {{name: Array.from(keywords[0] + (keywords.length > 1 ? ' +' + (keywords.length - 1) + ' more' : '')).slice(0, 200).join(''),
        keywords, lang: $('lang').value.trim().toLowerCase(), country: $('country').value.trim().toLowerCase() || c.country.toLowerCase(),
        lat: c.lat, lon: c.lon, zoom: +$('zoom').value || 15, depth: +$('depth').value, max_time: +$('max_time').value,
        email: $('email').checked, socials: $('socials').checked, tech: $('tech').checked, browser_sites: $('browser-sites').checked, verify_emails: $('verify').checked,
        reviews_max: +$('reviews').value || 0}};
      if (proxies.length) body.proxies = proxies;
      const r = await api('POST', '/api/v1/jobs', body), d = await r.json();
      if (!r.ok) return say('تعذر البدء' + (started ? ' بعد ' + started + ' مهمة' : '') + ': ' + d.message, 'bad');
      started++;
    }}
    say(started === 1 ? 'تم بدء المهمة. تعمل الآن في الخلفية وسيتم تحديث القائمة تلقائياً.'
      : 'تم بدء ' + started + ' مهام (مهمة لكل مدينة)، وتعمل بالتتابع مع تحديث القائمة تلقائياً.', 'ok');
  }} catch (e) {{ say(e.message, 'bad'); }}
  finally {{ go.disabled = false; gl.textContent = 'بدء الاستخراج'; load(); }}
}});
load(); setInterval(load, 3000);
let orJob = null, orLeads = [], orFilter = 'all', orPoll = 0, waPoll = 0, orAttachments = [];
const OR_DEFAULTS = {{template: '', gemini: 'gemini-2.5-flash', openai: 'gpt-4o-mini', ollama: 'llama3.2'}};
function renderAttachments() {{
  const box = $('or-img-list');
  box.replaceChildren();
  orAttachments.forEach((att, idx) => {{
    const pill = document.createElement('div'); pill.className = 'img-pill';
    const img = document.createElement('img'); img.className = 'img-thumb'; img.src = att.data_b64; img.alt = att.name;
    const nm = document.createElement('span'); nm.textContent = att.name + ' (' + Math.max(1, Math.round(att.size / 1024)) + ' KB)';
    const rm = document.createElement('button'); rm.type = 'button'; rm.className = 'img-rm'; rm.textContent = '×';
    rm.setAttribute('aria-label', 'إزالة ' + att.name);
    rm.addEventListener('click', () => {{ orAttachments.splice(idx, 1); renderAttachments(); }});
    pill.append(img, nm, rm); box.appendChild(pill);
  }});
}}
$('or-images').addEventListener('change', () => {{
  const files = [...($('or-images').files || [])];
  $('or-images').value = '';
  for (const f of files) {{
    if (orAttachments.length >= 5) {{ sayOr('or-gen-msg', 'الحد الأقصى 5 صور مرفقة فقط.', 'bad'); break; }}
    if (!['image/png', 'image/jpeg', 'image/webp', 'image/gif'].includes(f.type)) {{
      sayOr('or-gen-msg', 'الصيغ المدعومة فقط: PNG, JPG, WEBP, GIF.', 'bad'); continue;
    }}
    if (f.size > 8 * 1024 * 1024) {{
      sayOr('or-gen-msg', 'حجم الصورة "' + f.name + '" أكبر من 8 ميجابايت.', 'bad'); continue;
    }}
    const reader = new FileReader();
    reader.onload = () => {{
      if (orAttachments.length < 5 && typeof reader.result === 'string') {{
        orAttachments.push({{name: f.name, mime: f.type, size: f.size, data_b64: reader.result}});
        renderAttachments();
      }}
    }};
    reader.readAsDataURL(f);
  }}
}});
function sayOr(id, text, kind) {{ const el = $(id); el.textContent = text; el.className = kind || ''; }}
function updateSelCounts() {{
  $('or-sel-wa').textContent = orLeads.filter(l => l.selected && l.whatsapp_url).length;
  $('or-sel-em').textContent = orLeads.filter(l => l.selected && l.email).length;
  const vis = visibleOrLeads().filter(l => l.whatsapp_url || l.email);
  $('or-sel-all').checked = vis.length > 0 && vis.every(l => l.selected);
}}
function updateProviderUI() {{
  const p = $('or-provider').value;
  $('or-key-wrap').hidden = (p === 'template' || p === 'ollama');
  $('or-model-wrap').hidden = (p === 'template');
  $('or-model').placeholder = OR_DEFAULTS[p] || '';
}}
$('or-provider').addEventListener('change', updateProviderUI);
updateProviderUI();
$('or-close').addEventListener('click', () => {{ $('outreach-card').hidden = true; }});
document.querySelectorAll('[data-orfilter]').forEach(btn => {{
  btn.addEventListener('click', () => {{
    orFilter = btn.getAttribute('data-orfilter');
    document.querySelectorAll('[data-orfilter]').forEach(b => b.classList.toggle('active', b === btn));
    renderOutreach();
  }});
}});
$('or-sel-all').addEventListener('change', () => {{
  const checked = $('or-sel-all').checked;
  for (const l of visibleOrLeads()) if (l.whatsapp_url || l.email) l.selected = checked;
  renderOutreach();
}});
function visibleOrLeads() {{
  return orLeads.filter(l => {{
    if (orFilter === 'whatsapp') return !!l.whatsapp_url;
    if (orFilter === 'email') return !!l.email;
    if (orFilter === 'nosite') return !l.website;
    return true;
  }});
}}
function waHref(lead) {{
  if (!lead.whatsapp_url) return '';
  return lead.whatsapp_url + '?text=' + encodeURIComponent(lead.body || '');
}}
function renderOutreach() {{
  updateSelCounts();
  const tb = $('or-leads'); tb.replaceChildren();
  const rows = visibleOrLeads();
  if (!rows.length) {{
    const tr = document.createElement('tr'), td = document.createElement('td');
    td.colSpan = 5; td.className = 'empty-cell'; td.textContent = 'لا توجد نتائج مطابقة لهذا الفلتر.';
    tr.appendChild(td); tb.appendChild(tr); return;
  }}
  for (const l of rows) {{
    const tr = document.createElement('tr');
    const tdSel = document.createElement('td');
    const canPick = !!(l.whatsapp_url || l.email);
    const cb = document.createElement('input'); cb.type = 'checkbox'; cb.disabled = !canPick; cb.checked = !!(canPick && l.selected);
    cb.addEventListener('change', () => {{ l.selected = cb.checked; updateSelCounts(); }});
    tdSel.appendChild(cb); tr.appendChild(tdSel);

    const tdBiz = document.createElement('td');
    const nm = document.createElement('div'); nm.className = 'job-name'; nm.textContent = l.title || 'بدون اسم';
    const meta = document.createElement('div'); meta.className = 'mini-meta';
    meta.textContent = [l.category, l.review_rating ? ('★ ' + l.review_rating) : '', l.address].filter(Boolean).join(' · ');
    tdBiz.append(nm, meta);
    if (!l.website) {{ const b = document.createElement('span'); b.className = 'mini-badge'; b.textContent = 'بدون موقع'; tdBiz.appendChild(b); }}
    else if (l.intent_score !== '') {{ const b = document.createElement('span'); b.className = 'mini-badge'; b.textContent = 'جاهزية: ' + l.intent_score; tdBiz.appendChild(b); }}
    tr.appendChild(tdBiz);

    const tdCon = document.createElement('td');
    if (l.phone) {{ const p = document.createElement('div'); p.className = 'mini-meta ltr-num'; p.textContent = l.phone; tdCon.appendChild(p); }}
    if (l.email) {{ const e = document.createElement('div'); e.className = 'mini-meta ltr-num'; e.textContent = l.email; tdCon.appendChild(e); }}
    if (!l.phone && !l.email) {{ const n = document.createElement('span'); n.className = 'mini-meta'; n.textContent = 'لا توجد بيانات تواصل'; tdCon.appendChild(n); }}
    tr.appendChild(tdCon);

    const tdMsg = document.createElement('td');
    const box = document.createElement('div'); box.className = 'msg-edit';
    const subj = document.createElement('input'); subj.type = 'text'; subj.value = l.subject || ''; subj.placeholder = 'موضوع البريد...';
    const body = document.createElement('textarea'); body.rows = 3; body.value = l.body || ''; body.placeholder = 'نص الرسالة...';
    let waLink = null;
    subj.addEventListener('input', () => {{ l.subject = subj.value; }});
    body.addEventListener('input', () => {{ l.body = body.value; if (waLink) waLink.href = waHref(l); }});
    box.append(subj, body); tdMsg.appendChild(box); tr.appendChild(tdMsg);

    const tdAct = document.createElement('td');
    const wrap = document.createElement('div'); wrap.className = 'row';
    if (l.whatsapp_url) {{
      waLink = document.createElement('a'); waLink.className = 'btn-wa'; waLink.href = waHref(l);
      waLink.target = '_blank'; waLink.rel = 'noopener noreferrer'; waLink.textContent = 'إرسال واتساب';
      waLink.addEventListener('click', () => {{
        l.opened_whatsapp = true;
        api('POST', '/api/v1/outreach/mark', {{job_id: orJob ? orJob.ID : '', channel: 'whatsapp', recipient: l.whatsapp_url, title: l.title}})
          .then(() => renderOutreach()).catch(() => {{}});
      }});
      wrap.appendChild(waLink);
    }}
    const st = document.createElement('span');
    const stKind = l.liveStatus === 'failed' ? 'bad' : (l.liveStatus === 'sent' || l.sent_email || l.sent_whatsapp ? 'ok' : '');
    st.className = 'mini-badge ' + stKind;
    st.textContent = l.liveStatus === 'sent' ? 'تم الإرسال ✓' : l.liveStatus === 'failed' ? ('فشل: ' + (l.liveError || ''))
      : l.liveStatus === 'skipped' ? (l.liveError ? ('متخطّى: ' + l.liveError) : 'متخطّى')
      : (l.sent_email || l.sent_whatsapp) ? 'تمت مراسلته ✓' : l.opened_whatsapp ? 'تم فتح الرابط' : 'جاهز';
    wrap.appendChild(st); tdAct.appendChild(wrap); tr.appendChild(tdAct);
    tb.appendChild(tr);
  }}
}}
async function openOutreach(j) {{
  try {{
    const r = await api('GET', '/api/v1/jobs/' + j.ID + '/leads');
    const d = await r.json();
    if (!r.ok) return say(d.message || 'تعذر تحميل العملاء.', 'bad');
    orJob = j;
    orLeads = (d.leads || []).map(l => ({{...l, selected: !!(l.whatsapp_url || l.email), subject: '', body: '', liveStatus: '', liveError: ''}}));
    $('or-sub').textContent = 'المهمة: ' + j.Name;
    $('or-total').textContent = d.total || orLeads.length;
    $('or-wa-cnt').textContent = d.with_whatsapp || 0;
    $('or-em-cnt').textContent = d.with_email || 0;
    $('outreach-card').hidden = false;
    $('outreach-card').scrollIntoView({{behavior: 'smooth', block: 'start'}});
    pollWaStatus();
    await generateOutreach(true);
  }} catch (e) {{ say(e.message, 'bad'); }}
}}
async function generateOutreach(silentTemplate) {{
  if (!orJob || !orLeads.length) return;
  const prov = silentTemplate && $('or-provider').value !== 'template' && !$('or-ai-key').value.trim() && $('or-provider').value !== 'ollama'
    ? 'template' : $('or-provider').value;
  const btn = $('or-gen'); btn.disabled = true;
  if (!silentTemplate) sayOr('or-gen-msg', 'جاري توليد الرسائل المخصصة...', '');
  try {{
    const r = await api('POST', '/api/v1/outreach/generate', {{
      job_id: orJob.ID, provider: prov, offer: $('or-offer').value, language: $('or-lang').value,
      api_key: $('or-ai-key').value.trim(), model: $('or-model').value.trim()
    }});
    const d = await r.json();
    if (!r.ok) return sayOr('or-gen-msg', d.message || 'تعذر توليد الرسائل.', 'bad');
    const map = new Map((d.messages || []).map(m => [m.index, m]));
    for (const l of orLeads) {{
      const m = map.get(l.index);
      if (m) {{ l.subject = m.subject || ''; l.body = m.body || ''; }}
    }}
    renderOutreach();
    if (!silentTemplate) sayOr('or-gen-msg', (d.warnings && d.warnings[0]) || ('تم تجهيز ' + (d.messages || []).length + ' رسالة مخصصة.'), 'ok');
  }} catch (e) {{ sayOr('or-gen-msg', e.message, 'bad'); }}
  finally {{ btn.disabled = false; }}
}}
$('or-gen').addEventListener('click', () => generateOutreach(false));
async function pollOutreachStatus() {{
  try {{
    const r = await api('GET', '/api/v1/outreach/status');
    if (!r.ok) return;
    const s = await r.json();
    const byIdx = new Map((s.items || []).map(it => [it.index, it]));
    for (const l of orLeads) {{
      const it = byIdx.get(l.index);
      if (it) {{ l.liveStatus = it.status; l.liveError = it.error || ''; if (it.status === 'sent') l.sent_email = true; }}
    }}
    const pct = s.total ? Math.round((s.done / s.total) * 100) : 0;
    $('or-prog-wrap').hidden = !s.total;
    $('or-prog').value = pct;
    $('or-pct').textContent = pct + '%';
    $('or-stop').hidden = !s.running;
    $('or-send').disabled = !!s.running;
    const summary = 'تم الإرسال: ' + s.sent + ' · متخطّى: ' + s.skipped + ' · فشل: ' + s.failed + (s.current ? (' · الحالي: ' + s.current) : '');
    sayOr('or-send-msg', s.error ? (summary + ' — ' + s.error) : summary, s.failed && !s.sent ? 'bad' : 'ok');
    renderOutreach();
    if (!s.running && orPoll) {{ clearInterval(orPoll); orPoll = 0; }}
  }} catch (e) {{}}
}}
$('or-send').addEventListener('click', async () => {{
  if (!orJob) return;
  const items = orLeads.filter(l => l.selected && l.email && ((l.body || '').trim() || orAttachments.length)).map(l => ({{
    index: l.index, email: l.email, title: l.title, subject: l.subject, body: l.body
  }}));
  if (!items.length) return sayOr('or-send-msg', 'اختر عميلاً واحداً على الأقل لديه بريد إلكتروني ورسالة أو صورة جاهزة.', 'bad');
  try {{
    const r = await api('POST', '/api/v1/outreach/send', {{
      job_id: orJob.ID, sender_email: $('or-gmail').value.trim(), app_password: $('or-pass').value,
      delay_sec: +$('or-delay').value || 15, max_count: +$('or-limit').value || 25,
      skip_sent: $('or-skip-sent').checked,
      attachments: orAttachments.map(a => ({{name: a.name, mime: a.mime, data_b64: a.data_b64}})),
      items
    }});
    const d = await r.json();
    if (!r.ok) return sayOr('or-send-msg', d.message || 'تعذر بدء الإرسال.', 'bad');
    sayOr('or-send-msg', 'بدأ الإرسال التلقائي المتدرج...', 'ok');
    if (orPoll) clearInterval(orPoll);
    pollOutreachStatus();
    orPoll = setInterval(pollOutreachStatus, 1500);
  }} catch (e) {{ sayOr('or-send-msg', e.message, 'bad'); }}
}});
$('or-stop').addEventListener('click', () => {{
  api('POST', '/api/v1/outreach/stop', {{}}).then(() => pollOutreachStatus()).catch(() => {{}});
}});
async function pollWaStatus() {{
  try {{
    const r = await api('GET', '/api/v1/outreach/whatsapp/status');
    if (!r.ok) return;
    const d = await r.json();
    const c = d.connection || {{}}, s = d.job || {{}};
    const badge = $('or-wa-state');
    badge.className = 'mini-badge ' + (c.logged_in ? 'ok' : c.state === 'error' ? 'bad' : '');
    badge.textContent = c.logged_in ? 'متصل بـ WhatsApp Web ✓'
      : c.state === 'waiting_qr' ? 'امسح رمز QR في نافذة واتساب...'
      : c.state === 'loading' ? 'جاري تحميل واتساب...'
      : c.state === 'error' ? ('خطأ: ' + (c.error || '')) : 'غير متصل';
    $('or-wa-close').hidden = !c.open || !!s.running;
    const byIdx = new Map((s.items || []).map(it => [it.index, it]));
    for (const l of orLeads) {{
      const it = byIdx.get(l.index);
      if (it) {{ l.liveStatus = it.status; l.liveError = it.error || ''; if (it.status === 'sent') l.sent_whatsapp = true; }}
    }}
    const pct = s.total ? Math.round((s.done / s.total) * 100) : 0;
    $('or-wa-prog-wrap').hidden = !s.total;
    $('or-wa-prog').value = pct;
    $('or-wa-pct').textContent = pct + '%';
    $('or-wa-stop').hidden = !s.running;
    $('or-wa-send').disabled = !!s.running;
    if (s.total) {{
      const summary = 'تم الإرسال: ' + s.sent + ' · متخطّى: ' + s.skipped + ' · فشل: ' + s.failed + (s.current ? (' · الحالي: ' + s.current) : '');
      sayOr('or-wa-msg', s.error ? (summary + ' — ' + s.error) : summary, s.failed && !s.sent ? 'bad' : 'ok');
      renderOutreach();
    }}
    if (!s.running && c.state !== 'waiting_qr' && c.state !== 'loading' && waPoll) {{ clearInterval(waPoll); waPoll = 0; }}
  }} catch (e) {{}}
}}
$('or-wa-conn').addEventListener('click', async () => {{
  const btn = $('or-wa-conn'); btn.disabled = true;
  sayOr('or-wa-msg', 'جاري فتح نافذة WhatsApp Web...', '');
  try {{
    const r = await api('POST', '/api/v1/outreach/whatsapp/connect', {{}});
    const d = await r.json();
    if (!r.ok) return sayOr('or-wa-msg', d.message || 'تعذر فتح واتساب.', 'bad');
    sayOr('or-wa-msg', d.logged_in ? 'WhatsApp Web متصل وجاهز للإرسال التلقائي.' : 'امسح رمز QR من هاتفك داخل نافذة واتساب المفتوحة، وسيتم الحفظ تلقائياً.', 'ok');
    pollWaStatus();
    if (!waPoll) waPoll = setInterval(pollWaStatus, 2000);
  }} catch (e) {{ sayOr('or-wa-msg', e.message, 'bad'); }}
  finally {{ btn.disabled = false; }}
}});
$('or-wa-close').addEventListener('click', () => {{
  api('POST', '/api/v1/outreach/whatsapp/close', {{}}).then(() => pollWaStatus()).catch(() => {{}});
}});
$('or-wa-send').addEventListener('click', async () => {{
  if (!orJob) return;
  const items = orLeads.filter(l => l.selected && l.whatsapp_url && ((l.body || '').trim() || orAttachments.length)).map(l => ({{
    index: l.index, whatsapp_url: l.whatsapp_url, phone: l.phone, title: l.title, body: l.body
  }}));
  if (!items.length) return sayOr('or-wa-msg', 'حدّد عميلاً واحداً على الأقل لديه واتساب ورسالة أو صورة جاهزة من عمود (تحديد).', 'bad');
  try {{
    const r = await api('POST', '/api/v1/outreach/whatsapp/send', {{
      job_id: orJob.ID, delay_sec: Math.max(25, +$('or-wa-delay').value || 45),
      max_count: +$('or-wa-limit').value || 20, skip_sent: $('or-wa-skip').checked,
      attachments: orAttachments.map(a => ({{name: a.name, mime: a.mime, data_b64: a.data_b64}})),
      items
    }});
    const d = await r.json();
    if (!r.ok) return sayOr('or-wa-msg', d.message || 'تعذر بدء الإرسال عبر واتساب.', 'bad');
    sayOr('or-wa-msg', 'بدأ الإرسال التلقائي المتدرج عبر واتساب...', 'ok');
    if (waPoll) clearInterval(waPoll);
    pollWaStatus();
    waPoll = setInterval(pollWaStatus, 1500);
  }} catch (e) {{ sayOr('or-wa-msg', e.message, 'bad'); }}
}});
$('or-wa-stop').addEventListener('click', () => {{
  api('POST', '/api/v1/outreach/whatsapp/stop', {{}}).then(() => pollWaStatus()).catch(() => {{}});
}});
(function () {{  // update notice: GitHub's latest release once a day, shown only when it is newer than this copy
  const key = 'gmskit-update', day = 86400000, mine = '{version}';
  const num = v => (String(v).replace(/^v/, '').split('.').slice(0, 3).map(x => parseInt(x, 10) || 0));
  const newer = (a, b) => {{ const x = num(a), y = num(b); for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] > y[i]; return false; }};
  function show(tag) {{
    if (!/^v?\\d+\\.\\d+\\.\\d+/.test(tag || '') || !newer(tag, mine)) return;
    $('up-v').textContent = String(tag).replace(/^v/, '').slice(0, 20);
    $('up-link').href = '{repo}/releases/tag/' + encodeURIComponent(tag);
    $('update').hidden = false;
  }}
  try {{
    const c = JSON.parse(localStorage.getItem(key) || 'null');
    if (c && Date.now() - c.t < day) return show(c.tag);
  }} catch (e) {{}}
  fetch('{releases}', {{cache: 'no-store', credentials: 'omit', headers: {{Accept: 'application/vnd.github+json'}}}})
    .then(r => r.ok ? r.json() : null).then(d => {{
      if (!d || typeof d.tag_name !== 'string') return;
      show(d.tag_name);
      try {{ localStorage.setItem(key, JSON.stringify({{t: Date.now(), tag: d.tag_name}})); }} catch (e) {{}}
    }}).catch(() => {{}});
}})();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "gmskit-engine"
    sys_version = ""
    timeout = 30  # a client that stalls mid-body or idles on keep-alive would otherwise pin a thread for good

    def log_message(self, fmt, *args):  # errors are logged by reply(); polls would flood the log
        pass

    def reply(self, code, body=b"", ctype="application/json", headers=()):
        if ctype == "application/json":
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Engine", MARK)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        if self.close_connection:  # tell the client too, so it never reuses the socket
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        if code >= 400:
            log(f"{self.command} {self.path.split('?')[0]!r} -> {code}")  # repr: no control characters in the log

    def fail(self, code, message):
        if self.command != "GET":  # a refused POST or DELETE may leave its body unread on the socket
            self.close_connection = True
        self.reply(code, {"code": code, "message": message})

    def guard(self):
        """Host (DNS rebinding) and Origin (cross-site posts) checks, plus the optional key."""
        host = self.headers.get("Host", "")
        if not HOST_OK.match(host):
            self.close_connection = True
            self.fail(421, "this engine answers to localhost only")
            return False
        origin = self.headers.get("Origin")  # only this page: a dev server on another local port is another site
        if origin is not None and not (ORIGIN_OK.match(origin) and origin.split("://", 1)[1].lower() == host.lower()):
            self.close_connection = True
            self.fail(403, "requests from other websites are refused")
            return False
        key, path = self.server.api_key, self.path.split("?")[0]
        if key and path not in ("/", "/api/docs", "/api/openapi.json") and not hmac.compare_digest(
                self.headers.get("X-API-Key", "").encode("latin-1", "replace"), key.encode()):  # headers arrive as latin-1
            self.fail(401, "missing or wrong X-API-Key")
            return False
        return True

    def body(self, max_bytes=MAX_BODY):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self.close_connection = True
            self.fail(411, "send a Content-Length")
            return _REPLIED
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= max_bytes:
            self.close_connection = True
            mb = max(1, max_bytes >> 20)
            self.fail(413 if n > max_bytes else 400, f"the body must be {mb} MB or less")
            return _REPLIED
        try:
            return json.loads(self.rfile.read(n) or b"null")
        except (ValueError, RecursionError):  # bad JSON, bad UTF-8, or nested too deep to parse
            self.fail(400, "the body is not valid JSON")
            return _REPLIED

    def download(self, jid, query=""):
        data = self.server.store.read_csv(jid) if JOB_ID.match(jid or "") else None
        name = file_name(self.server.store.get(jid) if data is not None else None, jid or "")
        if data is None:
            return self.fail(404, "no results for this job (yet)")
        fmt = urllib.parse.parse_qs(query).get("format", ["csv"])[0]
        if fmt == "json":  # the same rows, every value a string, as in the CSV
            rows = list(csv.DictReader(io.StringIO(data.decode("utf-8", "replace"))))
            return self.reply(200, json.dumps(rows, ensure_ascii=False).encode(), "application/json; charset=utf-8",
                              [("Content-Disposition", f'attachment; filename="{name}.json"')])
        if fmt == "leads":
            return self.reply(200, jobs.leads_csv(data), "text/csv; charset=utf-8",
                              [("Content-Disposition", f'attachment; filename="{name}-leads.csv"')])
        if fmt == "xlsx":
            return self.reply(200, jobs.leads_xlsx(data),
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                              [("Content-Disposition", f'attachment; filename="{name}-leads.xlsx"')])
        if fmt != "csv":
            return self.fail(400, "format must be csv, leads, xlsx or json")
        self.reply(200, jobs.guard_csv(data), "text/csv; charset=utf-8",  # a spreadsheet opens it: no formulas
                   [("Content-Disposition", f'attachment; filename="{name}.csv"')])

    def outreach_runner(self):
        runner = getattr(self.server, "outreach", None)
        if runner is None:
            runner = outreach.OutreachRunner(log)
            self.server.outreach = runner
        return runner

    def wa_runner(self):
        runner = getattr(self.server, "wa_outreach", None)
        if runner is None:
            runner = outreach.WhatsAppRunner(log)
            self.server.wa_outreach = runner
        return runner

    def do_GET(self):
        if not self.guard():
            return
        path, _, query = self.path.partition("?")
        store = self.server.store
        if path == "/api/v1/jobs":  # null when empty, as before: the docs' health check
            return self.reply(200, [jobs.public(j) for j in store.all()] or None)
        if path == "/api/v1/outreach/status":
            return self.reply(200, self.outreach_runner().status())
        if path == "/api/v1/outreach/whatsapp/status":
            wa = self.wa_runner()
            return self.reply(200, {"connection": wa.connection_status(), "job": wa.status()})
        m = JOB_PATH.match(path)
        if m:
            if m.group(2) == "/download":
                return self.download(m.group(1), query)
            if m.group(2) == "/leads":
                data = store.read_csv(m.group(1))
                if data is None:
                    return self.fail(404, "no results for this job (yet)")
                leads = outreach.prepare_leads(data, store.outreach_history())
                return self.reply(200, {
                    "job_id": m.group(1),
                    "total": len(leads),
                    "with_email": sum(1 for l in leads if l["email"]),
                    "with_whatsapp": sum(1 for l in leads if l["whatsapp_url"]),
                    "leads": leads,
                })
            job = store.get(m.group(1))
            return self.reply(200, jobs.public(job)) if job else self.fail(404, "job not found")
        if path == "/download":  # the old web UI's download link
            return self.download(urllib.parse.parse_qs(query).get("id", [""])[0], query)
        if path == "/api/docs":
            nonce = secrets.token_urlsafe(16)
            csp = f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            return self.reply(200, docs_page(nonce).encode(), "text/html; charset=utf-8",
                              [("Content-Security-Policy", csp)])
        if path == "/api/v1/cities":
            return self.reply(200, find_cities(urllib.parse.parse_qs(query).get("q", [""])[0][:100]))
        if path == "/api/openapi.json":
            return self.reply(200, OPENAPI)
        if path == "/":
            nonce = secrets.token_urlsafe(16)
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                   "connect-src 'self' https://raw.githubusercontent.com https://api.github.com; img-src 'self' data:; "
                   "form-action 'self'; base-uri 'none'; "
                   "frame-ancestors 'none'")
            page = PAGE.format(nonce=nonce, version=VERSION, repo=REPO, sponsors=SPONSORS, releases=RELEASES, types=TYPES_JS,
                               sectors=SECTORS_JS, categories=CATEGORIES).encode()
            return self.reply(200, page, "text/html; charset=utf-8", [("Content-Security-Policy", csp)])
        self.fail(404, "not found")

    do_HEAD = do_GET  # the same headers (X-Engine included), no body

    def do_POST(self):
        if not self.guard():
            return
        path = self.path.split("?")[0]
        if path == "/api/v1/outreach/stop":
            stopped = self.outreach_runner().stop()
            return self.reply(200, {"stopped": stopped})
        if path == "/api/v1/outreach/whatsapp/stop":
            stopped = self.wa_runner().stop()
            return self.reply(200, {"stopped": stopped})
        if path == "/api/v1/outreach/whatsapp/connect":
            try:
                return self.reply(200, self.wa_runner().connect())
            except Exception as e:
                return self.fail(500, f"تعذر فتح نافذة WhatsApp Web: {e}")
        if path == "/api/v1/outreach/whatsapp/close":
            try:
                self.wa_runner().close_browser()
                return self.reply(200, {"closed": True})
            except RuntimeError as e:
                return self.fail(409, str(e))
        if path not in ("/api/v1/jobs", "/api/v1/outreach/generate", "/api/v1/outreach/send",
                        "/api/v1/outreach/mark", "/api/v1/outreach/whatsapp/send"):
            return self.fail(404, "not found")
        limit = MAX_MEDIA_BODY if path in ("/api/v1/outreach/send", "/api/v1/outreach/whatsapp/send") else MAX_BODY
        body = self.body(max_bytes=limit)
        if body is _REPLIED:
            return
        if path == "/api/v1/outreach/whatsapp/send":
            if not isinstance(body, dict):
                return self.fail(422, "JSON object expected")
            try:
                st = self.wa_runner().start(
                    self.server.store,
                    body.get("job_id") or "",
                    body.get("items"),
                    delay_sec=body.get("delay_sec", 45),
                    max_count=body.get("max_count", 20),
                    skip_sent=body.get("skip_sent", True),
                    attachments=body.get("attachments"),
                )
            except ValueError as e:
                return self.fail(422, str(e))
            except RuntimeError as e:
                return self.fail(409, str(e))
            return self.reply(202, st)
        if path == "/api/v1/outreach/mark":
            if not isinstance(body, dict):
                return self.fail(422, "JSON object expected")
            self.server.store.log_outreach(
                body.get("channel") or "whatsapp",
                body.get("recipient") or "",
                body.get("job_id") or "",
                body.get("title") or "",
                "opened",
            )
            return self.reply(200, {"ok": True})
        if path == "/api/v1/outreach/generate":
            if not isinstance(body, dict):
                return self.fail(422, "JSON object expected")
            jid = body.get("job_id") or ""
            data = self.server.store.read_csv(jid) if JOB_ID.match(jid) else None
            if data is None:
                return self.fail(404, "no results for this job (yet)")
            leads = outreach.prepare_leads(data, self.server.store.outreach_history())
            try:
                res = outreach.generate_messages(
                    leads,
                    provider=body.get("provider") or "template",
                    offer=body.get("offer") or "",
                    template=body.get("template") or "",
                    subject_template=body.get("subject_template") or "",
                    language=body.get("language") or "ar",
                    api_key=body.get("api_key") or "",
                    model=body.get("model") or "",
                    base_url=body.get("base_url") or "",
                )
            except ValueError as e:
                return self.fail(422, str(e))
            return self.reply(200, res)
        if path == "/api/v1/outreach/send":
            if not isinstance(body, dict):
                return self.fail(422, "JSON object expected")
            try:
                st = self.outreach_runner().start(
                    self.server.store,
                    body.get("job_id") or "",
                    body.get("items"),
                    body.get("sender_email") or "",
                    body.get("app_password") or "",
                    delay_sec=body.get("delay_sec", 15),
                    max_count=body.get("max_count", 25),
                    skip_sent=body.get("skip_sent", True),
                    attachments=body.get("attachments"),
                )
            except ValueError as e:
                return self.fail(422, str(e))
            except RuntimeError as e:
                return self.fail(409, str(e))
            return self.reply(202, st)
        try:
            name, data = jobs.validate(body)
        except ValueError as e:
            return self.fail(422, str(e))
        try:
            jid = self.server.store.create(name, data)
        except (UnicodeEncodeError, ValueError) as e:  # validate() keeps these out; a belt for the braces
            return self.fail(422, f"invalid body: {e}")
        except sqlite3.Error as e:  # a full disk or a locked database: answer, do not drop the connection
            return self.fail(500, f"could not store the job: {e}")
        self.server.worker.wake.set()
        log(f"job {jid} created: {len(data['keywords'])} keyword(s)")
        self.reply(201, {"id": jid})

    def do_DELETE(self):
        if not self.guard():
            return
        m = JOB_PATH.match(self.path.split("?")[0])
        if not m or m.group(2):
            return self.fail(404, "not found")
        if not self.server.store.delete(m.group(1)):  # delete first: a job claimed after the cancel sees it is gone
            return self.fail(404, "job not found")
        self.server.worker.cancel(m.group(1))
        log(f"job {m.group(1)} deleted")
        self.reply(200, {"message": "deleted"})


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # on Windows SO_REUSEADDR would let a second server share the port
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind also calls socket.getfqdn(), a reverse DNS lookup that took over
        # 30 s on a macOS runner before the engine could answer. The name is never used here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def port_taken(port):
    """True if something answers on 127.0.0.1:port. With SO_REUSEADDR, macOS lets a new server bind
    127.0.0.1:port while another listens on *:port (the Docker engine), and takes its traffic."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


class Server6(Server):
    address_family = socket.AF_INET6


def lock_data(folder):
    """An exclusive lock on <folder>/engine.lock, held for the engine's life: a second engine on the same
    data (serve.py --port N by hand) would flip the first one's job to pending and cut its CSV."""
    os.makedirs(folder, exist_ok=True)
    f = open(os.path.join(folder, "engine.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise OSError("its engine.lock is held")
    return f


def in_container():
    """True inside a Docker or Podman container (each leaves its marker file at the root)."""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def make_servers(port, store, worker, api_key="", host="127.0.0.1", outreach_runner=None, wa_runner=None):
    """The server on host:port. On 127.0.0.1 also one on [::1]:port when this machine has IPv6
    loopback (Windows tries ::1 first for "localhost" and waits ~2 s before falling back)."""
    if port and port_taken(port):
        raise OSError(f"something already listens on port {port}")
    runner = outreach_runner or outreach.OutreachRunner(log)
    wa = wa_runner or outreach.WhatsAppRunner(log)
    servers = [Server((host, port), Handler)]
    if host == "127.0.0.1":
        try:
            servers.append(Server6(("::1", servers[0].server_address[1]), Handler))
        except OSError:
            pass
    for s in servers:
        s.store, s.worker, s.api_key, s.outreach, s.wa_outreach = store, worker, api_key, runner, wa
    return servers


def main():
    ap = argparse.ArgumentParser(description="The kit's Google Maps engine (local HTTP API and web UI).")
    ap.add_argument("--port", type=int, help="default: SCRAPER_PORT from the environment or .env, else 8080")
    ap.add_argument("--data", default=os.path.join(browser.HOME, "data"), help="jobs and results folder")
    ap.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "0.0.0.0"),
                    help="0.0.0.0 is for the Docker image only, where Docker publishes the port on the "
                         "host's 127.0.0.1 (default: 127.0.0.1)")
    a = ap.parse_args()
    if a.host != "127.0.0.1" and not in_container():
        # On a laptop or server 0.0.0.0 opens the engine to the network: the Host check stops DNS
        # rebinding from a browser, not a machine that sends "Host: localhost" itself.
        sys.exit("✗ --host 0.0.0.0 is for the Docker image only. On this machine the engine listens on "
                 "127.0.0.1, which keeps other machines out.")
    env = read_env()
    try:
        port = a.port or int(env["SCRAPER_PORT"] or 8080)
    except ValueError:
        sys.exit(f"✗ SCRAPER_PORT is not a number: {env['SCRAPER_PORT']!r}")
    browser.make_home()
    browser.sweep_profiles()
    try:
        hold = lock_data(a.data)  # noqa: F841 - held for the engine's life
    except OSError as e:
        sys.exit(f"✗ Another engine already uses {a.data}: {e}. Stop it first (python3 scripts/engine.py stop, "
                 "or docker compose stop).")
    store = jobs.Store(a.data)
    headless = env["SCRAPER_HEADLESS"].strip().lower() not in ("0", "false", "no", "off")
    worker = jobs.Worker(store, log, headless=headless)
    outreach_runner = outreach.OutreachRunner(log)
    wa_runner = outreach.WhatsAppRunner(log)
    try:
        servers = make_servers(port, store, worker, env["SCRAPER_API_KEY"], a.host,
                               outreach_runner=outreach_runner, wa_runner=wa_runner)
    except OSError as e:
        sys.exit(f"✗ Cannot listen on {a.host}:{port}: {e}")
    # Only now: an engine that cannot bind (another one runs on this data) must not touch its jobs.
    resumed, failed = store.recover()
    if resumed:
        log(f"{resumed} job(s) were still working when the engine last stopped: they resume from their last "
            "finished keyword")
    if failed:
        log(f"{failed} job(s) stopped mid-run {jobs.MAX_RESUMES + 1} times: marked failed, rows kept")
    try:
        imported = store.import_kit1(os.path.join(browser.HOME, "kit1"), log)
    except Exception as e:  # the old jobs never stop the engine from starting
        imported = 0
        log(f"kit 1.x jobs not imported, tried again on the next start: {type(e).__name__}: {e}")
    if imported:
        log(f"{imported} job(s) from kit 1.x imported with their results")
    worker.start()
    chrome = browser.find_chrome()
    where = f"http://localhost:{port}" if a.host == "127.0.0.1" else \
        f"{a.host}:{port} in this container, published on the host's 127.0.0.1"
    log(f"engine {VERSION} on {where} (browser: {chrome or 'none found'}{'' if headless else ', as a window'}"
        f"{', API key required' if env['SCRAPER_API_KEY'] else ''})")
    if not headless and browser.always_headless(chrome):
        log("SCRAPER_HEADLESS=0 is set, but the only browser is the downloaded headless shell, which cannot "
            "open a window: install Google Chrome (or Chromium, Edge, Brave) for window mode")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if hasattr(signal, "SIGBREAK"):  # Windows: scripts/engine.py stop sends Ctrl-Break to the engine's group
        signal.signal(signal.SIGBREAK, lambda *_: sys.exit(0))
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    code = 0
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        log(f"engine crashed: {type(e).__name__}: {e}")
        code = 1
    finally:
        wa_runner.shutdown(wait=2)
        outreach_runner.shutdown(wait=2)
        worker.shutdown(wait=8)  # the job in progress saves its place and resumes on the next start
        log("engine stopped")
        # Website-pass threads may still be inside a fetch (up to SITE_HARD s each); the interpreter
        # would wait for them before closing the socket. The job is already saved: leave now.
        os._exit(code)


if __name__ == "__main__":
    main()
