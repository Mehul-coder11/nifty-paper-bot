import csv
from datetime import datetime
import io
import os
import re
from zoneinfo import ZoneInfo

from flask import Flask, jsonify
import requests

from strategy import generate_signal

app = Flask(__name__)

BASE_URL = "https://api.megabull.in"
IST = ZoneInfo("Asia/Kolkata")

API_KEY = os.getenv("MEGABULL_API_KEY", "").strip()
INDEX_TOKEN = os.getenv("NIFTY_INDEX_TOKEN", "").strip()
LOT_SIZE = int(os.getenv("LOT_QTY", "65"))
STRIKE_STEP = int(os.getenv("STRIKE_STEP", "50"))
STRIKE_BAND = int(os.getenv("STRIKE_BAND", "1"))  # ATM +/- 1 strike (3 strikes x CE & PE)
ONE_ACTIVE_TRADE = os.getenv("ONE_ACTIVE_TRADE", "true").strip().lower() in {"1", "true", "yes"}
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() in {"1", "true", "yes"}

TELEGRAM_BOT_TOKEN = os.getenv(
    "TELEGRAM_BOT_TOKEN",
    "8712576763:AAGkrKMCPaQgWe7i1Uy7Dx_uPHaBWjm536o",
).strip()
TELEGRAM_CHAT_ID = os.getenv(
    "TELEGRAM_CHAT_ID",
    "5111064278",
).strip()

_INSTRUMENT_CACHE = {"day": None, "index_token": "", "options": []}
OPEN_POSITIONS = {}
PREV_PRICES = {}


def _headers() -> dict:
    return {
        "api-key": API_KEY,
        "Content-Type": "application/json",
    }


def _send_telegram(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    trimmed = message[:3900] + ("\n... (truncated)" if len(message) > 3900 else "")
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": trimmed,
            },
            timeout=10,
        )
        if not resp.ok:
            print(f"Telegram API warning ({resp.status_code}): {resp.text}", flush=True)
    except Exception as exc:
        print(f"Telegram send error: {exc}", flush=True)


def _format_tick_message(now_ist: datetime, data: dict) -> str:
    ts = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
    status = data.get("status", "unknown")
    mode_label = "DRY_RUN=true (Simulated)" if DRY_RUN else "DRY_RUN=false (Live Paper)"

    if status != "tick_complete":
        return f"NIFTY Bot Tick | {ts}\nStatus: {status}\nMode: {mode_label}"

    lines = [
        f"NIFTY Bot Tick | {ts}",
        f"Mode: {mode_label} | Lot: {LOT_SIZE}",
        f"NIFTY LTP: {data.get('nifty_ltp')} | Watched: {data.get('candidates_watched')}",
        "--- Decisions ---",
    ]

    for item in data.get("results", []):
        if "error" in item:
            lines.append(f"ERR {item.get('contract')}: {item.get('error')}")
            continue

        if "selected_entry" in item:
            entry = item["selected_entry"]
            order_info = item.get("order")
            lines.append(
                f"SELECTED: {entry.get('action')} {entry.get('pos_key')} "
                f"@ {entry.get('price')} qty={entry.get('order_qty')} | order={order_info}"
            )
            continue

        sym = item.get("symbol") or item.get("contract")
        price = item.get("price")
        sig = item.get("signal")
        order_info = item.get("order")
        if order_info is not None:
            lines.append(f"{sym} | {price} | sig={sig} | order={order_info}")
        else:
            lines.append(f"{sym} | {price} | sig={sig}")

    return "\n".join(lines)


def _in_market_hours(now_ist: datetime | None = None) -> bool:
    now = now_ist or datetime.now(IST)
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 15) <= mins <= (15 * 60 + 30)


def _fetch_ltp(token: str) -> float:
    resp = requests.get(
        f"{BASE_URL}/api/marketwatch/ltp/{token}",
        headers=_headers(),
        timeout=10,
    )
    resp.raise_for_status()
    payload = resp.json()
    for obj in (payload, payload.get("data") if isinstance(payload, dict) else None):
        if isinstance(obj, dict):
            for field in ("ltp", "lastPrice", "last_price", "price"):
                if field in obj and obj[field] is not None:
                    return float(obj[field])
    return 0.0


def _load_instruments_once_per_day() -> tuple[str, list[dict]]:
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if _INSTRUMENT_CACHE["day"] == today_str and _INSTRUMENT_CACHE["options"]:
        idx = INDEX_TOKEN or _INSTRUMENT_CACHE["index_token"]
        return idx, _INSTRUMENT_CACHE["options"]

    meta = requests.get(
        f"{BASE_URL}/api/marketwatch/instruments",
        headers=_headers(),
        timeout=15,
    )
    meta.raise_for_status()
    url = meta.json().get("downloadUrl")
    if not url:
        return INDEX_TOKEN, []

    csv_resp = requests.get(url, timeout=20)
    csv_resp.raise_for_status()

    detected_index_token = INDEX_TOKEN
    options = []

    for row in csv.DictReader(io.StringIO(csv_resp.text)):
        symbol = (row.get("tradingSymbol") or "").strip().upper()
        name = (row.get("instrumentName") or "").strip().upper()
        token = (row.get("instrumentToken") or "").strip()
        if not token:
            continue

        # Auto-detect NIFTY index token if not explicitly set in env
        if not detected_index_token and symbol in {"NIFTY", "NIFTY 50", "NIFTY50"}:
            detected_index_token = token

        if not symbol.startswith("NIFTY"):
            continue
        if any(skip in symbol for skip in ("FIN SERVICE", "NEXT", "MIDCP")):
            continue

        opt_type = "CE" if (symbol.endswith("CE") or name.endswith("CE")) else (
            "PE" if (symbol.endswith("PE") or name.endswith("PE")) else ""
        )
        if not opt_type:
            continue

        strike_match = re.search(r"\b(\d{4,5})\s+(?:CE|PE)\b", name) or re.search(
            r"(\d{4,5})(?:CE|PE)$", symbol
        )
        if not strike_match:
            continue
        strike = int(strike_match.group(1))

        # Capture expiry label from instrumentName (e.g., "08 DEC" or "DEC")
        exp_match = re.search(r"NIFTY\s+(.+?)\s+\d{4,5}\s+(?:CE|PE)", name)
        expiry_label = exp_match.group(1).strip() if exp_match else name

        options.append({
            "option_type": opt_type,
            "token": token,
            "strike": strike,
            "expiry": expiry_label,
            "trading_symbol": symbol,
            "name": name,
        })

    _INSTRUMENT_CACHE["day"] = today_str
    _INSTRUMENT_CACHE["index_token"] = detected_index_token
    _INSTRUMENT_CACHE["options"] = options
    return detected_index_token, options


def _select_active_candidates(spot_ltp: float, all_options: list[dict]) -> list[dict]:
    if not all_options or spot_ltp <= 0:
        return []

    # Group by expiry label and pick the first listed active expiry block
    expiries = []
    for item in all_options:
        if item["expiry"] not in expiries:
            expiries.append(item["expiry"])

    target_expiry = expiries[0] if expiries else ""
    exp_options = [o for o in all_options if o["expiry"] == target_expiry]

    atm = int(round(spot_ltp / STRIKE_STEP) * STRIKE_STEP)
    min_strike = atm - (STRIKE_BAND * STRIKE_STEP)
    max_strike = atm + (STRIKE_BAND * STRIKE_STEP)

    selected = [
        o for o in exp_options
        if min_strike <= o["strike"] <= max_strike
    ]

    # Always keep any open position's token in the watch list so exit rules still run
    existing_tokens = {c["token"] for c in selected}
    for pos_key in OPEN_POSITIONS:
        _, tok = pos_key.split(":", 1)
        if tok not in existing_tokens:
            for o in all_options:
                if o["token"] == tok:
                    selected.append(o)
                    break

    return selected


def _place_order(token: str, side: str, qty: int) -> dict:
    order_body = {
        "instrumentToken": str(token),
        "qty": int(qty),
        "type": side,
        "duration": "MIS",
        "orderType": "MKT",
        "price": 0,
    }
    if DRY_RUN:
        return {"dry_run": True, "order": order_body}

    resp = requests.post(
        f"{BASE_URL}/api/order/buysell",
        headers=_headers(),
        json=order_body,
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "dry_run": DRY_RUN,
        "lot_size": LOT_SIZE,
        "one_active_trade": ONE_ACTIVE_TRADE,
    })


@app.route("/tick", methods=["GET", "POST"])
def tick():
    now_ist = datetime.now(IST)
    if not API_KEY:
        return jsonify({"error": "MEGABULL_API_KEY is missing"}), 400
    if not _in_market_hours(now_ist):
        payload = {"status": "outside_market_hours"}
        _send_telegram(_format_tick_message(now_ist, payload))
        return jsonify(payload)

    index_token, all_options = _load_instruments_once_per_day()
    if not index_token:
        return jsonify({"error": "Could not find NIFTY index token in instruments"}), 400

    nifty_ltp = _fetch_ltp(index_token)
    candidates = _select_active_candidates(nifty_ltp, all_options)

    buy_picks = []
    tick_log = []

    for c in candidates:
        token = c["token"]
        opt_type = c["option_type"]
        pos_key = f"{opt_type}:{token}"
        try:
            price = _fetch_ltp(token)
            prev_p = PREV_PRICES.get(pos_key, price)
            momentum = ((price - prev_p) / prev_p) if prev_p > 0 and price > 0 else 0.0
            PREV_PRICES[pos_key] = price

            bar = {
                "price": price,
                "option_type": opt_type,
                "strike": str(c["strike"]),
                "expiry": c["expiry"],
            }
            position = OPEN_POSITIONS.get(pos_key)
            signal = generate_signal(
                bar,
                position,
                {"equity": 100000.0, "initial_capital": 100000.0},
            )

            order_res = None
            if signal == "EXIT" and position is not None:
                sell_qty = position.get("qty", LOT_SIZE)
                order_res = _place_order(token, "SELL", sell_qty)
                OPEN_POSITIONS.pop(pos_key, None)
            elif isinstance(signal, dict) and signal.get("action") in {"BUY_CE", "BUY_PE"}:
                if position is None:
                    lots = max(1, int(signal.get("qty", 1)))
                    buy_picks.append({
                        "pos_key": pos_key,
                        "token": token,
                        "price": price,
                        "momentum": momentum,
                        "action": signal.get("action"),
                        "order_qty": lots * LOT_SIZE,
                    })

            tick_log.append({
                "contract": pos_key,
                "symbol": c["trading_symbol"],
                "price": price,
                "signal": signal,
                "order": order_res,
            })
        except Exception as exc:
            tick_log.append({"contract": pos_key, "error": str(exc)})

    has_open_any = len(OPEN_POSITIONS) > 0
    if buy_picks and not (ONE_ACTIVE_TRADE and has_open_any):
        best = max(buy_picks, key=lambda x: x["momentum"])
        order_res = _place_order(best["token"], "BUY", best["order_qty"])
        OPEN_POSITIONS[best["pos_key"]] = {
            "entry_price": best["price"],
            "qty": best["order_qty"],
        }
        tick_log.append({"selected_entry": best, "order": order_res})

    payload = {
        "status": "tick_complete",
        "nifty_index_token": index_token,
        "nifty_ltp": nifty_ltp,
        "candidates_watched": len(candidates),
        "results": tick_log,
    }
    _send_telegram(_format_tick_message(now_ist, payload))

    compact_results = [
        item for item in tick_log
        if item.get("signal") != "HOLD" or "selected_entry" in item or "error" in item
    ]
    return jsonify({
        "status": "tick_complete",
        "nifty_ltp": nifty_ltp,
        "candidates_watched": len(candidates),
        "actionable_count": len(compact_results),
        "results": compact_results,
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
    
