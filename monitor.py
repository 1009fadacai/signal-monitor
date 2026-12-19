import json, os, pathlib, sys, time
import numpy as np
import pandas as pd
import requests

BOT_TOKEN = os.environ.get("BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
FORCE_TEST = os.environ.get("FORCE_TEST") == "1"          # 測試：只推 1 則
LOOP_SECONDS = int(os.environ.get("LOOP_SECONDS", "0"))   # >0：持續執行，每隔幾秒一輪

HL_URL = "https://api.hyperliquid.xyz/info"
REQUEST_GAP = 1.25   # 每次請求間隔（秒），配合 Hyperliquid 每分鐘 1,200 權重的限流
CANDLES = 300

# 你的代號 -> Hyperliquid 代號
SYMBOLS = {
    "XAUUSDT": "xyz:GOLD", "XAGUSDT": "xyz:SILVER", "BZUSDT": "xyz:BRENTOIL",
    "NATGASUSDT": "xyz:NATGAS",
    "BTCUSDT": "BTC", "ETHUSDT": "ETH", "ZECUSDT": "ZEC",
    "COINUSDT": "xyz:COIN", "CRCLUSDT": "xyz:CRCL", "MSTRUSDT": "xyz:MSTR",
    "EWYUSDT": "xyz:EWY", "KORUUSDT": "xyz:KORU",
    "SOXLUSDT": "xyz:SOXL", "SOXSUSDT": "xyz:SOXS",
    "SAMSUNGUSDT": "xyz:SMSN", "SKHYNIXUSDT": "xyz:SKHX",
    "CXMTUSDT": "xyz:CXMT", "UNITREEUSDT": "xyz:UNITREE", "MINIMAXUSDT": "xyz:MINIMAX",
    "SPYUSDT": "xyz:SP500", "QQQUSDT": "xyz:XYZ100",
    "SNDKUSDT": "xyz:SNDK", "NVDAUSDT": "xyz:NVDA", "MRVLUSDT": "xyz:MRVL",
    "MUUSDT": "xyz:MU", "NBISUSDT": "xyz:NBIS", "CRWVUSDT": "xyz:CRWV",
    "DRAMUSDT": "xyz:DRAM", "AAPLUSDT": "xyz:AAPL", "AMDUSDT": "xyz:AMD",
    "ANTUSDT": "xyz:ANT", "SPCXUSDT": "xyz:SPCX", "TSLAUSDT": "xyz:TSLA",
    "GOOGLUSDT": "xyz:GOOGL", "METAUSDT": "xyz:META", "AMZNUSDT": "xyz:AMZN",
    "INTCUSDT": "xyz:INTC", "MSFTUSDT": "xyz:MSFT", "HOODUSDT": "xyz:HOOD",
    "RKLBUSDT": "xyz:RKLB", "GLWUSDT": "xyz:GLW", "ORCLUSDT": "xyz:ORCL",
    "BEUSDT": "xyz:BE", "COSTUSDT": "xyz:COST",
    "OPENAIUSDT": "io:OAI",
}
EXTRA_CHECK = ["xyz:SKHY"]  # --check 時多印出來比對用

TIMEFRAMES = ["15m", "1h", "4h", "1d"]
TF_MS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}

# ===== 信號開關 =====
ENABLE_KC1 = True    # 肯特納 1 觸及（盤中，不等收盤）
ENABLE_KC2 = False   # 肯特納 2 觸及（等收盤）
ENABLE_PB = True     # %B 穿越（等收盤）
ENABLE_WR = True     # W%R 穿越（等收盤）
ENABLE_LWMA = False  # LWMA 轉向（等收盤）

# ===== 參數 =====
KC1_LEN, KC1_MULT = 9, 2.0
KC2_LEN, KC2_MULT = 20, 1.5
PB_LEN, PB_MULT, PB_OB, PB_OS = 100, 2.0, 1.0, 0.0
WR_LEN, WR_OB, WR_OS = 100, -20.0, -80.0
LWMA_PERIOD, LWMA_WEIGHT = 20, 20

# ---------- 去重狀態 ----------
# key = 標的|週期|信號|K線時間，value = 推送時間。舊格式的狀態不能用，第一輪會靜默重建
STATE = pathlib.Path("state.json")
_raw = json.loads(STATE.read_text()) if STATE.exists() else {}
STATE_OK = _raw.get("_v") == 2
last_signal = _raw if STATE_OK else {"_v": 2}
SESSION = requests.Session()


def save_state():
    STATE.write_text(json.dumps(last_signal))


def prune_state(days=10):
    cutoff = int(time.time()) - days * 86400
    for k in [k for k, v in last_signal.items() if k != "_v" and v < cutoff]:
        del last_signal[k]


# ---------- 網路 ----------
def send_tg(text):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("沒有設定 BOT_TOKEN / CHAT_ID")
    for _ in range(3):
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": text},
            timeout=15,
        )
        if r.status_code == 429:
            try:
                wait = r.json().get("parameters", {}).get("retry_after", 5)
            except Exception:
                wait = 5
            time.sleep(wait + 1)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Telegram 限流，重試失敗")


def hl_post(body):
    for attempt in range(5):
        try:
            r = SESSION.post(HL_URL, json=body, timeout=20)
        except requests.exceptions.RequestException:
            time.sleep(3 * (attempt + 1))   # 連線中斷，稍等再試
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("Hyperliquid 請求重試失敗")


def fetch_df(coin, tf):
    now = int(time.time() * 1000)
    raw = hl_post({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": tf,
                "startTime": now - CANDLES * TF_MS[tf], "endTime": now},
    })
    df = pd.DataFrame(raw)
    if df.empty:
        return df
    for col in ["o", "h", "l", "c", "v"]:
        df[col] = df[col].astype(float)
    return df[["t", "T", "o", "h", "l", "c", "v"]].sort_values("t").reset_index(drop=True)


# ---------- 指標函數 ----------
def atr(df, length):
    prev_close = df["c"].shift(1)
    tr = pd.concat(
        [df["h"] - df["l"], (df["h"] - prev_close).abs(), (df["l"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / length, adjust=False).mean()


def keltner(df, length, mult):
    mid = df["c"].ewm(span=length, adjust=False).mean()
    a = atr(df, length)
    return mid + mult * a, mid - mult * a


def lwma(src, period, weight):
    sub = weight / period - 1
    num, den = 0, 0
    for i in range(period):
        w = (weight - i) - sub
        num = num + src.shift(i) * w
        den += w
    return num / den


def crossover(s, level):
    return (s.shift(1) <= level) & (s > level)


def crossunder(s, level):
    return (s.shift(1) >= level) & (s < level)


def kc_touch(df, length, mult, name, idxs):
    up, lo = keltner(df, length, mult)
    out = []
    for i in idxs:
        ts = int(df["t"].iloc[i])
        if df["h"].iloc[i] >= up.iloc[i]:
            out.append((f"{name} 上軌觸及", ts))
        if df["l"].iloc[i] <= lo.iloc[i]:
            out.append((f"{name} 下軌觸及", ts))
    return out


def check_signals(df, ic, il):
    """ic = 最後一根已收盤 K 線的位置；il = 進行中 K 線的位置（沒有則為 None）
    KC1 檢查 ic 和 il；其他信號只看 ic"""
    ts_closed = int(df["t"].iloc[ic])
    h, l, c = df["h"], df["l"], df["c"]
    sigs = []

    if ENABLE_KC1:
        sigs += kc_touch(df, KC1_LEN, KC1_MULT, "KC1", (ic,) if il is None else (ic, il))
    if ENABLE_KC2:
        sigs += kc_touch(df, KC2_LEN, KC2_MULT, "KC2", (ic,))

    if ENABLE_PB:
        basis = c.rolling(PB_LEN).mean()
        dev = PB_MULT * c.rolling(PB_LEN).std(ddof=0)
        pb = (c - (basis - dev)) / np.maximum(2 * dev, 1e-6)
        if crossover(pb, PB_OS).iloc[ic]:
            sigs.append(("%B 做多", ts_closed))
        if crossunder(pb, PB_OB).iloc[ic]:
            sigs.append(("%B 做空", ts_closed))

    if ENABLE_WR:
        hh = h.rolling(WR_LEN).max()
        ll = l.rolling(WR_LEN).min()
        wpr = -100 * (hh - c) / np.maximum(hh - ll, 0.0001)
        if crossover(wpr, WR_OS).iloc[ic]:
            sigs.append(("W%R 做多", ts_closed))
        if crossunder(wpr, WR_OB).iloc[ic]:
            sigs.append(("W%R 做空", ts_closed))

    if ENABLE_LWMA:
        lw = lwma(c, LWMA_PERIOD, LWMA_WEIGHT)
        rise = lw > lw.shift(1)
        fall = lw < lw.shift(1)
        if rise.iloc[ic] and not rise.iloc[ic - 1]:
            sigs.append(("LWMA 轉為上升", ts_closed))
        if fall.iloc[ic] and not fall.iloc[ic - 1]:
            sigs.append(("LWMA 轉為下降", ts_closed))

    return sigs


def fmt_time(ts):
    t = pd.to_datetime(ts, unit="ms", utc=True).tz_convert("Asia/Taipei")
    return f"{t:%m-%d %H:%M}"


def scan(label, coin, tf, silent):
    try:
        df = fetch_df(coin, tf)
        if len(df) < 30:
            return
        now = int(time.time() * 1000)
        live = df["T"].iloc[-1] >= now        # 最後一根是否還在進行中
        ic, il = (-2, -1) if live else (-1, None)
        price = df["c"].iloc[-1]
        if FORCE_TEST:
            sigs = [("TEST 測試訊號", int(df["t"].iloc[ic]))]
        else:
            sigs = check_signals(df, ic, il)
        # 去重 key 包含 K 線時間：每一根 K 線的每一種信號只會推一次
        new = [(s, t) for s, t in sigs
               if FORCE_TEST or f"{label}|{tf}|{s}|{t}" not in last_signal]
        if sigs:
            print(f"{label} {tf}: {[s for s, _ in sigs]}")
        if new:
            if not silent:
                send_tg(
                    f"{label} {tf}\n"
                    + "\n".join(f"• {s}（K線 {fmt_time(t)}）" for s, t in new)
                    + f"\n現價 {price}"
                )
                print(f"  -> 已推送 {label} {tf}: {[s for s, _ in new]}")
            if not FORCE_TEST:  # 推送成功（或靜默模式）才記錄；推送失敗下一輪會重試
                stamp = int(time.time())
                for s, t in new:
                    last_signal[f"{label}|{tf}|{s}|{t}"] = stamp
    except Exception as e:
        print(f"{label} {tf} 失敗: {e}")


def check():
    """列出每個標的抓得到幾根 1h K 線和最新價，用來和 TradingView 比對"""
    for label, coin in list(SYMBOLS.items()) + [(c, c) for c in EXTRA_CHECK]:
        try:
            df = fetch_df(coin, "1h")
            print(f"{label:12s} {coin:14s} 1h 共 {len(df):3d} 根  最新價 {df['c'].iloc[-1] if len(df) else '無資料'}")
        except Exception as e:
            print(f"{label:12s} {coin:14s} 失敗: {e}")
        time.sleep(REQUEST_GAP)


def run_once(targets, silent):
    for label, coin, tf in targets:
        scan(label, coin, tf, silent)
        save_state()          # 每掃一個就存檔，中途被中斷也不會重複推送
        time.sleep(REQUEST_GAP)
    prune_state()
    save_state()


def main():
    if "--check" in sys.argv:
        check()
        return
    targets = [(label, coin, tf) for tf in TIMEFRAMES for label, coin in SYMBOLS.items()]
    if FORCE_TEST:
        targets = targets[:1]
    # 沒有可用的狀態（第一次或舊格式）：只記錄現有信號、不推送，避免一次爆量
    silent = not STATE_OK and not FORCE_TEST
    while True:
        t0 = time.time()
        run_once(targets, silent)
        print(f"本輪完成，用時 {time.time() - t0:.0f} 秒")
        silent = False
        if not LOOP_SECONDS:
            break
        time.sleep(LOOP_SECONDS)


main()