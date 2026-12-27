import asyncio
import datetime
import hashlib
import json
import math
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from pydantic import BaseModel

try:
    from fyers_apiv3 import fyersModel
    HAS_FYERS = True
except ImportError:
    HAS_FYERS = False

app = FastAPI(title="Gann AOC Vidyalayam - Live")

# --- Security Password & FYERS Keys ---
APP_PASSWORD = os.getenv("APP_PASSWORD", "gann2026")
FYERS_CLIENT_ID = os.getenv("FYERS_CLIENT_ID", "")
FYERS_APP_SECRET = os.getenv("FYERS_APP_SECRET", "")
FYERS_PIN = os.getenv("FYERS_PIN", "")
FYERS_REFRESH_TOKEN = os.getenv("FYERS_REFRESH_TOKEN", "")
FYERS_ACCESS_TOKEN = os.getenv("FYERS_ACCESS_TOKEN", "")

# --- Telegram Bot Keys (Loaded from Render Environment) ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# --- Active Token Storage ---
current_access_token = FYERS_ACCESS_TOKEN
last_token_refresh = 0

# --- FYERS API Rate Limit Cache (5-sec cache) ---
CACHE_TTL_SECONDS = 5
option_chain_cache = {}
candles_cache = {}

# --- Telegram Alert Cooldown Memory (5 minutes) ---
ALERT_COOLDOWN_SECONDS = 300
last_alert_sent = {}
last_seen_price = {}
gann_alert_base_prices = {}


# --- Telegram Helper Functions ---
def send_telegram_message(text: str):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = json.dumps({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML"
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status == 200
    except Exception as e:
        print("Telegram Send Error:", e)
        return False


def can_send_alert(alert_key: str) -> bool:
    now = time.time()
    prev = last_alert_sent.get(alert_key, 0)
    if now - prev >= ALERT_COOLDOWN_SECONDS:
        last_alert_sent[alert_key] = now
        return True
    return False


# --- FYERS Token Auto-Refresh ---
def refresh_fyers_access_token():
    global current_access_token, last_token_refresh
    if not (FYERS_CLIENT_ID and FYERS_APP_SECRET and FYERS_PIN and FYERS_REFRESH_TOKEN):
        return False
    try:
        app_id_hash = hashlib.sha256(f"{FYERS_CLIENT_ID}:{FYERS_APP_SECRET}".encode()).hexdigest()
        payload = json.dumps({
            "grant_type": "refresh_token",
            "appIdHash": app_id_hash,
            "refresh_token": FYERS_REFRESH_TOKEN,
            "pin": FYERS_PIN
        }).encode("utf-8")

        req = urllib.request.Request(
            "https://api-t1.fyers.in/api/v3/validate-refresh-token",
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if res.get("s") == "ok" and "access_token" in res:
                current_access_token = res["access_token"]
                last_token_refresh = time.time()
                print("FYERS Access Token Auto-Refreshed Successfully!")
                return True
            else:
                print("FYERS Refresh Failed:", res)
                return False
    except Exception as e:
        print("FYERS Refresh Error:", e)
        return False


def get_fyers_client():
    global current_access_token, last_token_refresh
    if not current_access_token or (last_token_refresh > 0 and (time.time() - last_token_refresh > 43200)):
        refresh_fyers_access_token()

    if HAS_FYERS and FYERS_CLIENT_ID and current_access_token:
        return fyersModel.FyersModel(
            client_id=FYERS_CLIENT_ID,
            token=current_access_token,
            is_async=False,
            log_path=""
        )
    return None


def is_token_error(res: dict) -> bool:
    if not isinstance(res, dict):
        return False
    msg = str(res.get("message", "")).lower()
    code = res.get("code")
    return code in (-8, -15, -16, -17) or "token" in msg or "expire" in msg or "auth" in msg


INDEX_SYMBOLS = {
    "NIFTY": "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "SENSEX": "BSE:SENSEX-INDEX"
}


# --- Gann Square of 9 Levels Calculator ---
def calculate_gann_levels(base_price: float, is_spot: bool = None):
    if base_price is None or base_price <= 0:
        return [], ""

    if is_spot is None:
        is_index_spot = base_price > 10000
    else:
        is_index_spot = is_spot

    if is_index_spot:
        factor = 0.25
        steps = [16, 12, 8, 6, 4, 2, 1, 0.5, 0, -0.5, -1, -2, -4]
        mode_label = "SPOT / INDEX (0.5 Step ON)"
    else:
        factor = 1.0
        steps = [16, 12, 8, 6, 4, 2, 1, 0, -1, -2, -4]
        mode_label = "OPTION CHART (0.5 Step OFF)"

    levels = []
    root = math.sqrt(base_price)
    for step in steps:
        r = root + (step * factor)
        if r > 0:
            lvl = round(r * r, 2)
            if step > 0:
                zone_type = "TARGET / RES"
            elif step < 0:
                zone_type = "SUPPORT / BUY"
            else:
                zone_type = "BASE (1m Candle)"
            levels.append({
                "step": f"{step:+g}" if step != 0 else "BASE",
                "price": lvl,
                "type": zone_type
            })
    return levels, mode_label


# --- Check Gann Level Crosses and Send Telegram Alert ---
def check_gann_and_send_alerts(symbol_label: str, current_price: float, levels: list):
    if not current_price or current_price <= 0 or not levels:
        return
    prev_price = last_seen_price.get(symbol_label)
    last_seen_price[symbol_label] = current_price
    if prev_price is None or prev_price == current_price:
        return

    now_str = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).strftime("%I:%M:%S %p")
    for lv in levels:
        lvl_price = lv["price"]
        step = lv["step"]
        crossed_up = prev_price < lvl_price <= current_price
        crossed_down = prev_price > lvl_price >= current_price
        if crossed_up or crossed_down:
            direction = "CROSSED UP " if crossed_up else "BROKE DOWN "
            alert_key = f"GANN|{symbol_label}|{step}|{'UP' if crossed_up else 'DN'}"
            if can_send_alert(alert_key):
                msg = (
                    f"<b> GANN LINE / ANGLE ALERT</b>\n"
                    f"<b>Symbol:</b> {symbol_label}\n"
                    f"<b>Level:</b> Step {step} ({lv['type']})\n"
                    f"<b>Gann Price:</b> {lvl_price}\n"
                    f"<b>Current Price:</b> {current_price}\n"
                    f"<b>Direction:</b> {direction}\n"
                    f"<b>Time:</b> {now_str}"
                )
                send_telegram_message(msg)


# --- Serve HTML Home Page ---
@app.get("/", response_class=HTMLResponse)
async def get_home():
    html_path = Path(__file__).parent / "index.html"
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())


# --- Serve PWA manifest.json ---
@app.get("/manifest.json")
async def get_manifest():
    manifest_path = Path(_file_).parent / "manifest.json"
    if manifest_path.exists():
        return FileResponse(manifest_path, media_type="application/manifest+json")
    return JSONResponse({"error": "manifest.json not found"}, status_code=404)


# --- Health Check for UptimeRobot ---
@app.get("/health")
async def health_check():
    return {"status": "alive"}


# --- Telegram Bot Test Endpoint ---
@app.get("/api/test-telegram")
async def test_telegram():
    now_str = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).strftime("%d-%m-%Y %I:%M:%S %p")
    ok = send_telegram_message(
        f" <b>Gann AOC Vidyalayam</b> Telegram alerts connected successfully!\n"
        f" Time: {now_str}"
    )
    if ok:
        return {"status": "ok", "message": "Test message sent to Telegram!"}
    return {"status": "error", "message": "Check TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID."}


# --- 1m OB & Paper Trade Alert API ---
class SignalAlertRequest(BaseModel):
    symbol: str
    signal_type: str = "1m OB BUY"
    entry_price: float
    index_name: str = "NIFTY"
    note: str = ""


@app.post("/api/signal-alert")
async def signal_alert(req: SignalAlertRequest):
    idx = req.index_name.upper()
    sl_points = 25.0 if "SENSEX" in idx else 12.0
    sl_price = round(max(req.entry_price - sl_points, 0.05), 2)
    target_price = round(req.entry_price + (sl_points * 2), 2)
    alert_key = f"OB|{req.symbol}|{req.signal_type}"

    if not can_send_alert(alert_key):
        return {"status": "cooldown", "message": "Signal alert already sent recently."}

    now_str = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).strftime("%I:%M:%S %p")
    msg = (
        f" <b>{req.signal_type} (PAPER TRADE)</b>\n"
        f"<b>Strike:</b> {req.symbol}\n"
        f"<b>Entry Price:</b> Rs. {req.entry_price}\n"
        f"<b>Stop-Loss (SL):</b> Rs. {sl_price} (-{sl_points:g} pts)\n"
        f"<b>Target (1:2):</b> Rs. {target_price} (+{sl_points * 2:g} pts)\n"
        f"<b>Time:</b> {now_str}"
    )
    if req.note:
        msg += f"\n<b>Details:</b> {req.note}"

    sent = await asyncio.to_thread(send_telegram_message, msg)
    return {"status": "ok" if sent else "error"}


# --- Login API ---
class LoginRequest(BaseModel):
    password: str


@app.post("/api/login")
async def login(req: LoginRequest):
    if req.password == APP_PASSWORD:
        return {"status": "ok"}
    raise HTTPException(status_code=401, detail="Invalid password!")


# --- FYERS Live Option Chain API (Non-blocking + 5-sec Cache + Auto Token Retry) ---
@app.get("/api/option-chain/{index_name}")
async def get_option_chain(index_name: str):
    key = index_name.upper()
    now = time.time()

    cached = option_chain_cache.get(key)
    if cached and (now - cached["ts"] < CACHE_TTL_SECONDS):
        return cached["payload"]

    symbol = INDEX_SYMBOLS.get(key, "NSE:NIFTY50-INDEX")
    fyers = get_fyers_client()
    if not fyers:
        return {
            "status": "no_token",
            "message": "Check FYERS keys / REFRESH TOKEN in Render Environment.",
            "spot": 0,
            "data": []
        }

    try:
        res = await asyncio.to_thread(
            fyers.optionchain,
            data={"symbol": symbol, "strikecount": 6, "timestamp": ""}
        )

        # Retry once if access token expired
        if res.get("s") != "ok" and is_token_error(res):
            refreshed = await asyncio.to_thread(refresh_fyers_access_token)
            if refreshed:
                fyers = get_fyers_client()
                res = await asyncio.to_thread(
                    fyers.optionchain,
                    data={"symbol": symbol, "strikecount": 6, "timestamp": ""}
                )

        if res.get("s") == "ok" and "data" in res:
            options_chain = res["data"].get("optionsChain", [])
            spot = options_chain[0].get("ltp", 0) if options_chain else 0
            payload = {
                "status": "ok",
                "index": key,
                "spot": spot,
                "data": options_chain
            }
            option_chain_cache[key] = {"ts": now, "payload": payload}

            # Check live spot against a fixed base price for Gann alerts
            if spot and spot > 0:
                if key not in gann_alert_base_prices:
                    gann_alert_base_prices[key] = spot
                fixed_base = gann_alert_base_prices[key]
                levels, _ = calculate_gann_levels(fixed_base, is_spot=True)
                await asyncio.to_thread(check_gann_and_send_alerts, f"{key} SPOT", spot, levels)

            return payload
        return {"status": "error", "message": str(res), "spot": 0, "data": []}
    except Exception as e:
        return {"status": "error", "message": str(e), "spot": 0, "data": []}


# --- FYERS Historical & Live Candles API (5-sec Cache + Auto Token Retry) ---
@app.get("/api/candles")
async def get_candles(symbol: str, resolution: str = "5"):
    cache_key = f"{symbol}|{resolution}"
    now = time.time()

    cached = candles_cache.get(cache_key)
    if cached and (now - cached["ts"] < CACHE_TTL_SECONDS):
        return cached["payload"]

    fyers = get_fyers_client()
    if not fyers:
        return {"status": "no_token", "candles": []}

    today = datetime.date.today()
    range_from = (today - datetime.timedelta(days=5)).strftime("%Y-%m-%d")
    range_to = today.strftime("%Y-%m-%d")

    history_data = {
        "symbol": symbol,
        "resolution": resolution,
        "date_format": "1",
        "range_from": range_from,
        "range_to": range_to,
        "cont_flag": "1"
    }

    try:
        res = await asyncio.to_thread(fyers.history, data=history_data)

        # Retry once if access token expired
        if res.get("s") != "ok" and is_token_error(res):
            refreshed = await asyncio.to_thread(refresh_fyers_access_token)
            if refreshed:
                fyers = get_fyers_client()
                res = await asyncio.to_thread(fyers.history, data=history_data)

        if res.get("s") == "ok" and "candles" in res:
            formatted = []
            for c in res["candles"]:
                formatted.append({
                    "time": c[0] + 19800,  # Offset for IST (+5:30)
                    "open": c[1],
                    "high": c[2],
                    "low": c[3],
                    "close": c[4],
                    "volume": c[5]
                })
            payload = {"status": "ok", "candles": formatted}
            candles_cache[cache_key] = {"ts": now, "payload": payload}
            return payload
        return {"status": "error", "message": str(res), "candles": []}
    except Exception as e:
        return {"status": "error", "message": str(e), "candles": []}


# --- Real-Time WebSocket ---
@app.websocket("/ws/gann")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    base_price = 80000.0
    index_name = "SENSEX"
    selected_label = "SPOT"
    is_spot = True

    async def send_levels():
        levels, mode_label = calculate_gann_levels(base_price, is_spot=is_spot)
        payload = {
            "index": index_name,
            "label": selected_label,
            "base_price": base_price,
            "mode_label": f"{index_name} {selected_label} | {mode_label}",
            "levels": levels
        }
        await websocket.send_text(json.dumps(payload))

    try:
        await send_levels()
        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=2.0)
                msg = json.loads(data)
                if "base_price" in msg:
                    base_price = float(msg["base_price"])
                if "index_name" in msg:
                    index_name = str(msg["index_name"])
                if "label" in msg:
                    selected_label = str(msg["label"])
                if "is_spot" in msg:
                    is_spot = bool(msg["is_spot"])
                    if is_spot:
                        gann_alert_base_prices[index_name.upper()] = base_price
                await send_levels()
            except asyncio.TimeoutError:
                continue
            except (ValueError, json.JSONDecodeError):
                continue
    except WebSocketDisconnect:
        print("Client disconnected")
