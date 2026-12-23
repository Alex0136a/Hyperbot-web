"""v4.667 — « Cassure de zone » : module PAPER indépendant (jamais de live : le mode est codé en dur à « paper »).

Le bot surveille 24 h / 24 les actifs suivis et repère deux événements, sur des NIVEAUX de prix (jamais sur un nombre de bougies) :
  1. CASSURE : une accumulation (les 24 dernières bougies H1 cloturées tiennent dans une zone étroite) est quittée : le prix en direct dépasse le sommet (ou la base) de la zone
     de CASSURE_MARGE_PCT. Entrée au marché dans le sens de la cassure, au moment où le niveau est franchi (pas après N clôtures : une mèche de 5 % qui revient
     sur la 3e bougie ferait rater l'événement).
  2. REBOND sur le niveau cassé : après une cassure, le prix revient sur le niveau (sans perdre la zone) puis rebondit de CASSURE_REBOND_PCT depuis son point le plus bas (haut) : entrée dans le
     sens de la cassure. Mesuré en prix, pas en minutes.
Filtre Daily (règle de l'utilisateur, version « non contraire ») : le Daily peut être favorable OU neutre, jamais contraire (lecture de structure ZigZag de la fiche, avec cassure de structure).
Sortie : stop sous le niveau cassé (zone reperdue), objectif + suiveur + verrou du pic comme les ordres sur zone, durée maximale.
Totalement séparé des autres modes : réglages CASSURE_*, étiquette « 🧪 Cassure de zone », ces trades n'occupent pas l'actif pour les autres modes et ne dépendent pas de leurs filtres.
"""
import threading
import time

import mtf_analysis as mtf

DEFAULTS = {
    "CASSURE_ON": 1,
    "CASSURE_SYMBOLS": "BTC,ETH,SOL,HYPE,LINK,AAVE,SUI,TAO,XRP,BNB",
    "CASSURE_NOTIONAL_USD": 60.0,
    "CASSURE_LEVERAGE": 3,
    "CASSURE_MAX_OPEN": 3,
    "CASSURE_SCAN_SEC": 20,
    "CASSURE_COOLDOWN_H": 4.0,
    "CASSURE_HOLD_H": 24.0,
    "CASSURE_ZONE_BARS": 24,
    "CASSURE_ZONE_MAX_PCT": 3.5,
    "CASSURE_MARGE_PCT": 0.15,
    "CASSURE_MAX_EXT_ATR": 1.5,
    "CASSURE_SL_ATR": 0.5,
    "CASSURE_SL_MIN_PCT": 0.4,
    "CASSURE_SL_MAX_PCT": 3.0,
    "CASSURE_REBOND_ON": 1,
    "CASSURE_REBOND_PCT": 0.4,
    "CASSURE_ARMED_H": 12.0,
}
TAG = "Cassure de zone"
LOCK_ARM_FRAC, LOCK_FRACTION = 0.33, 0.5      # mêmes valeurs par défaut que les ordres sur zone (ZONEORD_LOCK_*)


# ───────── fonctions pures (testées sans réseau) ─────────
def detect_zone(cs, bars=24, max_pct=3.5):
    """Accumulation : les `bars` dernières bougies cloturées tiennent dans une zone de largeur <= max_pct % du prix. Retourne {lo, hi, width_pct} ou None."""
    if not cs or len(cs) < bars:
        return None
    w = cs[-bars:]
    hi, lo = max(float(c["h"]) for c in w), min(float(c["l"]) for c in w)
    mid = (hi + lo) / 2.0
    if mid <= 0 or hi <= lo:
        return None
    width = (hi - lo) / mid * 100
    if width > max_pct:
        return None
    return {"lo": lo, "hi": hi, "width_pct": width}


def daily_label(cs_d1, price=None):
    """Lecture du Daily, identique à la fiche actif : structure ZigZag (hh+hl haussière, lh+ll baissière, sinon neutre), avec cassure de structure (bos)."""
    try:
        zz = mtf.zigzag_features((cs_d1 or [])[-150:], price)
    except Exception:
        zz = None
    if not zz:
        return "inconnue"
    hs, ls = zz.get("hs"), zz.get("ls")
    st = "haussiere" if (hs == "hh" and ls == "hl") else ("baissiere" if (hs == "lh" and ls == "ll") else "neutre")
    bos = zz.get("bos") or 0
    if bos == 1 and st != "haussiere":
        st = "haussiere" if st == "neutre" else "neutre"
    elif bos == -1 and st != "baissiere":
        st = "baissiere" if st == "neutre" else "neutre"
    return st


def daily_ok(label, side):
    """Daily favorable ou neutre accepté ; contraire ou inconnu refusé."""
    if label in ("inconnue", None):
        return False
    return label != ("baissiere" if side == "long" else "haussiere")


def breakout_side(px, zone, marge_pct):
    """'long' si le prix en direct dépasse le sommet de la zone de la marge, 'short' sous la base, sinon None."""
    if px > zone["hi"] * (1 + marge_pct / 100.0):
        return "long"
    if px < zone["lo"] * (1 - marge_pct / 100.0):
        return "short"
    return None


def stop_pct_for(side, px, level, atr, sl_atr, sl_min, sl_max):
    """Stop = niveau cassé reperdu, moins/plus sl_atr x ATR H1. Retourne (sl_pct, None) ou (None, raison)."""
    stop = level - sl_atr * atr if side == "long" else level + sl_atr * atr
    d = (px - stop) / px * 100 if side == "long" else (stop - px) / px * 100
    if d <= 0:
        return None, "prix déjà au-delà du stop"
    if d > sl_max:
        return None, f"stop sous le niveau à {d:.2f} % (> {sl_max:g} %) : trop loin"
    return round(max(d, sl_min), 3), None


def rebound_ready(side, px, level, pull_ext, atr, rebond_pct):
    """Rebond sur le niveau cassé : le prix est revenu près du niveau (pull_ext = point extrême du repli) sans perdre la zone, puis repart de rebond_pct depuis cet extrême."""
    if side == "long":
        if not (level - 0.5 * atr <= pull_ext <= level + 0.25 * atr):
            return False
        return (px - pull_ext) / pull_ext * 100 >= rebond_pct and px > level
    if not (level - 0.25 * atr <= pull_ext <= level + 0.5 * atr):
        return False
    return (pull_ext - px) / pull_ext * 100 >= rebond_pct and px < level


class CassureZone:
    def __init__(self, bot, manual):
        self.bot = bot
        self.manual = manual
        self._thread = None
        self._cd = {}                 # (ticker, side) -> ts de la dernière ouverture
        self.zones = {}               # ticker -> zone armée {lo, hi, width_pct, ts_ok, used_long, used_short, cassure: {sens, ts, ext, pull}}
        self.etat = {"scan_ts": None, "scan_n": 0, "actifs": {}, "derniere_erreur": None, "ouverts": 0, "ouvertures": 0, "ouvertures_cassure": 0, "ouvertures_rebond": 0}

    def c(self, k):
        v = self.bot.cfg.get(k)
        return DEFAULTS[k] if v is None else v

    def symbols(self):
        return [x.strip().upper() for x in str(self.c("CASSURE_SYMBOLS") or "").split(",") if x.strip()]

    def on_cycle(self):
        try:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True, name="cassure-zone")
                self._thread.start()
        except Exception as e:
            self.etat["derniere_erreur"] = f"démarrage : {e}"

    def _loop(self):
        time.sleep(60)
        while True:
            try:
                if int(float(self.c("CASSURE_ON"))):
                    self.scan()
            except Exception as e:
                self.etat["derniere_erreur"] = f"{type(e).__name__}: {e}"
            time.sleep(max(10, float(self.c("CASSURE_SCAN_SEC"))))

    def items_test(self, statuses=("opening", "open", "closing")):
        return [i for i in list(self.manual.items.values()) if i.get("cassure") and i.get("status") in statuses]

    # ── un passage : une lecture par actif (bougies H1 en cache, prix en direct) ──
    def scan(self, now=None, candles_fn=None, price_fn=None):
        now = now or time.time()
        candles_fn = candles_fn or (lambda t, tf, n: self.bot._mtf_candles(t, tf, n))
        price_fn = price_fn or (lambda t: self.manual.price(t, "perp"))
        for t in self.symbols():
            try:
                self._actif(t, now, candles_fn, price_fn)
            except Exception as e:
                self.etat["actifs"][t] = {"statut": f"erreur : {type(e).__name__}: {e}"}
        self.etat["scan_ts"] = now
        self.etat["scan_n"] += 1
        self.etat["ouverts"] = len(self.items_test(("opening", "open")))

    def _actif(self, t, now, candles_fn, price_fn):
        info = {"statut": "pas de zone"}
        self.etat["actifs"][t] = info
        px = price_fn(t)
        cs = candles_fn(t, "1h", 60) or []
        if not px or len(cs) < int(self.c("CASSURE_ZONE_BARS")) + 14:
            info["statut"] = "données insuffisantes"
            return
        if now * 1000 - int(cs[-1]["t"]) > 2 * 3600 * 1000 + 120000:
            info["statut"] = "bougies H1 trop anciennes (non rafraîchies)"
            return
        px = float(px)
        atr = mtf.atr(cs[-30:]) or 0
        if atr <= 0:
            info["statut"] = "ATR H1 indisponible"
            return
        z = self._maj_zone(t, cs, px, now)
        if z is None:
            return
        info.update({"zone": [round(z["lo"], 6), round(z["hi"], 6)], "largeur_pct": round(z["width_pct"], 2), "prix": px})
        marge = float(self.c("CASSURE_MARGE_PCT"))
        sens = breakout_side(px, z, marge)
        if sens and not z.get("cassure"):
            lv0 = z["hi"] if sens == "long" else z["lo"]
            z["cassure"] = {"sens": sens, "ts": now, "pull": px}      # la cassure est datée dès qu'elle est vue (même si l'entrée est refusée)
            # vue trop tard (déjà étendue au-delà de CASSURE_MAX_EXT_ATR) : jamais d'entrée au marché sur cette cassure ; seul le rebond sur le niveau reste possible
            z["cassure"]["entree_cassure"] = abs(px - lv0) / atr > float(self.c("CASSURE_MAX_EXT_ATR"))
            z["cassure"]["trop_tard"] = z["cassure"]["entree_cassure"]
        zc = z.get("cassure")
        if not zc:
            info["statut"] = f"zone armée {z['lo']:.6g}–{z['hi']:.6g} : en attente de cassure"
            return
        s = zc["sens"]
        level = z["hi"] if s == "long" else z["lo"]
        # suivi du repli (point le plus bas / haut depuis la cassure) : prix + mèches des bougies H1 cloturées depuis
        after = [c for c in cs if int(c["t"]) / 1000.0 >= zc["ts"]]
        if s == "long":
            zc["pull"] = min([zc["pull"], px] + [float(c["l"]) for c in after])
        else:
            zc["pull"] = max([zc["pull"], px] + [float(c["h"]) for c in after])
        perdue = (px < level - 0.5 * atr) if s == "long" else (px > level + 0.5 * atr)
        if perdue or now - zc["ts"] > 24 * 3600:
            info["statut"] = f"cassure {s} abandonnée : niveau {level:.6g} reperdu ou trop ancien"
            self.zones.pop(t, None)
            return
        raison = self._garde(t, s, now)
        if raison:
            info["statut"] = f"cassure {s} : {raison}"
            return
        d1 = candles_fn(t, "1d", 120) or []
        lab = daily_label(d1, px)
        info["daily"] = lab
        if not daily_ok(lab, s):
            info["statut"] = f"cassure {s} : Daily {lab} (contraire ou inconnu) : pas d'entrée"
            return
        ext = abs(px - level) / atr
        msg = f"cassure {s} : en attente d'un rebond sur le niveau {level:.6g}"
        if zc.get("trop_tard"):
            msg = f"cassure {s} vue trop tard (déjà étendue de plus de {self.c('CASSURE_MAX_EXT_ATR'):g} ATR H1) : pas d'entrée au marché, seul un rebond sur le niveau {level:.6g} est possible"
        elif not zc.get("entree_cassure") and not z.get(f"used_{s}") and ext > float(self.c("CASSURE_MAX_EXT_ATR")):
            zc["trop_tard"] = True      # l'entrée a été retenue (Daily, places, délai) pendant que le prix s'éloignait : on ne court pas après
            msg = f"cassure {s} devenue trop étendue ({ext:.1f} ATR H1) pendant l'attente : seul un rebond sur le niveau reste possible"
        elif not zc.get("entree_cassure") and not z.get(f"used_{s}"):
            if self._ouvrir(t, s, px, level, atr, z, lab, "cassure", now, info):
                zc["entree_cassure"] = True
                z[f"used_{s}"] = True
            return
        if int(float(self.c("CASSURE_REBOND_ON"))) and not z.get("used_rebond"):
            if rebound_ready(s, px, level, zc["pull"], atr, float(self.c("CASSURE_REBOND_PCT"))):
                if self._ouvrir(t, s, px, level, atr, z, lab, "rebond", now, info):
                    z["used_rebond"] = True
                return
        info["statut"] = msg

    def _maj_zone(self, t, cs, px, now):
        bars = int(self.c("CASSURE_ZONE_BARS"))
        z_new = detect_zone(cs, bars, float(self.c("CASSURE_ZONE_MAX_PCT")))
        z = self.zones.get(t)
        if z is not None:
            if now - z["ts_ok"] > float(self.c("CASSURE_ARMED_H")) * 3600 and not z.get("cassure"):
                self.zones.pop(t, None)
                z = None
        if z_new is not None and (z is None or (not z.get("cassure") and px <= z["hi"] and px >= z["lo"])):
            if z is not None and abs(z_new["hi"] - z["hi"]) / z["hi"] < 0.002 and abs(z_new["lo"] - z["lo"]) / z["lo"] < 0.002:
                z["ts_ok"] = now
            else:
                z = {**z_new, "ts_ok": now, "used_long": False, "used_short": False, "used_rebond": False, "cassure": None}
                self.zones[t] = z
        return z

    def _garde(self, t, side, now):
        if any(i["ticker"] == t for i in self.items_test(("opening", "open", "closing"))):
            return "trade Cassure déjà ouvert sur cet actif"
        if len(self.items_test(("opening", "open"))) >= int(float(self.c("CASSURE_MAX_OPEN"))):
            return "maximum de trades Cassure ouverts atteint"
        cd_h = float(self.c("CASSURE_COOLDOWN_H"))
        last = max([self._cd.get((t, side), 0)] + [float(i.get("closed_at") or 0) for i in self.manual.items.values()
                                                  if i.get("cassure") and i.get("ticker") == t and i.get("direction") == side])
        if now - last < cd_h * 3600:
            return f"délai de {cd_h:g} h après le dernier trade Cassure"
        return None

    def _ouvrir(self, t, side, px, level, atr, z, lab, kind, now, info):
        sl, why = stop_pct_for(side, px, level, atr, float(self.c("CASSURE_SL_ATR")), float(self.c("CASSURE_SL_MIN_PCT")), float(self.c("CASSURE_SL_MAX_PCT")))
        if sl is None:
            info["statut"] = f"{kind} {side} : {why} : pas d'entrée"
            return False
        tp = round(min(max(z["width_pct"], 1.0), 4.0), 3)      # mouvement mesuré : hauteur de la zone, bornée ; ensuite le suiveur laisse courir
        trail = round(max(0.5 * sl, 0.15), 3)
        params = {"strategy": "libre", "ticker": t, "direction": side, "market": "perp", "mode": "paper", "confirm_live": False, "execution": "now",
                  "leverage": int(float(self.c("CASSURE_LEVERAGE"))), "notional_usd": float(self.c("CASSURE_NOTIONAL_USD")),
                  "sl_pct": sl, "tp_pct": tp, "tp_run": True, "tp_run_lock_pct": 0.0, "tp_run_trail_pct": trail,
                  "lock_arm_pct": round(max(tp * LOCK_ARM_FRAC, 0.1), 3), "lock_fraction": LOCK_FRACTION,
                  "require_valid": False, "no_ttp": True}
        with self.manual.lock:
            r = self.manual.submit(params)
            it = self.manual.items.get(r.get("id")) if isinstance(r, dict) else None
            if it is None:
                info["statut"] = f"{kind} {side} : refusé par le moteur manuel"
                return False
            it["cassure"] = {"type": kind, "niveau": level, "zone": [z["lo"], z["hi"]], "largeur_pct": round(z["width_pct"], 2), "daily": lab,
                             "atr_h1": atr, "ext_atr": round(abs(px - level) / atr, 2), "ts": now, "stop_pct": sl, "tp_pct": tp}
            it["max_hold_h"] = float(self.c("CASSURE_HOLD_H"))
            nom = "cassure du niveau" if kind == "cassure" else "rebond sur le niveau cassé"
            it["reasons"] = list(it.get("reasons") or []) + [
                f"🧪 {TAG} · {nom} {level:.6g} ({side}) : accumulation {z['lo']:.6g}–{z['hi']:.6g} ({z['width_pct']:.1f} % de large), Daily {lab} (non contraire). "
                f"Stop {sl:.2f} % (niveau reperdu), objectif {tp:g} % puis suiveur {trail:g} %, durée maximale {self.c('CASSURE_HOLD_H'):g} h."]
            self.manual._save(it)
        self._cd[(t, side)] = now
        self.etat["ouvertures"] += 1
        self.etat["ouvertures_" + kind] += 1
        info["statut"] = f"OUVERT {side} · {kind}"
        return True
