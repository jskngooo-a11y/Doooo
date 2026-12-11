import os
import time
import math
import logging
from datetime import datetime, timezone
from threading import Lock

import requests
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("aziz-signals")

API_BASE = "https://otcharts.com"
API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
DEFAULT_VENUE = os.getenv("DEFAULT_VENUE", "quotex").strip().lower()
CACHE_SECONDS = int(os.getenv("CACHE_SECONDS", "35"))
DEFAULT_TF = int(os.getenv("DEFAULT_TF", "60"))
ALLOWED_VENUES = {"quotex", "forex"}
ALLOWED_TFS = {60, 300}
cache = {}
cache_lock = Lock()
session = requests.Session()
session.headers.update({"Accept": "application/json"})


def api_get(path, params=None):
    if not API_KEY:
        raise RuntimeError("أضف OTCHARTS_API_KEY في Environment Variables على Render")
    try:
        response = session.get(
            API_BASE + path,
            headers={"Authorization": f"Bearer {API_KEY}"},
            params=params or {}, timeout=(5, 15)
        )
    except requests.RequestException as exc:
        raise RuntimeError("تعذر الاتصال بمزود بيانات السوق؛ تحقق من الاتصال وحالة الخدمة") from exc
    if response.status_code == 401:
        raise RuntimeError("مفتاح OTCharts غير صالح أو تم إلغاؤه")
    if response.status_code == 402:
        raise RuntimeError("الخطة الحالية لا تسمح بهذا الطلب أو انتهت الحصة؛ راجع خطة OTCharts")
    if response.status_code == 429:
        raise RuntimeError("تم تجاوز حد الطلبات؛ خفّض التحديث أو راجع حصة API")
    if response.status_code >= 400:
        raise RuntimeError(f"رفض مزود البيانات الطلب (HTTP {response.status_code})")
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError("استجابة غير مفهومة من مزود البيانات") from exc


def cached(key, loader):
    now = time.time()
    with cache_lock:
        item = cache.get(key)
        if item and now - item[0] < CACHE_SECONDS:
            return item[1]
    value = loader()
    with cache_lock:
        cache[key] = (now, value)
    return value


def get_symbols(venue):
    data = cached(("symbols", venue), lambda: api_get("/v1/symbols", {"venue": venue}))
    symbols = data.get("symbols", [])
    return [{
        "symbol": x.get("symbol"), "name": x.get("name") or x.get("symbol"),
        "open": x.get("open"), "payout": x.get("payout"),
        "isOtc": x.get("isOtc", venue == "quotex")
    } for x in symbols if x.get("symbol")]


def get_candles(venue, symbol, tf):
    data = cached(("candles", venue, symbol, tf), lambda: api_get(
        "/v1/candles", {"venue": venue, "symbol": symbol, "tf": tf, "limit": 500}
    ))
    out = []
    now = time.time()
    for c in data.get("candles", []):
        try:
            row = {"time": int(c["time"]), "open": float(c["open"]),
                   "high": float(c["high"]), "low": float(c["low"]),
                   "close": float(c["close"]), "volume": float(c.get("volume") or 0)}
            if all(math.isfinite(row[k]) for k in ("open", "high", "low", "close")) and row["time"] + tf <= now:
                out.append(row)
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda x: x["time"])
    # Drop duplicate timestamps and reject gaps in the recent section.
    unique = {x["time"]: x for x in out}
    return [unique[t] for t in sorted(unique)]


def ema(values, period):
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = value * k + result * (1 - k)
    return result


def rsi(values, period=14):
    if len(values) <= period:
        return 50.0
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0) for x in changes[-period:]]
    losses = [max(-x, 0) for x in changes[-period:]]
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def evaluate(closes):
    """Confluence filter; a signal is emitted only on a completed candle."""
    if len(closes) < 60:
        return {"side": "WAIT", "score": 0, "rsi": None, "reasons": ["نحتاج إلى 60 شمعة مغلقة على الأقل"]}
    fast, slow = ema(closes, 9), ema(closes, 21)
    r = rsi(closes)
    macd_now = (ema(closes, 12) or 0) - (ema(closes, 26) or 0)
    macd_prev = (ema(closes[:-1], 12) or 0) - (ema(closes[:-1], 26) or 0)
    momentum = closes[-1] - closes[-4]
    score_call = score_put = 0
    call_reasons, put_reasons = [], []
    if fast > slow:
        score_call += 1; call_reasons.append("EMA 9 أعلى من EMA 21")
    elif fast < slow:
        score_put += 1; put_reasons.append("EMA 9 أسفل EMA 21")
    if 50 < r < 68:
        score_call += 1; call_reasons.append("RSI يدعم الزخم الصاعد")
    elif 32 < r < 50:
        score_put += 1; put_reasons.append("RSI يدعم الزخم الهابط")
    if macd_now > macd_prev and macd_now > 0:
        score_call += 1; call_reasons.append("MACD يتحسن فوق الصفر")
    elif macd_now < macd_prev and macd_now < 0:
        score_put += 1; put_reasons.append("MACD يتراجع تحت الصفر")
    if momentum > 0:
        score_call += 1; call_reasons.append("الزخم القصير موجب")
    elif momentum < 0:
        score_put += 1; put_reasons.append("الزخم القصير سالب")
    # Avoid entries in extreme RSI conditions or when the two sides are too close.
    if r >= 72: score_call = 0
    if r <= 28: score_put = 0
    if score_call >= 3 and score_call - score_put >= 2:
        side, score, reasons = "CALL", score_call, call_reasons
    elif score_put >= 3 and score_put - score_call >= 2:
        side, score, reasons = "PUT", score_put, put_reasons
    else:
        side, score, reasons = "WAIT", max(score_call, score_put), ["التوافق غير كافٍ؛ الأفضل انتظار فرصة أوضح"]
    return {"side": side, "score": score, "rsi": round(r, 1), "reasons": reasons,
            "callScore": score_call, "putScore": score_put}


def backtest(candles):
    # Simple one-candle directional check. It is descriptive, not a forecast or proof of profitability.
    closes = [x["close"] for x in candles]
    wins = total = 0
    for i in range(60, len(candles) - 1):
        result = evaluate(closes[:i + 1])
        if result["side"] not in ("CALL", "PUT"):
            continue
        current, nxt = candles[i], candles[i + 1]
        if nxt["time"] - current["time"] != candles[i]["time"] - candles[i - 1]["time"]:
            continue
        total += 1
        wins += (nxt["close"] > nxt["open"]) if result["side"] == "CALL" else (nxt["close"] < nxt["open"])
    return {"wins": wins, "total": total, "rate": round(100 * wins / total, 1) if total else None}


@app.get("/")
def home():
    return render_template("index.html", default_venue=DEFAULT_VENUE, default_tf=DEFAULT_TF)


@app.get("/health")
def health():
    return jsonify(status="ok", app="AZIZ SIGNALS", data_key_configured=bool(API_KEY))


@app.get("/api/symbols")
def symbols_api():
    venue = request.args.get("venue", DEFAULT_VENUE).lower()
    if venue not in ALLOWED_VENUES:
        return jsonify(error="مصدر السوق غير مدعوم"), 400
    try:
        return jsonify(venue=venue, symbols=get_symbols(venue))
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 502


@app.get("/api/signal")
def signal_api():
    venue = request.args.get("venue", DEFAULT_VENUE).lower()
    symbol = request.args.get("symbol", "").strip()
    try:
        tf = int(request.args.get("tf", DEFAULT_TF))
    except ValueError:
        return jsonify(error="الإطار الزمني غير صالح"), 400
    if venue not in ALLOWED_VENUES or tf not in ALLOWED_TFS or not symbol:
        return jsonify(error="تحقق من السوق والزوج والإطار الزمني"), 400
    try:
        catalogue = get_symbols(venue)
        instrument = next((x for x in catalogue if x["symbol"] == symbol), None)
        if not instrument:
            return jsonify(error="الزوج غير موجود في قائمة هذا السوق"), 404
        if instrument["open"] is False:
            return jsonify(error="هذا الزوج مغلق لدى مزود البيانات حالياً", marketOpen=False), 200
        candles = get_candles(venue, symbol, tf)
        if len(candles) < 60:
            return jsonify(error="البيانات غير كافية؛ نحتاج 60 شمعة مغلقة على الأقل"), 200
        last = candles[-1]
        age = time.time() - (last["time"] + tf)
        if age > max(tf * 2, 180):
            return jsonify(error="البيانات قديمة؛ أوقفنا الإشارة لحمايتك", stale=True), 200
        gaps = [candles[i]["time"] - candles[i - 1]["time"] for i in range(max(1, len(candles) - 20), len(candles))]
        if any(g != tf for g in gaps):
            return jsonify(error="هناك فجوة في آخر الشموع؛ لا توجد إشارة حتى تعود البيانات المتصلة", stale=True), 200
        result = evaluate([x["close"] for x in candles])
        stats = backtest(candles)
        return jsonify(venue=venue, symbol=symbol, symbolName=instrument["name"],
                       isOtc=instrument["isOtc"], payout=instrument["payout"],
                       marketOpen=instrument["open"], tf=tf, side=result["side"],
                       score=result["score"], rsi=result["rsi"], reasons=result["reasons"],
                       candleTime=last["time"], candleCloseTime=last["time"] + tf,
                       price=last["close"], dataAge=round(max(0, age)),
                       backtest=stats, candles=candles[-80:])
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 502


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False)
