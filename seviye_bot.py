import json
import os
import time
from datetime import datetime, timezone

import requests

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
MANUAL = os.environ.get("MANUAL_RUN") == "true"   # sadece elle "Run workflow" ile calistirinca

SPOT = "https://data-api.binance.vision/api/v3"
FUT = "https://fapi.binance.com/fapi/v1"

# ---- AYARLAR ----
NEAR_PCT = 1.0               # fiyat dunun zirve/dibine bu yuzdeden yakinsa "yaklasiyor" uyarisi
BREAK_MAX_PCT = 1.5          # seviyeyi kirdiktan sonra en fazla bu kadar uzaklasmissa "kirdi" uyarisi
MIN_RANGE_PCT = 2.0          # dunun zirve-dip araligi bundan darsa (yatay gun) coin atlanir
TOP_N = 100                  # 24s hacmine gore en buyuk kac coin taransin
MIN_VOL_24H = 30_000_000     # 24s hacmi (USDT) bunun altindaki coinler taranmaz
MAX_ALERTS = 10              # bir mesajda en fazla kac uyari
STATE_FILE = "seviye_state.json"
STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "TRY", "BUSD",
           "BFUSD", "USD1", "USDE", "RLUSD", "XUSD", "USDS", "PYUSD", "AEUR",
           "USDD", "EURI", "EURC", "FRAX", "UST"}


def fp(x):
    """Fiyati okunur yazar (1650,87 gibi). Bilimsel gosterim kullanmaz."""
    if x >= 100:
        dec = 2
    elif x >= 1:
        dec = 4
    elif x >= 0.01:
        dec = 5
    elif x >= 0.0001:
        dec = 7
    else:
        dec = 9
    whole, frac = f"{x:.{dec}f}".split(".")
    frac = frac.rstrip("0").ljust(2, "0")          # en az 2 ondalik: 1691,20
    return f"{whole},{frac}"


def pct(v, digits=1):
    return f"%{abs(v):.{digits}f}".replace(".", ",")


def fmt_usd(x):
    if x >= 1e9:
        return f"{x / 1e9:.1f}".replace(".", ",") + " milyar$"
    return f"{x / 1e6:.0f} milyon$"


def looks_stable(t):
    try:
        last = float(t["lastPrice"])
        hi = float(t["highPrice"])
        lo = float(t["lowPrice"])
        return 0.95 <= last <= 1.05 and (hi - lo) / last < 0.01
    except Exception:
        return False


def send(text):
    requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": text},
        timeout=20,
    )


def send_chunks(blocks):
    cur = ""
    for b in blocks:
        if len(cur) + len(b) + 2 > 3600 and cur:
            send(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + b
    if cur:
        send(cur)


def get_list(url, params=None):
    try:
        data = requests.get(url, params=params, timeout=30).json()
    except Exception:
        return None
    return data if isinstance(data, list) else None


def pick_source():
    """Once Binance vadeli (perpetual) verisini dener; ulasilamazsa spot'a gecer."""
    t = get_list(FUT + "/ticker/24hr")
    if t:
        return FUT, t, "Binance vadeli (perpetual)"
    t = get_list(SPOT + "/ticker/24hr")
    return SPOT, t, "Binance spot (vadeli fiyatla çok yakın)"


def daily_levels(base, sym, today_start_ms):
    """Dunun (UTC gunu) en yuksek ve en dusuk fiyatini dondurur."""
    k = get_list(base + "/klines", {"symbol": sym, "interval": "1d", "limit": 3})
    if not k or len(k) < 2:
        return None
    prev = k[-2]                                   # son kapanmis gun = dun
    if abs(int(prev[0]) - (today_start_ms - 86400000)) > 1000:
        return None
    return [float(prev[2]), float(prev[3])]


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("levels", {"date": "", "data": {}})
    st.setdefault("sent", {})
    return st


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=1)


def main():
    state = load_state()
    now = datetime.now(timezone.utc)
    date = now.strftime("%Y-%m-%d")
    today_start_ms = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)

    base, tickers, label = pick_source()
    if not tickers:
        if MANUAL:
            send("Seviye botu: fiyat verisi alınamadı.")
        return

    pairs = [
        t for t in tickers
        if t["symbol"].endswith("USDT") and t["symbol"][:-4] not in STABLES
        and float(t["quoteVolume"]) >= MIN_VOL_24H
        and not looks_stable(t)
    ]
    pairs.sort(key=lambda t: float(t["quoteVolume"]), reverse=True)
    top = pairs[:TOP_N]

    if state["levels"].get("date") != date:        # yeni gun: seviyeleri yeniden al
        state["levels"] = {"date": date, "data": {}}
    levels = state["levels"]["data"]
    sent = state["sent"]

    alerts = []
    for t in top:
        sym = t["symbol"]
        try:
            price = float(t["lastPrice"])
            lv = levels.get(sym)
            if lv is None:
                lv = daily_levels(base, sym, today_start_ms)
                if lv is None:
                    continue
                levels[sym] = lv
            hi, lo = lv
            if lo <= 0 or (hi - lo) / lo * 100 < MIN_RANGE_PCT:
                continue
            d_hi = (hi - price) / hi * 100           # zirveye kalan (+) ya da gecilen (-) yuzde
            d_lo = (price - lo) / lo * 100           # dibe kalan (+) ya da gecilen (-) yuzde

            kind = None
            if 0 <= d_hi <= NEAR_PCT:
                kind = "yaklasiyor_zirve"
                title = f"🔼 {sym[:-4]}/USDT - dünün ZİRVESİNE yaklaşıyor"
                gap = f"zirveye {pct(d_hi)} kaldı"
            elif 0 <= d_lo <= NEAR_PCT:
                kind = "yaklasiyor_dip"
                title = f"🔽 {sym[:-4]}/USDT - dünün DİBİNE yaklaşıyor"
                gap = f"dibe {pct(d_lo)} kaldı"
            elif -BREAK_MAX_PCT <= d_hi < 0:
                kind = "kirdi_zirve"
                title = f"🚀 {sym[:-4]}/USDT - dünün zirvesini YUKARI KIRDI"
                gap = f"zirvenin {pct(d_hi)} üstünde"
            elif -BREAK_MAX_PCT <= d_lo < 0:
                kind = "kirdi_dip"
                title = f"⚠️ {sym[:-4]}/USDT - dünün dibini AŞAĞI KIRDI"
                gap = f"dibin {pct(d_lo)} altında"
            if kind is None:
                continue
            key = f"{date}|{sym}|{kind}"
            if key in sent:                           # ayni gun ayni uyari bir kez
                continue
            alerts.append((float(t["quoteVolume"]), key, (
                f"{title}\n"
                f"Dün: en yüksek {fp(hi)} | en düşük {fp(lo)}\n"
                f"Şu an: {fp(price)} ({gap})\n"
                f"24s hacim: {fmt_usd(float(t['quoteVolume']))}")))
        except Exception as e:
            print(sym, "hata:", e)

    outgoing = []
    if alerts:
        alerts.sort(key=lambda a: a[0], reverse=True)
        shown = alerts[:MAX_ALERTS]
        for _, key, _ in shown:
            sent[key] = int(now.timestamp())
        more = f"\n(+{len(alerts) - MAX_ALERTS} uyarı daha var)" if len(alerts) > MAX_ALERTS else ""
        outgoing.append(f"📍 DÜNÜN ZİRVE / DİP SEVİYELERİ\nVeri: {label}\n"
                        f"Dün = UTC günü (İstanbul saatiyle 03:00-03:00){more}")
        outgoing += [a[2] for a in shown]
        outgoing.append("Dünün zirve/dip bölgeleri dönüş ya da kırılım yaşanabilen alanlardır; "
                        "tek başına işlem sinyali değildir. Yatırım tavsiyesi değildir.")
    elif MANUAL:
        outgoing.append(f"Seviye botu test başarılı. Veri: {label}. {len(top)} coin tarandı, "
                        f"şu an dünün zirve/dibine yakın coin yok.")
    if outgoing:
        send_chunks(outgoing)
    state["sent"] = {k: v for k, v in sent.items() if k.split("|")[0] == date}
    save_state(state)


if __name__ == "__main__":
    main()
