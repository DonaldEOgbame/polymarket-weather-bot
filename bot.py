"""stormedge: a deliberately small Polymarket weather bot.

The whole strategy: when the average of four weather models lands at least
MIN_GAP_F away from a temperature bucket, and NO on that bucket costs 50-80c,
buy a fixed stake of NO and hold it until the market settles.

One background loop trades, one tiny web page shows it, one JSON file remembers it.
"""
import base64
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

log = logging.getLogger("stormedge")
HERE = Path(__file__).parent

# ---- Settings -------------------------------------------------------------
PAPER = os.getenv("PAPER_MODE", "true").strip().lower() != "false"
MODE = "paper" if PAPER else "live"
STAKE = float(os.getenv("STAKE", "2"))            # dollars per trade
MAX_OPEN = int(os.getenv("MAX_OPEN", "4"))        # positions at once
MAX_LOSS = float(os.getenv("MAX_LOSS", "8"))      # stop buying once down this much
BANKROLL = float(os.getenv("STARTING_BANKROLL", "20"))  # paper mode only
SCAN_MINUTES = float(os.getenv("SCAN_MINUTES", "30"))
STATE_PATH = Path(os.getenv("STATE_PATH", "data/state.json"))

# ---- Strategy -------------------------------------------------------------
MIN_GAP_F = 3.0                   # forecast must miss the bucket by this much
MIN_PRICE, MAX_PRICE = 0.50, 0.80  # what we will pay for NO
MAX_SPREAD = 0.05                 # skip books with a wide bid/ask
HIGH_WARM_F = 1.0                 # models run cold on daily highs; nudge them up
FEE_RATE = 0.05                   # taker fee = rate * p * (1-p) per share
MODELS = ("ecmwf_ifs025", "gfs_global", "icon_global", "gem_global")
MIN_MODELS = 3

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
METEO = "https://api.open-meteo.com/v1/forecast"

# city: (lat, lon, station id). Coordinates are the station each market settles
# on, not the city centre. The id must appear in the market's own rules or we skip
# it: forecasting the wrong station was the old bot's most expensive bug.
# Hong Kong is left out because it settles on unrounded tenths, not whole degrees.
STATIONS = {
    "New York": (40.7772, -73.8726, "KLGA"),
    "Chicago": (41.9742, -87.9073, "KORD"),
    "Miami": (25.7932, -80.2906, "KMIA"),
    "Dallas": (32.8471, -96.8518, "KDAL"),
    "Los Angeles": (33.9416, -118.4085, "KLAX"),
    "San Francisco": (37.6213, -122.3790, "KSFO"),
    "Austin": (30.1975, -97.6664, "KAUS"),
    "Houston": (29.6454, -95.2789, "KHOU"),
    "Seattle": (47.4502, -122.3088, "KSEA"),
    "Denver": (39.8467, -104.6562, "KDEN"),
    "Atlanta": (33.6407, -84.4277, "KATL"),
    "Toronto": (43.6777, -79.6248, "CYYZ"),
    "Mexico City": (19.4363, -99.0721, "MMMX"),
    "Panama": (8.9733, -79.5556, "MPMG"),
    "Buenos Aires": (-34.8222, -58.5358, "SAEZ"),
    "Sao Paulo": (-23.4356, -46.4731, "SBGR"),
    "London": (51.5048, 0.0495, "EGLC"),
    "Paris": (48.9694, 2.4414, "LFPB"),
    "Berlin": (52.3667, 13.5033, "EDDB"),
    "Amsterdam": (52.3105, 4.7683, "EHAM"),
    "Helsinki": (60.3172, 24.9633, "EFHK"),
    "Istanbul": (41.2753, 28.7519, "LTFM"),
    "Madrid": (40.4936, -3.5668, "LEMD"),
    "Milan": (45.6306, 8.7231, "LIMC"),
    "Moscow": (55.5915, 37.2615, "UUWW"),
    "Munich": (48.3537, 11.7750, "EDDM"),
    "Warsaw": (52.1657, 20.9671, "EPWA"),
    "Tel Aviv": (32.0114, 34.8867, "LLBG"),
    "Ankara": (40.1281, 32.9951, "LTAC"),
    "Jeddah": (21.6796, 39.1566, "OEJN"),
    "Lagos": (6.5774, 3.3212, "DNMM"),
    "Cape Town": (-33.9648, 18.6017, "FACT"),
    "Tokyo": (35.5523, 139.7798, "RJTT"),
    "Seoul": (37.4602, 126.4407, "RKSI"),
    "Shanghai": (31.1443, 121.8083, "ZSPD"),
    "Beijing": (40.0799, 116.5847, "ZBAA"),
    "Guangzhou": (23.3924, 113.2988, "ZGGG"),
    "Shenzhen": (22.6393, 113.8107, "ZGSZ"),
    "Chengdu": (30.5785, 103.9469, "ZUUU"),
    "Chongqing": (29.7192, 106.6417, "ZUCK"),
    "Wuhan": (30.7838, 114.2081, "ZHHH"),
    "Qingdao": (36.3319, 120.3742, "ZSQD"),
    "Busan": (35.1795, 128.9380, "RKPK"),
    "Taipei": (25.0694, 121.5525, "RCSS"),
    "Singapore": (1.3644, 103.9915, "WSSS"),
    "Kuala Lumpur": (2.7456, 101.7072, "WMKK"),
    "Jakarta": (-6.1256, 106.6559, "WIII"),
    "Manila": (14.5086, 121.0197, "RPLL"),
    "Karachi": (24.9065, 67.1608, "OPKC"),
    "Lucknow": (26.7606, 80.8893, "VILK"),
    "Wellington": (-41.3272, 174.8053, "NZWN"),
}
ALIASES = {"NYC": "New York", "New York City": "New York", "Panama City": "Panama",
           "Seoul (Incheon)": "Seoul"}


# ---- Reading a market -----------------------------------------------------
def parse_question(question, end_date):
    """'Will the highest temperature in Paris be 31°C on July 6?' ->
    dict(city, high, lo, hi, date), or None if it isn't one we understand.

    lo/hi are the settlement edges in °F. Markets settle on whole degrees, so
    '31°C' covers 30.5-31.5°C. None means open-ended."""
    m = re.search(r"(highest|lowest) temperature in (.+?) be (.+) on ([A-Z][a-z]+) (\d{1,2})\b",
                  question)
    if not m:
        return None
    kind, city, bucket, month, day = m.groups()
    city = ALIASES.get(city, city)
    if city not in STATIONS:
        return None
    unit = re.search(r"°\s*([CF])", bucket)
    nums = [float(n) for n in re.findall(r"(?<![\d.])-?\d+(?:\.\d+)?", bucket)]
    if not unit or not nums:
        return None
    if re.search(r"or (below|lower|less|under)", bucket):
        lo, hi = None, nums[0] + 0.5
    elif re.search(r"or (higher|above|more|over)", bucket):
        lo, hi = nums[0] - 0.5, None
    elif re.search(r"below|under|above|over|exceed|least|most|less|more", bucket):
        return None  # unfamiliar wording: don't guess
    elif len(nums) == 2 and nums[0] < nums[1]:
        lo, hi = nums[0] - 0.5, nums[1] + 0.5
    elif len(nums) == 1:
        lo, hi = nums[0] - 0.5, nums[0] + 0.5
    else:
        return None
    if unit.group(1) == "C":
        lo, hi = (None if x is None else x * 9 / 5 + 32 for x in (lo, hi))
    try:
        # The question has no year; take the one that lands nearest the close date.
        when = min((datetime.strptime(f"{month} {day} {end_date.year + d}", "%B %d %Y").date()
                    for d in (-1, 0, 1)), key=lambda x: abs((x - end_date).days))
    except ValueError:
        return None
    return {"city": city, "high": kind == "highest", "lo": lo, "hi": hi, "date": when.isoformat()}


def gap(forecast, lo, hi):
    """°F between the forecast and the nearest bucket edge (negative = inside)."""
    return max(lo - forecast if lo is not None else -999.0,
               forecast - hi if hi is not None else -999.0)


def fee(price, shares):
    return FEE_RATE * price * (1 - price) * shares


def as_list(value):
    return json.loads(value) if isinstance(value, str) else (value or [])


# ---- Network --------------------------------------------------------------
_http = requests.Session()


def get(url, **params):
    for attempt in range(3):
        try:
            r = _http.get(url, params=params, timeout=20)
            if r.status_code != 429 and r.status_code < 500:
                r.raise_for_status()
                return r.json()
            error = RuntimeError(f"{url} returned HTTP {r.status_code}: {r.text[:150]}")
        except (requests.ConnectionError, requests.Timeout) as e:
            error = e
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise error


def fetch_markets():
    """Every open temperature market we can read: a list of dicts."""
    out, now = [], datetime.now(timezone.utc)
    for page in range(20):
        events = get(f"{GAMMA}/events", tag_id=84, active="true", closed="false",
                     limit=100, offset=page * 100,
                     end_date_min=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     end_date_max=(now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        if not events:
            break
        for event in events:
            for m in event.get("markets") or []:
                parsed = read_market(m)
                if parsed:
                    out.append(parsed)
    return out


_wrong_station = set()  # only so each city is logged once


def read_market(m):
    if m.get("closed") or not m.get("active"):
        return None
    try:
        end = date.fromisoformat((m.get("endDate") or m.get("endDateIso") or "")[:10])
        outcomes = [o.lower() for o in as_list(m.get("outcomes"))]
        token = as_list(m.get("clobTokenIds"))[outcomes.index("no")]
    except (ValueError, IndexError):
        return None
    parsed = parse_question(m.get("question") or "", end)
    if not parsed:
        return None
    rules = f"{m.get('description') or ''} {m.get('resolutionSource') or ''}"
    if STATIONS[parsed["city"]][2].lower() not in rules.lower():
        if parsed["city"] not in _wrong_station:
            _wrong_station.add(parsed["city"])
            log.warning("Skipping %s: its rules no longer name %s", parsed["city"],
                        STATIONS[parsed["city"]][2])
        return None
    return {**parsed, "id": m["conditionId"], "token": str(token), "question": m["question"],
            # Selling YES at its best bid is the same trade as buying NO.
            "ask": round(1 - m["bestBid"], 4) if m.get("bestBid") else None}


def fetch_forecasts(cities):
    """{(city, date, is_high): °F}, for days that haven't started there yet."""
    cities = sorted(cities)
    if not cities:
        return {}
    data = get(METEO, latitude=",".join(str(STATIONS[c][0]) for c in cities),
               longitude=",".join(str(STATIONS[c][1]) for c in cities),
               daily="temperature_2m_max,temperature_2m_min", models=",".join(MODELS),
               temperature_unit="fahrenheit", timezone="auto", forecast_days=4)
    data = data if isinstance(data, list) else [data]
    if len(data) != len(cities):
        raise RuntimeError("Open-Meteo returned the wrong number of cities")
    out = {}
    for city, d in zip(cities, data):
        today = datetime.now(timezone.utc) + timedelta(seconds=d["utc_offset_seconds"])
        for i, day in enumerate(d["daily"]["time"]):
            if day <= today.strftime("%Y-%m-%d"):
                continue
            for high in (True, False):
                name = "temperature_2m_max" if high else "temperature_2m_min"
                temps = [(d["daily"].get(f"{name}_{m}") or [])[i:i + 1] for m in MODELS]
                temps = [t[0] for t in temps if t and t[0] is not None]
                if len(temps) >= MIN_MODELS:
                    out[city, day, high] = sum(temps) / len(temps) + (HIGH_WARM_F if high else 0)
    return out


def fetch_book(token):
    """(asks cheapest-first, best bid). The API does not return best-first."""
    book = get(f"{CLOB}/book", token_id=token)
    asks = sorted((float(a["price"]), float(a["size"])) for a in book.get("asks") or [])
    return asks, max((float(b["price"]) for b in book.get("bids") or []), default=0.0)


def fill_from_book(asks, dollars, limit):
    """Shares that `dollars` really buys by walking the book, or None if too thin."""
    left, shares = dollars, 0.0
    for price, size in asks:
        if price > limit:
            break
        spend = min(left, price * size)
        shares += spend / price
        left -= spend
        if left < 1e-9:
            return shares
    return None


def winner(market_id):
    """'YES', 'NO', or None while the market is unsettled."""
    for t in get(f"{CLOB}/markets/{market_id}").get("tokens") or []:
        if t.get("winner"):
            return t["outcome"].upper()
    return None


# ---- Live orders ----------------------------------------------------------
class Wallet:
    """The real Polymarket account. Only ever created in live mode."""

    def __init__(self):
        from py_clob_client_v2.client import ClobClient
        self.sig = int(os.getenv("POLYMARKET_SIG_TYPE", "0"))
        extra = {}
        if self.sig:
            extra = {"signature_type": self.sig, "funder": os.environ["POLYMARKET_FUNDER"]}
        self.client = ClobClient(CLOB, key=os.environ["POLYMARKET_PK"], chain_id=137, **extra)
        self.client.set_api_creds(self.client.create_or_derive_api_key())

    def cash(self):
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=self.sig)
        self.client.update_balance_allowance(params)
        return int(self.client.get_balance_allowance(params)["balance"]) / 1e6

    def buy(self, token, dollars, limit):
        """Fill-and-kill buy, never above `limit`. Returns (shares, dollars spent)."""
        from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType
        order = self.client.create_market_order(MarketOrderArgsV2(
            token_id=token, amount=dollars, side="BUY", price=limit, order_type=OrderType.FAK))
        r = self.client.post_order(order, OrderType.FAK)
        log.info("Order response: %s", r)
        spent, shares = float(r.get("makingAmount") or 0), float(r.get("takingAmount") or 0)
        if not (spent and shares):
            raise RuntimeError(f"no confirmed fill (status: {r.get('status') or 'unknown'})")
        return shares, spent


# ---- The bot --------------------------------------------------------------
class Bot:
    def __init__(self, path=STATE_PATH):
        self.path, self.lock, self.wallet = Path(path), threading.RLock(), None
        # A damaged file raises here on purpose. Starting blank would forget open
        # positions and could buy them twice.
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {}
        for key, default in (("trades", []), ("tried", {}), ("unconfirmed", {}), ("error", None)):
            self.state.setdefault(key, default)
        self.cash = None
        self.save()

    def save(self):
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state))
            os.replace(tmp, self.path)

    def trades(self, is_open):
        return [t for t in self.state["trades"]
                if t["mode"] == MODE and (t["pnl"] is None) == is_open]

    def realised(self):
        return sum(t["pnl"] for t in self.trades(False))

    def refresh_cash(self):
        if PAPER:
            cash = BANKROLL + self.realised() - sum(t["cost"] for t in self.trades(True))
        else:
            self.wallet = self.wallet or Wallet()
            cash = self.wallet.cash()
        self.cash = round(cash, 2)

    def cycle(self):
        """One pass: settle what's finished, then look for new trades."""
        errors = []
        for step in (self.settle, self.refresh_cash, self.enter):
            try:
                step()
            except Exception as e:
                log.exception("%s failed", step.__name__)
                errors.append(f"{step.__name__.replace('_', ' ')}: {e}")
                if step is not self.settle:
                    break  # never trade without knowing the cash balance
        with self.lock:
            self.state["error"] = "; ".join(errors)[:300] or None
            self.state["checked"] = datetime.now(timezone.utc).isoformat()
            self.save()

    def settle(self):
        failed = None
        for t in self.trades(True):
            try:
                result = winner(t["id"])
                if result:
                    with self.lock:
                        t["result"] = result
                        t["pnl"] = round((t["shares"] if result == "NO" else 0) - t["cost"], 4)
                        self.save()
                    log.info("SETTLED %s: %s, P&L $%.2f", t["question"], result, t["pnl"])
                else:
                    t["price_now"] = fetch_book(t["token"])[1] or t.get("price_now")
            except Exception as e:
                failed = e  # one bad market must not block the others
        if failed:
            raise failed

    def candidates(self):
        """Markets where the forecast clearly misses the bucket, widest gap first."""
        # Listed prices lag a little, so enter() rechecks the live order book. Filtering
        # here first saves reading about a thousand books every scan.
        markets = [m for m in fetch_markets() if m["ask"] and MIN_PRICE <= m["ask"] <= MAX_PRICE]
        forecasts = fetch_forecasts({m["city"] for m in markets})
        found = []
        for m in markets:
            f = forecasts.get((m["city"], m["date"], m["high"]))
            if f is not None and gap(f, m["lo"], m["hi"]) >= MIN_GAP_F:
                found.append({**m, "forecast": round(f, 1), "gap": round(gap(f, m["lo"], m["hi"]), 1)})
        log.info("%d markets in our price range, %d far from the forecast", len(markets), len(found))
        return sorted(found, key=lambda m: -m["gap"])

    def can_buy(self):
        # An order whose reply was lost might be a real position, so it holds a slot.
        held = len(self.trades(True)) + sum(k.startswith(MODE) for k in self.state["unconfirmed"])
        return (held < MAX_OPEN and self.realised() > -MAX_LOSS
                and self.cash >= STAKE * (1 + FEE_RATE))

    def enter(self):
        # One trade per city per day. Its buckets all settle on the same weather,
        # so a second one is the same bet twice.
        cutoff = (date.today() - timedelta(days=2)).isoformat()
        for name in ("tried", "unconfirmed"):
            self.state[name] = {k: v for k, v in self.state[name].items() if v >= cutoff}
        if not self.can_buy():
            return
        for m in self.candidates():
            if not self.can_buy():
                return
            key = f"{MODE}|{m['city']}|{m['date']}"
            if key in self.state["tried"]:
                continue
            asks, bid = fetch_book(m["token"])
            if not asks or not MIN_PRICE <= asks[0][0] <= MAX_PRICE or asks[0][0] - bid > MAX_SPREAD:
                continue
            limit = min(MAX_PRICE, round(asks[0][0] + 0.02, 2))
            shares = fill_from_book(asks, STAKE, limit)
            if shares:
                self.buy(m, key, shares, limit)

    def buy(self, m, key, shares, limit):
        with self.lock:
            # Written down BEFORE ordering: if the reply is lost we may already own
            # it, so this city and day is never attempted a second time.
            self.state["tried"][key] = m["date"]
            self.save()
        spent = STAKE
        if not PAPER:
            try:
                shares, spent = self.wallet.buy(m["token"], STAKE, limit)
            except Exception as e:
                self.state["unconfirmed"][key] = m["date"]
                self.save()
                raise RuntimeError(f"order unconfirmed for {m['question']}: {e}") from e
        price = spent / shares
        with self.lock:
            self.state["trades"].append({
                "mode": MODE, "id": m["id"], "token": m["token"], "question": m["question"],
                "date": m["date"], "side": "NO", "lo": m["lo"], "hi": m["hi"],
                "forecast": m["forecast"], "gap": m["gap"],
                "price": round(price, 4), "shares": round(shares, 4),
                "cost": round(spent + fee(price, shares), 4), "price_now": None,
                "opened": datetime.now(timezone.utc).isoformat(), "result": None, "pnl": None})
            self.save()
        log.info("BOUGHT NO %s at %.2f (forecast %.1fF)", m["question"], price, m["forecast"])
        self.refresh_cash()

    def summary(self):
        """Everything the page shows."""
        with self.lock:
            opened, closed = self.trades(True), self.trades(False)
            staked = sum(t["cost"] for t in closed)
            alerts = []
            if self.realised() <= -MAX_LOSS:
                alerts.append(f"Stopped buying: the ${MAX_LOSS:g} loss limit was reached.")
            for k in self.state["unconfirmed"]:
                mode, city, day = k.split("|")
                if mode == MODE:
                    alerts.append(f"An order for {city} on {day} may or may not have filled. "
                                  "Check Polymarket.")
            if self.state["error"]:
                alerts.append(self.state["error"])
            return json.loads(json.dumps({
                "mode": MODE, "cash": self.cash, "pnl": round(self.realised(), 2),
                "wins": sum(t["pnl"] > 0 for t in closed), "settled": len(closed),
                "roi": self.realised() / staked if staked else None,
                "open": opened, "history": closed[::-1], "alerts": alerts,
                "checked": self.state.get("checked"), "every": SCAN_MINUTES}))

    def run(self):
        while True:
            self.cycle()
            time.sleep(SCAN_MINUTES * 60)


# ---- Web page -------------------------------------------------------------
def make_handler(bot, password):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body=b"", kind="application/json", **headers):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            try:
                raw = base64.b64decode(self.headers.get("Authorization", "").removeprefix("Basic "))
                given = raw.partition(b":")[2]
            except ValueError:
                given = b""
            if hmac.compare_digest(given, password.encode()):
                return True
            self.reply(401, b"Password required", "text/plain",
                       WWW_Authenticate='Basic realm="stormedge"')
            return False

        def do_GET(self):
            if self.path == "/healthz":
                return self.reply(200, b"ok", "text/plain")
            if not self.allowed():
                return
            if self.path == "/":
                self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/favicon.svg":
                self.reply(200, (HERE / "favicon.svg").read_bytes(), "image/svg+xml")
            elif self.path == "/api":
                self.reply(200, json.dumps(bot.summary()).encode())
            else:
                self.reply(404)

        def log_message(self, *args):
            pass

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    password = os.getenv("DASHBOARD_PASSWORD")
    if not password:
        password = secrets.token_urlsafe(9)
        log.warning("DASHBOARD_PASSWORD is not set. Password for this run: %s", password)
    bot = Bot()
    threading.Thread(target=bot.run, daemon=True).start()
    port = int(os.getenv("PORT", "7777"))
    log.info("stormedge (%s) on http://localhost:%d", MODE, port)
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(bot, password)).serve_forever()


if __name__ == "__main__":
    main()
