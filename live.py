"""Live alerts for paper trading. Runs in GitHub Actions (.github/workflows/bot.yml).
If Alpaca PAPER keys are set (ALPACA_KEY/ALPACA_SECRET), every alerted setup is placed automatically
as a bracket order (entry + stop + target) in the Alpaca paper account, which shows in
TradingView once Alpaca is connected there. Without keys the bot stays alert-only. Prices come from Yahoo."""
import csv, math, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import data
from strategy import find_signal, find_pb, simulate

INDEXES = ["SPY", "QQQ"]
PB_UNIVERSE = ["NVDA", "AMZN", "TSLA", "META", "AAPL", "MSFT", "AMD", "GOOGL"]  # PB's usual large caps
ACCOUNT, RISK_PCT = 1_000, 0.01  # $1,000 of buys per day (like a real $1,000 cash account); risk 1% = $10
CASH_ACCOUNT = True  # trade only what a real $1,000 cash account would allow: no shorts (they need margin), settled cash only
NY = ZoneInfo("America/New_York")
HERE = os.path.dirname(__file__)
RESULTS = os.path.join(HERE, "results.csv")
TRADES = os.path.join(HERE, "trades.csv")  # every closed paper trade, for the daily and weekly money reports
REPORTED = os.path.join(HERE, ".reported_trades")  # trade alerts already sent by this job (afternoon scan -> scorecard)
TOPIC = os.getenv("NTFY_TOPIC")
if not TOPIC:
    sys.exit("Missing NTFY_TOPIC (.env locally, repo secret in GitHub)")

trading = None
if data.KEY and data.SECRET:
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import MarketOrderRequest, TakeProfitRequest, StopLossRequest
    from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass
    trading = TradingClient(data.KEY, data.SECRET, paper=True)  # PAPER ONLY - never change this
stale = set()  # (strategy, symbol) setups already logged as too old to alert
_paper_checked = False


def paper_only():
    """Second lock besides paper=True: refuse to touch any account that isn't an Alpaca PAPER account."""
    global _paper_checked
    if not _paper_checked:
        url = str(getattr(trading._base_url, "value", trading._base_url))
        acct = trading.get_account().account_number
        if "paper-api.alpaca.markets" not in url or not str(acct).startswith("PA"):
            notify("Trading BLOCKED", f"Not a paper account ({acct} @ {url}). No orders will be placed.")
            raise RuntimeError(f"refusing non-paper account {acct} @ {url}")
        _paper_checked = True


TV_SYMBOL = {"SPY": "AMEX:SPY", "QQQ": "NASDAQ:QQQ"}


def tv_link(sym):
    return f"https://www.tradingview.com/chart/?symbol={urllib.parse.quote(TV_SYMBOL.get(sym, sym))}"


def notify(title, msg, sym=None, tags=None):
    headers = {"Title": title}
    if tags:  # ntfy turns tag names into emoji in the title (headers can't carry emoji themselves)
        headers["Tags"] = tags
    if sym:
        # Tap opens the TradingView app (tested: the app scheme can't jump to a symbol); button opens the chart on the web.
        actions = [f"view, Open app, tradingview://", f"view, {sym} chart (web), {tv_link(sym)}"]
        headers.update({"Click": "tradingview://", "Actions": "; ".join(actions)})
    req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg.encode(), headers=headers)
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:  # an alert failure must not stop scanning/logging
        print("ntfy failed:", e)


def append(path, header, row):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


def today_bars(sym):
    now = datetime.now(NY)
    days = data.by_day(data.load(sym, now - timedelta(days=6), now, live=True))
    if len(days) < 2 or days[-1][0] != now.date():
        return None, None  # holiday / no data yet
    day = days[-1][1]
    return days[-2][1], day[day.index < now.replace(second=0, microsecond=0)]  # closed bars only


def alert_text(sym, sig):
    entry, stop, target = sig["entry"], sig["stop"], sig["target"]
    # 1% risk, but never more shares than the account can pay for (tight stops would otherwise balloon size)
    qty = min(math.floor(ACCOUNT * RISK_PCT / abs(stop - entry)), math.floor(ACCOUNT / entry))
    gain, loss = qty * abs(target - entry), qty * abs(stop - entry)
    side = "SELL SHORT" if sig["side"] == "short" else "BUY"
    msg = (f"{side} {qty} shares {sym} now (~{entry:.2f})\n"
           f"Target {target:.2f}: +${gain:,.0f} (price moves {abs(target-entry)/entry:.2%})\n"
           f"Stop {stop:.2f}: -${loss:,.0f} (price moves {abs(stop-entry)/entry:.2%})\n"
           f"Reward/risk {gain/loss:.1f}x | tap to open TradingView app")
    return msg, qty


def pb_picks():
    """PB trades the day's biggest premarket gainer (long) and loser (short) among his large caps."""
    gaps = {}
    for sym in PB_UNIVERSE:
        prev, day = today_bars(sym)
        if day is None:
            continue
        pre, pc = day.between_time("04:00", "09:29"), prev.between_time("09:30", "15:59").close
        if len(pre) and len(pc):
            gaps[sym] = pre.close.iloc[-1] / pc.iloc[-1] - 1
    if not gaps:
        return {}
    return {"long": max(gaps, key=gaps.get), "short": min(gaps, key=gaps.get)}


def plan(picks):
    """(strategy, symbol, side or None, alerted?) for today. Watch-only rows are only scored."""
    rows = [("TJR", s, None, True) for s in INDEXES]
    rows += [("PB", sym, side, True) for side, sym in picks.items()]
    rows += [("PB", s, None, False) for s in INDEXES] + [("TJR", s, None, False) for s in ["AMZN", "NVDA"]]
    return rows


def detect(name, side, prev, day):
    return find_signal(prev, day) if name == "TJR" else find_pb(prev, day, side)


def scan(start, end, sent, picks):
    """Alert on a setup if its entry bar falls in [start, end] (HH:MM, NY time).
    No saved state: each detector returns the day's first setup, so each one is alerted once,
    and the two cloud runs split the day by entry time so they never double-alert."""
    for name, sym, side, alerted in plan(picks):
        if not alerted or (name, sym) in sent:
            continue
        prev, day = today_bars(sym)
        if day is None or day.empty:
            continue
        sig = detect(name, side, prev, day)
        if not sig or not (start <= sig["time"].strftime("%H:%M") <= end):
            continue
        # Time-based, not bar-count: Yahoo sometimes serves a bar late or revised (SPY 9:52 on 2026-11-23
        # was dropped by the old 3-bar rule). Bar t closes at t+1 min; 6 min covers that lag.
        age = (datetime.now(NY) - sig["time"]).total_seconds() / 60 - 1
        if age > 6:
            if (name, sym) not in stale:
                stale.add((name, sym))
                print(datetime.now(NY), f"skipped stale {name} {sym} setup from {sig['time']:%H:%M} ({age:.0f} min old)")
            continue
        sent.add((name, sym))
        msg, qty = alert_text(sym, sig)
        if age >= 2:
            msg += f"\n(Setup closed {age:.0f} min ago: check price is still near entry)"
        why = {"long": " (top premarket gainer)", "short": " (top premarket loser)"}.get(side, "") if name == "PB" else ""
        auto = trading and qty >= 1
        if auto and CASH_ACCOUNT and sig["side"] == "short":
            auto = False
            msg += "\nNot traded: a real $1,000 cash account can't short (still scored as what-if)"
        elif auto:
            msg += "\nPlacing it automatically (paper)"
        print(datetime.now(NY), name, msg)
        notify(f"{name} setup: {sig['side']} {sym}{why}", msg, sym=sym)
        if auto:
            place(name, sym, sig, qty)


MIN_RR_LEFT = 1.0  # at the moment of placing, the target must still be at least as far away as the stop


def rr_left(sig, price):
    """Reward/risk still on the table at `price` (side-independent). <= 0 means price already hit the target or stop."""
    reward, risk = abs(sig["target"] - price), abs(sig["stop"] - price)
    between = min(sig["stop"], sig["target"]) < price < max(sig["stop"], sig["target"])
    return reward / risk if between and risk else 0.0


def last_price(sym):
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockLatestTradeRequest
    from alpaca.data.enums import DataFeed
    client = StockHistoricalDataClient(data.KEY, data.SECRET)
    return float(client.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=sym, feed=DataFeed.IEX))[sym].price)


def spent_today():
    """Cash account rule: sale proceeds settle the next business day (T+1), so each day only the settled
    $1,000 can buy stock; money freed by closing a trade can't be reused until tomorrow."""
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    start = datetime.combine(datetime.now(NY).date(), datetime.min.time(), NY)
    orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, after=start, nested=True, limit=500))
    return sum(float(o.filled_qty or 0) * float(o.filled_avg_price or 0) for o in orders if o.side == OrderSide.BUY
               and o.order_class == OrderClass.BRACKET)


def place(name, sym, sig, qty):
    """Auto-place a PAPER bracket order for an alerted setup, unless price already ran away from the entry."""
    try:
        paper_only()
        # 2026-11-25: NVDA short alerted at 142.71 filled at 142.38 = the target, so the trade was already over.
        price = last_price(sym)
        left = rr_left(sig, price)
        if left < MIN_RR_LEFT:
            return notify(f"Skipped: {sym} already moved", f"Price is {price:.2f} now (alert entry {sig['entry']:.2f}, "
                          f"stop {sig['stop']:.2f}, target {sig['target']:.2f}). Only {left:.1f}x reward/risk left, "
                          f"so no order was placed.")
        used = spent_today()
        qty = min(qty, math.floor((ACCOUNT - used) / price))  # stay within today's settled $1,000
        if qty < 1:
            return notify(f"Skipped: {sym}, budget used", f"${used:,.0f} of today's ${ACCOUNT:,} was already spent on buys. "
                          f"In a real cash account, money from a sale settles the next business day, so it can't be "
                          f"reused today. No order was placed.")
        order = trading.submit_order(MarketOrderRequest(
            symbol=sym, qty=qty, side=OrderSide.SELL if sig["side"] == "short" else OrderSide.BUY,
            time_in_force=TimeInForce.DAY, order_class=OrderClass.BRACKET,
            client_order_id=f"{name}-{sym}-{os.urandom(4).hex()}",  # strategy name, read back by closed_trades
            take_profit=TakeProfitRequest(limit_price=round(sig["target"], 2)),
            stop_loss=StopLossRequest(stop_price=round(sig["stop"], 2))))
        notify(f"Order placed: {sig['side']} {qty} {sym}",
               f"Paper order sent at ~{price:.2f} ({left:.1f}x reward/risk left). Stop {sig['stop']:.2f}, target {sig['target']:.2f} "
               f"are attached.\nOrder {order.id}")
    except Exception as e:  # e.g. price already past the stop/target: Alpaca rejects the bracket
        notify(f"Not placed: {sym}", f"Alpaca refused the order: {str(e)[:250]}")


def money(x):
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def closed_trades(day):
    """Today's finished paper trades: each filled bracket entry paired with its filled stop/target leg,
    or with the end-of-day close order (flatten) for that symbol. Trades still open are left out."""
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    start = datetime.combine(day, datetime.min.time(), NY)
    orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=start,
                                                 until=start + timedelta(days=1), nested=True, limit=500))
    closes = [o for o in orders if o.order_class != OrderClass.BRACKET and o.filled_at]
    trades = []
    for o in orders:
        if o.order_class != OrderClass.BRACKET or not o.filled_at:
            continue
        out = next((g for g in o.legs or [] if g.filled_at), None)
        how = ("hit target" if out.type.value == "limit" else "hit stop") if out else "closed at end of day"
        out = out or next((c for c in sorted(closes, key=lambda c: c.filled_at)
                           if c.symbol == o.symbol and c.side != o.side and c.filled_at > o.filled_at), None)
        if not out:
            continue
        side = "long" if o.side == OrderSide.BUY else "short"
        entry, exit_, qty = float(o.filled_avg_price), float(out.filled_avg_price), float(o.filled_qty)
        tag = (o.client_order_id or "").split("-")[0]
        trades.append({"id": str(o.id), "date": day.isoformat(), "time": out.filled_at.astimezone(NY).strftime("%H:%M"),
                       "strategy": tag if tag in ("TJR", "PB") else "", "sym": o.symbol, "side": side, "qty": qty,
                       "entry": entry, "exit": exit_, "how": how,
                       "pnl": round((exit_ - entry) * qty * (1 if side == "long" else -1), 2)})
    return trades


def trade_alert(t):
    won = t["pnl"] >= 0
    notify(f"{'Made' if won else 'Lost'} ${abs(t['pnl']):,.2f} on {t['sym']}",
           f"{'💰💰💰 Made money!' if won else '📉 Lost money.'} {t['strategy']} {t['side']} {t['qty']:g} {t['sym']}: "
           f"in at {t['entry']:.2f}, out at {t['exit']:.2f} ({t['how']}) = {money(t['pnl'])}",
           tags="moneybag,moneybag,moneybag" if won else "chart_with_downwards_trend")


def report_exits(lo, hi=None):
    """Alert each paper trade that closed at lo <= HH:MM < hi, once. The morning and afternoon jobs run on
    different machines, so they split the day by exit time; within one job the REPORTED file stops repeats."""
    if not trading:
        return
    seen = set(open(REPORTED).read().split()) if os.path.exists(REPORTED) else set()
    for t in closed_trades(datetime.now(NY).date()):
        if t["id"] not in seen and lo <= t["time"] and (hi is None or t["time"] < hi):
            trade_alert(t)
            with open(REPORTED, "a") as f:
                f.write(t["id"] + "\n")


def day_text(trades):
    """(title, body, tags) for the end-of-day money report."""
    if not trades:
        return "Today: no trades", "The bot didn't take any trades today.", None
    total = sum(t["pnl"] for t in trades)
    wins = sum(t["pnl"] >= 0 for t in trades)
    lines = [f"{t['sym']} {t['side']} {t['strategy']}: {money(t['pnl'])} ({t['how']})" for t in trades]
    head = f"{'💰 Made' if total >= 0 else '📉 Lost'} ${abs(total):,.2f} today"
    body = f"{head} from {len(trades)} trade(s): {wins} won, {len(trades) - wins} lost.\n" + "\n".join(lines)
    return (f"Today: {'made' if total >= 0 else 'lost'} ${abs(total):,.2f}", body,
            "moneybag" if total >= 0 else "chart_with_downwards_trend")


def week_text(rows):
    """(title, body, tags) for the Friday report, from trades.csv rows of this week."""
    if not rows:
        return "This week: no trades", "The bot didn't take any trades this week.", None
    pnl = [float(r["pnl"]) for r in rows]
    total, wins = sum(pnl), sum(p >= 0 for p in pnl)
    days = {}
    for r in rows:
        days[r["date"]] = days.get(r["date"], 0) + float(r["pnl"])
    strat = {}
    for r in rows:
        strat[r["strategy"] or "other"] = strat.get(r["strategy"] or "other", 0) + float(r["pnl"])
    best, worst = max(rows, key=lambda r: float(r["pnl"])), min(rows, key=lambda r: float(r["pnl"]))
    body = (f"{'💰 Made' if total >= 0 else '📉 Lost'} ${abs(total):,.2f} this week from {len(rows)} trade(s): "
            f"{wins} won, {len(rows) - wins} lost ({wins / len(rows):.0%} win rate).\n\nBy day:\n"
            + "\n".join(f"{datetime.strptime(d, '%Y-%m-%d'):%a %m-%d}: {money(v)}" for d, v in sorted(days.items()))
            + "\n\nBy strategy:\n" + "\n".join(f"{k}: {money(v)}" for k, v in sorted(strat.items()))
            + f"\n\nBest: {best['sym']} {best['date'][5:]} {money(float(best['pnl']))}"
            + f"\nWorst: {worst['sym']} {worst['date'][5:]} {money(float(worst['pnl']))}")
    return (f"This week: {'made' if total >= 0 else 'lost'} ${abs(total):,.2f}", body,
            "moneybag" if total >= 0 else "chart_with_downwards_trend")


def money_reports(today):
    """End of day: alert trades not yet alerted, save them all to trades.csv, send the day's money report,
    and on the week's last trading day (Friday, or earlier if Friday is a holiday) the week's report."""
    if not trading:
        return
    report_exits("12:30")  # afternoon exits, incl. the end-of-day closes
    trades = closed_trades(today)
    cols = ["date", "time", "strategy", "sym", "side", "qty", "entry", "exit", "how", "pnl"]
    for t in trades:
        append(TRADES, cols, [t[c] for c in cols])
    title, body, tags = day_text(trades)
    notify(title, body, tags=tags)
    if all(market_close(today + timedelta(days=d)) is None for d in range(1, 5 - today.weekday())):
        monday = (today - timedelta(days=today.weekday())).isoformat()
        rows = [r for r in csv.DictReader(open(TRADES))
                if monday <= r["date"] <= today.isoformat()] if os.path.exists(TRADES) else []
        notify(*week_text(rows)[:2], tags=week_text(rows)[2])


def flatten():
    """Day trades only: close every paper position and cancel leftover stop/target orders before the bell."""
    if not trading:
        return ""
    paper_only()
    trading.close_all_positions(cancel_orders=True)
    a = trading.get_account()
    return f"\nAlpaca paper P&L today: {float(a.equity) - float(a.last_equity):+,.2f} (equity {float(a.equity):,.2f})"


def score_day(pnl="", exit_time="15:55"):
    """Re-run today's setups on the full day and record what each would have made."""
    lines, picks = [], pb_picks()
    for name, sym, side, alerted in plan(picks):
        prev, day = today_bars(sym)
        sig = detect(name, side, prev, day) if day is not None else None
        if not sig:
            continue
        R = simulate(day, sig, exit_time)
        tag = "" if alerted else " (watch-only)"
        lines.append(f"{name} {sym}{tag} {sig['side']} @ {sig['time']:%H:%M}: {R:+.2f}R (${R*ACCOUNT*RISK_PCT:+,.0f})")
        append(RESULTS, ["date", "time", "strategy", "sym", "side", "entry", "stop", "target", "R", "alerted"],
               [sig["time"].date(), sig["time"].strftime("%H:%M"), name, sym, sig["side"],
                round(sig["entry"], 2), round(sig["stop"], 2), round(sig["target"], 2), round(R, 2), alerted])
    head = f"PB picks: {picks.get('long', '-')} (long), {picks.get('short', '-')} (short)"
    notify("Strategy check (what-if)", head + "\n" + ("\n".join(lines) if lines else "No setups today.") + pnl)
    print("scored:", head, lines or "no setups today")


def market_close(day=None):
    """Close time (HH:MM NY) from Alpaca's market calendar: "13:00" on half days, None on holidays.
    Without Alpaca keys, or if the calendar call fails, assume a normal 16:00 close."""
    day = day or datetime.now(NY).date()
    if not trading:
        return "16:00"
    try:
        from alpaca.trading.requests import GetCalendarRequest
        cal = trading.get_calendar(GetCalendarRequest(start=day, end=day))
    except Exception as e:
        print("calendar failed, assuming 16:00 close:", e)
        return "16:00"
    return cal[0].close.strftime("%H:%M") if cal and cal[0].date == day else None


def shift(hhmm, minutes):
    return (datetime.strptime(hhmm, "%H:%M") + timedelta(minutes=minutes)).strftime("%H:%M")


def wait_until(hhmm):
    while datetime.now(NY).strftime("%H:%M") < hhmm:
        time.sleep(20)


if __name__ == "__main__":
    # live.py scan 09:30 12:29   -> alerts for setups entered 09:30-12:29
    # live.py score              -> end-of-day scorecard (run after 15:56)
    if datetime.now(NY).weekday() >= 5:
        print("Weekend.")
        sys.exit()
    close = market_close()  # half days (e.g. day after Thanksgiving) close at 13:00
    if close is None:
        print("Market holiday: nothing to do.")
        sys.exit()
    last_entry = shift(close, -16)  # 15:44 on a normal day: leaves time before the exit at close-5
    if sys.argv[1:2] == ["score"]:
        wait_until(shift(close, -5))
        pnl = flatten()
        wait_until(shift(close, -3))
        try:
            money_reports(datetime.now(NY).date())
        except Exception as e:  # the strategy scorecard below must still go out
            notify("Money report failed", str(e)[:300])
        score_day(pnl, shift(close, -5))
        sys.exit()
    start, end = sys.argv[2], min(sys.argv[3], last_entry)
    if start > end:
        print(f"Early close at {close}: this window has nothing to scan.")
        sys.exit()
    wait_until(start)
    stop_at = (datetime.strptime(end, "%H:%M") + timedelta(minutes=2)).strftime("%H:%M")  # catch the last bar
    sent, errors, picks, last_min = set(), 0, None, None
    while datetime.now(NY).strftime("%H:%M") <= stop_at:
        time.sleep(5)
        try:
            now = datetime.now(NY)
            if now.strftime("%H:%M") != last_min and now.second >= 3 and now.strftime("%H:%M") <= stop_at:
                last_min = now.strftime("%H:%M")  # scan once per minute, ~3s after the bar closes
                if not picks:
                    picks = pb_picks()  # premarket is over by now, so the picks are fixed for the day
                    if start == "09:30":  # daily heartbeat: if this doesn't arrive by ~9:35, the bot isn't running
                        notify("Bot is on", f"Watching TJR on {', '.join(INDEXES)} and PB on "
                               f"{picks.get('long', '-')} (long) / {picks.get('short', '-')} (short) until "
                               f"{datetime.strptime(last_entry, '%H:%M'):%-I:%M %p}."
                               + (f" Early close today ({close})." if close != "16:00" else "")
                               + (" Paper trades place automatically (cash account rules: longs only, $1,000 of buys per day)." if trading else ""))
                scan(start, end, sent, picks)
                report_exits(start, "12:30" if start < "12:30" else None)  # "Made/Lost $" alert per closed trade
        except Exception as e:
            print("loop error:", e)
            errors += 1
            if errors == 3:  # a blip is normal; tell the phone if it keeps failing
                notify("Paper trader error", str(e)[:300])
