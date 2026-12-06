def _contract_key(bar: dict) -> tuple:
    opt_type = str(bar.get("option_type", "CE")).strip().upper()
    strike = str(bar.get("strike", "")).strip()
    expiry = str(bar.get("expiry", "")).strip()
    return (opt_type, strike, expiry)


def _safe_float(val, default=0.0) -> float:
    if val is None:
        return default
    try:
        out = float(val)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def generate_signal(bar: dict, position: dict | None, context: dict | None = None):
    """
    Trend-continuation breakout strategy focused on high-quality CE/PE
    momentum, stricter PE filtering, peak-aware position sizing, and
    asymmetric profit capture.
    """
    price = _safe_float(bar.get("price"), 0.0)
    if price <= 0.0:
        return "HOLD"

    books = getattr(generate_signal, "_books", None)
    if books is None:
        books = {}
        generate_signal._books = books

    key = _contract_key(bar)
    opt_type = key[0] if key[0] in {"CE", "PE"} else "CE"

    state = books.get(key)
    if state is None:
        state = {
            "count": 0,
            "prev_price": price,
            "prev_ema_fast": price,
            "prev_ema_mid": price,
            "ema_fast": price,
            "ema_mid": price,
            "ema_slow": price,
            "recent_highs": [],
            "peak_since_entry": price,
            "breakeven_armed": False,
        }
        books[key] = state

    state["count"] += 1
    prev_price = state["prev_price"]
    prev_ema_fast = state["ema_fast"]
    prev_ema_mid = state["ema_mid"]

    k_fast = 2.0 / (7.0 + 1.0)
    k_mid = 2.0 / (22.0 + 1.0)
    k_slow = 2.0 / (55.0 + 1.0)

    ema_fast = (price * k_fast) + (state["ema_fast"] * (1.0 - k_fast))
    ema_mid = (price * k_mid) + (state["ema_mid"] * (1.0 - k_mid))
    ema_slow = (price * k_slow) + (state["ema_slow"] * (1.0 - k_slow))

    jump_ratio = abs(price - prev_price) / prev_price if prev_price > 0 else 0.0
    bar_return = (price - prev_price) / prev_price if prev_price > 0 else 0.0

    recent_highs = state["recent_highs"]
    prior_high = max(recent_highs) if len(recent_highs) >= 5 else price
    recent_highs.append(price)
    if len(recent_highs) > 8:
        recent_highs.pop(0)

    state["prev_price"] = price
    state["prev_ema_fast"] = prev_ema_fast
    state["prev_ema_mid"] = prev_ema_mid
    state["ema_fast"] = ema_fast
    state["ema_mid"] = ema_mid
    state["ema_slow"] = ema_slow

    if state["count"] < 35 or jump_ratio > 0.11:
        return "HOLD"

    stop_loss_pct = 0.019
    breakeven_arm_pct = 0.020
    breakeven_floor_pct = 0.002
    trail_trigger_pct = 0.035
    trail_giveback_pct = 0.014
    take_profit_pct = 0.085

    if position is not None:
        entry_price = _safe_float(position.get("entry_price"), price)
        if entry_price > 0.0:
            pnl_pct = (price - entry_price) / entry_price

            if price > state["peak_since_entry"]:
                state["peak_since_entry"] = price

            if pnl_pct >= breakeven_arm_pct:
                state["breakeven_armed"] = True

            if pnl_pct >= take_profit_pct:
                state["peak_since_entry"] = 0.0
                state["breakeven_armed"] = False
                return "EXIT"

            if pnl_pct >= trail_trigger_pct:
                giveback = (state["peak_since_entry"] - price) / state["peak_since_entry"]
                if giveback >= trail_giveback_pct:
                    state["peak_since_entry"] = 0.0
                    state["breakeven_armed"] = False
                    return "EXIT"

            if state["breakeven_armed"] and pnl_pct <= breakeven_floor_pct:
                state["peak_since_entry"] = 0.0
                state["breakeven_armed"] = False
                return "EXIT"

            if (not state["breakeven_armed"]) and pnl_pct <= -stop_loss_pct:
                state["peak_since_entry"] = 0.0
                state["breakeven_armed"] = False
                return "EXIT"

        if price < ema_mid and ema_fast < ema_mid:
            state["peak_since_entry"] = 0.0
            state["breakeven_armed"] = False
            return "EXIT"

        return "HOLD"

    spread_pct = ((ema_fast - ema_mid) / ema_mid) if ema_mid > 0 else 0.0
    trend_aligned = (
        (ema_fast > ema_mid)
        and (ema_mid > ema_slow)
        and (ema_fast > prev_ema_fast)
        and (ema_mid > prev_ema_mid)
        and (price > ema_fast)
        and (spread_pct >= 0.0018)
    )
    breakout_ok = (price > prior_high) and (0.002 <= bar_return <= 0.030)
    premium_ok = price >= 50.0

    # Stricter threshold for PE since PE was a net drag in the last run
    if opt_type == "PE":
        pe_ok = spread_pct >= 0.0035 and (0.003 <= bar_return <= 0.022) and price >= 60.0
        qualified = trend_aligned and breakout_ok and premium_ok and pe_ok
    else:
        qualified = trend_aligned and breakout_ok and premium_ok

    if qualified:
        state["peak_since_entry"] = price
        state["breakeven_armed"] = False

        equity = _safe_float((context or {}).get("equity"), 100000.0)
        init_cap = _safe_float((context or {}).get("initial_capital"), 100000.0)

        # Track strategy equity peak to avoid scaling up during drawdowns
        eq_peak = _safe_float(getattr(generate_signal, "_eq_peak", init_cap), init_cap)
        if equity > eq_peak:
            eq_peak = equity
            generate_signal._eq_peak = eq_peak

        in_drawdown = (eq_peak - equity) > (0.04 * eq_peak)
        if in_drawdown or equity < init_cap * 1.10:
            qty = 1
        elif equity >= init_cap * 1.45:
            qty = 3
        else:
            qty = 2

        action = "BUY_PE" if opt_type == "PE" else "BUY_CE"
        return {"action": action, "qty": qty}

    return "HOLD"
