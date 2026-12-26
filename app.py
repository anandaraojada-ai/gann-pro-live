import asyncio
import datetime
import json
import math
import os
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

try:
    from fyers_apiv3 import fyersModel
    HAS_FYERS = True
except ImportError:
    HAS_FYERS = False

app = FastAPI(title="Gann Master Pro & Option Chain - Live")

# --- సెక్యూరిటీ పాస్‌వర్డ్ & FYERS Keys ---
APP_PASSWORD = os.getenv("APP_PASSWORD", "gann2026")
FYERS_CLIENT_ID = os.getenv("FYERS_CLIENT_ID", "")
FYERS_ACCESS_TOKEN = os.getenv("FYERS_ACCESS_TOKEN", "")

def get_fyers_client():
    if HAS_FYERS and FYERS_CLIENT_ID and FYERS_ACCESS_TOKEN:
        return fyersModel.FyersModel(
            client_id=FYERS_CLIENT_ID,
            token=FYERS_ACCESS_TOKEN,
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

# --- లాగిన్ API ---
class LoginRequest(BaseModel):
    password: str

@app.post("/api/login")
async def login(req: LoginRequest):
    if req.password == APP_PASSWORD:
        return {"status": "ok"}
    raise HTTPException(status_code=401, detail="తప్పు పాస్‌వర్డ్!")

# --- FYERS లైవ్ ఆప్షన్ చైన్ API (Non-blocking) ---
@app.get("/api/option-chain/{index_name}")
async def get_option_chain(index_name: str):
    symbol = INDEX_SYMBOLS.get(index_name.upper(), "NSE:NIFTY50-INDEX")
    fyers = get_fyers_client()
    if not fyers:
        return {
            "status": "no_token",
            "message": "Render Environment లో FYERS_CLIENT_ID / FYERS_ACCESS_TOKEN చెక్ చేయండి.",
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
            return {
                "status": "ok",
                "index": index_name.upper(),
                "spot": spot,
                "data": options_chain
            }
        return {"status": "error", "message": str(res), "spot": 0, "data": []}
    except Exception as e:
        return {"status": "error", "message": str(e), "spot": 0, "data": []}

# --- కొత్తది: FYERS అసలైన క్యాండిల్స్ API (Historical + Live) ---
@app.get("/api/candles")
async def get_candles(symbol: str, resolution: str = "5"):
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
                # FYERS format: [epoch_time, open, high, low, close, volume]
                formatted.append({
                    "time": c[0] + 19800,  # IST సమయం కోసం (+5:30)
                    "open": c[1],
                    "high": c[2],
                    "low": c[3],
                    "close": c[4],
                    "volume": c[5]
                })
            return {"status": "ok", "candles": formatted}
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
