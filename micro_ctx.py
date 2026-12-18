"""v4.635 — CONTEXTE DE MICROSTRUCTURE (MESURE SEULE).

Aucun ordre n en depend, aucune regle ne le lit : on photographie, au moment ou un ordre sur zone est CREE puis DECLENCHE, et a l ouverture d un
trade Tendance, ce que montrent le flux d ordres, le carnet, les bougies M5 et l horloge. On jugera plus tard (>= 200 trades, par sens et par
vague) si l un de ces elements separe les gagnants des perdants.

Contenu (cles courtes, toutes optionnelles : une valeur absente = non mesurable) :
  CVD (flux acheteur - vendeur agressif en USD, enregistreur de flux v4.349) :
    cvd15 / cvd30 / cvd60   (achats - ventes) / (achats + ventes) sur 15 / 30 / 60 min, de -1 (que des ventes) a +1 (que des achats)
    cvd_acc                 cvd des 15 dernieres minutes moins celui des 15 minutes precedentes (acceleration)
    big30                   (gros achats - gros ventes) / (total) sur 30 min
    div30                   +1 prix en hausse sur 30 min mais flux vendeur (< -0,10), -1 prix en baisse mais flux acheteur (> +0,10), sinon 0
  Carnet L2 (une requete Hyperliquid) : l2_spread (%), l2_i10 / l2_i25 / l2_i50 = (bids - asks) / (bids + asks) en USD dans 0,10 / 0,25 / 0,50 % du milieu
  Bougies M5 fermees :
    disp_n / disp_dir / disp_force   nombre (0 a 3) de bougies consecutives du meme sens a grand corps (>= 65 % de la bougie et >= 0,8 ATR M5), sens, deplacement en ATR
    fvg_dir / fvg_age / fvg_size / fvg_dist   dernier vide (Fair Value Gap) non comble sur 30 bougies : sens, age (bougies), taille %, distance du prix (%, + = prix au-dessus)
  Horloge : h_utc, min_ldn (minutes depuis 8 h 00 Londres), min_ny (minutes depuis 9 h 30 New York), jsem (0 = lundi)
  Macro : macro_next_min (minutes avant la prochaine annonce a fort impact, None si inconnue), macro_last_min (minutes depuis la derniere)
"""
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except Exception:      # pragma: no cover
    ZoneInfo = None


def _r(v, n=3):
    return None if v is None else round(float(v), n)


def cvd_features(rec, coin, now_ms, price_change_30=None):
    """Flux agressif recent depuis l enregistreur (memoire : 150 min)."""
    if rec is None:
        return {}
    out = {}
    now_ms = int(now_ms)

    def ratio(w0, w1):
        r = rec.window(coin, now_ms - w0 * 60000, now_ms - w1 * 60000)
        if not r:
            return None, None
        tot = r["buy"] + r["sell"]
        if tot <= 0:
            return None, None
        return (r["buy"] - r["sell"]) / tot, (r["big_buy"] - r["big_sell"]) / tot
    for w in (15, 30, 60):
        v, b = ratio(w, 0)
        out["cvd%d" % w] = _r(v)
        if w == 30:
            out["big30"] = _r(b)
    a, _ = ratio(15, 0)
    b_, _ = ratio(30, 15)
    out["cvd_acc"] = _r(a - b_) if (a is not None and b_ is not None) else None
    c30 = out.get("cvd30")
    if price_change_30 is not None and c30 is not None:
        out["div30"] = 1 if (price_change_30 > 0 and c30 < -0.10) else (-1 if (price_change_30 < 0 and c30 > 0.10) else 0)
    return {k: v for k, v in out.items() if v is not None}


def l2_features(info, coin, price=None):
    """Desequilibre du carnet pres du prix (une requete reseau, jamais bloquante : toute erreur renvoie {})."""
    if info is None:
        return {}
    try:
        book = info.post("/info", {"type": "l2Book", "coin": coin}) or {}
        lv = book.get("levels") or []
        if len(lv) != 2 or not lv[0] or not lv[1]:
            return {}
        bid, ask = float(lv[0][0]["px"]), float(lv[1][0]["px"])
        mid = (bid + ask) / 2.0
        if mid <= 0 or ask < bid:
            return {}
        out = {"l2_spread": _r((ask - bid) / mid * 100, 4)}
        bids, asks = lv[0], lv[1]
        try:      # v4.639 : 20 niveaux en precision maximale ne couvrent que ~0,05 % du prix : profondeurs lues sur un carnet regroupe a 4 chiffres significatifs (~0,45 % a 1,5 %)
            deep = info.post("/info", {"type": "l2Book", "coin": coin, "nSigFigs": 4}) or {}
            dl = deep.get("levels") or []
            if len(dl) == 2 and dl[0] and dl[1]:
                bids, asks = dl[0], dl[1]
                out["l2_cov"] = _r(min(mid - float(bids[-1]["px"]), float(asks[-1]["px"]) - mid) / mid * 100, 3)
        except Exception:
            pass
        for tag, pct in (("l2_i10", 0.10), ("l2_i25", 0.25), ("l2_i50", 0.50)):
            lo, hi = mid * (1 - pct / 100.0), mid * (1 + pct / 100.0)
            b = sum(float(x["px"]) * float(x["sz"]) for x in bids if float(x["px"]) >= lo)
            a = sum(float(x["px"]) * float(x["sz"]) for x in asks if float(x["px"]) <= hi)
            out[tag] = _r((b - a) / (b + a)) if (b + a) > 0 else None
        return {k: v for k, v in out.items() if v is not None}
    except Exception:
        return {}


def _atr(c, n=14):
    if len(c) < n + 1:
        return None
    trs = [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"])) for i in range(len(c) - n, len(c))]
    return sum(trs) / n


def candle_features(c, price=None):
    """Deplacement et vide de juste valeur sur les bougies M5 FERMEES (c : liste de {o,h,l,c})."""
    if not c or len(c) < 20:
        return {}
    out = {}
    atr = _atr(c)
    if atr and atr > 0:
        n, d, mv = 0, 0, 0.0
        for x in reversed(c[-3:]):
            rng = x["h"] - x["l"]
            body = abs(x["c"] - x["o"])
            sg = 1 if x["c"] > x["o"] else (-1 if x["c"] < x["o"] else 0)
            if rng <= 0 or sg == 0 or body / rng < 0.65 or body < 0.8 * atr or (d and sg != d):
                break
            d = sg
            n += 1
            mv += body
        out["disp_n"] = n
        out["disp_dir"] = d if n else 0
        out["disp_force"] = _r(mv / atr, 2) if n else 0.0
    px = price or c[-1]["c"]
    last = c[-30:]
    found = None
    for i in range(len(last) - 1, 1, -1):
        a, b = last[i - 2], last[i]
        if b["l"] > a["h"]:
            lo, hi, sg = a["h"], b["l"], 1
        elif b["h"] < a["l"]:
            lo, hi, sg = b["h"], a["l"], -1
        else:
            continue
        later = last[i + 1:]
        if any((x["l"] <= (lo + hi) / 2.0 if sg == 1 else x["h"] >= (lo + hi) / 2.0) for x in later):
            continue                                              # comble au moins a moitie : ignore
        found = (sg, len(last) - 1 - i, lo, hi)
        break
    if found and px > 0:
        sg, age, lo, hi = found
        dist = (px - hi) / px * 100 if px > hi else ((px - lo) / px * 100 if px < lo else 0.0)
        out.update({"fvg_dir": sg, "fvg_age": age, "fvg_size": _r((hi - lo) / px * 100, 3), "fvg_dist": _r(dist)})
    else:
        out["fvg_dir"] = 0
    return out


def clock_features(now_s=None):
    now = datetime.fromtimestamp(now_s or time.time(), timezone.utc)
    out = {"h_utc": now.hour, "jsem": now.weekday()}
    if ZoneInfo is not None:
        for tag, tz, hh, mm in (("min_ldn", "Europe/London", 8, 0), ("min_ny", "America/New_York", 9, 30)):
            try:
                loc = now.astimezone(ZoneInfo(tz))
                op = loc.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if op > loc:
                    op -= timedelta(days=1)
                out[tag] = int((loc - op).total_seconds() // 60)
            except Exception:
                pass
    return out


def macro_features(macro, now_s=None):
    if macro is None:
        return {}
    try:
        now_s = now_s or time.time()
        ev = macro.events(now_s)
        nxt = [e["ts"] for e in ev if e["ts"] >= now_s]
        prv = [e["ts"] for e in ev if e["ts"] < now_s]
        out = {}
        if nxt:
            out["macro_next_min"] = int((min(nxt) - now_s) // 60)
        if prv:
            out["macro_last_min"] = int((now_s - max(prv)) // 60)
        return out
    except Exception:
        return {}


def book_now(bot, coin):
    """v4.640 : etat du carnet enregistre (tranche de 5 min en cours, memoire seulement : aucune requete). BTC / ETH / PAXG."""
    try:
        rec = getattr(bot, "book_recorder", None)
        if rec is None:
            return {}
        with rec.lock:
            b = rec.cur.get(coin)
            if not b or b["n"] <= 0:
                return {}
            n = b["n"]
            return {"bk_imb25": _r(b["imb25"] / n), "bk_imb_cov": _r(b["imb_cov"] / n), "bk_wall_ratio": _r(b["wall_ratio"] / n),
                    "bk_gone": b["wall_gone"], "bk_hit": b["wall_hit"]}
    except Exception:
        return {}


def build(bot, coin, price=None, with_l2=True, cache_only=False):
    """Photographie complete. Chaque bloc est isole : une erreur ne supprime que ce bloc. Ne leve jamais d exception."""
    out = {}
    now_s = time.time()
    c5 = None
    try:
        try:
            c5 = bot._mtf_candles(coin, "5m", 60, cache_only=True) or (None if cache_only else bot._mtf_candles(coin, "5m", 60))
        except Exception:
            c5 = None
        px = float(price or (getattr(bot, "all_mids", None) or {}).get(coin) or 0) or None
        chg = None
        if c5 and len(c5) >= 7 and c5[-7]["c"] > 0:
            chg = (c5[-1]["c"] - c5[-7]["c"]) / c5[-7]["c"] * 100
        out.update(cvd_features(getattr(bot, "flow_recorder", None), coin, now_s * 1000, chg))
    except Exception:
        pass
    try:
        if c5:
            out.update(candle_features(c5, px))
    except Exception:
        pass
    try:
        if with_l2:
            out.update(l2_features(getattr(bot, "info", None), coin, price))
    except Exception:
        pass
    try:
        out.update(clock_features(now_s))
    except Exception:
        pass
    try:
        out.update(book_now(bot, coin))      # v4.640
    except Exception:
        pass
    try:
        mg = getattr(bot, "manual", None)
        macro = getattr(getattr(mg, "scalp", None), "macro", None)
        out.update(macro_features(macro, now_s))
    except Exception:
        pass
    return out


def geo_scalp(side, price, sl_pct, tp_pct, zone=None, level=None, c5=None):
    """v4.637 — GEOMETRIE A / B / C d une entree Scalp (MESURE SEULE).
    C = prix d entree, A = stop (invalidation), B = objectif.
      r               gain vise / stop (tp_pct / sl_pct)
      pos_c           position de C dans la zone depuis le bord d INVALIDATION (0 = collé au stop, 100 = loin du stop, donc entree « en poursuite »)
      zone_w          largeur de la zone en % du prix ; dist_niv  distance au niveau en % (+ = prix au-dessus)
      run1h / run3h   chemin DEJA fait dans le sens du trade depuis l extreme M5 des 1 h / 3 h precedentes (en %) : grand = on entre apres le mouvement
      sl_sur_run1h    stop / chemin deja fait sur 1 h (petit = stop minuscule face au mouvement)
    """
    out = {}
    try:
        px = float(price)
        if px <= 0:
            return {}
        if sl_pct and tp_pct:
            out["sl"] = _r(sl_pct, 3)
            out["tp"] = _r(tp_pct, 3)
            out["r"] = _r(float(tp_pct) / float(sl_pct), 2)
        if zone and zone[0] and zone[1] and zone[1] > zone[0]:
            lo, hi = float(zone[0]), float(zone[1])
            out["zone_w"] = _r((hi - lo) / px * 100, 3)
            out["pos_c"] = _r(((px - lo) / (hi - lo) if side == "long" else (hi - px) / (hi - lo)) * 100, 1)
        if level:
            out["dist_niv"] = _r((px / float(level) - 1) * 100, 3)
        if c5 and len(c5) >= 12:
            for tag, n in (("run1h", 12), ("run3h", 36)):
                seg = c5[-n:]
                if side == "long":
                    v = (px / min(x["l"] for x in seg) - 1) * 100
                else:
                    v = (max(x["h"] for x in seg) / px - 1) * 100
                out[tag] = _r(v, 3)
            if out.get("run1h") and sl_pct:
                out["sl_sur_run1h"] = _r(float(sl_pct) / out["run1h"], 2) if out["run1h"] > 0 else None
    except Exception:
        return {k: v for k, v in out.items() if v is not None}
    return {k: v for k, v in out.items() if v is not None}
