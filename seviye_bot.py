import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
MANUAL = os.environ.get("MANUAL_RUN") == "true"   # sadece elle "Run workflow" ile calistirinca

SPOT = "https://data-api.binance.vision/api/v3"
FUT = "https://fapi.binance.com/fapi/v1"
S3_LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"   # halka acik Binance veri deposu

# ---- NE UYARISI GELSIN ----
USE_WEEKLY = False           # True: gecen haftanin zirve/dibi de izlenir (kapali: sadece dunun)
SEND_BREAKS = True           # dunun zirve/dibini kirma uyarilari
SEND_RETESTS = True          # kirilimdan sonra geri test uyarilari
USE_PERP_FILTER = True       # sadece Binance vadeli (perpetual) kontrati olan coinler taranir

# ---- SEVIYE AYARLARI ----
NEAR_PCT = 0.7               # fiyat seviyeye bu yuzdeden yakinsa "yaklasiyor"
BREAK_MAX_PCT = 1.5          # seviyeyi kirdiktan sonra en fazla bu kadar uzaklasmissa "kirdi"
RETEST_AWAY_PCT = 0.4        # geri test icin kirilimdan sonra en az bu kadar uzaklasmis olmali
RETEST_PCT = 0.25            # fiyat seviyeye bu kadar yaklasirsa "geri test"
MIN_RANGE_D = 3.0            # dunun zirve-dip araligi bundan darsa coin atlanir
MIN_RANGE_W = 6.0            # gecen haftanin zirve-dip araligi bundan darsa coin atlanir

# ---- COK UYARIYI ENGELLEYEN AYARLAR ----
ONLY_CONFIRMED = True        # True: sadece RSI/hacim ile teyitli uyarilar gonderilir
RSI_HIGH_CONF = 65           # zirveye yaklasirken RSI en az bu kadar olmali (olasi donus)
RSI_LOW_CONF = 35            # dibe yaklasirken RSI en fazla bu kadar olmali (olasi tepki)
VOL_CONF = 1.5               # kirilimda hacim, son 20 mum ortalamasinin en az bu kati olmali
TOP_N = 60                   # 24s hacmine gore en buyuk kac coin taransin
MIN_VOL_24H = 30_000_000     # 24s hacmi (USDT) bunun altindaki coinler taranmaz
MAX_ALERTS = 5               # bir mesajda detayli en fazla kac uyari (kalanlar tek satirda)
DAILY_MAX_ALERTS = 25        # bir gunde gonderilecek en fazla uyari sayisi

# ---- DIGER ----
FOLLOW_UP_HOURS = 2          # kac saat sonra sonuc notu gonderilsin
STATE_FILE = "seviye_state.json"
TZ_NAME = "Europe/Istanbul"
STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "TRY", "BUSD",
           "BFUSD", "USD1", "USDE", "RLUSD", "XUSD", "USDS", "PYUSD", "AEUR",
           "USDD", "EURI", "EURC", "FRAX", "UST"}

KIND_NAMES = {
    "yaklasiyor_zirve": "Zirveye yaklaşma",
    "yaklasiyor_dip": "Dibe yaklaşma",
    "kirdi_zirve": "Zirve kırılımı",
    "kirdi_dip": "Dip kırılımı",
    "retest_zirve": "Zirve geri testi",
    "retest_dip": "Dip geri testi",
}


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
    frac = frac.rstrip("0").ljust(2, "0")
    return f"{whole},{frac}"


def pct(v, digits=1):
    return f"%{abs(v):.{digits}f}".replace(".", ",")


def x1(v):
    return f"{v:.1f}".replace(".", ",")


def spct(v, digits=2):
    s = f"{abs(v):.{digits}f}".replace(".", ",")
    return f"{'-' if v < 0 else '+'}%{s}"


def col(v):
    if v > 0.05:
        return "🟩"
    if v < -0.05:
        return "🟥"
    return "⬜"


def fmt_usd(x):
    if x >= 1e9:
        return f"{x / 1e9:.1f}".replace(".", ",") + " milyar$"
    return f"{x / 1e6:.0f} milyon$"


def hhmm(ms):
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(TZ_NAME)
    except Exception:
        tz = timezone(timedelta(hours=3))
    return datetime.fromtimestamp(ms / 1000, tz).strftime("%H:%M")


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
        json={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": True},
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


def rsi_last(closes, period=14):
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / period, losses / period
    r = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(d, 0)) / period
        al = (al * (period - 1) + max(-d, 0)) / period
        r = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    return r


def fetch_perp_symbols():
    """Binance USD-M vadeli (perpetual) sembol listesi (halka acik veri deposundan). Alinamazsa None."""
    syms, marker = set(), ""
    try:
        for _ in range(4):
            params = {"delimiter": "/", "prefix": "data/futures/um/daily/klines/"}
            if marker:
                params["marker"] = marker
            r = requests.get(S3_LIST, params=params, timeout=30)
            if r.status_code != 200:
                return None
            xml = r.text
            found = re.findall(r"<Prefix>data/futures/um/daily/klines/([^/<]+)/</Prefix>", xml)
            syms.update(found)
            if "<IsTruncated>true</IsTruncated>" not in xml or not found:
                break
            m = re.search(r"<NextMarker>([^<]+)</NextMarker>", xml)
            marker = m.group(1) if m else f"data/futures/um/daily/klines/{found[-1]}/"
    except Exception:
        return None
    return sorted(syms) or None


def has_perp(sym, perps):
    """Spot sembolunun vadeli karsiligi var mi? (1000PEPEUSDT gibi carpanli adlar dahil)"""
    cands = {sym, "1000" + sym, "10000" + sym, "1000000" + sym, "1M" + sym}
    return any(c in perps for c in cands)


def get_levels(base, sym, today_ms, week_ms):
    """Dunun ve (istenirse) gecen haftanin (UTC) en yuksek / en dusuk fiyatlari."""
    out = {}
    k = get_list(base + "/klines", {"symbol": sym, "interval": "1d", "limit": 3})
    if k and len(k) >= 2 and abs(int(k[-2][0]) - (today_ms - 86400000)) <= 1000:
        out["D"] = [float(k[-2][2]), float(k[-2][3])]
    if USE_WEEKLY:
        k = get_list(base + "/klines", {"symbol": sym, "interval": "1w", "limit": 3})
        if k and len(k) >= 2 and abs(int(k[-2][0]) - (week_ms - 7 * 86400000)) <= 1000:
            out["W"] = [float(k[-2][2]), float(k[-2][3])]
    return out


def confirm_data(base, sym, cache):
    """15 dakikalik RSI ve son mumun hacim orani (RSI / hacim teyidi icin)."""
    if sym in cache:
        return cache[sym]
    res = None
    k = get_list(base + "/klines", {"symbol": sym, "interval": "15m", "limit": 80})
    if k and len(k) >= 40:
        k = k[:-1]                                  # son (acik) mumu atla
        closes = [float(c[4]) for c in k]
        vols = [float(c[5]) for c in k]
        avg = sum(vols[-21:-1]) / 20
        res = (rsi_last(closes), vols[-1] / avg if avg > 0 else 0)
    cache[sym] = res
    return res


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    if st.get("version") != 3:                      # eski surum kayitlari temizlenir
        st = {"version": 3}
    st.setdefault("levels", {"date": "", "data": {}})
    st.setdefault("sent", {})
    st.setdefault("breaks", {})
    st.setdefault("signals", [])
    st.setdefault("stats", {})
    st.setdefault("perps", {"date": "", "list": []})
    return st


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=1)


def outcome_text(sig, final, hi, lo):
    k, lvl = sig["kind"], sig["level"]
    if k == "yaklasiyor_zirve":
        return "Zirveyi kırdı" if hi > lvl else "Zirveyi geçemedi"
    if k == "yaklasiyor_dip":
        return "Dibi kırdı" if lo < lvl else "Dibi kıramadı"
    if k == "kirdi_zirve":
        return "Kırılım tuttu" if final >= lvl else "Seviyenin altına döndü (başarısız kırılım)"
    if k == "kirdi_dip":
        return "Kırılım tuttu" if final <= lvl else "Seviyenin üstüne döndü (başarısız kırılım)"
    if k == "retest_zirve":
        return "Seviye destek oldu" if final > lvl else "Seviye tutmadı"
    return "Seviye direnç oldu" if final < lvl else "Seviye tutmadı"


def follow_up(state, now_ms):
    """Uyariden 2 saat sonra sonucu hesaplar."""
    items, gains, keep = [], [], []
    for sig in state["signals"]:
        end_ms = sig["t0"] + FOLLOW_UP_HOURS * 3600 * 1000
        if now_ms < end_ms + 5000:
            keep.append(sig)
            continue
        if now_ms > end_ms + 6 * 3600 * 1000:
            continue
        start = -(-sig["t0"] // 900000) * 900000
        k = get_list(sig["base"] + "/klines", {"symbol": sig["sym"], "interval": "15m",
                                               "startTime": start, "limit": 10})
        if not k:
            keep.append(sig)
            continue
        k = [c for c in k if c[6] <= end_ms and c[6] < now_ms]
        if len(k) < 6:
            keep.append(sig)
            continue
        entry, d = sig["entry"], sig["d"]
        final = float(k[-1][4])
        hi = max(float(c[2]) for c in k)
        lo = min(float(c[3]) for c in k)
        chg = (final / entry - 1) * 100
        side = {1: "LONG", -1: "SHORT", 0: "yön fikri yok"}[d]
        if d != 0:
            gain = chg * d
            head = f"{col(gain)} {sig['sym'][:-4]}/USDT ({hhmm(sig['t0'])}) {KIND_NAMES[sig['kind']]} - {sig['nm']}"
            result = f"Beklenen yön ({side}) sonucu: {col(gain)} {spct(gain)}"
            gains.append((sig["kind"], gain))
        else:
            head = f"⬜ {sig['sym'][:-4]}/USDT ({hhmm(sig['t0'])}) {KIND_NAMES[sig['kind']]} - {sig['nm']}"
            result = "Yön fikri yok, kâr/zarar hesaplanmadı"
        items.append(
            f"{head}\n"
            f"Seviye: {fp(sig['level'])} | Uyarı fiyatı: {fp(entry)}\n"
            f"2 saat sonra: {fp(final)} ({hhmm(sig['t0'])} → {hhmm(int(k[-1][6]) + 1)})\n"
            f"Fiyat 2 saatte {spct(chg)} {'yükseldi' if chg > 0 else 'düştü'} "
            f"(en yüksek {spct((hi / entry - 1) * 100, 1)}, en düşük {spct((lo / entry - 1) * 100, 1)})\n"
            f"{result}\n"
            f"{outcome_text(sig, final, hi, lo)}")
        if d != 0:
            for key in ("all", sig["kind"]):
                st = state["stats"].setdefault(key, {"n": 0, "win": 0, "sum": 0.0})
                st["n"] += 1
                st["win"] += 1 if gain > 0 else 0
                st["sum"] += gain
    state["signals"] = keep

    blocks = []
    if items:
        blocks.append(f"⏱ {FOLLOW_UP_HOURS} SAAT SONRA - SEVİYE UYARILARI SONUÇLARI")
        blocks += items
        if gains:
            g = [x[1] for x in gains]
            wins = sum(1 for x in g if x > 0)
            a = state["stats"]["all"]
            lines = [f"Özet: {len(g)} uyarı, {wins} tanesi beklenen yönde kazandırdı. "
                     f"Ortalama: {col(sum(g) / len(g))} {spct(sum(g) / len(g))}",
                     f"Genel: {a['n']} uyarı, %{a['win'] / a['n'] * 100:.0f} kazandırdı, "
                     f"ortalama {col(a['sum'] / a['n'])} {spct(a['sum'] / a['n'])}"]
            for kk, name in KIND_NAMES.items():
                s2 = state["stats"].get(kk)
                if s2 and s2["n"] >= 3:
                    lines.append(f"- {name}: {s2['n']} uyarı, %{s2['win'] / s2['n'] * 100:.0f} kazandırdı, "
                                 f"ort. {spct(s2['sum'] / s2['n'])}")
            blocks.append("\n".join(lines))
        blocks.append("Fiyat, uyarı anındaki fiyattan hesaplanır. Yüzdeler kaldıraçsızdır; komisyon dahil değil.")
    return blocks


def main():
    state = load_state()
    now_s = time.time()
    now_ms = int(now_s * 1000)
    now = datetime.fromtimestamp(now_s, timezone.utc)
    date = now.strftime("%Y-%m-%d")
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_ms = int(today.timestamp() * 1000)
    week_start = today - timedelta(days=today.weekday())     # pazartesi 00:00 UTC
    week_ms = int(week_start.timestamp() * 1000)
    week_id = week_start.strftime("%Y-%m-%d")

    fu_blocks = follow_up(state, now_ms)

    base, tickers, label = pick_source()
    if not tickers:
        if MANUAL:
            send("Seviye botu: fiyat verisi alınamadı.")
        save_state(state)
        return

    pairs = [
        t for t in tickers
        if t["symbol"].endswith("USDT") and t["symbol"][:-4] not in STABLES
        and float(t["quoteVolume"]) >= MIN_VOL_24H
        and not looks_stable(t)
    ]
    perp_note = ""
    if USE_PERP_FILTER and base == SPOT:               # spot verisiyle calisiyorsak vadeli olmayanlari ele
        if state["perps"].get("date") != date or not state["perps"].get("list"):
            lst = fetch_perp_symbols()
            if lst:
                state["perps"] = {"date": date, "list": lst}
        perps = set(state["perps"].get("list", []))
        if perps:
            pairs = [t for t in pairs if has_perp(t["symbol"], perps)]
        else:
            perp_note = " (vadeli listesi alınamadı, tüm coinler tarandı)"
    pairs.sort(key=lambda t: float(t["quoteVolume"]), reverse=True)
    top = pairs[:TOP_N]

    if state["levels"].get("date") != date:
        state["levels"] = {"date": date, "data": {}}
    levels = state["levels"]["data"]
    sent, breaks = state["sent"], state["breaks"]
    cache = {}

    alerts = []
    for t in top:
        sym = t["symbol"]
        try:
            price = float(t["lastPrice"])
            vol24 = float(t["quoteVolume"])
            lv = levels.get(sym)
            if lv is None:
                lv = get_levels(base, sym, today_ms, week_ms)
                levels[sym] = lv
            cands = []                                   # (kind, lname, hi, lo, lid, bk)
            for lname in (("W", "D") if USE_WEEKLY else ("D",)):
                if lname not in lv:
                    continue
                hi, lo = lv[lname]
                min_rng = MIN_RANGE_W if lname == "W" else MIN_RANGE_D
                if lo <= 0 or (hi - lo) / lo * 100 < min_rng:
                    continue
                lid = week_id if lname == "W" else date
                d_hi = (hi - price) / hi * 100
                d_lo = (price - lo) / lo * 100
                # kirilim kayitlari ve geri test
                for dr, dist, lvl in ((1, -d_hi, hi), (-1, -d_lo, lo)):
                    bk = f"{lid}|{sym}|{lname}|{dr}"
                    rec = breaks.get(bk)
                    if rec is None and 0 < dist <= BREAK_MAX_PCT:
                        rec = breaks[bk] = {"level": lvl, "away": dist, "retested": False, "t": now_ms}
                    elif rec is not None and dist > rec["away"]:
                        rec["away"] = dist
                    if (SEND_RETESTS and rec and not rec["retested"] and rec["away"] >= RETEST_AWAY_PCT
                            and abs(dist) <= RETEST_PCT):
                        cands.append(("retest_zirve" if dr == 1 else "retest_dip", lname, hi, lo, lid, bk))
                if 0 < -d_hi <= BREAK_MAX_PCT:
                    if SEND_BREAKS:
                        cands.append(("kirdi_zirve", lname, hi, lo, lid, None))
                elif 0 < -d_lo <= BREAK_MAX_PCT:
                    if SEND_BREAKS:
                        cands.append(("kirdi_dip", lname, hi, lo, lid, None))
                elif 0 <= d_hi <= NEAR_PCT:
                    cands.append(("yaklasiyor_zirve", lname, hi, lo, lid, None))
                elif 0 <= d_lo <= NEAR_PCT:
                    cands.append(("yaklasiyor_dip", lname, hi, lo, lid, None))

            for kind, lname, hi, lo, lid, bk in cands:
                key = f"{lid}|{sym}|{lname}|{kind}"
                if key in sent:
                    continue
                nm = "dünün" if lname == "D" else "geçen haftanın"
                lvl = hi if kind.endswith("zirve") else lo
                idea, teyit = 0, None
                if kind.startswith("retest"):
                    idea = 1 if kind == "retest_zirve" else -1
                    away = breaks[bk]["away"]
                    teyit = f"kırılımdan sonra geri test (en fazla {pct(away)} uzaklaştı)"
                else:
                    cd = confirm_data(base, sym, cache)
                    if cd is None:
                        continue
                    rsi_v, ratio = cd
                    if kind == "yaklasiyor_zirve" and rsi_v >= RSI_HIGH_CONF:
                        idea, teyit = -1, f"RSI {rsi_v:.0f} (yüksek), olası dönüş"
                    elif kind == "yaklasiyor_dip" and rsi_v <= RSI_LOW_CONF:
                        idea, teyit = 1, f"RSI {rsi_v:.0f} (düşük), olası tepki"
                    elif kind == "kirdi_zirve" and ratio >= VOL_CONF:
                        idea, teyit = 1, f"hacim {x1(ratio)}x, hacimli kırılım"
                    elif kind == "kirdi_dip" and ratio >= VOL_CONF:
                        idea, teyit = -1, f"hacim {x1(ratio)}x, hacimli kırılım"
                    elif ONLY_CONFIRMED:
                        continue                          # teyitsiz uyari gonderilmez
                    else:
                        teyit = f"teyitsiz (RSI {rsi_v:.0f}, hacim {x1(ratio)}x)"
                d_hi = (hi - price) / hi * 100
                d_lo = (price - lo) / lo * 100
                titles = {
                    "yaklasiyor_zirve": (f"🔼 {sym[:-4]}/USDT - {nm} ZİRVESİNE yaklaşıyor", f"zirveye {pct(d_hi)} kaldı"),
                    "yaklasiyor_dip": (f"🔽 {sym[:-4]}/USDT - {nm} DİBİNE yaklaşıyor", f"dibe {pct(d_lo)} kaldı"),
                    "kirdi_zirve": (f"🚀 {sym[:-4]}/USDT - {nm} zirvesini YUKARI KIRDI", f"zirvenin {pct(d_hi)} üstünde"),
                    "kirdi_dip": (f"⚠️ {sym[:-4]}/USDT - {nm} dibini AŞAĞI KIRDI", f"dibin {pct(d_lo)} altında"),
                    "retest_zirve": (f"🔁 {sym[:-4]}/USDT - {nm} zirvesine GERİ TEST", "kırılan zirve şimdi destek mi?"),
                    "retest_dip": (f"🔁 {sym[:-4]}/USDT - {nm} dibine GERİ TEST", "kırılan dip şimdi direnç mi?"),
                }
                title, gap = titles[kind]
                idea_txt = {1: "LONG", -1: "SHORT", 0: "yok"}[idea]
                period = "Dün" if lname == "D" else "Geçen hafta"
                text = (f"{title}\n"
                        f"{period}: en yüksek {fp(hi)} | en düşük {fp(lo)}\n"
                        f"Şu an: {fp(price)} ({gap})\n"
                        f"Teyit: {teyit} | Beklenen yön: {idea_txt}\n"
                        f"24s hacim: {fmt_usd(vol24)}\n"
                        f"Grafik: https://www.tradingview.com/chart/?symbol=BINANCE%3A{sym}.P")
                sig = {"sym": sym, "kind": kind, "nm": nm, "d": idea, "entry": price,
                       "level": lvl, "t0": now_ms, "base": base}
                alerts.append((0 if lname == "W" else 1, -vol24, key, text, sig, bk))
                break                                     # bir coin icin bir calismada tek uyari
        except Exception as e:
            print(sym, "hata:", e)

    outgoing = []
    sent_today = sum(1 for v in sent.values() if v >= now_s - 86400)
    room = DAILY_MAX_ALERTS - sent_today
    if alerts and room > 0:
        alerts.sort(key=lambda a: (a[0], a[1]))
        alerts = alerts[:room]
        shown, rest = alerts[:MAX_ALERTS], alerts[MAX_ALERTS:]
        for a in alerts:
            sent[a[2]] = int(now_s)
            if a[5]:
                breaks[a[5]]["retested"] = True
        for a in shown:
            state["signals"].append(a[4])
        outgoing.append(f"📍 SEVİYE UYARILARI ({'dünün ve geçen haftanın' if USE_WEEKLY else 'dünün'} zirve/dibi)\n"
                        f"Veri: {label}{perp_note}\n"
                        f"Dün = UTC günü (İstanbul saatiyle 03:00-03:00)")
        outgoing += [a[3] for a in shown]
        if rest:
            names = ", ".join(f"{a[4]['sym'][:-4]} ({KIND_NAMES[a[4]['kind']].lower()})" for a in rest)
            outgoing.append(f"Diğer uyarılar (detaysız): {names}")
        outgoing.append("Zirve/dip bölgeleri dönüş ya da kırılım yaşanabilen alanlardır; tek başına "
                        "işlem sinyali değildir. 'Beklenen yön' bir tahmin değil, sonucu ölçmek için "
                        "kullanılan varsayımdır. Yatırım tavsiyesi değildir.")
    elif MANUAL and not fu_blocks:
        outgoing.append(f"Seviye botu test başarılı. Veri: {label}{perp_note}. {len(top)} coin tarandı, "
                        f"şu an teyitli seviye uyarısı yok.")
    outgoing += fu_blocks
    if outgoing:
        send_chunks(outgoing)

    cutoff = now_s - 8 * 86400
    state["sent"] = {k: v for k, v in sent.items() if v >= cutoff}
    state["breaks"] = {k: v for k, v in breaks.items() if v.get("t", 0) / 1000 >= cutoff}
    save_state(state)


if __name__ == "__main__":
    main()
