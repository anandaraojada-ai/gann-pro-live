import asyncio
import datetime
import hashlib
import json
import math
import os
import time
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

app = FastAPI(title="Gann AOC విద్యాలయం - Live")

# --- సెక్యూరిటీ పాస్‌వర్డ్ & FYERS Keys ---
APP_PASSWORD = os.getenv("APP_PASSWORD", "gann2026")
FYERS_CLIENT_ID = os.getenv("FYERS_CLIENT_ID", "")
FYERS_APP_SECRET = os.getenv("FYERS_APP_SECRET", "")
FYERS_PIN = os.getenv("FYERS_PIN", "")
FYERS_REFRESH_TOKEN = os.getenv("FYERS_REFRESH_TOKEN", "")
FYERS_ACCESS_TOKEN = os.getenv("FYERS_ACCESS_TOKEN", "")

# --- ప్రస్తుత ఆక్టివ్ టోకెన్‌ను మెమొరీలో ఉంచడానికి ---
current_access_token = FYERS_ACCESS_TOKEN
last_token_refresh = 0

# --- నలుగురు ఒకేసారి వాడుకున్నప్పుడు FYERS API లిమిట్ కాపాడే క్యాష్ (5-sec cache) ---
CACHE_TTL_SECONDS = 5
option_chain_cache = {}
candles_cache = {}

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
    # టోకెన్ లేకపోయినా లేదా 12 గంటలు దాటినా ఆటోమేటిక్‌గా రిఫ్రెష్ చేయడం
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

INDEX_SYMBOLS = {
    "NIFTY": "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "SENSEX": "BSE:SENSEX-INDEX"
}

# --- GANN SQUARE OF 9 లెవెల్స్ కాలిక్యులేటర్ ---
def calculate_gann_levels(base_price: float, is_spot: bool = None):
    if base_price is None or base_price <= 0:
        return [], ""

    if is_spot is None:
        is_index_spot = base_price > 10000
    else:
        is_index_spot = is_spot

    # ఆటో స్కేలింగ్ మరియు 0.5 స్టెప్ రూల్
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

# --- HTML పేజీని ఓపెన్ చేయడం ---
@app.get("/", response_class=HTMLResponse)
async def get_home():
    html_path = Path(__file__).parent / "index.html"
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())

# --- PWA manifest.json సర్వ్ చేయడం (మొబైల్ ఫుల్-స్క్రీన్ కోసం) ---
@app.get("/manifest.json")
async def get_manifest():
    manifest_path = Path(__file__).parent / "manifest.json"
    if manifest_path.exists():
        return FileResponse(manifest_path, media_type="application/manifest+json")
    return JSONResponse({"error": "manifest.json not found"}, status_code=404)

# --- UptimeRobot కోసం Health Check ---
@app.get("/health")
async def health_check():
    return {"status": "alive"}

# --- లాగిన్ API ---
class LoginRequest(BaseModel):
    password: str

@app.post("/api/login")
async def login(req: LoginRequest):
    if req.password == APP_PASSWORD:
        return {"status": "ok"}
    raise HTTPException(status_code=401, detail="తప్పు పాస్‌వర్డ్!")

# --- FYERS లైవ్ ఆప్షన్ చైన్ API (Non-blocking + 5-sec Cache) ---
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
            "message": "Render Environment లో FYERS కీలు / REFRESH TOKEN చెక్ చేయండి.",
            "spot": 0,
            "data": []
        }

    try:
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
            return payload
        return {"status": "error", "message": str(res), "spot": 0, "data": []}
    except Exception as e:
        return {"status": "error", "message": str(e), "spot": 0, "data": []}

# --- FYERS అసలైన క్యాండిల్స్ API (Historical + Live + 5-sec Cache) ---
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

    try:
        res = await asyncio.to_thread(
            fyers.history,
            data={
                "symbol": symbol,
                "resolution": resolution,
                "date_format": "1",
                "range_from": range_from,
                "range_to": range_to,
                "cont_flag": "1"
            }
        )
        if res.get("s") == "ok" and "candles" in res:
            formatted = []
            for c in res["candles"]:
                formatted.append({
                    "time": c[0] + 19800,  # IST సమయం కోసం (+5:30)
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

# --- రియల్-టైమ్ WEBSOCKET ---
@app.websocket("/ws/gann")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    base_price = 346.0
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
                await send_levels()
            except asyncio.TimeoutError:
                continue
            except (ValueError, json.JSONDecodeError):
                continue
    except WebSocketDisconnect:
        print("Client disconnected")
