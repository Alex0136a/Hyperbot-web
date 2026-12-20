"""v4.517 — ORDRES SUR ZONE (paper par defaut, live si ZONEORD_LIVE = 1) : le bot programme lui-meme un rebond sur le support / la resistance Daily que le prix vient de quitter,
dans le sens de la tendance, puis annule l ordre si l evenement ne se produit pas ou le contredit. Les ordres sont des ordres programmes ordinaires
(type « rebond confirme » du Trading Manuel) : declenchement, SL, objectif et suiveur sont geres par le moteur manuel. Live : seulement apres bascule volontaire (ZONEORD_LIVE = 1) ; les ordres paper et live ne se melangent pas."""
import time
try:
    import micro_ctx      # v4.635 : contexte de microstructure (mesure seule ; si le fichier manque, la mesure est simplement absente)
except Exception:
    micro_ctx = None
import threading

import mtf_analysis as mtf

DEFAULTS = {"ZONEORD_TREND_D1_STRUCT": 1, "ZONEORD_ON": 1, "ZONEORD_LIVE": 0, "ZONEORD_LOCK_ON": 1, "ZONEORD_LOCK_ARM_FRAC": 0.33, "ZONEORD_LOCK_FRACTION": 0.5, "ZONEORD_HOLD_H": 6, "ZONEORD_RECENT_ON": 1, "ZONEORD_REC_GRACE_H": 2.0, "ZONEORD_REC_TREND_H1": 1, "ZONEORD_REC_HOURS": 10, "ZONEORD_REC_MIN_VISITS": 2, "ZONEORD_REC_MERGE_ATR": 0.6, "ZONEORD_REC_ZONE_WIDTH_ATR": 2.0, "ZONEORD_REC_MAX_DIST_FRAC": 0.6, "ZONEORD_REC_MIN_RANGE_ATR": 6.0, "ZONEORD_REC_SL_ATR": 1.0, "ZONEORD_REC_BREAK_ATR": 1.0, "ZONEORD_M15_COUNTER_BLOCK": 1, "ZONEORD_JOURNAL_ON": 1, "ZONEORD_REC_EXPIRY_H": 4, "ZONEORD_BTC_ON": 1, "ZONEORD_TREND_ON": 1, "ZONEORD_TREND_SL_PCT": 2.0, "ZONEORD_TREND_TP_PCT": 6.0, "ZONEORD_TREND_LOCK_ARM": 2.0, "ZONEORD_TREND_LOCK_FRAC": 0.5, "ZONEORD_TREND_LOCK2_ARM": 4.0, "ZONEORD_TREND_LOCK2_FRAC": 0.8, "ZONEORD_TREND_HOLD_H": 24, "ZONEORD_SYMBOLS": ["BTC", "ETH", "HYPE", "TAO", "SUI", "SOL", "LINK", "AAVE", "PAXG"], "ZONEORD_ZONE_MAX_WIDTH_ATR": 1.0, "ZONEORD_ZONE_H4": 1, "ZONEORD_MIN_TOUCHES": 2, "ZONEORD_MIN_DIST_ATR": 0.1, "ZONEORD_SL_MAX_ATR": 1.0, "ZONEORD_MAX_DIST_ATR": 1.5,
            "ZONEORD_CONFIRM_PCT": 0.1, "ZONEORD_SL_BUFFER_ATR": 0.3, "ZONEORD_SL_MAX_PCT": 6.0, "ZONEORD_MIN_RR": 1.5, "ZONEORD_MAX_RR": 4.0, "ZONEORD_TP_BUFFER_PCT": 0.3,
            "ZONEORD_NOTIONAL_USD": 60.0, "ZONEORD_LEVERAGE": 3, "ZONEORD_MAX_ORDERS": 5, "ZONEORD_EXPIRY_H": 48, "ZONEORD_BREAK_ATR": 0.5, "ZONEORD_TRAIL_PCT": 1.0}


class ZoneOrders:
    def __init__(self, bot, manual):
        self.bot, self.manual = bot, manual
        self._miss = {}         # v4.629 : agregats (heure, actif, sens, categorie) en attente d'ecriture
        self._miss_flush_ts = time.time()
        self.diag = {}          # ticker -> (ts, texte) : pourquoi un ordre est (ou n'est pas) programme
        self._last = 0
        self._busy = False
        self.why = ""

    def c(self, k):
        v = self.bot.cfg.get(k)
        return DEFAULTS[k] if v is None else v

    # ── lecture du marche (pure vis-a-vis du trading) ──
    def view(self, ticker, cache_only=False, recent=None):
        if recent is None:
            recent = bool(int(self.c("ZONEORD_RECENT_ON")))
        if recent:
            return self.view_recent(ticker, cache_only)
        return self.view_zones(ticker, cache_only)

    # ── v4.526 : lecture de la FENETRE RECENTE (sommet / base des dernieres heures, bougies 15 min) ──
    @staticmethod
    def window_levels(cs, tol, min_visits=2):
        """Pur : sommet et base d'une fenetre de bougies. Une « visite » = une bougie (ou un groupe de bougies a moins de 2 bougies d'ecart)
        dont la meche atteint le niveau a tol pres. Retourne (sommet, base) : dict {low, high, visits, react_pct, last_bars} ou None si moins de min_visits."""
        n = len(cs)
        top, base = max(c["h"] for c in cs), min(c["l"] for c in cs)
        R = top - base
        out = []
        for kind in ("top", "base"):
            lvl = top if kind == "top" else base
            idx = [i for i, c in enumerate(cs) if ((c["h"] >= lvl - tol) if kind == "top" else (c["l"] <= lvl + tol))]
            visits, last = [], None
            for i in idx:
                if last is not None and i - last <= 2:
                    visits[-1].append(i)
                else:
                    visits.append([i])
                last = i
            react = []
            for vs in visits:
                e = vs[-1]
                nxt = cs[e + 1:e + 5]
                if nxt and R > 0:
                    react.append(((lvl - min(c["l"] for c in nxt)) if kind == "top" else (max(c["h"] for c in nxt) - lvl)) / R * 100)
            if len(visits) >= min_visits and R > 0:
                out.append({"low": (lvl - tol) if kind == "top" else lvl, "high": lvl if kind == "top" else (lvl + tol), "level": lvl, "visits": len(visits),
                            "react_pct": round(sum(react) / len(react)) if react else 0, "last_bars_ago": n - 1 - visits[-1][-1]})
            else:
                out.append(None)
        return out[0], out[1]

    def view_recent(self, ticker, cache_only=False):
        hours = float(self.c("ZONEORD_REC_HOURS"))
        bars = max(int(hours * 4), 12)
        cs = self.bot._mtf_candles(ticker, "15m", max(bars + 30, 96), cache_only=cache_only)
        if not cs or len(cs) < bars + 14:
            self.why = f"historique 15 min insuffisant ({len(cs or [])} bougies)"
            return None
        if time.time() * 1000 - int(cs[-1]["t"]) > 3 * 900 * 1000:
            self.why = "bougies 15 min trop anciennes (non rafraîchies)"
            return None
        price = self.manual.price(ticker, "perp")
        if not price:
            return None
        a = mtf.atr(cs[-(bars + 14):]) or 0
        if a <= 0:
            return None
        win = cs[-bars:]
        hi, lo = max(c["h"] for c in win), min(c["l"] for c in win)
        # v4.527 : niveaux = sommets / bases INTERMEDIAIRES de la fenetre (pivots 15 min regroupes), pas seulement ses extremes absolus :
        # quand le marche descend, le haut absolu est au debut de la fenetre et la base est celle qui se forme maintenant (1 visite).
        zs = mtf.find_zones(win, pivot=2, lookback=bars, merge_atr=float(self.c("ZONEORD_REC_MERGE_ATR")), min_touches=int(self.c("ZONEORD_REC_MIN_VISITS")),
                            max_width_atr=float(self.c("ZONEORD_REC_ZONE_WIDTH_ATR")) or None)
        sup, res = mtf.nearest_zones(zs, float(price))
        top, base = self._lvl(res, win, "top"), self._lvl(sup, win, "base")
        d1 = self.bot._mtf_candles(ticker, "1d", 230, cache_only=cache_only)
        trd = mtf.trend(d1 + [{**d1[-1], "c": float(price)}])[0] if d1 and len(d1) >= 60 else "inconnue"
        tr, ttf = trd, "Daily"
        if int(self.c("ZONEORD_REC_TREND_H1")):      # v4.533 : ordre de 4 h tenu 6 h : la tendance qui compte est celle de l H1 ; le Daily reste affiche (trend_d)
            h1 = self.bot._mtf_candles(ticker, "1h", 230, cache_only=cache_only)
            tr, ttf = (mtf.trend(h1 + [{**h1[-1], "c": float(price)}])[0] if h1 and len(h1) >= 60 else "inconnue"), "H1"
        mom = (float(price) - win[-4]["c"]) / (hi - lo) * 100 if hi > lo else 0.0
        return {"recent": True, "price": float(price), "atr15": a, "top": top, "base": base, "win_hi": hi, "win_lo": lo, "R": hi - lo, "trend": tr, "trend_tf": ttf, "trend_d": trd, "zs": [{"low": q["low"], "high": q["high"]} for q in (zs or [])],
                "mom_pct": round(mom), "hours": hours}

    @staticmethod
    def _lvl(zn, win, kind):
        """Pur : habille une zone de la fenetre (visites = pivots regroupes, rejet apres le dernier contact, anciennete)."""
        if zn is None:
            return None
        R = max(c["h"] for c in win) - min(c["l"] for c in win)
        n = len(win)
        last = None
        for i in range(n - 2, -1, -1):
            if win[i]["l"] <= zn["high"] and win[i]["h"] >= zn["low"]:
                last = i
                break
        react = 0
        if last is not None and R > 0:
            nxt = win[last + 1:last + 9]
            if nxt:
                react = round(((max(c["h"] for c in nxt) - zn["high"]) if kind == "base" else (zn["low"] - min(c["l"] for c in nxt))) / R * 100)
        return {"low": zn["low"], "high": zn["high"], "level": zn["high"] if kind == "base" else zn["low"], "visits": zn["touches"], "react_pct": max(react, 0),
                "last_bars_ago": (n - 1 - last) if last is not None else n}

    @staticmethod
    def _geo(side, edge, sl_pct, tp_raw_pct, tp_pct, kind, zone_w_pct=None):
        """v4.633 — MESURE SEULE : geometrie A / B / C du trade. C = entree (bord de zone), A = stop (invalidation), B = cible brute (zone opposee, ou 2 x le stop, ou extreme de la fenetre).
        r_brut = (B - C) / (C - A) avant plafonnement ; r = apres plafonnement de l objectif ; pos_c_pct = place de C dans le segment A-B (0 = C colle a A, 100 = C colle a B)."""
        try:
            sg = 1 if side == "long" else -1
            a = edge * (1 - sg * sl_pct / 100.0)
            b = edge * (1 + sg * tp_raw_pct / 100.0)
            tot = sl_pct + tp_raw_pct
            return {"c": round(edge, 8), "a": round(a, 8), "b": round(b, 8), "b_kind": kind, "sl_pct": round(sl_pct, 3), "tp_brut_pct": round(tp_raw_pct, 3), "tp_pct": round(tp_pct, 3),
                    "r_brut": round(tp_raw_pct / sl_pct, 2) if sl_pct > 0 else None, "r": round(tp_pct / sl_pct, 2) if sl_pct > 0 else None,
                    "pos_c_pct": round(sl_pct / tot * 100, 1) if tot > 0 else None, "zone_w_pct": (round(zone_w_pct, 3) if zone_w_pct is not None else None)}
        except Exception:
            return None

    def plan_recent(self, side, v, c):
        """Pur : ordre sur le sommet (short) ou la base (long) de la fenetre recente, ou (None, raison)."""
        p, a, R = v["price"], v["atr15"], v["R"]
        if side == "long" and v["trend"] == "baissiere":
            return None, f"tendance {v.get('trend_tf', 'Daily')} baissière : pas d'achat sur base"
        if side == "short" and v["trend"] == "haussiere":
            return None, f"tendance {v.get('trend_tf', 'Daily')} haussière : pas de vente sur sommet"
        if R < c["ZONEORD_REC_MIN_RANGE_ATR"] * a:
            return None, f"fenêtre {v['hours']:g} h trop étroite ({R / p * 100:.2f} % de hauteur, {R / a:.1f} ATR 15 min ; minimum {c['ZONEORD_REC_MIN_RANGE_ATR']:g})"
        z = v["top"] if side == "short" else v["base"]
        nom = "sommet" if side == "short" else "base"      # niveaux intermediaires de la fenetre
        if z is None:
            return None, f"{nom} de la fenêtre {v['hours']:g} h : aucun niveau visité {int(c['ZONEORD_REC_MIN_VISITS'])} fois ou plus au-{'dessus' if side == 'short' else 'dessous'} du prix"
        edge = z["low"] if side == "short" else z["high"]
        zt = f"{nom} {z['level']:.6g} ({z['visits']} visites, rejet moyen {z['react_pct']} % de la fenêtre, dernière il y a {z['last_bars_ago'] * 15} min)"
        dist = (edge - p) if side == "short" else (p - edge)
        if dist <= 0:
            return None, f"prix déjà sur le {nom} ({zt})"
        if dist > c["ZONEORD_REC_MAX_DIST_FRAC"] * R:
            return None, f"{zt} trop loin ({dist / R * 100:.0f} % de la fenêtre, maximum {c['ZONEORD_REC_MAX_DIST_FRAC'] * 100:.0f} %)"
        far = z["high"] + c["ZONEORD_REC_SL_ATR"] * a if side == "short" else z["low"] - c["ZONEORD_REC_SL_ATR"] * a
        sl = abs(far - edge) / edge * 100
        if sl > c["ZONEORD_SL_MAX_PCT"]:
            return None, f"stop trop large ({sl:.2f} %) pour le {nom}"
        opp = v["base"] if side == "short" else v["top"]
        # objectif : le niveau opposé le plus proche s'il offre assez de gain, sinon l'extrême de la fenêtre (le plus loin que le prix a déjà été)
        cands = ([(opp["high"] if side == "short" else opp["low"])] if opp is not None else []) + [v["win_lo"] if side == "short" else v["win_hi"]]
        tp = 0.0
        for tx in cands:
            tp = abs(edge - tx) / edge * 100 if ((side == "short" and tx < edge) or (side == "long" and tx > edge)) else 0.0
            if tp >= c["ZONEORD_MIN_RR"] * sl:
                break
        if tp < c["ZONEORD_MIN_RR"] * sl:
            return None, f"gain visé trop faible ({tp:.2f} % pour un stop de {sl:.2f} %, {zt})"
        tp_raw_ = tp
        tp = min(tp, c["ZONEORD_MAX_RR"] * sl)
        geo = ZoneOrders._geo(side, edge, max(sl, 0.2), tp_raw_, tp, "fenetre", (z["high"] - z["low"]) / edge * 100)
        obs = {"visits": z["visits"], "react_pct": z["react_pct"], "last_min": z["last_bars_ago"] * 15, "range_atr": round(R / a, 1), "range_pct": round(R / p * 100, 2),
               "pos_pct": (round((p - v["win_lo"]) / R * 100) if R > 0 else None), "mom_pct": v.get("mom_pct"), "dist_atr": round(dist / a, 2), "dist_pct_win": (round(dist / R * 100) if R > 0 else None),
               "rr": round(tp / max(sl, 0.2), 2), "sl_atr15": round(max(sl, 0.2) / (a / p * 100), 2), "atr15_pct": round(a / p * 100, 3),
               "trend_h1": (v["trend"] if v.get("trend_tf") == "H1" else None), "trend_d": v.get("trend_d"), "hours": v.get("hours")}
        return {"edge": edge, "sl_pct": round(max(sl, 0.2), 3), "tp_pct": round(tp, 3), "zone": [z["low"], z["high"]], "dist_atr": round(dist / a, 2), "recent": True, "txt": zt, "obs": obs, "geo": geo}, None

    def contradiction_recent(self, item, v):
        zo = item.get("zone_order") or {}
        lo, hi = zo.get("zone", (None, None))
        if lo is None or v is None or not v.get("recent"):
            return None
        a, p, R = v["atr15"], v["price"], v["R"]
        short = item["direction"] == "short"
        brk = float(self.c("ZONEORD_REC_BREAK_ATR")) * a
        if short and p > hi + brk:
            return "sommet dépassé"
        if (not short) and p < lo - brk:
            return "base cassée"
        if (short and v["trend"] == "haussiere") or ((not short) and v["trend"] == "baissiere"):
            return f"la tendance {v.get('trend_tf', 'Daily')} est devenue contraire"
        z = v["top"] if short else v["base"]
        tol = max(0.5 * a, 0.0007 * p)
        tgt = lo if short else hi
        ek = (lambda q: q["low"]) if short else (lambda q: q["high"])
        # v4.534 : la fenetre de 10 h GLISSE : le niveau de l ordre n est pas forcement le plus proche a chaque recalcul. Il reste valable tant qu une zone de
        # la fenetre le retrouve (meme non la plus proche) ; sinon grace de ZONEORD_REC_GRACE_H heures depuis la creation avant annulation (16 des 19 annulations du 30/10 etaient des « recalculs »).
        still = any(abs(ek(q) - tgt) <= tol for q in (v.get("zs") or []) if q) or (z is not None and abs(ek(z) - tgt) <= tol)
        if not still and time.time() - float(zo.get("created") or time.time()) > float(self.c("ZONEORD_REC_GRACE_H")) * 3600:
            return f"le {'sommet' if short else 'bas'} n'est plus un niveau de la fenêtre {v['hours']:g} h (recalcul, après {float(self.c('ZONEORD_REC_GRACE_H')):g} h de grâce)"
        dist = (tgt - p) if short else (p - tgt)
        if dist > 1.5 * float(self.c("ZONEORD_REC_MAX_DIST_FRAC")) * R:
            return "le prix s'est trop éloigné du niveau : le retour n'est plus attendu"
        return None

    def view_zones(self, ticker, cache_only=False):
        # Chargement PROPRE (hors cache seul) : le module ne depend plus d un autre pour avoir les bougies Daily ; la fonction ne rappelle
        # le reseau qu une fois par bougie Daily et par actif (temporisation interne).
        d1 = self.bot._mtf_candles(ticker, "1d", 230, cache_only=cache_only)
        if not d1 or len(d1) < 60:
            self.why = f"historique Daily insuffisant ({len(d1 or [])} bougies)"
            return None
        if time.time() * 1000 - int(d1[-1]["t"]) > 2.2 * 86400 * 1000:
            self.why = "bougies Daily trop anciennes (non rafraîchies)"
            return None
        price = self.manual.price(ticker, "perp")
        if not price:
            return None
        a = mtf.atr(d1) or 0
        if a <= 0:
            return None
        tr, _, _ = mtf.trend(d1 + [{**d1[-1], "c": float(price)}])
        zc, tfn = d1, "Daily"
        if int(self.c("ZONEORD_ZONE_H4")):
            # v4.525 : zones sur le H4 (pivot confirme en 8 h au lieu de 2 jours, 20 jours d'historique) ; volatilite (ATR), distances et stops restent mesures en ATR Daily
            h4 = self.bot._mtf_candles(ticker, "4h", 260, cache_only=cache_only)
            if not h4 or len(h4) < 60:
                self.why = f"historique H4 insuffisant ({len(h4 or [])} bougies)"
                return None
            if time.time() * 1000 - int(h4[-1]["t"]) > 2.2 * 4 * 3600 * 1000:
                self.why = "bougies H4 trop anciennes (non rafraîchies)"
                return None
            zc, tfn = h4, "H4"
        az = mtf.atr(zc) or 0
        wcap = float(self.c("ZONEORD_ZONE_MAX_WIDTH_ATR"))
        zones = mtf.find_zones(zc, lookback=self.bot.cfg.get("MTF_ZONE_LOOKBACK", 120), min_touches=int(self.c("ZONEORD_MIN_TOUCHES")),
                               max_width_atr=((wcap * a / az) if (wcap and az) else (self.bot.cfg.get("MTF_ZONE_MAX_WIDTH_ATR", 0) or None)))
        sup, res = mtf.nearest_zones(zones, float(price))
        for q in (sup, res):
            if q is not None:      # dernier contact : derniere bougie (hors les 2 dernieres) dont la meche touche la zone
                tol = 0.1 * az
                for cd in reversed(zc[:-2]):
                    if cd["l"] <= q["high"] + tol and cd["h"] >= q["low"] - tol:
                        q["age_h"] = round((time.time() * 1000 - int(cd["t"])) / 3600000.0)
                        break
        return {"price": float(price), "atr": a, "sup": sup, "res": res, "trend": tr, "zones": zones, "zone_tf": tfn}

    def h4_info(self, ticker, price, cache_only=True):
        """Observation seule (v4.520) : tendance H4 et position du prix par rapport a sa moyenne 20 H4. Jamais bloquant, None si indisponible."""
        try:
            h4 = self.bot._mtf_candles(ticker, "4h", 260, cache_only=cache_only)
            if not h4 or len(h4) < 60 or not price:
                return None
            tr, _, _ = mtf.trend(h4 + [{**h4[-1], "c": float(price)}])
            e20 = mtf.ema([x["c"] for x in h4], 20)
            return {"trend": tr, "vs_ema20_pct": round((float(price) / e20 - 1) * 100, 2) if e20 else None}
        except Exception:
            return None

    def flow_info(self, ticker, subscribe=False):
        """Observation seule (v4.537) : part des achats agressifs sur les 10 dernieres minutes (flux WebSocket du bot), sans filtre. None si pas de flux.
        subscribe=True : s'abonne a la volee a l'actif (a la creation seulement) ; au declenchement on lit le tampon sans rien ouvrir."""
        try:
            buffers = getattr(self.bot, "_ws_trades_buffer", None)
            if buffers is None:
                return None
            if subscribe and ticker not in buffers:
                try:
                    self.manual.scalp._flow(ticker)
                except Exception:
                    pass
                return None
            lim = (time.time() - 600) * 1000
            b = a = 0.0
            n = 0
            for x in list(buffers.get(ticker) or []):
                if x.get("t", 0) < lim:
                    continue
                sz = float(x.get("sz") or 0)
                if x.get("side") == "B":
                    b += sz
                elif x.get("side") == "A":
                    a += sz
                else:
                    continue
                n += 1
            if n == 0 or b + a <= 0:
                return None
            return {"buy": round(b / (b + a), 3), "n": n}
        except Exception:
            return None

    @staticmethod
    def plan(side, v, c):
        """Pur : ordre a programmer, ou (None, raison). side : long (rebond sur le support quitte) / short (sur la resistance quittee)."""
        p, a = v["price"], v["atr"]
        z, opp = (v["sup"], v["res"]) if side == "long" else (v["res"], v["sup"])
        if side == "long" and v["trend"] == "baissiere":
            return None, "tendance Daily baissière : pas d'achat sur support"
        if side == "short" and v["trend"] == "haussiere":
            return None, "tendance Daily haussière : pas de vente sur résistance"
        if z is None:
            return None, "aucun support" if side == "long" else "aucune résistance"
        edge = z["high"] if side == "long" else z["low"]            # bord de la zone du cote du prix
        dist = (p - edge) / a if side == "long" else (edge - p) / a
        _ag = z.get("age_h")
        zt = (f"{'support' if side == 'long' else 'résistance'} {v.get('zone_tf', '')} {z['low']:.6g}–{z['high']:.6g} ({z.get('touches', '?')} contacts"
              + (f", dernier il y a {_ag / 24:.1f} j" if _ag is not None and _ag >= 36 else (f", dernier il y a {_ag} h" if _ag is not None else "")) + ")")
        if dist < 0:
            return None, f"prix dans {zt}" if z["low"] <= p <= z["high"] else f"prix au-delà de {zt}"
        if dist < c["ZONEORD_MIN_DIST_ATR"]:
            return None, f"prix trop près de {zt} ({dist:.2f} ATR Daily, minimum {c['ZONEORD_MIN_DIST_ATR']:g})"
        if dist > c["ZONEORD_MAX_DIST_ATR"]:
            return None, f"{zt} trop loin ({dist:.1f} ATR Daily, maximum {c['ZONEORD_MAX_DIST_ATR']:g})"
        far = z["low"] - c["ZONEORD_SL_BUFFER_ATR"] * a if side == "long" else z["high"] + c["ZONEORD_SL_BUFFER_ATR"] * a
        sl_dist = abs(edge - far)
        if c.get("ZONEORD_SL_MAX_ATR", 0) > 0:
            sl_dist = min(sl_dist, c["ZONEORD_SL_MAX_ATR"] * a)      # v4.523 : le risque dépend de la volatilité, pas de la largeur de la zone
        sl = sl_dist / edge * 100
        if sl > c["ZONEORD_SL_MAX_PCT"]:
            return None, f"stop trop large ({sl:.1f} %, maximum {c['ZONEORD_SL_MAX_PCT']:g} %) pour {zt}, ATR Daily {a / edge * 100:.1f} % du prix"
        buf = c["ZONEORD_TP_BUFFER_PCT"] / 100.0
        kind_ = "zone"
        if opp is not None:
            tpx = opp["low"] * (1 - buf) if side == "long" else opp["high"] * (1 + buf)
            tp = abs(tpx - edge) / edge * 100
        else:
            tp = 2 * sl
            kind_ = "2xstop"
        if (side == "long" and opp is not None and opp["low"] <= edge) or (side == "short" and opp is not None and opp["high"] >= edge):
            tp = 2 * sl
            kind_ = "2xstop"
        if tp < c["ZONEORD_MIN_RR"] * sl:
            return None, f"gain visé trop faible ({tp:.2f} % pour un stop de {sl:.2f} %, {zt})"
        tp_raw_ = tp
        tp = min(tp, c["ZONEORD_MAX_RR"] * sl)          # objectif plafonne : la zone opposee peut etre tres loin ; ensuite le suiveur laisse courir
        return {"edge": edge, "sl_pct": round(max(sl, 0.2), 3), "tp_pct": round(tp, 3), "zone": [z["low"], z["high"]], "dist_atr": round(dist, 2),
                "geo": ZoneOrders._geo(side, edge, max(sl, 0.2), tp_raw_, tp, kind_, (z["high"] - z["low"]) / edge * 100)}, None

    def trend_aligned(self, t, side):
        """v4.613 : vrai si H1, H4 et Daily sont toutes dans le sens de l'ordre (derniere cloture du bon cote de sa moyenne exponentielle : 20 en H1 et H4, 5 en Daily).
        Meme regle en Paper et en Live (miroir pour les longs). Toute erreur ou historique insuffisant -> False (comportement normal)."""
        try:
            want = 1 if side == "long" else -1
            for tf, n, span in (("1h", 60, 20), ("4h", 60, 20), ("1d", 30, 5)):
                cs = self.bot._mtf_candles(t, tf, n, cache_only=True) or []
                cl = [float(x["c"]) for x in cs]
                if len(cl) < max(span + 5, 12):
                    return False
                ema, al = cl[0], 2.0 / (span + 1.0)
                for x in cl[1:]:
                    ema = al * x + (1 - al) * ema
                if (1 if cl[-1] > ema else (-1 if cl[-1] < ema else 0)) != want:
                    return False
            return True
        except Exception:
            return False

    def daily_structure_ok(self, t, side):
        """v4.658 : vrai si la STRUCTURE du Daily est dans le sens du trade (long : sommets ET creux plus hauts ; short : plus bas), meme lecture que la fiche actif
        (ZigZag sur bougies Daily cloturees). Toute erreur ou historique insuffisant -> False (le mode tendance n est pas active : comportement normal)."""
        try:
            cs = self.bot._mtf_candles(t, "1d", 120, cache_only=True) or []
            zz = mtf.zigzag_features(cs[-150:])
            if not zz:
                return False
            return (zz.get("hs"), zz.get("ls")) == (("hh", "hl") if side == "long" else ("lh", "ll"))
        except Exception:
            return False

    def btc_against(self, side):
        """v4.612 : raison de refuser un ordre contre la tendance H1 de BTC (dernier cloture H1 de BTC du mauvais cote de sa moyenne exponentielle 20 H1), ou None. Meme regle en Paper et en Live."""
        try:
            if not int(float(self.c("ZONEORD_BTC_ON") or 0)):
                return None
            cache = getattr(self, "_btc_h1", None)
            if cache is None or time.time() - cache[0] > 60:
                cs = self.bot._mtf_candles("BTC", "1h", 60, cache_only=True) or []
                cl = [float(x["c"]) for x in cs]
                if len(cl) < 30:
                    return None
                ema, al = cl[0], 2.0 / 21.0
                for x in cl[1:]:
                    ema = al * x + (1 - al) * ema
                cache = self._btc_h1 = (time.time(), 1 if cl[-1] > ema else (-1 if cl[-1] < ema else 0))
            pos = cache[1]
            if (side == "long" and pos < 0) or (side == "short" and pos > 0):
                return "contre la tendance H1 de BTC (" + ("sous" if pos < 0 else "au-dessus de") + " sa moyenne 20 H1)"
        except Exception:
            return None
        return None

    def btc_trade_against(self, ticker, side, mode="paper"):
        """v4.643 : raison de refus si un trade Auto zone BTC est DEJA ouvert dans le sens contraire (ex. TAO long alors que BTC est short). L or (PAXG) est exempte : pas de correlation avec BTC. Paper seulement."""
        try:
            t = str(ticker).upper()
            if t in ("BTC", "PAXG") or mode == "live" or not int(float(self.bot.cfg.get("ZONEORD_BTC_TRADE_BLOCK", 1) or 0)):
                return None
            for i in list(self.manual.items.values()):
                if i.get("ticker") == "BTC" and i.get("zone_order") and i.get("mode") != "live" and i.get("status") in ("open", "opening") and i.get("direction") != side:
                    return f"contraire au trade BTC Auto zone déjà ouvert (BTC {i.get('direction')})"
        except Exception:
            return None
        return None

    def contradiction(self, item, v):
        bw = self.btc_against(item.get("direction")) or self.btc_trade_against(item.get("ticker"), item.get("direction"), item.get("mode") or "paper")      # v4.612 : ordre annule si BTC passe contre lui (v4.643 : ou si un trade BTC ouvert est contraire ; l or exempte)
        if str(item.get("ticker")).upper() == "PAXG":
            bw = None
        if bw:
            return bw
        """Pur : raison d'annuler un ordre programme (zone cassee, tendance retournee, zone disparue), ou None."""
        zo = item.get("zone_order") or {}
        if zo.get("recent"):
            return self.contradiction_recent(item, v)
        lo, hi = zo.get("zone", (None, None))
        if lo is None or v is None or v.get("recent"):
            return None
        a, p = v["atr"], v["price"]
        brk = float(self.c("ZONEORD_BREAK_ATR")) * a
        long_ = item["direction"] == "long"
        if long_ and p < lo - brk:
            return "support cassé"
        if not long_ and p > hi + brk:
            return "résistance cassée"
        edge = hi if long_ else lo
        dist = (p - edge) / a if long_ else (edge - p) / a
        if dist > 1.5 * float(self.c("ZONEORD_MAX_DIST_ATR")):
            return f"le prix s'est trop éloigné de la zone ({dist:.1f} ATR Daily) : le retour n'est plus attendu"
        if (long_ and v["trend"] == "baissiere") or (not long_ and v["trend"] == "haussiere"):
            return "la tendance Daily est devenue contraire"
        z = v["sup"] if long_ else v["res"]
        if z is None or abs((z["high"] if long_ else z["low"]) - (hi if long_ else lo)) > 0.75 * a:
            if not any(abs((q["high"] if long_ else q["low"]) - (hi if long_ else lo)) <= 0.75 * a for q in v["zones"]):
                return "la zone n'existe plus (zones recalculées)"
        return None

    def _coexist(self, ticker, mode="paper"):
        """v4.641 : actifs ou l Auto zone (PAPER seulement) s ouvre meme si un autre mode (Top-Down, manuel...) a deja une position : pour evaluer l actif.
        Un seul trade Auto zone a la fois par actif reste la regle. Jamais en live."""
        try:
            if mode != "paper":
                return False
            lst = {x.strip().upper() for x in str(self.bot.cfg.get("ZONEORD_COEXIST_ASSETS", "PAXG") or "").split(",") if x.strip()}
            return str(ticker).upper() in lst
        except Exception:
            return False

    def _busy_for(self, ticker):
        """v4.641 : actif occupe ? Pour les actifs en coexistence, seuls les trades Auto zone comptent."""
        if not self._coexist(ticker):
            return self.manual.ticker_busy(ticker)
        try:
            return any(i.get("ticker") == ticker and i.get("zone_order") and i.get("mode") != "live" and i.get("status") in ("opening", "open", "closing")
                       for i in list(self.manual.items.values()))
        except Exception:
            return True

    def _other_position(self, item):
        """Vrai si une AUTRE position (ouverte ou en cours d'ouverture) existe sur le meme actif : un ordre sur zone n'en ouvre pas une seconde, surtout pas en sens inverse."""
        try:
            co = self._coexist(item.get("ticker"), item.get("mode") or "paper")      # v4.641 : actif en coexistence : seules les positions Auto zone comptent
            return any(i is not item and i.get("ticker") == item.get("ticker") and i.get("status") in ("open", "opening") and i.get("mode") == item.get("mode")
                       and (not co or i.get("zone_order")) for i in list(self.manual.items.values()))
        except Exception:
            return False

    def _m15_counter(self, item):
        """v4.587 : raison de refus si la tendance M15 (cloture > EMA20 > EMA50 haussiere, inverse baissiere ; cache de bougies seul) est CONTRE le sens de l ordre : vente en M15 haussier, achat en M15 baissier. Sinon None (neutre, ou lecture impossible : pas de blocage)."""
        try:
            c15 = self.bot._mtf_candles(item["ticker"], "15m", 60, cache_only=True)
            if not c15 or len(c15) < 50:
                return None
            cl = [x["c"] for x in c15]
            e20, e50 = mtf.ema(cl, 20), mtf.ema(cl, 50)
            if not e20 or not e50:
                return None
            m15 = "haussiere" if (cl[-1] > e20 > e50) else ("baissiere" if (cl[-1] < e20 < e50) else "neutre")
            long_ = item.get("direction") == "long"
            if m15 == "haussiere" and not long_:
                return "contre la tendance M15 (vente alors que le M15 est haussier)"
            if m15 == "baissiere" and long_:
                return "contre la tendance M15 (achat alors que le M15 est baissier)"
        except Exception:
            return None
        return None

    def _ctx_fire(self, ticker):
        """v4.602 (MESURE SEULE, cache de bougies uniquement, aucune requete reseau) : qualite de tendance au declenchement d un ordre sur zone,
        memes cles que le trade Scalp (`tq`) : efficacite BTC 1 h / 4 h, de l actif, ecart a la moyenne 1 h, panier, pente H1 36 h et lignes inclinees."""
        import scalp_crypto
        out = {}
        try:
            b = [float(x["c"]) for x in (self.bot._mtf_candles("BTC", "5m", 60, cache_only=True) or [])]
            if len(b) >= 49:
                out["er_btc_1h"] = round(scalp_crypto._eff_ratio(b[-13:]), 3)
                out["er_btc_4h"] = round(scalp_crypto._eff_ratio(b[-49:]), 3)
        except Exception:
            pass
        try:
            a = [float(x["c"]) for x in (self.bot._mtf_candles(ticker, "5m", 60, cache_only=True) or [])]
            if len(a) >= 13:
                out["er_actif_1h"] = round(scalp_crypto._eff_ratio(a[-13:]), 3)
                m = sum(a[-12:]) / 12
                out["ecart_moy_1h_pct"] = round((a[-1] - m) / m * 100, 3)
        except Exception:
            pass
        try:
            c1 = self.bot._mtf_candles(ticker, "1h", 60, cache_only=True) or []
            if len(c1) >= 40:
                out.update({k: v for k, v in mtf.slope_features(c1[:-1] if len(c1) > 1 else c1).items() if v is not None})
        except Exception:
            pass
        try:      # v4.604 : tendance H1 sur 6 / 12 / 24 h et deplacement des 30 dernieres minutes (mesure seule, cache uniquement)
            out.update(mtf.horizon_features(self.bot._mtf_candles(ticker, "1h", 60, cache_only=True), self.bot._mtf_candles(ticker, "5m", 60, cache_only=True)))
        except Exception:
            pass
        try:
            reg = getattr(self.manual.scalp, "regime", None) or {}
            for k in ("basket_er_2h", "basket_er_4h", "basket_2h"):
                if reg.get(k) is not None:
                    out[k] = reg[k]
        except Exception:
            pass
        return out or None

    def still_valid(self, item):
        """Appele par le moteur manuel au declenchement : (True, '') ou (False, raison)."""
        try:
            if self._other_position(item):
                return False, "une position est déjà ouverte sur cet actif (un seul sens à la fois)"
            v = self.view(item["ticker"], cache_only=True, recent=bool((item.get("zone_order") or {}).get("recent")))       # cache seul : appele depuis le fil des prix, aucune requete reseau ici
            r = self.contradiction(item, v)
            if r is None and v is not None and int(float(self.c("ZONEORD_M15_COUNTER_BLOCK") or 0)):
                r = self._m15_counter(item)      # v4.587 : pas d entree contre la tendance M15 (comme le Scalp)
            if r is None and v is not None:
                (item.get("zone_order") or {})["h4_fire"] = self.h4_info(item["ticker"], v["price"], cache_only=True)      # v4.520 : observation
                (item.get("zone_order") or {})["flow_fire"] = self.flow_info(item["ticker"])        # v4.537 : observation (flux 10 min), jamais bloquant
                try:      # v4.581 : Ichimoku M5 / M15 / H1 au declenchement (MESURE SEULE, cache de bougies uniquement)
                    (item.get("zone_order") or {})["ich_fire"] = mtf.ichimoku_obs(lambda t_, tf_, n_: self.bot._mtf_candles(t_, tf_, n_, cache_only=True), item["ticker"], v.get("price"))
                except Exception:
                    pass
                try:      # v4.582 : zones de liquidite M5 / M15 au declenchement (MESURE SEULE, cache de bougies uniquement)
                    (item.get("zone_order") or {})["liq_fire"] = mtf.liquidity_obs(lambda t_, tf_, n_: self.bot._mtf_candles(t_, tf_, n_, cache_only=True), item["ticker"], v.get("price"))
                except Exception:
                    pass
                try:      # v4.597 : ZigZag M5 / M15 / H1 au declenchement (MESURE SEULE, pivots confirmes, cache de bougies uniquement)
                    (item.get("zone_order") or {})["zz_fire"] = mtf.zigzag_obs(lambda t_, tf_, n_: self.bot._mtf_candles(t_, tf_, n_, cache_only=True), item["ticker"], v.get("price"))
                    (item.get("zone_order") or {})["zza_fire"] = mtf.zigzag_align((item.get("zone_order") or {}).get("zz_fire"), item.get("direction"), "rebond")      # aide a la decision (aucun blocage)
                except Exception:
                    pass
                try:      # v4.602 : contexte d entree (tendance H1, panier, flux 5/15/30 min, positions Auto zone deja ouvertes dans le meme sens) : MESURE SEULE, jamais bloquant
                    if int(float(self.c("ZONEORD_JOURNAL_ON") or 0)):
                        zo_ = item.get("zone_order") or {}
                        zo_["tq_fire"] = self._ctx_fire(item["ticker"])
                        if micro_ctx is not None:      # v4.635 : microstructure au declenchement (cache de bougies, une requete carnet) : MESURE SEULE
                            zo_["mi_fire"] = micro_ctx.build(self.bot, item["ticker"], price=v.get("price"), with_l2=True, cache_only=True)
                        zo_["flx_fire"] = self.manual.scalp._flux_before(item["ticker"], int(time.time() * 1000))
                        zo_["raf_fire"] = self.manual.scalp._rafale_obs(item["ticker"], item.get("direction"), item.get("mode"), zone_only=True)
                except Exception:
                    pass
                try:      # v4.540 : positions de sens contraire ouvertes sur d autres actifs (observation, jamais bloquant)
                    (item.get("zone_order") or {})["contra_fire"] = self.manual.scalp.contra_open(item["ticker"], item["direction"], item.get("mode"), cache_only=True)
                except Exception:
                    pass
            return (r is None), (r or "")
        except Exception:
            return True, ""

    # ── cycle ──
    def on_cycle(self):
        if not int(self.c("ZONEORD_ON")) or self._busy or time.time() - self._last < 60:
            return
        self._last, self._busy = time.time(), True
        threading.Thread(target=self._run, daemon=True).start()

    def _upgrade_open(self):
        """v4.530 : applique le verrou progressif et la duree maximale aux positions sur zone DEJA OUVERTES (ouvertes avant cette version)."""
        c = {k: float(self.c(k)) for k in ("ZONEORD_LOCK_ON", "ZONEORD_LOCK_ARM_FRAC", "ZONEORD_LOCK_FRACTION", "ZONEORD_HOLD_H")}
        for it in list(self.manual.items.values()):
            if not it.get("zone_order") or it.get("status") != "open" or it.get("zo_v530"):
                continue
            with self.manual.lock:
                if it.get("status") != "open" or it.get("zo_v530"):
                    continue
                lp = self.lock_params(it.get("tp_pct"), c)
                if lp and not it.get("lock_arm_pct"):
                    it["lock_arm_pct"], it["lock_fraction"] = lp["lock_arm_pct"], lp["lock_fraction"]
                if c["ZONEORD_HOLD_H"] > 0 and not it.get("max_hold_h"):
                    it["max_hold_h"] = c["ZONEORD_HOLD_H"]
                it["zo_v530"] = True
                self.manual._save(it)
                self.manual._log(f"#{it['id']} {it['ticker']} : ordre sur zone déjà ouvert — verrou progressif (dès +{it.get('lock_arm_pct')} %, garantit {int((it.get('lock_fraction') or 0) * 100)} % du pic) et durée maximale {it.get('max_hold_h')} h appliqués", "signal")

    def _run(self):
        try:
            self._upgrade_open()
            self._cancel_pass()
            self._create_pass()
        except Exception as e:
            self.diag["_erreur"] = (time.time(), f"{type(e).__name__}: {e}")
        finally:
            self._busy = False

    def _mine(self):
        return [i for i in list(self.manual.items.values()) if i.get("zone_order") and i.get("status") == "scheduled"]

    def summary(self):
        """Bilan des ordres sur zone (paper / live separes) : programmes, declenches, annules, expires, net des trades clos."""
        import db
        out = {"paper": {"scheduled": 0, "open": 0, "closed": 0, "cancelled": 0, "expired": 0, "wins": 0, "net_usd": 0.0},
               "live": {"scheduled": 0, "open": 0, "closed": 0, "cancelled": 0, "expired": 0, "wins": 0, "net_usd": 0.0}}
        for i in list(self.manual.items.values()):
            if i.get("zone_order") and i.get("status") in ("scheduled", "open"):
                out["live" if i.get("mode") == "live" else "paper"][i["status"]] += 1
        for r in db.manual_history(400):
            d = r["data"]
            if not d.get("zone_order"):
                continue
            o = out["live" if d.get("mode") == "live" else "paper"]
            st = r.get("status")
            if st == "closed" and d.get("entry_price"):
                o["closed"] += 1
                pnl = float(d.get("pnl") or 0)
                o["net_usd"] = round(o["net_usd"] + pnl, 2)
                o["wins"] += 1 if pnl > 0 else 0
            elif st in ("cancelled", "expired"):
                o[st] += 1
        out["h4"] = self._h4_breakdown()
        try:      # v4.538 : que se passe-t-il apres un STOP LOSS d ordre sur zone (observation)
            import scalp_crypto
            its = [("Auto zone", r["data"]) for r in db.manual_history(400) if r["data"].get("zone_order") and r.get("status") == "closed"]
            out["stops"] = scalp_crypto.post_stop_summary(its).get("Auto zone")
        except Exception:
            out["stops"] = None
        return out

    def _h4_breakdown(self):
        """Observation (v4.520) : trades clos (paper + live) par tendance H4 au declenchement, et selon que le prix etait deja du bon cote de la moyenne 20 H4."""
        import db
        grp = {}
        for r in db.manual_history(400):
            d = r["data"]
            zo = d.get("zone_order")
            if not zo or r.get("status") != "closed" or not d.get("entry_price"):
                continue
            h = zo.get("h4_fire") or zo.get("h4_create")
            if not h:
                continue
            sgn = 1 if d.get("direction") == "long" else -1
            vs = h.get("vs_ema20_pct")
            keys = ["H4 " + str(h.get("trend"))]
            if vs is not None:
                keys.append("H4 : prix du bon côté de la moyenne 20" if sgn * vs > 0 else "H4 : prix encore du mauvais côté de la moyenne 20")
            pnl = float(d.get("pnl") or 0)
            for k in keys:
                g = grp.setdefault(k, {"label": k, "n": 0, "wins": 0, "net_usd": 0.0})
                g["n"] += 1
                g["wins"] += 1 if pnl > 0 else 0
                g["net_usd"] = round(g["net_usd"] + pnl, 2)
        return sorted(grp.values(), key=lambda g: g["label"])


    def _cancel_pass(self):
        for it in self._mine():
            if int(self.c("ZONEORD_RECENT_ON")) and not (it.get("zone_order") or {}).get("recent"):
                with self.manual.lock:      # v4.526 : ordre de l'ancien mode (zones longues) remplace par la lecture de la fenetre recente
                    if it.get("status") == "scheduled":
                        self.manual._finish_order(it, "cancelled", "ordre sur zone annulé : remplacé par la lecture de la fenêtre récente (v4.526)")
                continue
            if self._other_position(it):      # v4.528 : l'autre côté s'est déclenché (ou une position existe) : cet ordre n'a plus de raison d'être
                with self.manual.lock:
                    if it.get("status") == "scheduled":
                        self.manual._finish_order(it, "cancelled", "ordre sur zone annulé : une position est déjà ouverte sur cet actif (un seul sens à la fois)")
                continue
            try:
                r = self.contradiction(it, self.view(it["ticker"], recent=bool((it.get("zone_order") or {}).get("recent"))))
            except Exception:
                r = None
            if r:
                with self.manual.lock:
                    if it.get("status") == "scheduled":
                        self.manual._finish_order(it, "cancelled", f"ordre sur zone annulé : {r}")

    @staticmethod
    def _miss_cat(msg):
        """v4.629 : classe le message de refus d'une entree en categorie courte (mesure seule)."""
        m = str(msg or "").lower()
        if m.startswith("ordre programmé à"):
            return "cree"
        for key, cat in (("déjà programmé", "ordre_deja_programme"), ("position déjà ouverte", "actif_deja_pris"), ("btc", "btc_contre"),
                         ("trop loin", "zone_trop_loin"), ("éloigné", "zone_trop_loin"), ("tendance", "tendance_contraire_zone"),
                         ("refusé par le moteur", "refus_moteur"), ("maximal", "plafond_ordres")):
            if key in m:
                return cat
        return "pas_de_zone"

    def _miss_note(self, t, side, msg, price):
        """v4.629 : MESURE SEULE : agrege par heure (heure locale UTC-4) pourquoi une entree n'a pas eu lieu. Ne bloque rien, jamais d'exception vers l'appelant."""
        try:
            now = time.time()
            hour_ms = int(now // 3600 * 3600 * 1000)
            aligned = 1 if self.trend_aligned(t, side) else 0
            same = sum(1 for i in list(self.manual.items.values()) if i.get("zone_order") and i.get("direction") == side and i.get("status") in ("opening", "open", "closing"))
            k = (hour_ms, t, side, self._miss_cat(msg))
            acc = self._miss.setdefault(k, {"n": 0, "na": 0, "same": 0, "pf": price, "pl": price, "hi": price, "lo": price})
            acc["n"] += 1
            acc["na"] += aligned
            acc["same"] = max(acc["same"], same)
            if price:
                acc["pl"] = price
                acc["hi"] = max(acc["hi"] or price, price)
                acc["lo"] = min(acc["lo"] or price, price)
                if not acc["pf"]:
                    acc["pf"] = price
            if now - self._miss_flush_ts > 300:
                self._miss_flush()
        except Exception:
            pass

    def _miss_flush(self):
        try:
            self._miss_flush_ts = time.time()
            rows = [(k[0], k[1], k[2], k[3], a["n"], a["na"], a["same"], a["pf"], a["pl"], a["hi"], a["lo"]) for k, a in self._miss.items()]
            self._miss = {}
            import db
            db.zoneord_miss_flush(rows)
        except Exception:
            pass

    def _create_pass(self):
        c = {k: float(self.c(k)) for k in DEFAULTS if k not in ("ZONEORD_ON", "ZONEORD_LIVE", "ZONEORD_SYMBOLS")}
        _pen = ({x.strip().upper() for x in str(self.bot.cfg.get("SELECTION_PENALTY_ASSETS", "SOL,LINK,TAO") or "").split(",") if x.strip()}
                if int(float(self.bot.cfg.get("SELECTION_PENALTY_ON", 1) or 0)) else set())      # v4.640 : actifs alourdis
        try:
            _rr_extra = float(self.bot.cfg.get("ZONEORD_PENALTY_RR_EXTRA", 0.5) or 0)
        except Exception:
            _rr_extra = 0.0
        for t in sorted(list(self.c("ZONEORD_SYMBOLS")), key=lambda x: str(x).upper() in _pen):      # v4.640 : les actifs alourdis passent en dernier (places d ordres limitees)
            if len(self._mine()) >= int(c["ZONEORD_MAX_ORDERS"]):
                self.diag[t] = (time.time(), "nombre maximal d'ordres sur zone atteint")
                for _sd in ("long", "short"):
                    self._miss_note(t, _sd, "maximal", None)      # v4.629 : mesure seule
                continue
            self.why = ""
            cc = dict(c)
            if str(t).upper() in _pen and _rr_extra > 0:      # v4.640 : actif alourdi : gain / risque minimal releve
                cc["ZONEORD_MIN_RR"] = float(c["ZONEORD_MIN_RR"]) + _rr_extra
            v = self.view(t)
            if v is None:
                self.diag[t] = (time.time(), self.why or "prix indisponible")
                continue
            msgs = []
            for side in ("long", "short"):
                if any(i["ticker"] == t and i["direction"] == side for i in self._mine()):
                    msgs.append(f"{side} : ordre déjà programmé")
                    self._miss_note(t, side, "déjà programmé", (v or {}).get("price"))      # v4.629 : mesure seule
                    continue
                bw = None if str(t).upper() == "PAXG" else (self.btc_against(side) or self.btc_trade_against(t, side))      # v4.612 ; v4.643 : trade BTC ouvert contraire ; l or (PAXG) exempte du filtre BTC
                if bw:
                    msgs.append(f"{side} : {bw}")
                    self._miss_note(t, side, "btc", (v or {}).get("price"))      # v4.629 : mesure seule
                    k_ = (t, side)
                    last_ = getattr(self, "_btc_log", {}).get(k_, 0)
                    if time.time() - last_ > 1800:
                        self._btc_log = {**getattr(self, "_btc_log", {}), k_: time.time()}
                        self.manual._log(f"ordre sur zone {t} {side} refusé : {bw}", "info")
                    continue
                pl, why = (self.plan_recent(side, v, cc) if v.get("recent") else self.plan(side, v, cc))
                if pl is None:
                    msgs.append(f"{side} : {why}")
                    self._miss_note(t, side, why, (v or {}).get("price"))      # v4.629 : mesure seule
                    continue
                if self._busy_for(t):
                    msgs.append(f"{side} : position déjà ouverte")
                    self._miss_note(t, side, "position déjà ouverte", (v or {}).get("price"))      # v4.629 : mesure seule
                    continue
                _sres = self._submit(t, side, v, pl, c)
                msgs.append(f"{side} : " + _sres)
                self._miss_note(t, side, _sres, (v or {}).get("price"))      # v4.629 : mesure seule
            if v.get("recent"):
                msgs.insert(0, f"fenêtre {v['hours']:g} h : {v['win_lo']:.6g}–{v['win_hi']:.6g}, prix {v['price']:.6g}, élan 1 h {v['mom_pct']:+d} % de la fenêtre, tendance {v.get('trend_tf', 'Daily')} {v['trend']}{(' (Daily ' + str(v.get('trend_d')) + ')') if v.get('trend_tf') == 'H1' and v.get('trend_d') != v['trend'] else ''}")
            self.diag[t] = (time.time(), " · ".join(msgs))

    @staticmethod
    def lock_params(tp_pct, c):
        """Pur : verrou progressif des ordres sur zone : des que le gain maximal atteint une part (ZONEORD_LOCK_ARM_FRAC) de la distance a l'objectif,
        le stop garantit ZONEORD_LOCK_FRACTION du gain maximal (il ne fait que monter / descendre)."""
        if not int(c.get("ZONEORD_LOCK_ON", 1)) or not tp_pct:
            return {}
        return {"lock_arm_pct": round(max(float(tp_pct) * float(c["ZONEORD_LOCK_ARM_FRAC"]), 0.1), 3), "lock_fraction": float(c["ZONEORD_LOCK_FRACTION"])}

    def _submit(self, t, side, v, pl, c):
        up = side == "long"
        tm = bool(int(c.get("ZONEORD_TREND_ON", 0))) and self.trend_aligned(t, side)      # v4.613 : cas exceptionnel, H1 + H4 + Daily alignees : le trade suit la tendance jusqu'au bout
        tm_refus_d1 = False
        if tm and int(float(c.get("ZONEORD_TREND_D1_STRUCT", 1))) and not self.daily_structure_ok(t, side):      # v4.658 : le mode tendance exige AUSSI un Daily favorable en structure (19-20/12 : 10 trades en mode tendance, 1 gagnant, -8,75 $, Daily jamais haussier en structure)
            tm, tm_refus_d1 = False, True
        if tm:
            pl = {**pl, "sl_pct": max(float(pl["sl_pct"]), float(c["ZONEORD_TREND_SL_PCT"])), "tp_pct": float(c["ZONEORD_TREND_TP_PCT"])}
        trail = max(float(c["ZONEORD_TRAIL_PCT"]), 0.25 * pl["sl_pct"]) if not pl.get("recent") else max(0.5 * pl["sl_pct"], 0.15)
        params = {"strategy": "libre", "ticker": t, "direction": side, "market": "perp", "mode": ("live" if int(self.c("ZONEORD_LIVE")) else "paper"), "confirm_live": bool(int(self.c("ZONEORD_LIVE"))), "execution": "bounce_up" if up else "bounce_down",
                  "trigger_price": pl["edge"], "confirm_pct": c["ZONEORD_CONFIRM_PCT"], "leverage": int(c["ZONEORD_LEVERAGE"]), "notional_usd": c["ZONEORD_NOTIONAL_USD"],
                  "sl_pct": pl["sl_pct"], "tp_pct": pl["tp_pct"], "tp_run": True, "tp_run_lock_pct": 0.0, "tp_run_trail_pct": round(trail, 3),
                  "expiry_hours": (c["ZONEORD_REC_EXPIRY_H"] if pl.get("recent") else c["ZONEORD_EXPIRY_H"]), "require_valid": False, "no_ttp": True, **(self.lock_params(pl["tp_pct"], c) if not tm else {"lock_arm_pct": float(c["ZONEORD_TREND_LOCK_ARM"]), "lock_fraction": float(c["ZONEORD_TREND_LOCK_FRAC"])})}
        fl0 = self.flow_info(t, subscribe=True)      # v4.537 : avant le verrou (l'abonnement a la volee peut toucher le reseau)
        mi0 = None
        try:      # v4.635 : microstructure a la creation (CVD, carnet, deplacement, FVG, sessions, macro) : MESURE SEULE, avant le verrou car une requete reseau (carnet)
            if micro_ctx is not None and int(float(self.c("ZONEORD_JOURNAL_ON") or 0)):
                mi0 = micro_ctx.build(self.bot, t, with_l2=True)
        except Exception:
            mi0 = None
        try:
            with self.manual.lock:
                res = self.manual.submit(params)
                it = self.manual.items.get(res.get("id")) if isinstance(res, dict) else None
                if it is not None:
                    it["zone_order"] = {"mi_create": mi0, "zone": pl["zone"], "trend": v["trend"], "created": time.time(), "dist_atr": pl["dist_atr"], "recent": bool(pl.get("recent")), "obs": pl.get("obs"), "geo": pl.get("geo"), "sl_final": pl["sl_pct"], "tp_final": pl["tp_pct"], "h4_create": self.h4_info(t, v["price"], cache_only=False), "flow_create": fl0}
                    if pl.get("recent"):
                        it["reasons"] = [f"🎯 Ordre sur {'base' if up else 'sommet'} récent (programmé par le bot) : {pl['txt']} ; fenêtre {v['hours']:g} h en bougies 15 min, tendance {v.get('trend_tf', 'Daily')} {v['trend']}. "
                                         f"Se déclenche sur {'un rebond' if up else 'un recul'} de {c['ZONEORD_CONFIRM_PCT']:g} % après retour au niveau ; annulé si le niveau est dépassé / cassé, si la tendance se retourne, "
                                         f"si le niveau disparaît de la fenêtre ou après {c['ZONEORD_REC_EXPIRY_H']:g} h."]
                    else:
                        it["reasons"] = [f"🎯 Ordre sur zone (programmé par le bot) : {'support' if up else 'résistance'} {v.get('zone_tf', 'Daily')} {pl['zone'][0]:.6g}–{pl['zone'][1]:.6g} quitté "
                                         f"(prix à {pl['dist_atr']} ATR Daily), tendance Daily {v['trend']}. Se déclenche sur "
                                         f"{'un rebond' if up else 'un recul'} de {c['ZONEORD_CONFIRM_PCT']:g} % après retour au niveau ; annulé si la zone casse, si la tendance se retourne ou après {c['ZONEORD_EXPIRY_H']:g} h."]
                    if float(c.get("ZONEORD_HOLD_H", 0)) > 0:
                        it["max_hold_h"] = float(c["ZONEORD_HOLD_H"])
                    if tm_refus_d1:
                        it["tm_d1_refus"] = True        # mesure : l ordre aurait ete en mode tendance sans l exigence du Daily en structure
                        it["reasons"] = list(it.get("reasons") or []) + ["📐 Mode tendance non activé : le Daily n'est pas favorable en structure (sommets et creux), l'ordre suit les réglages normaux."]
                    if tm:
                        it["trend_mode"] = True
                        it["max_hold_h"] = float(c["ZONEORD_TREND_HOLD_H"])
                        it["reasons"] = list(it.get("reasons") or []) + [f"📐 Mode tendance (v4.613) : H1, H4 et Daily alignées dans le sens du trade : stop large {pl['sl_pct']:g} %, verrou dès +{c['ZONEORD_TREND_LOCK_ARM']:g} % "
                                                                         f"(garantit {int(c['ZONEORD_TREND_LOCK_FRAC'] * 100)} % du pic), durée maximale {c['ZONEORD_TREND_HOLD_H']:g} h, sans sortie d'hésitation."]
                    it["zo_v530"] = True
                    self.manual._save(it)
            return f"ordre programmé à {pl['edge']:.6g} (stop {pl['sl_pct']} %, objectif {pl['tp_pct']} %)"
        except Exception as e:
            return f"refusé par le moteur manuel : {e}"
