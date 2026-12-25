import asyncio
import json
import math
import os
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI(title="Gann Master Pro - FastAPI Live")

# --- సెక్యూరిటీ పాస్‌వర్డ్ (Cloud Environment Variable లో APP_PASSWORD మార్చుకోవచ్చు) ---
APP_PASSWORD = os.getenv("APP_PASSWORD", "gann2026")

# --- GANN SQUARE OF 9 లెవెల్స్ కాలిక్యులేటర్ ---
def calculate_gann_levels(base_price: float, is_sensex_spot: bool = False):
    if base_price is None or base_price <= 0:
        return []
    
    # ఆటో స్కేలింగ్: ఇండెక్స్ (>10000) అయితే 0.25, ఆప్షన్ (<10000) అయితే 1.0
    factor = 0.25 if base_price > 10000 else 1.0
    
    # Sensex కు 0.5 స్టెప్ లేకుండా
    if is_sensex_spot:
        steps = [16, 12, 8, 6, 4, 2, 1, 0, -1, -2, -4]
    else:
        steps = [16, 12, 8, 6, 4, 2, 1, 0.5, 0, -0.5, -1, -2, -4]
        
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
    return levels

# --- HTML పేజీని ఓపెన్ చేయడం ---
@app.get("/", response_class=HTMLResponse)
async def get_home():
    with open("index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())

# --- లాగిన్ API ---
class LoginRequest(BaseModel):
    password: str

@app.post("/api/login")
async def login(req: LoginRequest):
    if req.password == APP_PASSWORD:
        return {"status": "ok"}
    raise HTTPException(status_code=401, detail="తప్పు పాస్‌వర్డ్!")

# --- రియల్-టైమ్ WEBSOCKET (Zero-Lag Tick Updates) ---
@app.websocket("/ws/gann")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    base_price = 346.0
    ltp = 346.0
    is_sensex_spot = False
    index_name = "SENSEX"
    
    try:
        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=0.5)
                msg = json.loads(data)
                if "base_price" in msg:
                    base_price = float(msg["base_price"])
                    ltp = base_price
                if "is_sensex_spot" in msg:
                    is_sensex_spot = bool(msg["is_sensex_spot"])
                if "index_name" in msg:
                    index_name = str(msg["index_name"])
            except asyncio.TimeoutError:
                pass

            levels = calculate_gann_levels(base_price, is_sensex_spot)
            payload = {
                "index": index_name,
                "base_price": base_price,
                "ltp": round(ltp, 2),
                "levels": levels
            }
            await websocket.send_text(json.dumps(payload))
            await asyncio.sleep(0.5)
    except WebSocketDisconnect:
        print("Client disconnected")

