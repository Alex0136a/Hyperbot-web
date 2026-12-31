"""v4.675 — ALERTE DE CHANGEMENT DE COULEUR DE LA FICHE ACTIF (lecture seule : aucun ordre, aucune règle de trading).

Un fil surveille la fiche des actifs suivis (FICHEALERTE_SYMBOLS) et des actifs de tes trades LIVE ouverts, et envoie une notification téléphone :
  - TRADE LIVE OUVERT (sur cet actif et dans le sens du trade) : TOUT changement de couleur (vert / orange / rouge) ; l'actif est relu toutes les FICHEALERTE_LIVE_SCAN_SEC ;
  - AUTRES CAS : seulement quand un sens passe au VERT, ou quand un sens devient NETTEMENT favorable (score supérieur d'au moins FICHEALERTE_NET_PTS points à celui de l'autre
    sens, 3 par défaut = seuil « Avantage net » de la fiche, et couleur non rouge).
Pour éviter le bruit :
  - la première lecture d'un actif ne déclenche rien (elle fixe la référence) ;
  - le changement doit être CONFIRMÉ par FICHEALERTE_CONFIRM lectures consécutives (2 par défaut) ;
  - une fiche « gris » (données incomplètes) est ignorée : ni référence ni alerte ;
  - au plus une alerte par actif et par sens toutes les FICHEALERTE_COOLDOWN_MIN minutes (la référence, elle, est toujours mise à jour).
  - v4.680 REPERE « CALME » : trade LIVE à −0,5 % puis −0,8 % de prix (FICHEALERTE_CALM_LEVEL1 / LEVEL2) → message « situation inchangée / modifiée » + perte en % de marge + distance au stop du bot.
Le bot n'utilise PAS ces alertes pour décider : c'est une information pour toi. Réglage des notifications : « ALERTES TÉLÉPHONE » (case « Fiche actif »).
"""
import threading
import time

DEFAULTS = {
    "FICHEALERTE_ON": 1,
    "FICHEALERTE_SYMBOLS": "BTC,ETH,SOL,HYPE,LINK,AAVE,SUI,PAXG,XRP,BNB",
    "FICHEALERTE_SCAN_SEC": 300,
    "FICHEALERTE_CONFIRM": 2,
    "FICHEALERTE_COOLDOWN_MIN": 30,
    "FICHEALERTE_LIVE_SCAN_SEC": 120,
    "FICHEALERTE_NET_PTS": 3.0,
    "FICHEALERTE_CALM_ON": 1,
    "FICHEALERTE_CALM_LEVEL1": 0.5,
    "FICHEALERTE_CALM_LEVEL2": 0.8,
}
_EMOJI = {"vert": "🟢", "orange": "🟠", "rouge": "🔴"}


class FicheAlerte:
    def __init__(self, bot, manual=None):
        self.bot = bot
        self.manual = manual
        self._thread = None
        self._last_scan = {}     # ticker -> ts de la derniere lecture
        self.base = {}           # (ticker, sens) -> couleur de référence confirmée
        self.pend = {}           # (ticker, sens) -> (couleur vue, nombre de lectures consécutives)
        self.last_alert = {}     # (ticker, sens) -> ts de la dernière alerte envoyée
        self.calm = {}           # id trade live -> niveaux deja annonces (v4.680)
        self.calm_ref = {}       # id trade live -> (couleur, tendances) vus a la 1re lecture si la fiche d ouverture manque
        self.journal = []        # 60 derniers changements confirmés
        self.etat = {"scan_ts": None, "scan_n": 0, "actifs": {}, "derniere_erreur": None, "alertes": 0, "changements": 0}

    def c(self, k):
        v = self.bot.cfg.get(k)
        return DEFAULTS[k] if v is None else v

    def symbols(self):
        return [x.strip().upper() for x in str(self.c("FICHEALERTE_SYMBOLS") or "").split(",") if x.strip()]

    def live_trades(self):
        """Trades LIVE ouverts (manuels ou importés d'Hyperliquid) : {(ticker, sens): numéro}. Lecture seule."""
        out = {}
        try:
            for i in list(getattr(self.manual, "items", {}).values()):
                if i.get("mode") == "live" and i.get("status") in ("open", "opening") and i.get("ticker") and i.get("direction"):
                    out[(i["ticker"], i["direction"])] = i.get("id")
        except Exception:
            pass
        return out

    # ── démarrage paresseux : appelé à chaque cycle du bot, ne lance qu'un seul fil ──
    def on_cycle(self):
        try:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True, name="fiche-alerte")
                self._thread.start()
        except Exception as e:
            self.etat["derniere_erreur"] = f"démarrage : {e}"

    def _loop(self):
        time.sleep(120)              # laisse le bot démarrer ; décalé par rapport au « Test Analyse Actifs » (45 s)
        while True:
            try:
                if int(float(self.c("FICHEALERTE_ON"))):
                    self.scan()
            except Exception as e:
                self.etat["derniere_erreur"] = f"{type(e).__name__}: {e}"
            time.sleep(60)      # le passage ne lit que les actifs « dus » (live : FICHEALERTE_LIVE_SCAN_SEC ; autres : FICHEALERTE_SCAN_SEC)

    def scan(self, fiche_fn=None, now=None, pause=3.0):
        import api as _api
        fiche_fn = fiche_fn or (lambda t: _api.actif_fiche(t, "bot"))
        now = now or time.time()
        live = self.live_trades()
        live_t = {t for (t, _) in live}
        due_s = max(60.0, float(self.c("FICHEALERTE_SCAN_SEC")))
        due_l = max(60.0, float(self.c("FICHEALERTE_LIVE_SCAN_SEC")))
        n = 0
        for t in list(dict.fromkeys(list(live_t) + self.symbols())):
            gap = due_l if t in live_t else due_s
            if now - self._last_scan.get(t, -1e18) < gap - 1:
                continue
            self._last_scan[t] = now
            n += 1
            try:
                res = fiche_fn(t)
            except Exception as e:
                self.etat["actifs"][t] = {"statut": f"fiche indisponible ({type(e).__name__})"}
                time.sleep(pause)      # espace les appels Hyperliquid (limite de débit)
                continue
            try:
                self._lire(t, res, now, live)
            except Exception as e:
                self.etat["actifs"][t] = {"statut": f"erreur : {type(e).__name__}: {e}"}
            time.sleep(pause)
        if n:
            self.etat["scan_ts"] = now
            self.etat["scan_n"] += 1
        self.etat["live"] = [{"ticker": t, "sens": sd, "id": i} for (t, sd), i in live.items()]

    def _net(self, concl):
        """Sens NETTEMENT favorable : score supérieur d'au moins FICHEALERTE_NET_PTS à celui de l'autre sens, et couleur non rouge. None sinon."""
        try:
            cl, cs = concl["long"], concl["short"]
            sl, ss = cl.get("score"), cs.get("score")
            if sl is None or ss is None:
                return None
            d = float(ss) - float(sl)
            pts = float(self.c("FICHEALERTE_NET_PTS"))
            side = "short" if d >= pts else "long" if d <= -pts else None
            if side and (concl[side].get("couleur") == "rouge"):
                return None
            return side
        except Exception:
            return None

    def _lire(self, t, res, now, live=None):
        live = live if live is not None else self.live_trades()
        concl = (res or {}).get("conclusion") or {}
        cols = {}
        for side in ("long", "short"):
            col = (concl.get(side) or {}).get("couleur")
            if col not in _EMOJI:                      # gris / absent : on n'y touche pas
                continue
            cols[side] = col
            self._observer(t, side, col, res, now, live.get((t, side)))
        try:
            self._calme(t, res, now, live, cols)
        except Exception as e:
            self.etat["derniere_erreur"] = f"calme : {type(e).__name__}: {e}"
        if len(cols) == 2:
            self._observer_net(t, self._net(concl), cols, res, now)
        self.etat["actifs"][t] = {"statut": "ok", "couleurs": cols, "net": self.base.get((t, "net")), "live": [s for (x, s) in live if x == t], "ts": now}

    def _confirme(self, key, val, ref):
        """Confirmation par lectures consécutives ; True quand le changement est acquis (la référence est alors mise à jour)."""
        if val == ref:
            self.pend.pop(key, None)
            return False
        p = self.pend.get(key)
        n = p[1] + 1 if p and p[0] == val else 1
        self.pend[key] = (val, n)
        if n < max(1, int(float(self.c("FICHEALERTE_CONFIRM")))):
            return False
        self.base[key] = val
        self.pend.pop(key, None)
        return True

    def _observer(self, t, side, col, res, now, live_id=None):
        key = (t, side)
        ref = self.base.get(key)
        if ref is None:                                # première lecture : référence, aucune alerte
            self.base[key] = col
            return
        if not self._confirme(key, col, ref):
            return
        self.etat["changements"] += 1
        c = (res.get("conclusion") or {}).get(side) or {}
        ev = {"ts": now, "ticker": t, "sens": side, "avant": ref, "apres": col, "prix": res.get("prix"), "score": c.get("score"), "live": live_id}
        self.journal.append(ev)
        del self.journal[:-60]
        if live_id is None and col != "vert":          # hors trade live : seul le passage au VERT est annoncé
            ev["alerte"] = "non annoncée (hors trade live, seul le passage au vert l'est)"
            return
        if live_id is None and self._en_cooldown(key, now):
            ev["alerte"] = "retenue (délai entre deux alertes du même actif et sens)"
            return
        if live_id is not None and self._en_cooldown(key, now, live=True):
            ev["alerte"] = "retenue (moins de 5 min depuis la dernière alerte live de cet actif et sens)"
            return
        titre = (f"📌 LIVE #{live_id} · Fiche {t} · {side.upper()} : {_EMOJI[ref]} {ref} → {_EMOJI[col]} {col}" if live_id is not None
                 else f"🟢 Fiche {t} · {side.upper()} passe au VERT (était {_EMOJI[ref]} {ref})")
        ev["alerte"] = self._envoyer(titre, t, side, res, c, live_id is not None)
        if ev["alerte"] == "envoyée":
            self.last_alert[key] = now
            self.etat["alertes"] += 1

    def _en_cooldown(self, key, now, live=False):
        last = self.last_alert.get(key)
        cd = 300.0 if live else float(self.c("FICHEALERTE_COOLDOWN_MIN")) * 60
        return last is not None and now - last < cd

    def _observer_net(self, t, net, cols, res, now):
        key = (t, "net")
        if key not in self.base:                       # première lecture : référence
            self.base[key] = net
            return
        ref = self.base[key]
        if not self._confirme(key, net, ref) or net is None:
            return                                     # la perte d'avantage net n'est pas annoncée
        self.etat["changements"] += 1
        c = (res.get("conclusion") or {}).get(net) or {}
        o = (res.get("conclusion") or {}).get("short" if net == "long" else "long") or {}
        ev = {"ts": now, "ticker": t, "sens": net, "avant": "net:" + str(ref), "apres": "net:" + net, "prix": res.get("prix"), "score": c.get("score"), "live": None}
        self.journal.append(ev)
        del self.journal[:-60]
        if cols.get(net) == "vert":                    # déjà couvert par l'alerte « passe au vert »
            ev["alerte"] = "non annoncée (le sens est vert : alerte « vert » à part)"
            return
        key2 = (t, "net-alerte")
        if self._en_cooldown(key2, now):
            ev["alerte"] = "retenue (délai entre deux alertes du même actif)"
            return
        f = lambda x: f"{x:+.1f}".replace(".", ",").replace("-", "\u2212")
        titre = f"⚖️ Fiche {t} : avantage net {net.upper()} ({f(c.get('score'))} contre {f(o.get('score'))})"
        ev["alerte"] = self._envoyer(titre, t, net, res, c, False)
        if ev["alerte"] == "envoyée":
            self.last_alert[key2] = now
            self.etat["alertes"] += 1

    _AB = {"haussiere": "h", "baissiere": "b", "neutre": "n"}
    _TFN = {"daily": "Daily", "h4": "H4", "h1": "H1", "m15": "M15"}

    def _tendances(self, res):
        return {k: self._AB.get((v or {}).get("tendance"), "?") for k, v in (res.get("tfs") or {}).items() if isinstance(v, dict)}

    def _calme(self, t, res, now, live, cols):
        """v4.680 — REPERE « CALME » (information seule, aucun ordre) : quand un trade LIVE ouvert perd FICHEALERTE_CALM_LEVEL1 / LEVEL2 % de PRIX contre l entree (0,5 puis 0,8 par defaut),
        une notification dit si la SITUATION est INCHANGEE (meme couleur de fiche et memes tendances qu a l ouverture) ou MODIFIEE (et quoi), avec la perte en % de prix et de marge
        et la distance au stop du bot. Un seul message par niveau et par trade."""
        if not int(float(self.c("FICHEALERTE_CALM_ON"))):
            return
        try:
            lv = sorted({float(self.c(k)) for k in ("FICHEALERTE_CALM_LEVEL1", "FICHEALERTE_CALM_LEVEL2") if float(self.c(k)) > 0})
        except Exception:
            lv = [0.5, 0.8]
        if not lv:
            return
        for (tk, side), tid in live.items():
            if tk != t or tid is None or side not in cols:
                continue
            it = (getattr(self.manual, "items", {}) or {}).get(tid)
            if not it:
                continue
            try:
                e = float(it.get("entry_price") or 0)
                px = float(it.get("last_price") or res.get("prix") or 0)
            except Exception:
                continue
            if e <= 0 or px <= 0:
                continue
            move = (1 if side == "long" else -1) * (px - e) / e * 100
            now_t = self._tendances(res)
            f0 = it.get("fiche") or {}
            if tid not in self.calm_ref:
                self.calm_ref[tid] = (f0.get("c") or cols[side], dict(f0.get("t") or now_t), "l'ouverture" if f0.get("c") else "la 1re lecture")
            fait = self.calm.setdefault(tid, set())
            neufs = [x for x in lv if move <= -x and x not in fait]
            if not neufs:
                continue
            fait.update(x for x in lv if move <= -x)      # tous les niveaux deja franchis sont marques ; on annonce le plus profond
            niv = max(neufs)
            c0, t0, src = self.calm_ref[tid]
            ch = []
            if cols[side] != c0:
                ch.append(f"fiche {_EMOJI.get(c0, c0)} {c0} \u2192 {_EMOJI[cols[side]]} {cols[side]}")
            for k in ("daily", "h4", "h1", "m15"):
                a, b = (t0 or {}).get(k), now_t.get(k)
                if a and b and a != b:
                    ch.append(f"{self._TFN[k]} {a}\u2192{b}")
            lev = float(it.get("leverage") or 1)
            sl = float(it.get("sl_pct") or 0)
            fr = lambda x: f"{x:.2f}".replace(".", ",")
            verdict = "Situation INCHANGÉE" if not ch else "Situation MODIFIÉE : " + " ; ".join(ch)
            titre = f"📌 LIVE #{tid} · {t} {side.upper()} à \u2212{fr(abs(move))} % · {'✅ ' if not ch else '⚠️ '}{verdict.split(' :')[0]}"
            corps = (f"{verdict if ch else 'Même couleur de fiche et mêmes tendances qu\'à ' + src}. Perte {fr(abs(move))} % de prix = {fr(abs(move) * lev)} % de marge (x{lev:g})"
                     + (f" · stop du bot à \u2212{fr(sl)} % (reste {fr(max(sl - abs(move), 0))} %)" if sl else "")
                     + f" · fiche {cols[side]} {((res.get('conclusion') or {}).get(side) or {}).get('score')}")
            ev = {"ts": now, "ticker": t, "sens": side, "avant": "calme", "apres": f"-{niv:g}%", "prix": px, "live": tid, "calme": "inchangée" if not ch else "modifiée"}
            ev["alerte"] = self._envoyer(titre, t, side, {"prix": px, "resume": []}, {}, True, corps=corps, tag=f"calme-{tid}-{niv:g}")
            if ev["alerte"] == "envoyée":
                self.etat["alertes"] += 1
            self.journal.append(ev)
            del self.journal[:-60]

    def _envoyer(self, titre, t, side, res, c, live, corps=None, tag=None):
        if corps is None:
            r = {x.get("t"): x.get("x") for x in (res.get("resume") or [])}
            suite = (r.get("À attendre") or "").replace("À attendre : ", "")
            corps = f"{res.get('prix')} · {side.upper()} score {c.get('score')} / {c.get('max')}" + (f" · {suite[:130]}" if suite else "")
        try:
            self.bot.emit("log", {"msg": f"{titre} — {corps}", "level": "warn" if live else "info"})
        except Exception:
            pass
        push = getattr(self.bot, "push", None)
        if push is None:
            return "non envoyée (alertes téléphone indisponibles)"
        try:
            if not int(push.pref("fiche_couleur")):
                return "non envoyée (désactivée dans ALERTES TÉLÉPHONE)"
            ok = push.notify(titre, corps, tag=tag or f"fiche-{t}-{side}", url="/?tab=manuel", urgent=bool(live))
            return "envoyée" if ok else "non envoyée (aucun appareil abonné ou limite atteinte ; visible dans l'historique)"
        except Exception as e:
            return f"erreur : {type(e).__name__}: {e}"
