"""v4.660 — « Test Analyse Actifs » : module PAPER indépendant.

Le vert de la fiche actif DÉCIDE (c'est un test, demandé explicitement le 20/12) : quand la fiche d'un actif suivi est VERTE pour un sens, un trade paper est ouvert au marché,
étiqueté « Test Analyse Actifs · <profil> ». Aucun filtre existant, aucun réglage des autres modes n'est touché ; ces trades n'occupent pas l'actif pour les autres modes
(manual.ticker_busy les ignore) et ne dépendent pas de leurs filtres.

v4.682 : ouvre AUSSI quand un sens est « très favorable » (déclencheur « avantage net ») : score supérieur d'au moins TESTANA_NET_PTS points à celui de l'autre sens (3 par défaut, comme
l'alerte de la fiche) et couleur non rouge (donc orange ; le vert garde le déclencheur « vert »). Chaque trade porte son déclencheur pour pouvoir comparer les deux.

Profil (la fiche choisit, règle de l'utilisateur : Tendance / Swing exigent le Daily) :
  - Daily + H4 + H1 + M15 tous dans le sens du trade  -> « Tendance/Swing » (durée maximale longue)
  - vert sans le Daily aligné                          -> « Scalp/Auto zone » (durée maximale courte)
Sortie : stop = niveau « Idée fausse » de la fiche (stop en prix sur ce niveau), sortie si la fiche devient ROUGE pour ce sens, durée maximale du profil.
JAMAIS de live : le mode est codé en dur à « paper ».
"""
import re
import threading
import time

DEFAULTS = {
    "TESTANA_ON": 1,
    "TESTANA_SYMBOLS": "BTC,ETH,SOL,HYPE,LINK,AAVE,SUI,PAXG,XRP,BNB",
    "TESTANA_NET_ON": 1,
    "TESTANA_NET_PTS": 3.0,
    "TESTANA_NOTIONAL_USD": 60.0,
    "TESTANA_LEVERAGE": 3,
    "TESTANA_MAX_OPEN": 8,
    "TESTANA_SCAN_SEC": 300,
    "TESTANA_COOLDOWN_H": 2.0,
    "TESTANA_HOLD_TREND_H": 72.0,
    "TESTANA_HOLD_SCALP_H": 6.0,
    "TESTANA_SL_MIN_PCT": 0.3,
    "TESTANA_SL_MAX_PCT": 3.0,
}
TAG = "Test Analyse Actifs"
_RE_INVAL = re.compile(r"Idée fausse si clôture H1 (?:sous|au-dessus de) ([\d.]+)")


def inval_level(entrees):
    """Niveau « Idée fausse » lu dans les lignes d'entrée de la fiche (None si absent)."""
    for e in entrees or []:
        m = _RE_INVAL.search(str(e))
        if m:
            try:
                return float(m.group(1))
            except Exception:
                return None
    return None


def choisir_profil(tfs, side):
    """Profil selon l'alignement des 4 cadres de la fiche : 'trend' si Daily + H4 + H1 + M15 dans le sens, sinon 'scalp'."""
    want = "haussiere" if side == "long" else "baissiere"
    ok = all(((tfs or {}).get(k) or {}).get("tendance") == want for k in ("d1", "h4", "h1", "m15"))
    return ("trend", "Tendance/Swing") if ok else ("scalp", "Scalp/Auto zone")


class TestAnalyse:
    def __init__(self, bot, manual):
        self.bot = bot
        self.manual = manual
        self._thread = None
        self._cd = {}                 # (ticker, side) -> ts de la derniere fermeture / ouverture
        self.etat = {"scan_ts": None, "scan_n": 0, "actifs": {}, "derniere_erreur": None, "ouverts": 0, "ouvertures": 0, "sorties_rouge": 0}

    def c(self, k):
        v = self.bot.cfg.get(k)
        return DEFAULTS[k] if v is None else v

    def symbols(self):
        return [x.strip().upper() for x in str(self.c("TESTANA_SYMBOLS") or "").split(",") if x.strip()]

    # ── démarrage paresseux : appelé à chaque cycle du bot, ne lance qu'un seul fil ──
    def on_cycle(self):
        try:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True, name="test-analyse-actifs")
                self._thread.start()
        except Exception as e:
            self.etat["derniere_erreur"] = f"démarrage : {e}"

    def _loop(self):
        time.sleep(45)                # laisse le bot démarrer (prix, bougies en cache)
        while True:
            try:
                if int(float(self.c("TESTANA_ON"))):
                    self.scan()
            except Exception as e:
                self.etat["derniere_erreur"] = f"{type(e).__name__}: {e}"
            time.sleep(max(60, float(self.c("TESTANA_SCAN_SEC"))))

    # ── un passage : sorties d'abord, puis entrées ──
    def items_test(self, statuses=("opening", "open", "closing")):
        return [i for i in list(self.manual.items.values()) if i.get("test_ana") and i.get("status") in statuses]

    def scan(self, fiche_fn=None, now=None, pause=3.0):
        import api as _api
        fiche_fn = fiche_fn or (lambda t: _api.actif_fiche(t, "bot"))
        now = now or time.time()
        fiches = {}
        for t in self.symbols():
            try:
                fiches[t] = fiche_fn(t)
            except Exception as e:
                fiches[t] = None
                self.etat["actifs"][t] = {"statut": f"fiche indisponible ({type(e).__name__})"}
            time.sleep(pause)      # espace les appels Hyperliquid (limite de débit)
        self._sorties(fiches)
        for t, res in fiches.items():
            if res:
                try:
                    self._entree(t, res, now)
                except Exception as e:
                    self.etat["actifs"][t] = {"statut": f"erreur entrée : {type(e).__name__}: {e}"}
        self.etat["scan_ts"] = now
        self.etat["scan_n"] += 1
        self.etat["ouverts"] = len(self.items_test(("opening", "open")))

    def _couleur(self, res, side):
        return ((res.get("conclusion") or {}).get(side) or {}).get("couleur")

    def _sorties(self, fiches):
        for it in self.items_test(("open",)):
            res = fiches.get(it["ticker"])
            if not res:
                continue
            side = it["direction"]
            if self._couleur(res, side) == "rouge":
                try:
                    self.manual.close(it["id"], "TEST ANALYSE : fiche rouge (sortie)")
                    self.etat["sorties_rouge"] += 1
                    self._cd[(it["ticker"], side)] = time.time()
                except Exception as e:
                    self.etat["derniere_erreur"] = f"sortie #{it.get('id')} : {e}"

    def _net(self, res):
        """Sens NETTEMENT favorable : score supérieur d'au moins TESTANA_NET_PTS points à celui de l'autre sens, couleur non rouge. None sinon."""
        try:
            c = res.get("conclusion") or {}
            sl, ss = (c.get("long") or {}).get("score"), (c.get("short") or {}).get("score")
            if sl is None or ss is None:
                return None
            d = float(ss) - float(sl)
            pts = float(self.c("TESTANA_NET_PTS"))
            side = "short" if d >= pts else "long" if d <= -pts else None
            if side and (c.get(side) or {}).get("couleur") in ("rouge", None, "gris"):
                return None
            return side
        except Exception:
            return None

    def _entree(self, t, res, now):
        st = {"long": self._couleur(res, "long"), "short": self._couleur(res, "short")}
        info = {"long": st["long"], "short": st["short"], "score_long": ((res.get("conclusion") or {}).get("long") or {}).get("score"),
                "score_short": ((res.get("conclusion") or {}).get("short") or {}).get("score"), "statut": "pas de vert"}
        self.etat["actifs"][t] = info
        if res.get("marche_ferme"):
            info["statut"] = "marché Forex / Or fermé : pas d'entrée"
            return
        verts = [s for s in ("long", "short") if st[s] == "vert"]
        decl = "vert"
        if len(verts) > 1:
            info["statut"] = "vert dans les deux sens : ignoré"
            return
        if verts:
            side = verts[0]
        else:
            side = self._net(res) if int(float(self.c("TESTANA_NET_ON"))) else None
            if not side:
                return
            decl = "avantage net"
            info["statut"] = f"avantage net {side} (écart de score ≥ {float(self.c('TESTANA_NET_PTS')):g}, non rouge)"
        if any(i["ticker"] == t for i in self.items_test(("opening", "open", "closing"))):
            info["statut"] = f"{decl} {side} : trade Test déjà ouvert sur cet actif"
            return
        if len(self.items_test(("opening", "open"))) >= int(float(self.c("TESTANA_MAX_OPEN"))):
            info["statut"] = f"{decl} {side} : maximum de trades Test ouverts atteint"
            return
        cd_h = float(self.c("TESTANA_COOLDOWN_H"))
        last = max([self._cd.get((t, side), 0)] + [float(i.get("closed_at") or 0) for i in self.manual.items.values()
                                                  if i.get("test_ana") and i.get("ticker") == t and i.get("direction") == side])
        if now - last < cd_h * 3600:
            info["statut"] = f"{decl} {side} : délai de {cd_h:g} h après le dernier trade Test"
            return
        px = float(res.get("prix") or 0)
        lvl = inval_level(((res.get("conclusion") or {}).get(side) or {}).get("entrees"))
        if not px or not lvl:
            info["statut"] = f"{decl} {side} : niveau « Idée fausse » introuvable : pas d'entrée"
            return
        sl = abs(px - lvl) / px * 100
        if not (float(self.c("TESTANA_SL_MIN_PCT")) <= sl <= float(self.c("TESTANA_SL_MAX_PCT"))):
            info["statut"] = f"{decl} {side} : stop « Idée fausse » à {sl:.2f} % hors limites ({self.c('TESTANA_SL_MIN_PCT'):g}–{self.c('TESTANA_SL_MAX_PCT'):g} %) : pas d'entrée"
            return
        code, nom = choisir_profil(res.get("tfs"), side)
        hold = float(self.c("TESTANA_HOLD_TREND_H" if code == "trend" else "TESTANA_HOLD_SCALP_H"))
        params = {"strategy": "libre", "ticker": t, "direction": side, "market": "perp", "mode": "paper", "confirm_live": False, "execution": "now",
                  "leverage": int(float(self.c("TESTANA_LEVERAGE"))), "notional_usd": float(self.c("TESTANA_NOTIONAL_USD")),
                  "sl_pct": round(sl, 3), "tp_pct": None, "require_valid": False, "no_ttp": True}
        with self.manual.lock:
            r = self.manual.submit(params)
            it = self.manual.items.get(r.get("id")) if isinstance(r, dict) else None
            if it is None:
                info["statut"] = f"{decl} {side} : refusé par le moteur manuel"
                return
            it["test_ana"] = {"profil": nom, "code": code, "couleur": st[side], "declencheur": decl, "score": ((res.get("conclusion") or {}).get(side) or {}).get("score"),
                              "score_autre": ((res.get("conclusion") or {}).get("short" if side == "long" else "long") or {}).get("score"),
                              "inval": lvl, "tendances": {k: (v or {}).get("tendance") for k, v in (res.get("tfs") or {}).items() if isinstance(v, dict)}, "ts": now}
            it["max_hold_h"] = hold
            _sc = ((res.get("conclusion") or {}).get(side) or {}).get("score")
            _so = ((res.get("conclusion") or {}).get("short" if side == "long" else "long") or {}).get("score")
            _why = "fiche VERTE" if decl == "vert" else "AVANTAGE NET (fiche %s, score %s contre %s)" % (st[side], _sc, _so)
            it["reasons"] = list(it.get("reasons") or []) + [f"🧪 {TAG} · {nom} : {_why} ({side}), stop sur « Idée fausse » {lvl:g} ({sl:.2f} %), sortie si la fiche devient rouge, durée maximale {hold:g} h."]
            self.manual._save(it)
        self._cd[(t, side)] = now
        self.etat["ouvertures"] += 1
        info["statut"] = f"OUVERT {side} · {nom} · {decl}"
