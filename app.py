import json, os, time
import requests
from flask import Flask, request

BOT_TOKEN = os.environ["BOT_TOKEN"]
SECRET = os.environ["SECRET"]
SITE = os.environ.get("RENDER_EXTERNAL_URL", "")
CG_KEY = os.environ.get("CG_KEY", "")

TRADE_USD = 20
MAX_OPEN = 3
TAKE_PROFIT = 0.03
STOP_LOSS = 0.02
COST = 0.0035
BATCH = 4
SKIP = {"usdt", "usdc", "dai", "usds", "usde", "fdusd", "tusd", "pyusd", "usd1",
        "usdd", "wbtc", "weth", "steth", "wsteth", "weeth", "wbeth", "wbt"}

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
app = Flask(__name__)


def load():
    s = {"owner": None, "queue": [], "signals": {}, "open": {}, "closed": []}
    if os.path.exists(DB):
        with open(DB) as f:
            s.update(json.load(f))
    return s


def save(s):
    with open(DB + ".tmp", "w") as f:
        json.dump(s, f)
    os.replace(DB + ".tmp", DB)


def send(chat, text):
    if chat:
        try:
            requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                          json={"chat_id": chat, "text": text[:4000]}, timeout=15)
        except Exception:
            pass


def gecko(path, **params):
    h = {"x-cg-demo-api-key": CG_KEY} if CG_KEY else {}
    r = requests.get("https://api.coingecko.com/api/v3" + path,
                     params=params, headers=h, timeout=20)
    r.raise_for_status()
    return r.json()


def ema(v, n):
    k, e = 2 / (n + 1), v[0]
    for x in v[1:]:
        e = x * k + e * (1 - k)
    return e


def rsi_series(v, n=14):
    gain = loss = 0.0
    out = []
    for i in range(1, len(v)):
        d = v[i] - v[i - 1]
        g, l = max(d, 0), max(-d, 0)
        if i <= n:
            gain += g / n
            loss += l / n
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + l) / n
        if i >= n:
            out.append(100 if loss == 0 else 100 - 100 / (1 + gain / loss))
    return out


def analyze(cid):
    d = gecko(f"/coins/{cid}/market_chart", vs_currency="usd", days=30)
    prices = [p for _, p in d["prices"]]
    vols = [v for _, v in d["total_volumes"]]
    if len(prices) < 250:
        return None
    price, rsi = prices[-1], rsi_series(prices)
    volume_up = vols[-1] > sum(vols[-168:]) / 168
    window = prices[-120:]
    high, low = max(window), min(window)
    retrace = (high - price) / (high - low) if high > low else 0
    pullback = (ema(prices, 50) > ema(prices, 200)
                and min(rsi[-4:-1]) < 40 and rsi[-1] > rsi[-2]
                and window.index(low) < window.index(high)
                and 0.45 <= retrace <= 0.65 and volume_up)
    pump = price / prices[-2] - 1 > 0.03 and volume_up
    name = "اصلاح در روند صعودی" if pullback else "پامپ" if pump else None
    return {"signal": name, "price": price, "rsi": round(rsi[-1]), "time": time.time()}


def check_exits(s):
    if not s["open"]:
        return
    rows = gecko("/coins/markets", vs_currency="usd", ids=",".join(s["open"]))
    for row in rows:
        t = s["open"].get(row["id"])
        if not t or not row["current_price"]:
            continue
        ch = row["current_price"] / t["entry"] - 1
        if ch >= TAKE_PROFIT or ch <= -STOP_LOSS:
            pnl = TRADE_USD * (1 - COST) * (1 + ch) * (1 - COST) - TRADE_USD
            s["closed"].append({"coin": t["symbol"], "pnl": pnl, "type": t["type"]})
            del s["open"][row["id"]]
            send(s["owner"], f"فروش مجازی {t['symbol']}: {pnl:+.2f} دلار")


def scan_batch(s):
    if not s["queue"]:
        rows = gecko("/coins/markets", vs_currency="usd",
                     order="market_cap_desc", per_page=60, page=1)
        s["queue"] = [[r["id"], r["symbol"].upper()] for r in rows
                      if r["symbol"] not in SKIP][:40]
    for _ in range(min(BATCH, len(s["queue"]))):
        cid, sym = s["queue"][0]
        res = analyze(cid)
        s["queue"].pop(0)
        if not res:
            continue
        old = s["signals"].get(sym, {}).get("signal")
        s["signals"][sym] = res
        kind = res["signal"]
        if kind and kind != old and cid not in s["open"] and len(s["open"]) < MAX_OPEN:
            s["open"][cid] = {"symbol": sym, "entry": res["price"], "type": kind}
            send(s["owner"], f"خرید مجازی {sym} در {res['price']:.6g}\n{kind}")


@app.route("/")
def home():
    return "ok"


@app.route("/cron/<key>")
def cron(key):
    if key != SECRET:
        return "no", 403
    s = load()
    try:
        check_exits(s)
        scan_batch(s)
    except Exception as e:
        return f"error: {type(e).__name__}"
    finally:
        save(s)
    return "ok"


@app.route("/setup/<key>")
def setup(key):
    if key != SECRET:
        return "no", 403
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
                      json={"url": SITE + "/hook", "secret_token": SECRET}, timeout=15)
    return r.text


@app.route("/hook", methods=["POST"])
def hook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
        return "no", 403
    msg = (request.get_json(silent=True) or {}).get("message") or {}
    chat, text = msg.get("chat", {}).get("id"), msg.get("text", "")
    s = load()
    if s["owner"] is None and text == "/start":
        s["owner"] = chat
        save(s)
    if chat != s["owner"]:
        return "ok"
    if text == "/scan":
        found = [f"{k}: {d['signal']} (RSI {d['rsi']})" for k, d in s["signals"].items()
                 if d["signal"] and time.time() - d["time"] < 3600]
        send(chat, f"بررسی‌شده: {len(s['signals'])} ارز\n" + ("\n".join(found) or "فعلاً سیگنالی نیست."))
    elif text == "/trades":
        rows = [f"{t['symbol']} در {t['entry']:.6g} ({t['type']})" for t in s["open"].values()]
        send(chat, "\n".join(rows) or "معامله‌ی بازی نیست.")
    elif text == "/report":
        done = s["closed"]
        wins = sum(t["pnl"] > 0 for t in done)
        send(chat, f"معامله‌ها: {len(done)} | سودده: {wins}\nسود/زیان: {sum(t['pnl'] for t in done):+.2f} دلار")
    else:
        send(chat, "دستورها: /scan /trades /report")
    return "ok"
