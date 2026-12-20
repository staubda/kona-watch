"""Nightly used Hyundai Kona Electric watcher.

Collects listings from Autotrader (nationwide), CarMax and Carvana with a real
headless browser, filters them against config.json, checks each candidate on
the selling dealer's own website, remembers every VIN between runs
(data/state.json), and posts a report as a GitHub issue.

Run locally:  python watch.py            (needs: pip install -r requirements.txt
                                          and: python -m playwright install chromium)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
import traceback
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "config.json").read_text())
STATE_PATH = ROOT / "data" / "state.json"
DEBUG_DIR = ROOT / "debug"
REPORT_PATH = ROOT / "report.md"

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
VIN_KEYS = {"vin", "vehicleidentificationnumber", "vinnumber"}
TODAY = dt.datetime.now(dt.timezone(dt.timedelta(hours=-8))).date()

BAY_AREA_CITIES = {
    "san francisco", "oakland", "berkeley", "san rafael", "novato", "corte madera", "mill valley",
    "petaluma", "santa rosa", "napa", "vallejo", "fairfield", "vacaville", "concord", "walnut creek",
    "pleasanton", "dublin", "livermore", "hayward", "fremont", "san leandro", "richmond", "el cerrito",
    "daly city", "colma", "south san francisco", "san mateo", "burlingame", "redwood city",
    "san carlos", "belmont", "palo alto", "mountain view", "sunnyvale", "santa clara", "san jose",
    "milpitas", "union city", "newark", "san bruno", "millbrae", "pittsburg", "antioch", "martinez",
    "pleasant hill", "danville", "san ramon", "sonoma", "rohnert park", "benicia", "alameda",
    "emeryville", "cupertino", "los gatos", "campbell", "gilroy", "morgan hill",
}

debug: dict = {"started": dt.datetime.utcnow().isoformat() + "Z", "pages": [], "errors": []}


# ----------------------------------------------------------------------------
# Generic extraction of vehicle records from any JSON a page contains
# ----------------------------------------------------------------------------

def walk_vehicles(obj, out: list, depth: int = 0):
    """Find every dict that carries a VIN, anywhere in a JSON tree."""
    if depth > 40:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in VIN_KEYS and isinstance(v, str) and VIN_RE.match(v.strip().upper()):
                out.append(obj)
                break
        for v in obj.values():
            if isinstance(v, (dict, list)):
                walk_vehicles(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                walk_vehicles(v, out, depth + 1)


def flatten(d, prefix: str = "", depth: int = 0, out=None):
    if out is None:
        out = []
    if depth > 4:
        return out
    if isinstance(d, dict):
        for k, v in d.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                flatten(v, p, depth + 1, out)
            else:
                out.append((p.lower(), v))
    elif isinstance(d, list):
        for i, v in enumerate(d[:20]):
            flatten(v, f"{prefix}[{i}]", depth + 1, out)
    return out


def last_key(path: str) -> str:
    return re.sub(r"\[\d+\]", "", path).split(".")[-1]


def to_number(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"-?\d[\d,]*\.?\d*", v.replace("$", ""))
        if m:
            try:
                return float(m.group(0).replace(",", ""))
            except ValueError:
                return None
    return None


def pick(flat, keys, *, parent_hint=None, number=False, lo=None, hi=None, avoid=()):
    for want in keys:
        for path, v in flat:
            if last_key(path) != want:
                continue
            if any(a in path for a in avoid):
                continue
            if parent_hint and not any(h in path for h in parent_hint):
                continue
            if number:
                n = to_number(v)
                if n is None or (lo is not None and n < lo) or (hi is not None and n > hi):
                    continue
                return n
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return v
    return None


PRICE_KEYS = ["saleprice", "internetprice", "sellingprice", "finalprice", "listprice", "price",
              "derivedprice", "displayprice", "baseprice", "msrp"]
MILE_KEYS = ["mileage", "odometer", "miles", "mileagevalue", "odometerreading", "value"]


def normalize(raw: dict, source: str, page_url: str) -> dict:
    flat = flatten(raw)
    vin = None
    for k, v in raw.items():
        if k.lower() in VIN_KEYS and isinstance(v, str):
            vin = v.strip().upper()
    price = pick(flat, PRICE_KEYS, number=True, lo=5000, hi=90000,
                 avoid=("monthly", "payment", "lease", "msrp", "fee", "downpayment"))
    miles = pick(flat, ["mileage", "odometer", "miles", "mileagevalue", "odometerreading"],
                 number=True, lo=0, hi=400000)
    if miles is None:
        miles = pick(flat, ["value"], parent_hint=("mileage", "odometer"), number=True, lo=0, hi=400000)
    year = pick(flat, ["year", "modelyear", "modeldate", "vehiclemodeldate"], number=True, lo=2000, hi=2030)
    trim_txt = " ".join(str(x) for x in [
        pick(flat, ["trim", "trimname", "vehicleconfiguration", "style", "series"]),
        pick(flat, ["name"], parent_hint=("trim",)),
        pick(flat, ["title", "name", "heading", "description"], avoid=("owner", "dealer", "seller", "make", "brand")),
    ] if x)
    interior = pick(flat, ["interiorcolor", "vehicleinteriorcolor", "interiorcolorname", "interior",
                           "genericinteriorcolor", "interiorgenericcolor"])
    if interior is None:
        interior = pick(flat, ["name", "description", "color"], parent_hint=("interior",))
    exterior = pick(flat, ["exteriorcolor", "exteriorcolorname", "color", "exterior"],
                    avoid=("interior",))
    dealer = pick(flat, ["name", "dealername", "displayname"], parent_hint=("owner", "dealer", "seller", "store"))
    if dealer is None:
        dealer = pick(flat, ["dealername", "storename", "sellername"])
    city = pick(flat, ["city", "addresslocality", "storecity"])
    state = pick(flat, ["state", "addressregion", "statecode", "storestate"])
    distance = pick(flat, ["distance", "distancefromsearch", "distancemiles"], number=True, lo=0, hi=6000)
    phone = pick(flat, ["phone", "phonenumber", "telephone"])
    certified = False
    for path, v in flat:
        lk = last_key(path)
        if ("certified" in lk or lk in ("cpo", "iscpo")) and v is True:
            certified = True
        if isinstance(v, str) and re.search(r"\bcertified\b", v, re.I) and lk in (
                "listingtype", "type", "condition", "certificationtype", "title", "badge", "name"):
            certified = True
    website = None
    for path, v in flat:
        if isinstance(v, str) and v.startswith("http") and any(w in path for w in ("website", "homepage", "dealerurl", "dealersite")):
            website = v
            break
    url = None
    for path, v in flat:
        if isinstance(v, str) and any(last_key(path) == k for k in ("vdpurl", "detailurl", "url", "href", "link", "permalink")):
            if v.startswith("/") or v.startswith("http"):
                if "image" in v or v.endswith((".jpg", ".png", ".webp")):
                    continue
                url = v
                break
    if url and url.startswith("/"):
        p = urlparse(page_url)
        url = f"{p.scheme}://{p.netloc}{url}"
    blob = json.dumps(raw).lower()
    status_flags = [w for w in ("sold", "sale pending", "pending", "on hold", "in transit", "pre-order",
                                "preorder", "coming soon", "reserved") if re.search(rf"\b{re.escape(w)}\b", blob)]
    return {
        "vin": vin, "source": source, "price": price, "miles": miles,
        "year": int(year) if year else None, "trim_text": trim_txt, "interior": interior,
        "exterior": exterior, "dealer": dealer, "city": city, "state": state, "distance": distance,
        "phone": phone, "certified": certified, "dealer_website": website, "url": url,
        "flags": status_flags, "electric_hint": ("electric" in blob or '"ev"' in blob),
    }


def merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        if k == "flags":
            out["flags"] = sorted(set(a.get("flags", [])) | set(v or []))
        elif k == "certified":
            out["certified"] = a.get("certified") or v
        elif out.get(k) in (None, "", []) and v not in (None, "", []):
            out[k] = v
    return out


# ----------------------------------------------------------------------------
# Browser
# ----------------------------------------------------------------------------

def json_blobs_from_html(html: str) -> list:
    blobs = []
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", html, re.S | re.I):
        body = m.group(1).strip()
        if not body or len(body) < 50:
            continue
        candidates = []
        if body[0] in "[{":
            candidates.append(body)
        for am in re.finditer(r"=\s*(\{.*\}|\[.*\])\s*;?\s*$", body, re.S):
            candidates.append(am.group(1))
        for c in candidates:
            try:
                blobs.append(json.loads(c))
            except Exception:
                continue
    return blobs


BLOCK_MARKERS = ("access denied", "just a moment", "are you a robot", "verify you are human",
                 "request unsuccessful", "pardon our interruption", "captcha")


class Browser:
    def __init__(self, pw):
        # Plain headless Chrome. No attempt to disguise automation: sites that
        # block bots are reported as BLOCKED and skipped.
        self.b = pw.chromium.launch(headless=True)
        self.ctx = self.b.new_context(viewport={"width": 1366, "height": 900}, locale="en-US",
                                      timezone_id="America/Los_Angeles")

    def load(self, url: str, source: str, wait_ms: int = 4000, scroll: bool = True) -> dict:
        """Open a page; return its text, HTML and every vehicle record found in its JSON."""
        page = self.ctx.new_page()
        json_payloads = []

        def on_response(resp):
            try:
                ct = resp.headers.get("content-type", "")
                if "json" in ct and resp.request.resource_type in ("xhr", "fetch"):
                    body = resp.text()
                    if "vin" in body.lower() and len(body) < 8_000_000:
                        json_payloads.append(json.loads(body))
            except Exception:
                pass

        page.on("response", on_response)
        info = {"url": url, "source": source, "status": None, "title": None, "blocked": False,
                "vehicle_records": 0, "json_responses_with_vin": 0, "error": None}
        html, text = "", ""
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            info["status"] = resp.status if resp else None
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(wait_ms)
            if scroll:
                for _ in range(6):
                    page.mouse.wheel(0, 2500)
                    page.wait_for_timeout(700)
            html = page.content()
            text = page.inner_text("body")[:400000]
            info["title"] = page.title()
        except Exception as e:  # noqa: BLE001
            info["error"] = f"{type(e).__name__}: {e}"[:300]
        finally:
            page.close()
        low = (info["title"] or "").lower() + " " + text[:3000].lower()
        info["blocked"] = (any(m in low for m in BLOCK_MARKERS) or (info["status"] or 0) in (403, 429)
                           or ("currently unavailable" in low and "incident number" in low))
        raws: list = []
        for blob in json_blobs_from_html(html) + json_payloads:
            walk_vehicles(blob, raws)
        info["json_responses_with_vin"] = len(json_payloads)
        info["vehicle_records"] = len(raws)
        info["text_len"] = len(text)
        info["text_sample"] = text[:1500]
        info["raw_samples"] = [json.dumps(r)[:2500] for r in raws[:2]]
        debug["pages"].append(info)
        return {"html": html, "text": text, "raws": raws, "info": info}


# ----------------------------------------------------------------------------
# Classification helpers
# ----------------------------------------------------------------------------

def trim_of(v: dict):
    t = (v.get("trim_text") or "")
    if re.search(r"\blimited\b", t, re.I):
        return "Limited"
    if re.search(r"\bSEL\b", t, re.I):
        return "SEL"
    if re.search(r"\bSE\b", t):
        return "SE"
    return None


def interior_class(interior):
    if not interior:
        return "unknown"
    s = interior.lower()
    if any(w in s for w in CONFIG["light_interior_words"]):
        return "light"
    if any(w in s for w in CONFIG["dark_interior_words"]):
        return "dark"
    if "dark" in s:
        return "dark"
    if "gray" in s or "grey" in s:
        return "light"  # Hyundai's plain "Gray" is the light gray interior
    return "unknown"


def is_local(v: dict) -> bool:
    if v.get("distance") is not None:
        return v["distance"] <= CONFIG["local_radius_miles"]
    city = (v.get("city") or "").lower()
    st = (v.get("state") or "").upper()
    return st in ("CA", "") and city in BAY_AREA_CITIES


def shipping_for(v: dict):
    if is_local(v):
        return None
    st = (v.get("state") or "").upper()
    for tier in ("west", "mid"):
        if st in CONFIG["shipping_estimates"][tier]["states"]:
            t = CONFIG["shipping_estimates"][tier]
            return (t["low"], t["high"])
    t = CONFIG["shipping_estimates"]["far"]
    return (t["low"], t["high"])


# ----------------------------------------------------------------------------
# Collection
# ----------------------------------------------------------------------------

def collect(br: Browser) -> tuple[dict, dict]:
    vehicles: dict[str, dict] = {}
    coverage: dict[str, str] = {}

    def add(raws, source, url):
        n = 0
        for r in raws:
            v = normalize(r, source, url)
            if not v["vin"]:
                continue
            n += 1
            vehicles[v["vin"]] = merge(vehicles[v["vin"]], v) if v["vin"] in vehicles else v
        return n

    # Autotrader: up to 4 pages of 100
    at_total, at_blocked = 0, False
    seen_before = 0
    for first in (0, 100, 200, 300):
        url = CONFIG["sources"]["autotrader"].format(first=first)
        res = br.load(url, "autotrader")
        if res["info"]["blocked"]:
            at_blocked = True
            break
        at_total += add(res["raws"], "autotrader", url)
        m = re.search(r"([\d,]+)\s+Matches", res["text"], re.I)
        if m:
            coverage["autotrader_matches"] = m.group(1)
        if len(vehicles) == seen_before:
            break
        seen_before = len(vehicles)
        if m and first + 100 >= int(m.group(1).replace(",", "")):
            break
    coverage["autotrader"] = "BLOCKED" if at_blocked else f"{at_total} records"

    if at_blocked or at_total == 0:
        kb_total, kb_blocked, seen_before = 0, False, len(vehicles)
        for first in (0, 100, 200, 300):
            url = CONFIG["sources"]["kbb"].format(first=first)
            res = br.load(url, "kbb")
            if res["info"]["blocked"]:
                kb_blocked = True
                break
            kb_total += add(res["raws"], "kbb", url)
            if len(vehicles) == seen_before:
                break
            seen_before = len(vehicles)
        coverage["kbb (backup)"] = "BLOCKED" if kb_blocked else f"{kb_total} records"

    # Hand-added leads (any car seen anywhere); checked on the dealer's site every run
    leads_path = ROOT / "leads.json"
    if leads_path.exists():
        for lead in json.loads(leads_path.read_text()):
            vin = lead.get("vin", "").upper()
            if not VIN_RE.match(vin):
                continue
            base = {"vin": vin, "source": "lead", "price": None, "miles": None, "year": None, "trim_text": "",
                    "interior": None, "exterior": None, "dealer": None, "city": None, "state": None,
                    "distance": None, "phone": None, "certified": False, "dealer_website": None, "url": None,
                    "flags": [], "electric_hint": True}
            base.update({k: v for k, v in lead.items() if k in base})
            base["vin"] = vin
            vehicles[vin] = merge(vehicles[vin], base) if vin in vehicles else base
        coverage["leads"] = f"{len(json.loads(leads_path.read_text()))} hand-added"

    return vehicles, coverage


def candidates_from(vehicles: dict) -> tuple[list, dict]:
    keep, dropped = [], {"year": 0, "trim": 0, "price": 0, "miles": 0, "light": 0, "incomplete": 0}
    for v in vehicles.values():
        v["trim"] = trim_of(v)
        if v["year"] not in CONFIG["years"]:
            dropped["year"] += 1
            continue
        if v["trim"] not in CONFIG["trims"]:
            dropped["trim"] += 1
            continue
        if v["price"] is None or v["miles"] is None:
            dropped["incomplete"] += 1
            v["note"] = "missing price or miles"
            keep.append(v)  # keep, but report as needing a look
            continue
        if v["price"] > CONFIG["trims"][v["trim"]]["max_price"]:
            dropped["price"] += 1
            continue
        if v["miles"] >= CONFIG["max_miles_exclusive"]:
            dropped["miles"] += 1
            continue
        v["interior_class"] = interior_class(v.get("interior"))
        if v["interior_class"] == "light":
            dropped["light"] += 1
            continue
        keep.append(v)
    return keep, dropped


DEALER_SEARCH_PATTERNS = [
    "/used-vehicles/?q={vin}",                   # Dealer Inspire
    "/used-inventory/index.htm?search={vin}",    # Dealer.com
    "/searchused.aspx?q={vin}",                  # DealerOn
    "/inventory/used?search={vin}",
    "/used-inventory?q={vin}",
]


def verify_on_dealer_site(br: Browser, v: dict) -> None:
    """Sets v['verify'] to confirmed / sold / unconfirmed, with a reason and URL."""
    vin = v["vin"]
    if v["source"] in ("carmax", "carvana"):
        flags = set(v.get("flags") or [])
        if flags & {"sold", "sale pending", "pending", "reserved"}:
            v["verify"], v["verify_why"] = "sold", ",".join(sorted(flags))
        elif flags & {"pre-order", "preorder", "coming soon", "on hold", "in transit"}:
            v["verify"], v["verify_why"] = "unconfirmed", "seller marks it " + ",".join(sorted(flags))
        else:
            v["verify"], v["verify_why"] = "confirmed", f"listed on {v['source']}.com"
        return
    site = v.get("dealer_website")
    if not site:
        v["verify"], v["verify_why"] = "unconfirmed", "dealer website not found in listing"
        return
    p = urlparse(site)
    base = f"{p.scheme or 'https'}://{p.netloc}"
    blocked = 0
    for pat in DEALER_SEARCH_PATTERNS:
        url = base + pat.format(vin=vin)
        res = br.load(url, "dealer", wait_ms=3000, scroll=False)
        if res["info"]["blocked"]:
            blocked += 1
            if blocked >= 2:
                break
            continue
        if res["info"]["error"]:
            continue
        hay = res["html"].upper() + res["text"].upper()
        if vin in hay:
            # Pull dealer-side details for this VIN if the page has them
            for r in res["raws"]:
                d = normalize(r, "dealer", url)
                if d["vin"] == vin:
                    v["dealer_price"] = d["price"]
                    if d.get("interior") and not v.get("interior"):
                        v["interior"] = d["interior"]
                    if d.get("miles") and not v.get("miles"):
                        v["miles"] = d["miles"]
                    break
            if not v.get("interior"):
                m = re.search(r"Interior(?:\s+Color)?\s*:?\s*([A-Za-z /-]{3,30})", res["text"])
                if m:
                    v["interior"] = m.group(1).strip()
            i = res["text"].upper().find(vin)
            window = res["text"][max(0, i - 600): i + 600].lower() if i >= 0 else ""
            if re.search(r"\b(sold|sale pending|pending sale|in transit|on hold)\b", window):
                v["verify"], v["verify_why"], v["verify_url"] = "unconfirmed", "dealer page marks it sold/pending/in transit", url
            else:
                v["verify"], v["verify_why"], v["verify_url"] = "confirmed", "VIN shown on dealer site", url
            return
    if blocked:
        v["verify"], v["verify_why"] = "unconfirmed", f"{p.netloc} blocks automated checks"
    else:
        v["verify"], v["verify_why"] = "unconfirmed", f"VIN not found on {p.netloc} (unknown site layout, or car gone)"


# ----------------------------------------------------------------------------
# State and report
# ----------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"vins": {}, "runs": []}


def fmt_money(x):
    return f"${x:,.0f}" if x is not None else "?"


def fmt_miles(x):
    return f"{x/1000:.1f}K mi" if x is not None else "? mi"


def line_for(v: dict) -> str:
    tag = "**<20K** " if (v.get("miles") or 99999) < CONFIG["preferred_max_miles"] else ""
    loc = ", ".join(x for x in [v.get("city"), v.get("state")] if x) or "location ?"
    dist = f" ({v['distance']:.0f} mi away)" if v.get("distance") is not None else ""
    price = v.get("dealer_price") or v.get("price")
    ship = shipping_for(v)
    ship_txt = f" + ~{fmt_money(ship[0])}-{fmt_money(ship[1])} shipping" if ship else ""
    cert = "certified, " if v.get("certified") else ""
    link = v.get("verify_url") or v.get("url")
    price_txt = f"[{fmt_money(price)}]({link})" if link else fmt_money(price)
    interior = v.get("interior") or "interior unknown"
    return (f"- {tag}{v.get('year')} {v.get('trim')}, {v.get('exterior') or '?'} / {interior}, "
            f"{cert}{fmt_miles(v.get('miles'))}, {price_txt}{ship_txt} — {v.get('dealer') or v['source']}, "
            f"{loc}{dist}. VIN {v['vin']}")


def sort_key(v):
    under = 0 if (v.get("miles") or 99999) < CONFIG["preferred_max_miles"] else 1
    return (under, not v.get("certified"), v.get("dealer_price") or v.get("price") or 99999)


def main() -> int:
    from playwright.sync_api import sync_playwright

    state = load_state()
    DEBUG_DIR.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        br = Browser(pw)
        vehicles, coverage = collect(br)
        cands, dropped = candidates_from(vehicles)
        cands.sort(key=sort_key)
        checks = 0
        for v in cands:
            if checks >= int(os.environ.get("MAX_CHECKS", CONFIG["max_dealer_checks_per_run"])):
                v["verify"], v["verify_why"] = "unconfirmed", "not checked tonight (check limit)"
                continue
            try:
                verify_on_dealer_site(br, v)
            except Exception as e:  # noqa: BLE001
                v["verify"], v["verify_why"] = "unconfirmed", f"check failed: {e}"[:200]
            checks += 1
            v["interior_class"] = interior_class(v.get("interior"))
        br.b.close()

    cands = [v for v in cands if v.get("interior_class") != "light"]
    for v in cands:
        if v.get("dealer_price") and not v.get("price"):
            v["price"] = v["dealer_price"]

    # ---- compare with memory
    today = TODAY.isoformat()
    vins = state["vins"]
    new, drops, still = [], [], []
    for v in cands:
        rec = vins.get(v["vin"])
        price = v.get("dealer_price") or v.get("price")
        if rec is None:
            new.append(v)
            rec = {"first_seen": today, "prices": []}
        else:
            last_price = rec["prices"][-1][1] if rec["prices"] else None
            if price and last_price and last_price - price >= CONFIG["price_drop_alert"]:
                v["was"] = last_price
                drops.append(v)
            still.append(v)
        if price and (not rec["prices"] or rec["prices"][-1][1] != price):
            rec["prices"].append([today, price])
        rec.update({k: v.get(k) for k in ("year", "trim", "miles", "interior", "exterior", "dealer",
                                          "city", "state", "certified", "source", "verify", "url")})
        rec["last_seen"] = today
        rec["missed_runs"] = 0
        rec["active"] = True
        vins[v["vin"]] = rec

    sources_ok = "BLOCKED" not in str(coverage.get("autotrader", "")) and len(vehicles) > 20
    gone = []
    seen_now = {v["vin"] for v in cands}
    for vin, rec in vins.items():
        if rec.get("active") and vin not in seen_now and rec.get("last_seen") != today:
            if sources_ok and vin not in vehicles:
                rec["missed_runs"] = rec.get("missed_runs", 0) + 1
                if rec["missed_runs"] >= 2:
                    rec["active"] = False
                    rec["gone_on"] = today
                    gone.append((vin, rec))

    state["runs"] = (state.get("runs", []) + [{"date": today, "coverage": coverage,
                                                "candidates": len(cands)}])[-60:]
    STATE_PATH.parent.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True))

    # ---- report
    def section(title, items):
        if not items:
            return f"### {title}\nNone.\n"
        return f"### {title}\n" + "\n".join(line_for(v) for v in items) + "\n"

    confirmed = [v for v in cands if v.get("verify") == "confirmed"]
    unconf = [v for v in cands if v.get("verify") != "confirmed"]
    new_conf_local = [v for v in new if v.get("verify") == "confirmed" and is_local(v)]
    new_conf_nat = [v for v in new if v.get("verify") == "confirmed" and not is_local(v)]
    under20 = sum(1 for v in cands if (v.get("miles") or 99999) < CONFIG["preferred_max_miles"])

    parts = [
        f"## Kona Electric watch — {TODAY.strftime('%b %-d')}\n",
        f"{len(cands)} cars match (2024–25 SEL ≤$25K / Limited ≤$29K, <30K mi, interior not light); "
        f"{under20} under 20K mi; {len(confirmed)} confirmed on the seller's own site.\n",
        section("New, confirmed locally", new_conf_local),
        section("New, confirmed nationally (would ship)", new_conf_nat[:8]),
        section("Price drops", drops),
    ]
    if gone:
        parts.append("### Gone (probably sold)\n" + "\n".join(
            f"- {r.get('year')} {r.get('trim')}, {fmt_miles(r.get('miles'))}, {r.get('dealer')}, "
            f"{r.get('city')} {r.get('state')} (last {fmt_money(r['prices'][-1][1]) if r.get('prices') else '?'})"
            for _, r in gone) + "\n")
    parts.append(section("All confirmed matches", confirmed))
    parts.append(section("Unconfirmed — call to check", unconf[:15]))
    if len(unconf) > 15:
        parts.append(f"…and {len(unconf) - 15} more unconfirmed in data/state.json.\n")
    parts.append("### Coverage\n" + ", ".join(f"{k}: {v}" for k, v in coverage.items())
                 + f"; {len(vehicles)} unique VINs seen; dealer checks: {min(len(cands), CONFIG['max_dealer_checks_per_run'])}.\n"
                 + "Dropped: " + ", ".join(f"{k} {n}" for k, n in dropped.items()) + "\n")
    report = "\n".join(parts)
    REPORT_PATH.write_text(report)

    debug["finished"] = dt.datetime.utcnow().isoformat() + "Z"
    debug["coverage"] = coverage
    debug["candidates"] = cands
    (DEBUG_DIR / "last_run.json").write_text(json.dumps(debug, indent=1, default=str)[:3_000_000])

    post_issue(report, len(new_conf_local) + len(new_conf_nat), len(drops), len(gone))
    print(report)
    from collections import Counter
    why = Counter(re.sub(r"[\w.-]+\.(com|net|org|us)", "<site>", v.get("verify_why", "")) for v in cands)
    print("\n=== SUMMARY (send this to Claude) ===")
    print("coverage:", coverage)
    print("vins seen:", len(vehicles), "| matches:", len(cands), "| confirmed:", len(confirmed))
    print("dealer check outcomes:", dict(why))
    sample = vehicles[next(iter(vehicles))] if vehicles else {}
    print("fields present in listings:", sorted(k for k, v in sample.items() if v not in (None, "", [], False)))
    return 0


def post_issue(report: str, n_new: int, n_drops: int, n_gone: int) -> None:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo or os.environ.get("NO_ISSUE"):
        return

    def api(method, path, body=None):
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"null")

    try:
        for iss in api("GET", "/issues?state=open&labels=kona-report&per_page=50") or []:
            api("PATCH", f"/issues/{iss['number']}", {"state": "closed"})
        bits = [f"{n_new} new" if n_new else "", f"{n_drops} price drop{'s' * (n_drops != 1)}" if n_drops else "",
                f"{n_gone} sold" if n_gone else ""]
        summary = ", ".join(b for b in bits if b) or "no changes"
        api("POST", "/issues", {"title": f"Kona watch {TODAY.strftime('%b %-d')}: {summary}",
                                 "body": report[:60000], "labels": ["kona-report"]})
    except Exception:  # noqa: BLE001
        debug["errors"].append("issue: " + traceback.format_exc()[-800:])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        debug["errors"].append(traceback.format_exc())
        DEBUG_DIR.mkdir(exist_ok=True)
        (DEBUG_DIR / "last_run.json").write_text(json.dumps(debug, indent=1, default=str)[:3_000_000])
        raise
