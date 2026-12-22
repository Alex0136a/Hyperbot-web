"""
mtf_analysis.py — v4.299 — ANALYSE MULTI-UNITES DE TEMPS (approche \"top-down\").

1. Unite de temps MAJEURE (H4 ou Daily) : tendance de fond et ZONES CLES
   (supports / resistances issus des sommets et creux de marche).
2. Unite de temps INFERIEURE (H1 ou M15) : quand le prix est DANS une zone,
   recherche d une BOUGIE DE RETOURNEMENT (avalement, marteau / etoile
   filante, etoile du matin / du soir) pour entrer avec precision.

Fonctions pures (aucun acces reseau) : les bougies sont des dicts
{\"t\", \"o\", \"h\", \"l\", \"c\", \"v\"} tries du plus ancien au plus recent, et
ne contiennent QUE des bougies cloturees.
"""


def ema(values, period):
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    e = sum(values[:period]) / period
    for v in values[period:]:
        e = v * k + e * (1 - k)
    return e


def atr(candles, period=14):
    """Moyenne des amplitudes vraies (True Range) sur les dernieres bougies."""
    if len(candles) < 2:
        return None
    trs = []
    for prev, cur in zip(candles[:-1], candles[1:]):
        trs.append(max(cur["h"] - cur["l"], abs(cur["h"] - prev["c"]), abs(cur["l"] - prev["c"])))
    trs = trs[-period:]
    return sum(trs) / len(trs) if trs else None


def trend(candles, fast=50, slow=200):
    """Tendance de fond : \"haussiere\" si cloture > EMA rapide > EMA lente,
    \"baissiere\" dans le cas inverse, sinon \"neutre\"."""
    closes = [c["c"] for c in candles]
    ef, es = ema(closes, fast), ema(closes, slow)
    if ef is None or es is None:
        return "inconnue", ef, es
    last = closes[-1]
    if last > ef > es:
        return "haussiere", ef, es
    if last < ef < es:
        return "baissiere", ef, es
    return "neutre", ef, es


def find_zones(candles, pivot=2, lookback=120, merge_atr=0.6, min_touches=1, max_width_atr=None):
    """Zones cles : sommets et creux de marche (pivots) regroupes quand ils
    sont proches (a moins de merge_atr x ATR). Chaque zone : bornes basse et
    haute, nombre de contacts. Le role support / resistance depend ensuite de
    la position du prix (un ancien plafond casse devient un plancher).
    v4.357 — max_width_atr (optionnel) : largeur MAXIMALE d une zone, en ATR. Le regroupement se fait de proche en
    proche : sur une longue consolidation, des dizaines de pivots s enchainent et forment UNE zone de 40 a 50 % du
    prix ("zone unique", "prix DANS le support" quasi permanent, aucune zone opposee). Avec la limite, une zone
    n absorbe plus un pivot qui la ferait depasser cette largeur : il ouvre une nouvelle zone. None = comportement
    d origine, inchange (intraday)."""
    window = candles[-lookback:]
    a = atr(window) or 0
    levels = []
    for i in range(pivot, len(window) - pivot):
        hi, lo = window[i]["h"], window[i]["l"]
        neigh = [window[j] for j in range(i - pivot, i + pivot + 1) if j != i]
        if all(hi > n["h"] for n in neigh):
            levels.append(hi)
        if all(lo < n["l"] for n in neigh):
            levels.append(lo)
    if not levels or a <= 0:
        return []
    levels.sort()
    zones = [{"low": levels[0], "high": levels[0], "touches": 1}]
    max_w = (max_width_atr * a) if max_width_atr else None
    for lv in levels[1:]:
        z = zones[-1]
        if lv - z["high"] <= merge_atr * a and (max_w is None or lv - z["low"] <= max_w):
            z["high"] = lv
            z["touches"] += 1
        else:
            zones.append({"low": lv, "high": lv, "touches": 1})
    # une zone a toujours une epaisseur minimale (un quart d ATR)
    for z in zones:
        if z["high"] - z["low"] < 0.25 * a:
            mid = (z["high"] + z["low"]) / 2
            z["low"], z["high"] = mid - 0.125 * a, mid + 0.125 * a
    return [z for z in zones if z["touches"] >= min_touches]


def nearest_zones(zones, price):
    """(zone support la plus proche SOUS le prix, zone resistance la plus
    proche AU-DESSUS du prix)."""
    below = [z for z in zones if z["low"] <= price]
    above = [z for z in zones if z["high"] >= price]
    support = max(below, key=lambda z: z["high"]) if below else None
    resistance = min(above, key=lambda z: z["low"]) if above else None
    return support, resistance


def in_zone(price, zone, tolerance):
    return zone is not None and zone["low"] - tolerance <= price <= zone["high"] + tolerance


def _body(c):
    return abs(c["c"] - c["o"])


def _pivots(candles, kind, left=2, right=1):
    """v4.352 — indices des pivots : creux (kind "low") ou sommets (kind "high") locaux, strictement plus
    bas / plus haut que `left` bougies avant et au plus egal a `right` bougies apres (confirme 1 bougie plus tard)."""
    out = []
    for i in range(left, len(candles) - right):
        if kind == "low":
            v = candles[i]["l"]
            ok = all(v < candles[i - k]["l"] for k in range(1, left + 1)) and all(v <= candles[i + k]["l"] for k in range(1, right + 1))
        else:
            v = candles[i]["h"]
            ok = all(v > candles[i - k]["h"] for k in range(1, left + 1)) and all(v >= candles[i + k]["h"] for k in range(1, right + 1))
        if ok:
            out.append(i)
    return out


def double_pattern(candles, direction, tol_atr=0.35, min_gap=8, max_gap=45, lookback=70, max_age=3, min_depth_atr=1.5, min_body_atr=0.5):
    """v4.352 — SUR DEMANDE EXPLICITE (Swing) : figure de retournement a DEUX POINTS, sur la DERNIERE bougie cloturee.
      "long"  : double creux — deux creux au meme niveau (ecart <= tol_atr x ATR), separes de min_gap a max_gap bougies,
                avec une ligne de cou au moins min_depth_atr x ATR AU-DESSUS des creux (figure reelle, pas du bruit),
                le second recent (<= max_age bougies) ; confirme quand la derniere bougie est haussiere, cloture
                au-dessus du plus haut de la bougie du second creux, et reste SOUS la ligne de cou (le plus haut entre les
                deux creux : il reste de la place jusqu a la cible).
      "short" : double sommet, symetrique.
    Retourne (nom, extreme de la figure) ou (None, None). Aucune information du futur."""
    if len(candles) < 20:
        return None, None
    c = candles[-lookback:]
    a = atr(c) or 0
    if a <= 0:
        return None, None
    n, last = len(c), c[-1]
    kind = "low" if direction == "long" else "high"
    key = "l" if direction == "long" else "h"
    piv = _pivots(c, kind)
    if len(piv) < 2:
        return None, None
    i2 = piv[-1]
    if n - 1 - i2 > max_age or i2 >= n - 1:      # le second point doit etre recent ET deja confirme
        return None, None
    for i1 in reversed(piv[:-1]):
        gap = i2 - i1
        if gap < min_gap:
            continue
        if gap > max_gap:
            break
        v1, v2 = c[i1][key], c[i2][key]
        if abs(v1 - v2) > tol_atr * a:
            continue
        seg = c[i1:i2 + 1]
        if direction == "long":
            neck = max(x["h"] for x in seg)
            if neck - max(v1, v2) < min_depth_atr * a:
                continue
            rng = last["h"] - last["l"]
            strong = (last["c"] - last["o"]) >= min_body_atr * a and rng > 0 and (last["c"] - last["l"]) / rng >= 0.6
            confirmed = strong and last["c"] > c[i2]["h"] and last["c"] < neck
            extreme, label = min(v1, v2), "double creux"
        else:
            neck = min(x["l"] for x in seg)
            if min(v1, v2) - neck < min_depth_atr * a:
                continue
            rng = last["h"] - last["l"]
            strong = (last["o"] - last["c"]) >= min_body_atr * a and rng > 0 and (last["h"] - last["c"]) / rng >= 0.6
            confirmed = strong and last["c"] < c[i2]["l"] and last["c"] > neck
            extreme, label = max(v1, v2), "double sommet"
        if confirmed:
            return f"{label} ({v1:.6g} / {v2:.6g}, ecart {abs(v1 - v2) / a:.2f} ATR, {gap} bougies)", extreme
        return None, None                            # la paire la plus proche n est pas confirmee
    return None, None


def candle_signal(candles, direction):
    """Signal de retournement sur la DERNIERE bougie cloturee.
    direction \"long\" : avalement haussier, marteau, etoile du matin.
    direction \"short\" : avalement baissier, etoile filante, etoile du soir.
    Retourne (nom, bougie la plus extreme du motif) ou (None, None)."""
    if len(candles) < 3:
        return None, None
    c1, c2, c3 = candles[-3], candles[-2], candles[-1]
    rng = c3["h"] - c3["l"]
    if rng <= 0:
        return None, None
    body3 = _body(c3)
    upper3 = c3["h"] - max(c3["o"], c3["c"])
    lower3 = min(c3["o"], c3["c"]) - c3["l"]
    if direction == "long":
        if c2["c"] < c2["o"] and c3["c"] > c3["o"] and c3["c"] >= c2["o"] and c3["o"] <= c2["c"] and body3 > _body(c2):
            return "avalement haussier", min(c2["l"], c3["l"])
        if lower3 >= 2 * max(body3, rng * 0.05) and upper3 <= max(body3, rng * 0.1) and (c3["c"] - c3["l"]) / rng >= 0.6:
            return "marteau", c3["l"]
        if (c1["c"] < c1["o"] and _body(c2) <= 0.3 * _body(c1) and c3["c"] > c3["o"]
                and c3["c"] >= (c1["o"] + c1["c"]) / 2):
            return "etoile du matin", min(c1["l"], c2["l"], c3["l"])
    else:
        if c2["c"] > c2["o"] and c3["c"] < c3["o"] and c3["c"] <= c2["o"] and c3["o"] >= c2["c"] and body3 > _body(c2):
            return "avalement baissier", max(c2["h"], c3["h"])
        if upper3 >= 2 * max(body3, rng * 0.05) and lower3 <= max(body3, rng * 0.1) and (c3["h"] - c3["c"]) / rng >= 0.6:
            return "etoile filante", c3["h"]
        if (c1["c"] > c1["o"] and _body(c2) <= 0.3 * _body(c1) and c3["c"] < c3["o"]
                and c3["c"] <= (c1["o"] + c1["c"]) / 2):
            return "etoile du soir", max(c1["h"], c2["h"], c3["h"])
    return None, None


def rejection_1m(c1, direction, zone, tol, now, n=15, wick_frac=0.5, min_rng_mult=0.8):
    """v4.558 — REJET CONFIRME SUR BOUGIES 1 MIN dans une zone (Swing FX). Pur.
    c1 : bougies 1 min (anciennes d abord, t en ms) ; direction : "short" (rejet d une resistance) ou "long" (rejet d un support) ;
    zone : {"low", "high"} ; tol : tolerance de contact ; now : heure (s). Seules les bougies CLOTUREES comptent.
    Rejet = sur les n dernieres bougies, la bougie qui va le plus loin dans la zone a une longue meche cote zone (>= wick_frac de sa hauteur,
    hauteur >= min_rng_mult x la hauteur habituelle) ET la derniere bougie cloturee confirme : cloture sous le bas (short) / au-dessus du haut (long) de la
    bougie de rejet. Retourne (nom, extreme, age_s) ou (None, None, None). L extreme sert de base au stop (au-dela du rejet, pas au-dela de toute la zone)."""
    now_ms = now * 1000.0
    cs = [c for c in (c1 or []) if c["t"] + 60000 <= now_ms]
    if len(cs) < n + 5:
        return None, None, None
    win = cs[-n:]
    rngs = sorted(c["h"] - c["l"] for c in cs[-40:])
    med = rngs[len(rngs) // 2]
    last = win[-1]
    if direction == "short":
        rej = max(win, key=lambda c: c["h"])
        ext = rej["h"]
        if ext < zone["low"] - tol or ext > zone["high"] + tol:
            return None, None, None
        wick = rej["h"] - max(rej["o"], rej["c"])
        confirmed = last["c"] < rej["l"]
    else:
        rej = min(win, key=lambda c: c["l"])
        ext = rej["l"]
        if ext > zone["high"] + tol or ext < zone["low"] - tol:
            return None, None, None
        wick = min(rej["o"], rej["c"]) - rej["l"]
        confirmed = last["c"] > rej["h"]
    rng = rej["h"] - rej["l"]
    if rng <= 0 or rng < min_rng_mult * med or wick < wick_frac * rng or rej is last or not confirmed:
        return None, None, None
    return "rejet 1 min", ext, now - (last["t"] / 1000.0 + 60)


def plan_trade(direction, price, zone, target_zone, pattern_extreme, major_atr, sl_buffer_atr=0.15):
    """SL au-dela de la zone ET de l extreme du motif (+ marge), objectif sur
    la zone opposee. Retourne dict (sl, tp, risk_pct, reward_pct, rr)."""
    buf = major_atr * sl_buffer_atr
    if direction == "long":
        sl = min(zone["low"], pattern_extreme) - buf
        tp = target_zone["low"] if target_zone and target_zone["low"] > price else None
        risk = price - sl
        reward = (tp - price) if tp else None
    else:
        sl = max(zone["high"], pattern_extreme) + buf
        tp = target_zone["high"] if target_zone and target_zone["high"] < price else None
        risk = sl - price
        reward = (price - tp) if tp else None
    if risk <= 0:
        return None
    return {"sl": sl, "tp": tp, "risk_pct": risk / price * 100,
            "reward_pct": (reward / price * 100) if reward else None,
            "rr": (reward / risk) if reward else None}


def _linreg(ys):
    """(pente par barre, R2) de la regression lineaire de ys sur 0..n-1."""
    n = len(ys)
    if n < 3:
        return None, None
    mx, my = (n - 1) / 2.0, sum(ys) / n
    sxx = sum((i - mx) ** 2 for i in range(n))
    sxy = sum((i - mx) * (y - my) for i, y in enumerate(ys))
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0:
        return None, None
    b = sxy / sxx
    r2 = (sxy * sxy / (sxx * syy)) if syy > 0 else 0.0
    return b, r2


def slope_features(candles, n=36, lookback=48, piv=2):
    """v4.489 — MESURE SEULE (aucune decision n en depend) : pente de la tendance et lignes de support / resistance inclinees.
    - pente_atr   : pente de la regression des clotures sur les n dernieres bougies, en multiples d ATR par bougie ;
    - pente_pct   : meme pente en % du prix par bougie (1 h : % par heure) ;
    - pente_r2    : qualite de la tendance (1 = droite parfaite, 0 = bruit) ;
    - lig_sup_dist_pct / lig_sup_pente_pct : ecart du prix a la ligne de support (par les deux derniers creux) et sa pente (% prix / bougie) ;
    - lig_res_dist_pct / lig_res_pente_pct : idem pour la resistance (deux derniers sommets) ;
    - canal_pct   : ecart resistance - support au prix actuel, en % du prix (si les deux lignes existent).
    Valeurs None quand les donnees manquent."""
    out = {k: None for k in ("pente_atr", "pente_pct", "pente_r2", "lig_sup_dist_pct", "lig_sup_pente_pct", "lig_res_dist_pct", "lig_res_pente_pct", "canal_pct")}
    try:
        if not candles or len(candles) < max(n, 12):
            return out
        last = float(candles[-1]["c"])
        if last <= 0:
            return out
        closes = [float(c["c"]) for c in candles[-n:]]
        b, r2 = _linreg(closes)
        a = atr(candles[-(n + 1):])
        if b is not None:
            out["pente_pct"] = round(b / last * 100, 4)
            out["pente_r2"] = round(r2, 3)
            if a:
                out["pente_atr"] = round(b / a, 4)
        w = candles[-lookback:]
        L = len(w)
        lows, highs = [], []
        for i in range(piv, L - piv):
            neigh = [w[j] for j in range(i - piv, i + piv + 1) if j != i]
            if all(float(w[i]["l"]) < float(x["l"]) for x in neigh):
                lows.append((i, float(w[i]["l"])))
            if all(float(w[i]["h"]) > float(x["h"]) for x in neigh):
                highs.append((i, float(w[i]["h"])))
        def line(pts):
            if len(pts) < 2:
                return None
            (i1, y1), (i2, y2) = pts[-2], pts[-1]
            if i2 == i1:
                return None
            m = (y2 - y1) / (i2 - i1)
            return m, y2 + m * ((L - 1) - i2)       # pente par bougie, valeur projetee sur la derniere bougie
        sl_, rl_ = line(lows), line(highs)
        if sl_:
            out["lig_sup_dist_pct"] = round((last - sl_[1]) / last * 100, 3)
            out["lig_sup_pente_pct"] = round(sl_[0] / last * 100, 4)
        if rl_:
            out["lig_res_dist_pct"] = round((rl_[1] - last) / last * 100, 3)
            out["lig_res_pente_pct"] = round(rl_[0] / last * 100, 4)
        if sl_ and rl_:
            out["canal_pct"] = round((rl_[1] - sl_[1]) / last * 100, 3)
    except Exception:
        pass
    return out


def range_scenario(d1, h4, price, bars=20, max_atr=7.0, sup=None, res=None):
    """v4.512/v4.513 — FOURCHETTE et SCENARIO argumente (information seulement : aucun filtre, aucune entree n en depend).
    Bornes : si une zone de support ET une zone de resistance Daily distinctes encadrent le prix (sup / res), la fourchette
    va du HAUT du support au BAS de la resistance ; sinon plus bas / plus haut des `bars` dernieres bougies Daily.
    Prix hors fourchette (> 0,25 ATR au-dela d une borne) = SORTIE : le scenario decrit la cassure, son objectif (hauteur
    de la fourchette projetee) et le retour qui l annulerait. Retourne None si historique insuffisant, sinon un dict."""
    if not d1 or len(d1) < max(bars, 15) or not price:
        return None
    a = atr(d1) or 0.0
    if a <= 0:
        return None
    w = d1[-bars:]
    src = f"extrêmes des {len(w)} derniers jours"
    zone_ok = bool(sup and res and sup is not res and sup["high"] < res["low"])
    if zone_ok:
        lo, hi = sup["high"], res["low"]
        src = f"zones Daily (support {sup['low']:.6g}-{sup['high']:.6g}, résistance {res['low']:.6g}-{res['high']:.6g})"
        touch_lo, touch_hi = int(sup.get("touches", 1)), int(res.get("touches", 1))
    else:
        lo, hi = min(c["l"] for c in w), max(c["h"] for c in w)
        tol0 = 0.25 * a
        touch_hi = sum(1 for c in w if c["h"] >= hi - tol0)
        touch_lo = sum(1 for c in w if c["l"] <= lo + tol0)
    if hi <= lo:
        return None
    mid = (hi + lo) / 2.0
    h = hi - lo
    width_atr = h / a
    tol = 0.25 * a
    side = [1 if c["c"] > mid else -1 for c in w]
    trips = sum(1 for i in range(1, len(side)) if side[i] != side[i - 1])      # traversees du milieu = allers-retours
    is_range = bool(width_atr <= max_atr and touch_hi >= 2 and touch_lo >= 2)
    pos = (price - lo) / h
    out_up, out_dn = price > hi + tol, price < lo - tol
    if zone_ok:      # dans la zone de support / resistance : encore DANS la fourchette (la sortie = au-dela de la zone entiere)
        out_dn = price < sup["low"] - tol
        out_up = price > res["high"] + tol
    tr_d = trend(d1)[0]
    tr_4 = trend(h4)[0] if h4 and len(h4) >= 60 else "inconnue"
    args = [(f"tendance Daily {tr_d}", 1 if tr_d == "haussiere" else -1 if tr_d == "baissiere" else 0),
            (f"tendance H4 {tr_4}", 1 if tr_4 == "haussiere" else -1 if tr_4 == "baissiere" else 0)]
    if out_dn:
        args.append((f"prix SOUS la fourchette ({(lo - price) / price * 100:.1f} % sous {lo:.6g}) : cassure baissière", -1))
    elif out_up:
        args.append((f"prix AU-DESSUS de la fourchette ({(price - hi) / price * 100:.1f} % au-dessus de {hi:.6g}) : cassure haussière", 1))
    elif is_range:
        if pos >= 0.8:
            args.append((f"prix dans le haut de la fourchette ({pos * 100:.0f} %) : rejet probable", -1))
        elif pos <= 0.2:
            args.append((f"prix dans le bas de la fourchette ({pos * 100:.0f} %) : rebond probable", 1))
        else:
            args.append((f"prix au milieu de la fourchette ({pos * 100:.0f} %) : pas d avantage", 0))
    if h4 and len(h4) >= 7:
        a4 = atr(h4) or 0.0
        chg = h4[-1]["c"] - h4[-7]["c"]
        if a4 > 0 and abs(chg) >= 0.5 * a4:
            args.append((f"momentum H4 sur 24 h {'haussier' if chg > 0 else 'baissier'} ({chg / h4[-7]['c'] * 100:+.1f} %)", 1 if chg > 0 else -1))
    score = sum(s for _, s in args)
    bias = "haussier" if score >= 2 else "baissier" if score <= -2 else "neutre"
    f = lambda x: f"{x:.6g}"
    head = (f"{'fourchette' if is_range else 'plage'} {f(lo)}-{f(hi)} [{src}] (largeur {h / mid * 100:.1f} %, {width_atr:.1f} ATR Daily, "
            f"{trips} aller(s)-retour(s) sur {len(w)} j, {touch_hi} contact(s) haut / {touch_lo} bas) · prix à {pos * 100:.0f} %")
    if not is_range and not (out_up or out_dn):
        head += " · pas de consolidation nette (trop large ou peu de contacts)"
    arg_txt = " ; ".join(f"{t} ({'+' if s > 0 else ''}{s})" for t, s in args)
    if out_dn:
        sc = (f"SORTIE PAR LE BAS : cassure de {f(lo)} → objectif {f(lo - h)} (hauteur de la fourchette projetée) ; "
              f"invalidée si une clôture Daily revient au-dessus de {f(lo)} (retour dans la fourchette, risque de piège baissier)")
    elif out_up:
        sc = (f"SORTIE PAR LE HAUT : cassure de {f(hi)} → objectif {f(hi + h)} (hauteur de la fourchette projetée) ; "
              f"invalidée si une clôture Daily revient sous {f(hi)} (retour dans la fourchette, risque de piège haussier)")
    elif is_range and pos >= 0.5:
        sc = (f"A) rejet de {f(hi)} → retour vers {f(mid)} puis {f(lo)}, invalide si une clôture Daily dépasse {f(hi + tol)} ; "
              f"B) cassure : clôture Daily > {f(hi + tol)} → objectif {f(hi + h)}")
    elif is_range:
        sc = (f"A) rebond sur {f(lo)} → retour vers {f(mid)} puis {f(hi)}, invalide si une clôture Daily passe sous {f(lo - tol)} ; "
              f"B) cassure : clôture Daily < {f(lo - tol)} → objectif {f(lo - h)}")
    else:
        sc = f"niveaux de référence : bas {f(lo)} · haut {f(hi)} (clôture Daily au-delà de ±{f(tol)} = cassure)"
    texte = f"{head} · arguments : {arg_txt} → penche {bias} (score {score:+d}) · {sc}"
    return {"lo": lo, "hi": hi, "mid": mid, "width_pct": h / mid * 100, "width_atr": width_atr, "is_range": is_range,
            "trips": trips, "touch_hi": touch_hi, "touch_lo": touch_lo, "pos": pos, "out_up": out_up, "out_dn": out_dn,
            "from_zones": zone_ok, "args": args, "score": score, "bias": bias, "texte": texte}


# ───────────────────────── v4.581 — ICHIMOKU (MESURE SEULE) ─────────────────────────
def ichimoku_features(candles, price=None, t_n=9, k_n=26, s_n=52, shift=26):
    """v4.581 — MESURE SEULE (aucune decision n en depend) : lignes Ichimoku (parametres MT5 par defaut 9 / 26 / 52, decalage 26).
    candles : bougies CLOTUREES, de la plus ancienne a la plus recente (cles h, l, c). price : prix de reference (defaut : derniere cloture).
    Aucune donnee future : chaque valeur n utilise que des bougies deja cloturees. Les ecarts sont en % du prix de reference.
    - p_tenkan_pct / p_kijun_pct : ecart du prix a la Tenkan (9) et a la Kijun (26) ;
    - tk_pct : Tenkan - Kijun en % (positif : Tenkan au-dessus) ; tk_barres : bougies depuis le dernier croisement Tenkan / Kijun (None si > 20) ;
    - kijun_pente_pct : variation de la Kijun sur 5 bougies ;
    - chikou_pct : cloture actuelle comparee a celle d il y a 26 bougies (position de la Chikou) ;
    - nuage_proj_* : nuage PROJETE (Senkou A / B calcules sur les 52 dernieres bougies, tracees 26 bougies plus loin) ;
    - nuage_* : nuage ACTUEL (celui trace au-dessus de la bougie courante, calcule il y a 26 bougies) ; il faut au moins 78 bougies, sinon None.
    Pour un nuage : pos = +1 prix au-dessus, -1 en dessous, 0 dedans ; dist_pct = ecart signe au bord le plus proche (0 dedans) ;
    epais_pct = epaisseur ; couleur = +1 (Senkou A au-dessus de B) ou -1."""
    try:
        cs = [x for x in (candles or []) if x.get("h") is not None and x.get("l") is not None and x.get("c") is not None]
        n = len(cs)
        if n < k_n:
            return None
        H = [float(x["h"]) for x in cs]
        L = [float(x["l"]) for x in cs]
        C = [float(x["c"]) for x in cs]
        px = float(price) if price else C[-1]
        if not px > 0:
            return None

        def mid(i, w):          # milieu (plus haut + plus bas) / 2 des w bougies finissant a l indice i inclus
            if i + 1 < w:
                return None
            return (max(H[i + 1 - w:i + 1]) + min(L[i + 1 - w:i + 1])) / 2.0

        def lines(i):
            return mid(i, t_n), mid(i, k_n)

        def cloud(i):           # Senkou A / B calcules a l indice i
            tk, kj = lines(i)
            sb = mid(i, s_n)
            if tk is None or kj is None or sb is None:
                return None
            return (tk + kj) / 2.0, sb

        def pos(a, b):
            top, bot = max(a, b), min(a, b)
            if px > top:
                return 1, (px - top) / px * 100
            if px < bot:
                return -1, (px - bot) / px * 100
            return 0, 0.0

        r = lambda v, d=3: (round(v, d) if v is not None else None)
        out = {"n": n}
        tk, kj = lines(n - 1)
        out["p_tenkan_pct"] = r((px - tk) / px * 100)
        out["p_kijun_pct"] = r((px - kj) / px * 100)
        out["tk_pct"] = r((tk - kj) / px * 100)
        if n >= k_n + 5:
            kj5 = lines(n - 6)[1]
            out["kijun_pente_pct"] = r((kj - kj5) / px * 100)
        sign_now = (tk > kj) - (tk < kj)
        out["tk_barres"] = None
        for back in range(1, 21):
            i = n - 1 - back
            if i < k_n - 1:
                break
            a, b = lines(i)
            sg = (a > b) - (a < b)
            if sg != sign_now and sg != 0:
                out["tk_barres"] = back
                break
        if n > shift:
            out["chikou_pct"] = r((C[-1] / C[-1 - shift] - 1) * 100)
        cp = cloud(n - 1)
        if cp:
            p_, d_ = pos(*cp)
            out.update({"nuage_proj_pos": p_, "nuage_proj_dist_pct": r(d_), "nuage_proj_epais_pct": r(abs(cp[0] - cp[1]) / px * 100),
                        "nuage_proj_couleur": 1 if cp[0] >= cp[1] else -1})
        if n - 1 - shift >= s_n - 1:
            cc = cloud(n - 1 - shift)
            if cc:
                p_, d_ = pos(*cc)
                out.update({"nuage_pos": p_, "nuage_dist_pct": r(d_), "nuage_epais_pct": r(abs(cc[0] - cc[1]) / px * 100),
                            "nuage_couleur": 1 if cc[0] >= cc[1] else -1})
        return out
    except Exception:
        return None


def ichimoku_lecture(f):
    """v4.632 — MESURE / AFFICHAGE SEUL : lecture synthetique d un resultat de ichimoku_features().
    Trois signes : nuage (+1 prix au-dessus, 0 dedans, -1 dessous), Tenkan-Kijun (+1 / -1), prix par rapport a la Kijun (+1 / -1).
    lecture : 'haussier' (les trois +1), 'baissier' (les trois -1), 'dans_nuage' (prix dans le nuage), sinon 'mixte'."""
    if not f:
        return None
    try:
        nu = f.get("nuage_pos")
        tk = f.get("tk_pct")
        kj = f.get("p_kijun_pct")
        sg = lambda v: None if v is None else (1 if v > 0 else (-1 if v < 0 else 0))
        t, k = sg(tk), sg(kj)
        if nu is None or t is None or k is None:
            lec = None
        elif nu == 0:
            lec = "dans_nuage"
        elif nu == 1 and t == 1 and k == 1:
            lec = "haussier"
        elif nu == -1 and t == -1 and k == -1:
            lec = "baissier"
        else:
            lec = "mixte"
        return {"nuage": nu, "tk": t, "kijun": k, "lecture": lec}
    except Exception:
        return None


def ichimoku_obs(fetch, ticker, price=None):
    """v4.581 — MESURE SEULE : Ichimoku en M5, M15 et H1 depuis le cache de bougies (aucune requete reseau).
    fetch(ticker, tf, count) renvoie les bougies cloturees ; la fonction ne declenche jamais de rechargement."""
    out = {}
    for tf, key, cnt in (("5m", "m5", 60), ("15m", "m15", 60), ("1h", "h1", 230)):
        try:
            f = ichimoku_features(fetch(ticker, tf, cnt) or [], price)
            if f:
                out[key] = f
        except Exception:
            pass
    return out or None


# ───────────────────── v4.582 — ZONES DE LIQUIDITE (MESURE SEULE) ─────────────────────
def liquidity_features(candles, price=None, pivot=2, tol_atr=0.3, sweep_bars=6, break_bars=3):
    """v4.582 — MESURE SEULE (aucune decision n en depend). Zones de liquidite lues sur des bougies CLOTUREES (de la plus ancienne a la plus recente).
    - Egaux hauts (eqh) / egaux bas (eql) : au moins 2 pivots (sommets / creux sur `pivot` bougies de chaque cote) regroupes a moins de
      tol_atr x ATR l un de l autre. Niveau = le plus haut des egaux hauts (le plus bas des egaux bas) : la ou s accumulent les stops.
      Les pivots ne sont confirmes qu apres `pivot` bougies : la derniere bougie n entre jamais dans un niveau (aucune donnee future).
    - eqh_dist_pct / eql_dist_pct : distance du prix au plus proche niveau AU-DESSUS (eqh) / EN DESSOUS (eql), en % du prix ; *_n = nombre de pivots ;
      *_age = bougies depuis le dernier pivot du niveau.
    - sweep_haut / sweep_bas : bougies depuis le dernier BALAYAGE (None si aucun sur les `sweep_bars` dernieres bougies) : une bougie dont la meche depasse
      un niveau d egaux hauts (bas) mais dont la cloture revient du bon cote.
    - rupt_haut / rupt_bas : RUPTURE d un niveau, clotures a l appui, sur les `break_bars` dernieres bougies : 0 aucune, 1 la bougie a CLOTURE au-dela du niveau,
      2 la bougie ENTIERE (meche comprise) est au-dela ; la derniere cloture doit etre encore au-dela du niveau. rupt_*_k = bougies depuis la rupture (0 = derniere bougie)."""
    try:
        cs = [x for x in (candles or []) if all(x.get(k) is not None for k in ("o", "h", "l", "c"))]
        n = len(cs)
        if n < 25:
            return None
        H = [float(x["h"]) for x in cs]
        L = [float(x["l"]) for x in cs]
        C = [float(x["c"]) for x in cs]
        px = float(price) if price else C[-1]
        a = atr(cs[-31:])
        if not (px > 0 and a and a > 0):
            return None
        tol = tol_atr * a
        r = lambda v, d=3: (round(v, d) if v is not None else None)
        hi_idx = [i for i in range(pivot, n - 1 - pivot) if H[i] == max(H[i - pivot:i + pivot + 1])]
        lo_idx = [i for i in range(pivot, n - 1 - pivot) if L[i] == min(L[i - pivot:i + pivot + 1])]

        def spaced(idx, vals, high):      # deux pivots a moins de 4 bougies l un de l autre = un seul contact (on garde le plus extreme)
            kept = []
            for i in idx:
                if kept and i - kept[-1] < 4:
                    if (vals[i] > vals[kept[-1]]) == high:
                        kept[-1] = i
                else:
                    kept.append(i)
            return kept
        hi_idx, lo_idx = spaced(hi_idx, H, True), spaced(lo_idx, L, False)

        def clusters(idx, vals, high):
            out, cur = [], []
            for i in sorted(idx, key=lambda k: vals[k]):
                if cur and abs(vals[i] - vals[cur[0]]) > tol:
                    out.append(cur)
                    cur = []
                cur.append(i)
            if cur:
                out.append(cur)
            res = []
            for g in out:
                if len(g) >= 2:
                    lvl = max(vals[i] for i in g) if high else min(vals[i] for i in g)
                    res.append({"lvl": lvl, "n": len(g), "last": max(g)})
            return res

        eqh = clusters(hi_idx, H, True)
        eql = clusters(lo_idx, L, False)
        out = {"n": n, "atr_pct": r(a / px * 100)}
        up = [e for e in eqh if e["lvl"] > px]
        dn = [e for e in eql if e["lvl"] < px]
        if up:
            e = min(up, key=lambda k: k["lvl"])
            out.update({"eqh_dist_pct": r((e["lvl"] - px) / px * 100), "eqh_n": e["n"], "eqh_age": n - 1 - e["last"]})
        if dn:
            e = max(dn, key=lambda k: k["lvl"])
            out.update({"eql_dist_pct": r((px - e["lvl"]) / px * 100), "eql_n": e["n"], "eql_age": n - 1 - e["last"]})
        # balayages : meche au-dela d un niveau d egaux, cloture revenue de l autre cote
        sh = sb = None
        for e in eqh:
            for j in range(n - 1, max(n - 1 - sweep_bars, e["last"]), -1):
                if H[j] > e["lvl"] and C[j] <= e["lvl"]:
                    k = n - 1 - j
                    sh = k if sh is None else min(sh, k)
                    break
        for e in eql:
            for j in range(n - 1, max(n - 1 - sweep_bars, e["last"]), -1):
                if L[j] < e["lvl"] and C[j] >= e["lvl"]:
                    k = n - 1 - j
                    sb = k if sb is None else min(sb, k)
                    break
        out["sweep_haut"], out["sweep_bas"] = sh, sb
        # ruptures confirmees par une cloture (bougie complete)
        rh = rb = 0
        kh = kb = None
        eh = eb = None
        for e in eqh:
            for j in range(n - 1, max(n - 1 - break_bars, e["last"]), -1):
                if C[j - 1] <= e["lvl"] < C[j] and C[-1] > e["lvl"]:
                    code = 2 if L[j] > e["lvl"] else 1
                    k = n - 1 - j
                    if kh is None or k < kh or (k == kh and code > rh):
                        rh, kh, eh = code, k, e
                    break
        for e in eql:
            for j in range(n - 1, max(n - 1 - break_bars, e["last"]), -1):
                if C[j - 1] >= e["lvl"] > C[j] and C[-1] < e["lvl"]:
                    code = 2 if H[j] < e["lvl"] else 1
                    k = n - 1 - j
                    if kb is None or k < kb or (k == kb and code > rb):
                        rb, kb, eb = code, k, e
                    break
        out.update({"rupt_haut": rh, "rupt_haut_k": kh, "rupt_bas": rb, "rupt_bas_k": kb})
        # v4.583 : detail du niveau rompu (pour le journal des ruptures)
        if eh is not None:
            out.update({"rupt_haut_lvl": eh["lvl"], "rupt_haut_n": eh["n"], "rupt_haut_dist": r((C[-1] - eh["lvl"]) / eh["lvl"] * 100)})
        if eb is not None:
            out.update({"rupt_bas_lvl": eb["lvl"], "rupt_bas_n": eb["n"], "rupt_bas_dist": r((eb["lvl"] - C[-1]) / eb["lvl"] * 100)})
        return out
    except Exception:
        return None


def zigzag_features(candles, price=None, dev_atr=2.0):
    """v4.597 — MESURE SEULE (aucune decision n en depend). ZigZag sur bougies CLOTUREES (de la plus ancienne a la plus recente).
    Un pivot n est CONFIRME que lorsque le prix s est eloigne de l extreme candidat d au moins dev_atr x ATR : le dernier segment (en cours) n est jamais
    un pivot, donc aucune donnee future et aucun redessin dans les valeurs retournees.
    n = pivots confirmes ; last = type du dernier pivot confirme (H sommet / L creux) ; dist_pct = distance du prix a ce pivot (en % du prix, signee : + si le prix est au-dessus) ;
    age = bougies depuis ce pivot ; leg = sens du segment en cours (1 haussier, -1 baissier) ; leg_pct = amplitude du segment en cours depuis le dernier pivot (en % du pivot) ;
    retr_pct = part de ce segment deja reprise par le prix (0 = au plus loin, 100 = revenu au pivot) ; prev_pct = amplitude du dernier segment confirme (en %) ;
    hs = structure des deux derniers sommets confirmes (hh plus haut / lh plus bas) ; ls = idem pour les deux derniers creux (hl plus haut / ll plus bas)."""
    try:
        cs = [x for x in (candles or []) if all(x.get(k) is not None for k in ("h", "l", "c"))]
        n = len(cs)
        if n < 30:
            return None
        H = [float(x["h"]) for x in cs]
        L = [float(x["l"]) for x in cs]
        px = float(price) if price else float(cs[-1]["c"])
        a = atr(cs[-31:])
        if not (px > 0 and a and a > 0):
            return None
        dev = dev_atr * a
        piv = []                                   # (indice, prix, "H" / "L")
        d = 0                                      # 0 pas encore de sens, 1 segment haussier, -1 baissier
        hi_i, lo_i = 0, 0                          # extremes candidats
        for i in range(1, n):
            if d == 0:
                if H[i] > H[hi_i]:
                    hi_i = i
                if L[i] < L[lo_i]:
                    lo_i = i
                if H[hi_i] - L[lo_i] >= dev:
                    if lo_i < hi_i:
                        piv.append((lo_i, L[lo_i], "L")); d = 1; lo_i = hi_i
                    else:
                        piv.append((hi_i, H[hi_i], "H")); d = -1; hi_i = lo_i
                    # lo_i / hi_i designent maintenant l extreme candidat du segment en cours
            elif d == 1:
                if H[i] >= H[hi_i]:
                    hi_i = i
                elif H[hi_i] - L[i] >= dev:
                    piv.append((hi_i, H[hi_i], "H")); d = -1; lo_i = i
            else:
                if L[i] <= L[lo_i]:
                    lo_i = i
                elif H[i] - L[lo_i] >= dev:
                    piv.append((lo_i, L[lo_i], "L")); d = 1; hi_i = i
        if not piv:
            return None
        last_i, last_p, last_t = piv[-1]
        ext = H[hi_i] if d == 1 else L[lo_i]
        span = abs(ext - last_p)
        retr = (abs(ext - px) / span * 100) if span > 0 else None
        prev = abs(piv[-1][1] - piv[-2][1]) / piv[-2][1] * 100 if len(piv) >= 2 else None
        hs_l = [p for _, p, t in piv if t == "H"][-2:]
        ls_l = [p for _, p, t in piv if t == "L"][-2:]
        # v4.665 : CASSURE DE STRUCTURE (lecture de la fiche seulement ; hs / ls ci-dessous ne changent pas). Le segment en cours n est jamais un pivot confirme : pendant une
        # cassure, le dernier sommet (ou creux) confirme reste l ancien. bos = 1 si le segment haussier en cours a depasse le dernier sommet confirme ET que le prix est
        # encore au moins 1 ATR au-dessus ; bos = -1 symetrique avec le dernier creux ; 0 sinon (y compris une cassure deja reperdue).
        bos, bos_lvl = 0, None
        if d == 1 and hs_l and ext > hs_l[-1] and px - hs_l[-1] >= a:      # marge : le prix doit rester au moins 1 ATR au-dessus du niveau (cassure reperdue a 6 h : 20 % sans marge, 10 % avec)
            bos, bos_lvl = 1, hs_l[-1]
        elif d == -1 and ls_l and ext < ls_l[-1] and ls_l[-1] - px >= a:
            bos, bos_lvl = -1, ls_l[-1]
        r = lambda v, k=3: (round(v, k) if v is not None else None)
        pt = cs[last_i].get("t")
        return {"pp": last_p, "pt": (int(pt) if pt is not None else None), "n": len(piv), "last": last_t, "dist_pct": r((px - last_p) / px * 100), "age": n - 1 - last_i, "leg": d,
                "leg_pct": r((ext - last_p) / last_p * 100), "retr_pct": r(retr, 0), "prev_pct": r(prev),
                "hs": (("hh" if hs_l[1] > hs_l[0] else "lh") if len(hs_l) == 2 else None),
                "ls": (("hl" if ls_l[1] > ls_l[0] else "ll") if len(ls_l) == 2 else None), "bos": bos, "bos_niveau": bos_lvl}
    except Exception:
        return None


def zigzag_align(zz, side, kind=None):
    """v4.597 — AIDE A LA DECISION (aucun blocage) : le sens de l entree est-il aligne avec la structure ZigZag ? zz = resultat de zigzag_obs.
    Verdict : ok / attention / aberration + raisons. Seuils fixes d avance (hypotheses a confirmer sur les trades, jamais ajustes apres coup).
    - Suivi de tendance (continuation, cassure, tendance) : ABERRATION si la structure M15 entiere (sommets ET creux) est contre le sens du trade
      ET que le segment en cours va contre le sens ; ATTENTION si la structure M15 est entierement contre le sens, ou partiellement contre avec un segment
      contraire, ou si la structure H1 est entierement contre le sens, ou si l entree poursuit un segment deja etendu (retracement < 25 %, amplitude >= 1,5 x le
      segment precedent).
    - Rebond (achat sur base, vente sur sommet) : le segment contraire est voulu ; ABERRATION seulement si les structures M15 ET H1 sont entierement
      contre le rebond ; ATTENTION si l une des deux l est."""
    try:
        m = (zz or {}).get("m15")
        if not m:
            return None
        h = (zz or {}).get("h1") or {}
        s = 1 if side == "long" else -1

        def against(f):
            if not f:
                return 0
            up = (f.get("hs") == "hh") + (f.get("ls") == "hl")
            dn = (f.get("hs") == "lh") + (f.get("ls") == "ll")
            return dn if s > 0 else up      # 0, 1 ou 2 : nombre de composantes (sommets, creux) CONTRE le sens du trade
        am, ah = against(m), against(h)
        why, lvl = [], 0
        if kind == "rebond":
            if am == 2 and ah == 2:
                lvl = 2
                why.append("structures M15 et H1 entièrement contre le rebond")
            elif am == 2 or ah == 2:
                lvl = 1
                why.append("structure " + ("M15" if am == 2 else "H1") + " entièrement contre le rebond")
        else:
            if am == 2 and m.get("leg") == -s:
                lvl = 2
                why.append("structure M15 entièrement contre le sens et segment M15 contraire")
            elif am == 2 or (am >= 1 and m.get("leg") == -s):
                lvl = 1
                why.append("structure M15 contre le sens" + (" avec segment contraire" if m.get("leg") == -s else ""))
            if ah == 2:
                lvl = max(lvl, 1)
                why.append("structure H1 entièrement contre le sens")
            lp, pv, rt = m.get("leg_pct"), m.get("prev_pct"), m.get("retr_pct")
            if m.get("leg") == s and rt is not None and rt < 25 and pv and lp is not None and abs(lp) >= 1.5 * pv:
                lvl = max(lvl, 1)
                why.append("poursuite d'un segment M15 déjà étendu (peu de retracement)")
        return {"v": ("ok", "attention", "aberration")[lvl], "why": why}
    except Exception:
        return None


def zigzag_obs(fetch, ticker, price=None):
    """v4.597 — MESURE SEULE : ZigZag M5 / M15 / H1 depuis le cache de bougies (aucune requete reseau)."""
    out = {}
    for tf, key, cnt in (("5m", "m5", 120), ("15m", "m15", 120), ("1h", "h1", 120)):
        try:
            f = zigzag_features(fetch(ticker, tf, cnt) or [], price)
            if f:
                out[key] = f
        except Exception:
            pass
    return out or None


def liquidity_obs(fetch, ticker, price=None):
    """v4.582 — MESURE SEULE : zones de liquidite en M5 et M15 depuis le cache de bougies (aucune requete reseau)."""
    out = {}
    for tf, key, cnt in (("5m", "m5", 60), ("15m", "m15", 60)):
        try:
            f = liquidity_features(fetch(ticker, tf, cnt) or [], price)
            if f:
                out[key] = f
        except Exception:
            pass
    return out or None


def horizon_features(c1h=None, c5=None):
    """v4.604 — MESURE SEULE (aucune decision n en depend) : la tendance sur plusieurs horizons et l extension recente du prix.
    - pente_pct_6h / 12h / 24h, pente_r2_6h / 12h / 24h : pente de regression des clotures H1 (en % du prix par heure) et sa qualite,
      sur les 6 / 12 / 24 dernieres bougies H1 CLOTUREES (la bougie en cours est exclue) ;
    - mv30_pct / mv30_atr : deplacement du prix sur les 30 dernieres minutes (6 bougies 5 min), en % et en multiples d ATR 5 min (signe : + = hausse).
    Valeurs absentes quand les donnees manquent."""
    out = {}
    try:
        if c1h and len(c1h) >= 8:
            cl = c1h[:-1]
            last = float(cl[-1]["c"])
            for n in (6, 12, 24):
                if len(cl) >= n and last > 0:
                    b, r2 = _linreg([float(c["c"]) for c in cl[-n:]])
                    if b is not None:
                        out[f"pente_pct_{n}h"] = round(b / last * 100, 4)
                        out[f"pente_r2_{n}h"] = round(r2, 3)
    except Exception:
        pass
    try:
        if c5 and len(c5) >= 20:
            a = atr(c5[-15:])
            p0, p1 = float(c5[-7]["c"]), float(c5[-1]["c"])
            if p0 > 0:
                out["mv30_pct"] = round((p1 - p0) / p0 * 100, 3)
                if a and a > 0:
                    out["mv30_atr"] = round((p1 - p0) / a, 2)
    except Exception:
        pass
    return out
