"""
api.py — Backend FastAPI pour HyperBot Web (déploiement GitHub + Railway).

Sert :
  - l API JSON consommée par index.html (voir contrat dans le fichier HTML)
  - le fichier index.html lui-meme sur "/"

Demarrage local :
    pip install -r requirements.txt
    uvicorn api:app --host 0.0.0.0 --port 8000

Variables d environnement (voir README.md pour la liste complete) :
    HYPERBOT_DATA_DIR        dossier de donnees persistantes (DB + logs + capital)
    HYPERBOT_SECRET_KEY      cle secrete pour signer les tokens de session
    HYPERBOT_PRIVATE_KEY / HYPERBOT_WALLET_ADDRESS / HYPERBOT_FINNHUB_API_KEY
"""
import os
import sys
import json
import queue
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

from fastapi import FastAPI, HTTPException, Header, Query, Depends, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

# v3.2 — FIX CRITIQUE : les imports locaux (db, auth, bot_engine) DOIVENT se
# faire AVANT tout changement de repertoire courant (os.chdir). Auparavant,
# le chdir vers HYPERBOT_DATA_DIR (ex: /data) se faisait avant ces imports :
# Python resolvait alors "import db" par rapport au NOUVEAU repertoire
# courant (/data) au lieu du dossier contenant le code (/app), provoquant
# un crash systematique ("ModuleNotFoundError: No module named 'db'") des
# qu un Volume etait monte et HYPERBOT_DATA_DIR defini.
import db
import auth
import bot_engine as be
import replay_research as rr   # v4.347 — rejeu historique des entrees (lecture seule)
import asset_cards as ac       # v4.349 — fiche actif (lecture seule)
# v4.274 — FIX : importe ICI, avec les autres modules, AVANT le os.chdir()
# vers le dossier de donnees ci-dessous. Importe apres (v4.273), Python le
# cherchait dans le Volume -> "ModuleNotFoundError: No module named
# 'manual_trading'" et le serveur ne demarrait plus.
import manual_trading
import push_alerts             # v4.376 — alertes telephone

# ── Dossier de donnees persistantes (a monter en Volume sur Railway) ─────
# Fait APRES les imports ci-dessus : seuls les FICHIERS ecrits a l execution
# (base SQLite, capital, logs, session) doivent utiliser ce dossier — pas la
# resolution des modules Python, deja faite a ce stade.
_DATA_DIR = os.environ.get("HYPERBOT_DATA_DIR", ".")
_DATA_DIR_CONFIGURED = "HYPERBOT_DATA_DIR" in os.environ
os.makedirs(_DATA_DIR, exist_ok=True)
# v4.274 — garde-fou : le dossier du code reste importable apres le chdir
# (uvicorn ajoute "." RELATIF a sys.path, qui designerait sinon le Volume).
_CODE_DIR = os.path.dirname(os.path.abspath(__file__))
if _CODE_DIR not in sys.path:
    sys.path.insert(0, _CODE_DIR)
os.chdir(_DATA_DIR)

# ─────────────────────────────────────────────────────────────────────────
#  INITIALISATION
# ─────────────────────────────────────────────────────────────────────────
db.init_db()
# v4.244 — SUR DEMANDE EXPLICITE : purge le journal permanent au
# demarrage (rythme naturel de redeploiement de ce bot, suffisant pour
# eviter une croissance illimitee sans necessiter de tache planifiee
# separee).
try:
    db.purge_log_history()
except Exception as e:
    print(f"[LOG-HISTORY] Echec purge au demarrage : {e}")

# Nos 6 symboles reellement supportes (voir bot_engine.CONFIG["SYMBOLS"]).
# L interface propose 30 cryptos (ALL_COINS) — on ne peut en activer que
# parmi ce sous-ensemble reellement tradable par ce bot.
SUPPORTED_TICKERS = [be.ticker_from_slot_key(s) for s in be.CONFIG["SYMBOLS"]]

cfg = dict(be.CONFIG)

# v3.2 : fallback via variable d environnement pour ACTIVE_COINS — permet de
# fixer les actifs actifs sans dependre d un Volume Railway (comme pour les
# cles Hyperliquid/Finnhub). Une eventuelle valeur enregistree en base (via
# l interface web, necessite un Volume) reste prioritaire si presente.
def _norm_ticker(t: str) -> str:
    """v4.264 — normalise un ticker SANS casser les marches HIP-3 : "btc" ->
    "BTC", mais "xyz:eur"/"XYZ:EUR" -> "xyz:EUR" (prefixe DEX en minuscules,
    comme dans toute la configuration). Un simple .upper() produisait
    "XYZ:EUR", qui ne correspondait plus jamais a rien."""
    t = (t or "").strip()
    if ":" in t:
        dex, coin = t.split(":", 1)
        return f"{dex.lower()}:{coin.upper()}"
    return t.upper()


_env_active_coins = os.environ.get("HYPERBOT_ACTIVE_COINS", "").strip()
if _env_active_coins:
    cfg["ACTIVE_COINS"] = [_norm_ticker(c) for c in _env_active_coins.split(",") if c.strip()]

# v4.269 — FIX BUG CRITIQUE : le profil (SWING/SCALP) etait applique APRES
# les reglages enregistres par l utilisateur, et ecrasait donc a CHAQUE
# redemarrage tous les reglages avances qu il contient (RSI, TTP, flux, SL…) :
# un reglage modifie dans l interface revenait silencieusement a sa valeur
# par defaut au deploiement suivant. Ordre corrige : profil d abord, puis les
# reglages de l utilisateur par-dessus.
_saved_overrides = db.get_all_config_overrides()
be.apply_profile(cfg, _saved_overrides.get("PROFILE", cfg.get("PROFILE", "swing")))
for k, v in _saved_overrides.items():
    cfg[k] = v

# v4.595 — SUR DEMANDE EXPLICITE (21/11) : Spot-Accum et Accumulation mis en pause (AutoZone reprend leurs fonctions).
# Migration UNIQUE : l'etat enregistre est force a False une seule fois ; ensuite l'utilisateur peut les reactiver dans l'interface.
if db.get_meta("mig_4595_accum_off") is None:
    for _k in ("SPOT_ACCUM_ENABLED", "ACCUMULATION_ENABLED"):
        cfg[_k] = False
        db.set_config_override(_k, False)
    db.set_meta("mig_4595_accum_off", db.now_iso())

if db.get_meta("initial_balance") is None:
    db.set_meta("initial_balance", str(cfg["CAPITAL_USD"]))
if db.get_meta("reset_at") is None:
    db.set_meta("reset_at", db.now_iso())

# ── Diagnostic de persistance ────────────────────────────────────────────
# BOOT_COUNT est stocke en base : s il repart TOUJOURS a 1 apres chaque
# redeploiement Railway (au lieu de s incrementer 1, 2, 3...), c est la
# preuve que les donnees ne persistent pas — HYPERBOT_DATA_DIR ne pointe
# pas vers un Volume monte. Visible dans /health et dans les logs de
# demarrage.
BOOT_COUNT = int(db.get_meta("boot_count", "0")) + 1
_PROC_START = time.time()      # v4.515 : demarrage du processus (statut serveur)
db.set_meta("boot_count", str(BOOT_COUNT))
_startup_warnings = []
if not _DATA_DIR_CONFIGURED:
    _startup_warnings.append(
        "HYPERBOT_DATA_DIR n est pas definie — les donnees (base, capital, cle "
        "API) NE PERSISTERONT PAS entre deux redeploiements Railway. Cree un "
        "Volume (Settings > Volumes), monte-le par exemple sur /data, et "
        "definis HYPERBOT_DATA_DIR=/data."
    )
if BOOT_COUNT == 1:
    _startup_warnings.append(
        "Premier demarrage detecte pour cette base de donnees (boot_count=1). "
        "Si ce nombre repart TOUJOURS a 1 apres un redeploiement, le Volume "
        "n est pas correctement monte — voir /health."
    )

event_queue = queue.Queue()
bot = be.BotEngine(cfg, event_queue)
# v4.273 — trading manuel (doit exister AVANT le demarrage du moteur : la
# reprise des positions tient compte des positions manuelles)
bot.manual = manual_trading.ManualTrading(bot)
# v4.376 — alertes sur telephone (Web Push). Sans `cryptography`, elles sont simplement indisponibles.
push = push_alerts.PushAlerts(_DATA_DIR, log=print, closed_trades_since=lambda since: db.get_all_closed_trades(since=since))
push.ticker_from_slot = be.ticker_from_slot_key
bot.push = push
push.start()

log_buffer = deque(maxlen=3000)
_state_lock = threading.Lock()

# v3.2 — FIX : l interface (index.html) attend un champ "message" (pas "msg")
# et des niveaux "success"/"warning"/"error" (tout le reste s affiche en
# gris) — alors que le bot (bot_engine.py) emet des niveaux "ok"/"warn"/
# "error"/"win"/"loss"/"info"/"signal"/"dim". Sans cette traduction, TOUS
# les logs s affichaient sans aucun texte visible (mauvais nom de champ) et
# sans les bonnes couleurs.
_LEVEL_MAP = {"ok": "success", "win": "success", "warn": "warning", "loss": "error", "error": "error"}


def _push_log(level_raw: str, msg: str):
    now = datetime.now(timezone.utc).isoformat()
    log_buffer.append({
        "time": now,
        "level": _LEVEL_MAP.get(level_raw, "info"),
        "message": msg,
    })
    # v4.244 — SUR DEMANDE EXPLICITE : persiste EGALEMENT les niveaux
    # significatifs (pas le bruit "info"/"dim"/"signal" repete a chaque
    # cycle) dans le journal permanent, consultable au-dela du buffer en
    # memoire (3000 lignes, quelques heures seulement).
    if level_raw in ("warn", "error", "ok", "win", "loss"):
        try:
            db.append_log_history(now, level_raw, msg)
        except Exception as e:
            print(f"[LOG-HISTORY] Echec ecriture journal permanent : {e}")


for _w in _startup_warnings:
    _push_log("warn", _w)


def _compute_protected_trade_ids():
    """IDs exacts (pas les coins) des trades en base correspondant a des
    positions REELLEMENT ouvertes en memoire du bot en ce moment — utilise
    a la fois par le nettoyage manuel et le balayage automatique au
    demarrage."""
    protected_ids = []
    # v4.264 — FIX BUG CRITIQUE : ne parcourait que bot.states — les
    # positions Accumulation (bot.accum_states) n etaient jamais protegees,
    # leur ligne etait supprimee par le nettoyage au demarrage, puis la
    # position etait reclassee "forex" au redeploiement suivant.
    for states in (bot.states, bot.accum_states):
        for slot_key, s in states.items():
            if not s.position:
                continue
            tid = db.get_open_trade_id_by_uid(s.position.get("trade_uid"))
            if not tid:
                ticker = be.ticker_from_slot_key(slot_key)
                action = "LONG" if s.position["type"] == "long" else "SHORT"
                tid = db.get_open_trade_id_by_coin_action(ticker, action, s.position.get("strategy"))
            if tid:
                protected_ids.append(tid)
    # v4.273 — positions manuelles ouvertes
    for item in list(bot.manual.items.values()):
        if item.get("status") in ("open", "opening", "closing"):
            tid = db.get_open_trade_id_by_uid(item.get("trade_uid"))
            if tid:
                protected_ids.append(tid)
    return protected_ids


def _consume_events():
    """Tourne en tache de fond : lit la queue du BotEngine et persiste les
    evenements pertinents (logs en memoire, trades en base)."""
    while True:
        try:
            ev = event_queue.get(timeout=1)
        except queue.Empty:
            continue
        etype, data = ev.get("type"), ev.get("data") or {}
        try:
            if etype == "log":
                _push_log(data.get("level", "info"), data.get("msg", ""))
            elif etype == "ws_event":
                db.insert_ws_event(data.get("kind", "unknown"), data.get("message", ""))
            elif etype == "trade_opened":
                # v4.264 — deja ecrit de facon synchrone par bot_engine (trace
                # indexee par trade_uid) ; sinon repli : insertion/completion.
                if not data.get("persisted"):
                    db.upsert_open_trade(data)
            elif etype == "trade":
                ticker = be.ticker_from_slot_key(data.get("symbol", ""))
                action = "LONG" if data.get("type") == "long" else "SHORT"
                # v4.264 — correspondance EXACTE par identifiant de trade,
                # repli sur coin/sens/strategie pour les trades anciens.
                trade_id = db.get_open_trade_id_by_uid(data.get("trade_uid"))
                if not trade_id:
                    trade_id = db.get_open_trade_id_by_coin_action(ticker, action, data.get("strategy"))
                if trade_id:
                    db.close_trade(trade_id, data.get("exit"), data.get("pnl"), data.get("reason"), peak_pnl=data.get("peak_pnl_usd"), peak_pnl_pct=data.get("peak_pnl_pct"), fees_paid=data.get("fees_paid"), exit_price_source=data.get("exit_price_source"), mtf_trend_intact_at_close=data.get("mtf_trend_intact_at_close"),
                                   pnl_min_pct=data.get("pnl_min_pct"), pnl_min_after_touch_pct=data.get("pnl_min_after_touch_pct"),
                                   peak_at_min_after_pct=data.get("peak_at_min_after_pct"), touch_delay_sec=data.get("touch_delay_sec"),
                                   path_complete=data.get("path_complete"))
                else:
                    # v3.2 — diagnostic : auparavant, si aucune ligne ouverte
                    # ne correspondait (coin/action), la fermeture etait
                    # perdue EN SILENCE (le trade restait "ouvert" en base
                    # pour toujours, jamais comptabilise dans le Bilan, meme
                    # si la position etait bien fermee en memoire).
                    # v4.220 — SUR DEMANDE EXPLICITE, FIX BUG CRITIQUE : ne
                    # se contente plus de logger — cree un enregistrement de
                    # secours directement, pour ne plus jamais perdre le
                    # PnL/statistiques de cette fermeture, meme sans pouvoir
                    # retrouver la ligne d ouverture d origine (confidence,
                    # levier, SL/TP initiaux resteront vides pour cette
                    # ligne specifiquement, mais le PnL est preserve).
                    # v4.313 — SUR DEMANDE EXPLICITE : la ligne "ouverte"
                    # d origine, elle, reste orpheline en base pour toujours
                    # (jamais fermee) — confirme par un cas reel (plusieurs
                    # orphelins Spot-Accum/Funding/Forex). Journalise ici
                    # TOUT ce qui pourrait expliquer l echec de correspondance
                    # (trade_uid recherche, et l etat REEL de toutes les
                    # lignes encore ouvertes pour ce coin+action, toutes
                    # strategies confondues) — la PROCHAINE occurrence donnera
                    # la preuve exacte au lieu de deviner.
                    debug_rows = db.debug_open_rows_for_coin_action(ticker, action)
                    msg = (f"[event_consumer] ATTENTION : aucun trade ouvert trouve en base pour {ticker}/{action} "
                           f"(symbol brut={data.get('symbol')!r}, type brut={data.get('type')!r}, "
                           f"trade_uid recherche={data.get('trade_uid')!r}, strategy recherchee={data.get('strategy')!r}) "
                           f"— lignes encore ouvertes pour ce coin/action (toutes strategies) : {debug_rows} "
                           f"— creation d un enregistrement de secours.")
                    print(msg)
                    _push_log("error", msg)
                    db.insert_orphaned_closed_trade(
                        ticker, action, data.get("entry"), data.get("exit"), data.get("pnl"),
                        data.get("reason"), strategy=data.get("strategy"), trade_mode=data.get("trade_mode"),
                        peak_pnl=data.get("peak_pnl_usd"), peak_pnl_pct=data.get("peak_pnl_pct"),
                        fees_paid=data.get("fees_paid"),
                    )
            elif etype == "startup_ready":
                # v3.2 — "programme balai" automatique au demarrage : a ce
                # stade, la reconciliation Hyperliquid (mode live) ou la
                # restauration des positions paper (voir bot_engine.py) est
                # DEJA terminee — bot.states reflete donc l etat REEL exact.
                # Tout trade "ouvert" en base qui ne correspond a AUCUNE
                # position reelle a cet instant precis est forcement un
                # orphelin (pas besoin d attendre 24h de delai comme pour le
                # nettoyage manuel en cours de session, ou l incertitude est
                # plus grande) — nettoyage immediat pour un tableau de bord
                # propre des le demarrage.
                try:
                    protected_ids = _compute_protected_trade_ids()
                    dup, stale = db.cleanup_signals(stale_hours=0, protected_ids=protected_ids)
                    if dup or stale:
                        msg = f"🧹 Nettoyage automatique au demarrage : {dup} doublon(s) + {stale} orphelin(s) supprime(s)."
                        print(f"[AUDIT] {msg}")
                        _push_log("ok", msg)
                except Exception as e:
                    print(f"[event_consumer] Erreur nettoyage automatique au demarrage : {e}")
            elif etype == "active_coins_auto_added":
                # v3.2 — un actif inactif vient d etre auto-active suite a une
                # opportunite de tres forte confiance (voir
                # _gate_active_or_auto_activate dans bot_engine.py). On
                # persiste la nouvelle liste pour qu elle survive aux
                # redemarrages, exactement comme un changement manuel.
                new_list = data.get("active_coins")
                if new_list:
                    db.set_config_override("ACTIVE_COINS", new_list)
                    print(f"[AUDIT] ACTIVE_COINS auto-etendu suite a une opportunite forte sur {data.get('ticker')} : {new_list}")
        except Exception as e:
            print(f"[event_consumer] Erreur traitement evenement {etype}: {e}")
        push.on_event(etype, data)      # v4.376 — alertes (apres l ecriture en base : la perte du jour inclut ce trade)


threading.Thread(target=_consume_events, daemon=True).start()

app = FastAPI(title="HyperBot API")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


# ── v4.605 (MESURE SEULE) : octets envoyes par route (trafic sortant) depuis le demarrage ──
_EGRESS = {}
_EGRESS_LOCK = threading.Lock()


class _ByteCounter:
    """Middleware ASGI pur : compte les octets du corps des reponses HTTP, par route (apres compression si elle existe). Aucun effet sur les reponses."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        n = [0]

        async def _snd(m):
            if m.get("type") == "http.response.body":
                n[0] += len(m.get("body") or b"")
            await send(m)
        try:
            await self.app(scope, receive, _snd)
        finally:
            try:
                import re as _re
                path = getattr(scope.get("route"), "path", None) or _re.sub(r"\d+", "#", str(scope.get("path", "")))[:60]
                with _EGRESS_LOCK:
                    d = _EGRESS.setdefault(path, [0, 0])
                    d[0] += 1
                    d[1] += n[0]
            except Exception:
                pass


# v4.677 : COMPRESSION GZIP des reponses (JSON >= 1 Ko). Avant : aucune compression, /api/manual/state pesait ~1 Mo par appel (toutes les 4 s). Ajoutee AVANT le compteur d'octets :
# le compteur (plus externe) mesure donc les octets reellement envoyes. Les reponses deja compressees a la main (historique complet) ne sont pas recompressees.
try:
    from starlette.middleware.gzip import GZipMiddleware as _GZip
    try:
        app.add_middleware(_GZip, minimum_size=1000, compresslevel=5)
    except TypeError:
        app.add_middleware(_GZip, minimum_size=1000)
except Exception as _e_gz:
    print(f"[GZIP] compression indisponible : {type(_e_gz).__name__}: {_e_gz}")
app.add_middleware(_ByteCounter)


def _egress_report(uptime_s):
    with _EGRESS_LOCK:
        L = [(k, v[0], v[1]) for k, v in _EGRESS.items()]
    tot = sum(x[2] for x in L)
    top = sorted(L, key=lambda x: -x[2])[:6]
    h = max(uptime_s / 3600.0, 1e-6)
    return {"total_mb": round(tot / 1048576, 1), "per_h_mb": round(tot / 1048576 / h, 1),
            "top": [{"p": k, "n": n, "mb": round(b / 1048576, 1), "avg_kb": round(b / n / 1024, 1) if n else 0} for k, n, b in top]}


# ── v4.605 (MESURE SEULE) : plus gros postes de memoire (estimation par echantillonnage, mise en cache 2 min) ──
_MEMREP = [0.0, None]
_MEM_MODULES = ("bot_engine", "scalp_crypto", "zone_orders", "manual_trading", "mtf_analysis", "flow_recorder")


def _est_size(o, seen, depth=0):
    import collections as _c
    oid = id(o)
    if oid in seen:
        return 0
    seen.add(oid)
    sz = sys.getsizeof(o)
    if depth > 6:
        return sz
    try:
        if isinstance(o, dict):
            it = list(o.items())
            if it:
                step = max(1, len(it) // 30)
                smp = it[::step][:30]
                sz += sum(_est_size(k, seen, depth + 1) + _est_size(v, seen, depth + 1) for k, v in smp) * len(it) / len(smp)
        elif isinstance(o, (list, tuple, set, frozenset, _c.deque)):
            it = list(o)
            if it:
                step = max(1, len(it) // 30)
                smp = it[::step][:30]
                sz += sum(_est_size(v, seen, depth + 1) for v in smp) * len(it) / len(smp)
        elif type(o).__module__ in _MEM_MODULES and hasattr(o, "__dict__"):
            sz += _est_size(vars(o), seen, depth + 1)
    except Exception:
        pass
    return sz


def _mem_report():
    now = time.time()
    if _MEMREP[1] is not None and now - _MEMREP[0] < 120:
        return _MEMREP[1]
    out = {"now_mb": None, "top": []}
    try:
        with open("/proc/self/status") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    out["now_mb"] = round(int(ln.split()[1]) / 1024)
    except Exception:
        pass
    rows = []
    try:
        owners = [("bot", bot), ("manual", getattr(bot, "manual", None)), ("scalp", getattr(getattr(bot, "manual", None), "scalp", None)),
                  ("zones", getattr(getattr(bot, "manual", None), "zones", None))]
        for oname, ow in owners:
            if ow is None:
                continue
            for k, v in list(vars(ow).items()):
                if isinstance(v, (dict, list, set, tuple)) or type(v).__name__ == "deque" or type(v).__module__ in _MEM_MODULES:
                    try:
                        n = len(v) if hasattr(v, "__len__") else None
                        rows.append((f"{oname}.{k}", n, _est_size(v, set())))
                    except Exception:
                        pass
        rows.sort(key=lambda x: -x[2])
        out["top"] = [{"k": k, "n": n, "mb": round(b / 1048576, 1)} for k, n, b in rows[:8] if b >= 262144]
    except Exception as e:
        out["error"] = f"{type(e).__name__}"
    _MEMREP[0], _MEMREP[1] = now, out
    return out


@app.on_event("shutdown")
def _on_shutdown():
    # Best-effort : accumule le temps de fonctionnement si le process
    # s arrete proprement (Railway envoie SIGTERM avant un redeploiement).
    # Ne couvre pas un arret brutal (crash, kill -9) — dans ce cas, la
    # derniere fraction de temps depuis "running_since" ne sera comptee
    # qu au prochain calcul via _get_running_seconds si "running_since"
    # est encore renseigne (le calcul inclut deja la session en cours).
    # v4.14 — trading_enabled (pas running, qui reste toujours actif tant
    # que le process tourne desormais) : ce compteur mesure le temps de
    # TRADING actif, pas la duree de vie du process/moteur.
    if bot.trading_enabled:
        _mark_running_stop_and_accumulate()


# ─────────────────────────────────────────────────────────────────────────
#  TEMPS DE FONCTIONNEMENT REEL (exclut les periodes d arret)
# ─────────────────────────────────────────────────────────────────────────
# total_running_seconds (persiste en base) + running_since (horodatage du
# demarrage en cours, tant que le bot tourne). La duree affichee au client
# ne compte donc que le temps ou le bot a reellement tourne, jamais les
# periodes ou il etait arrete — contrairement a un simple "temps ecoule
# depuis le dernier reset".
def _mark_running_start():
    db.set_meta("running_since", db.now_iso())


def _mark_running_stop_and_accumulate():
    since = db.get_meta("running_since")
    if not since:
        return
    try:
        started = datetime.fromisoformat(since)
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        total = float(db.get_meta("total_running_seconds", "0")) + max(elapsed, 0)
        db.set_meta("total_running_seconds", str(total))
    except Exception as e:
        print(f"[uptime] Erreur calcul temps de fonctionnement: {e}")
    finally:
        db.set_meta("running_since", "")


def _get_running_seconds() -> float:
    """Temps de fonctionnement cumule, y compris la session en cours si le
    bot tourne actuellement (sans attendre un arret pour la comptabiliser)."""
    total = float(db.get_meta("total_running_seconds", "0"))
    since = db.get_meta("running_since")
    if since:
        try:
            started = datetime.fromisoformat(since)
            total += max((datetime.now(timezone.utc) - started).total_seconds(), 0)
        except Exception:
            pass
    return total


# ─────────────────────────────────────────────────────────────────────────
#  AUTO-DEMARRAGE PERSISTANT (independant de la page web)
# ─────────────────────────────────────────────────────────────────────────
# Le bot tourne cote serveur (dans ce process), pas dans le navigateur : une
# fois lance, il continue de tourner meme navigateur ferme. Pour qu il
# redemarre TOUT SEUL apres un redeploiement/redemarrage Railway (sans
# intervention manuelle sur la page web), on persiste un etat souhaite
# ("running"/"stopped") en base, mis a jour par /api/bot/start et
# /api/bot/stop. Au boot du process, on relit cet etat :
#   - "running" (valeur par defaut, y compris au tout premier deploiement)
#     -> demarrage automatique si la cle/wallet sont configures
#   - "stopped" (l utilisateur a explicitement clique ARRETER) -> reste
#     arrete tant qu il ne clique pas DEMARRER, meme apres un redeploiement.
def _auto_start_if_desired():
    # v4.14 — SUR DEMANDE EXPLICITE : le MOTEUR (collecte de prix,
    # indicateurs, WebSocket, gestion des positions ouvertes) doit tourner
    # en continu des que le process demarre, INDEPENDAMMENT du dernier etat
    # "running"/"stopped" choisi par l utilisateur — cet etat persiste ne
    # controle desormais plus que l ouverture de NOUVEAUX trades.
    if not cfg.get("PRIVATE_KEY") or not cfg.get("WALLET_ADDRESS"):
        _push_log("warn", "Moteur non demarre : cle API / wallet Hyperliquid non configures. Configurez-les puis redemarrez le service.")
        return
    bot.start_engine()
    _push_log("ok", "Moteur demarre (collecte de prix/indicateurs, WebSocket) — actif en continu.")

    desired = db.get_meta("bot_desired_state", "running")
    if desired != "running":
        _push_log("info", "Trading non active automatiquement (dernier etat : ARRETE manuellement). Le moteur tourne, mais aucun nouveau trade ne s ouvrira tant que DEMARRER n est pas reclique.")
        return
    bot.start()
    _mark_running_start()
    _push_log("ok", "Trading active automatiquement (etat persistant : en cours d execution).")


_auto_start_if_desired()


# ─────────────────────────────────────────────────────────────────────────
#  AUTHENTIFICATION
# ─────────────────────────────────────────────────────────────────────────
class AuthBody(BaseModel):
    email: str
    password: str


def require_user(authorization: Optional[str] = Header(None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Authentification requise")
    token = authorization.split(" ", 1)[1]
    email = auth.decode_token(token)
    if not email:
        raise HTTPException(401, "Token invalide ou expire")
    # v4.264 — le compte doit toujours exister (un token d un compte supprime
    # ne donne plus acces au bot).
    if not db.get_user_by_email(email):
        raise HTTPException(401, "Compte inconnu")
    return email


@app.post("/api/register")
def register(body: AuthBody):
    # Un seul compte proprietaire pour ce bot — l inscription se ferme
    # d elle-meme des qu un premier compte existe (evite qu un tiers
    # s inscrive et prenne le controle du bot si l URL fuite).
    if db.user_count() > 0:
        raise HTTPException(403, "Inscription fermee — un compte existe deja sur cette instance")
    if len(body.password) < 8:
        raise HTTPException(400, "Mot de passe trop court (8 caracteres minimum)")
    if db.get_user_by_email(body.email):
        raise HTTPException(400, "Ce compte existe deja")
    db.create_user(body.email, auth.hash_password(body.password))
    return {"ok": True}


@app.post("/api/login")
def login(body: AuthBody):
    user = db.get_user_by_email(body.email)
    if not user or not auth.verify_password(body.password, user["password_hash"]):
        raise HTTPException(401, "Email ou mot de passe incorrect")
    token = auth.create_token(body.email)
    return {"token": token, "email": body.email}


@app.post("/api/logout")
def logout(email: str = Depends(require_user)):
    # JWT sans etat : rien a invalider cote serveur, le client oublie le token.
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────
#  HELPERS DE MAPPING (bot_engine <-> contrat API)
# ─────────────────────────────────────────────────────────────────────────
def _mask(secret: Optional[str]) -> str:
    if not secret:
        return ""
    return "****" + secret[-4:] if len(secret) > 4 else "****"


def _public_config() -> Dict[str, Any]:
    last_times = [s.last_price_time for s in bot.states.values() if s.last_price_time]
    return {
        "trading_mode": cfg.get("MODE", "paper"),
        "fees_in_stats": bool(cfg.get("FEES_IN_STATS", 1)),                       # v4.355
        "fee_round_trip_pct": float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)),
        "profile": cfg.get("PROFILE", "swing"),
        "position_pct": cfg.get("POSITION_SIZE_PCT"),
        # v4.10 — moteur ASYMETRIQUE : SL en % de E (perte $ plafonnee,
        # independante du levier), TP en % de mouvement de prix (gain $
        # amplifie par le levier). max_loss_usd/quick_profit_usd = valeurs $
        # informatives a titre indicatif (capital courant, levier x1 pour le TP).
        # Utiliser sl_pct_of_e / ttp_arm1_price_pct pour les valeurs reelles.
        "max_loss_usd": round(cfg["CAPITAL_USD"] * cfg["POSITION_SIZE_PCT"] / 100 * cfg.get("SL_PCT_OF_E", 1.0) / 100, 4),
        "quick_profit_usd": round(cfg["CAPITAL_USD"] * cfg["POSITION_SIZE_PCT"] / 100 * cfg.get("TTP_ARM1_PRICE_PCT", 1.0) / 100, 4),
        "sl_pct_of_e": cfg.get("SL_PCT_OF_E", 1.0),
        "ttp_arm1_price_pct": cfg.get("TTP_ARM1_PRICE_PCT", 1.0),
        "ttp_lock1_price_pct": cfg.get("TTP_LOCK1_PRICE_PCT", 0.8),
        "ttp_arm2_price_pct": cfg.get("TTP_ARM2_PRICE_PCT", 1.3),
        "ttp_trail_gap_price_pct": cfg.get("TTP_TRAIL_GAP_PRICE_PCT", 0.3),
        "max_open_trades": cfg.get("MAX_OPEN_TRADES", 15),
        "auto_activate_confidence_pct": cfg.get("AUTO_ACTIVATE_CONFIDENCE_PCT", 80.0),
        "active_coins": cfg.get("ACTIVE_COINS") or SUPPORTED_TICKERS,
        "manual_exclude_coins": cfg.get("MANUAL_EXCLUDE_COINS", []),
        "supported_coins": SUPPORTED_TICKERS,
        "wallet": cfg.get("WALLET_ADDRESS", ""),
        "api_key": _mask(cfg.get("PRIVATE_KEY", "")),
        "finnhub_key": _mask(cfg.get("FINNHUB_API_KEY", "")),
        "filter_hours": cfg.get("CRYPTO_OFFPEAK_ENABLED", True),
        "filter_weekend": bool(cfg.get("FOREX_SYMBOLS")),
        "filter_macro": cfg.get("CPI_BLACKOUT_ENABLED", True),
        "accumulation_enabled": cfg.get("ACCUMULATION_ENABLED", False),
        "accumulation_require_trend_confirm": cfg.get("ACCUMULATION_REQUIRE_TREND_CONFIRM", False),
        "accumulation_max_trades": cfg.get("ACCUMULATION_MAX_TRADES", 3),
        "accumulation_proximity_pct": cfg.get("ACCUMULATION_PROXIMITY_PCT", 1.0),
        "sl_ttp_adaptive_enabled": cfg.get("SL_TTP_ADAPTIVE_ENABLED", False),
        "funding_mode_enabled": cfg.get("FUNDING_MODE_ENABLED", False),
        "funding_mode_live_allowed": cfg.get("FUNDING_MODE_LIVE_ALLOWED", False),
        "strategy_mode_override": cfg.get("STRATEGY_MODE_OVERRIDE", {
            "forex": None, "accumulation": None, "funding_contrarian": None, "spot_accumulation": None,
        }),
        "strategy_trading_enabled": cfg.get("STRATEGY_TRADING_ENABLED", {
            "forex": True, "accumulation": True, "funding_contrarian": True, "spot_accumulation": True,
        }),
        "require_sr_ema200_separation": cfg.get("REQUIRE_SR_EMA200_SEPARATION", True),
        "unified_require_sr_amplitude": cfg.get("UNIFIED_REQUIRE_SR_AMPLITUDE", False),
        "unified_simplified_mode": cfg.get("UNIFIED_SIMPLIFIED_MODE", True),
        "unified_full_simplified_mode": cfg.get("UNIFIED_FULL_SIMPLIFIED_MODE", True),
        "ttp_trend_hold_filter_enabled": cfg.get("TTP_TREND_HOLD_FILTER_ENABLED", True),
        "unified_require_adx_confirm": cfg.get("UNIFIED_REQUIRE_ADX_CONFIRM", False),
        "ttp_dynamic_from_arm1": cfg.get("TTP_DYNAMIC_FROM_ARM1", True),
        "spot_accum_enabled": cfg.get("SPOT_ACCUM_ENABLED", False),
        "spot_accum_sl_enabled": cfg.get("SPOT_ACCUM_SL_ENABLED", False),
        "spot_accum_require_adx_confirm": cfg.get("SPOT_ACCUM_REQUIRE_ADX_CONFIRM", False),
        "accumulation_reversal_exit_enabled": cfg.get("ACCUMULATION_REVERSAL_EXIT_ENABLED", True),
        "spot_accum_hard_sl_enabled": cfg.get("SPOT_ACCUM_HARD_SL_ENABLED", True),
        "accumulation_active_coins": cfg.get("ACCUMULATION_ACTIVE_COINS"),
        "funding_active_coins": cfg.get("FUNDING_ACTIVE_COINS"),
        "spot_accum_active_coins": cfg.get("SPOT_ACCUM_ACTIVE_COINS"),
        "ai_continuous": db.get_config_override("ai_continuous", False),
        "running": bot.trading_enabled,
        "is_running": bot.trading_enabled,
        "engine_running": bot.running,  # v4.14 — moteur (collecte/WS), toujours actif independamment du trading
        "started_at": db.get_meta("running_since") or None,
        "last_scan": max(last_times).isoformat() if last_times else None,
        "ws_connected": bot.info is not None,
        "ws_healthy": bot._is_ws_healthy() if bot.info is not None else False,
        "offpeak_hour_start": cfg.get("CRYPTO_OFFPEAK_HOUR_START_UTC", 21),
        "offpeak_hour_end": cfg.get("CRYPTO_OFFPEAK_HOUR_END_UTC", 23),
        "hyperliquid_configured": bool(cfg.get("PRIVATE_KEY") and cfg.get("WALLET_ADDRESS")),
    }


def _apply_and_persist(key: str, value):
    cfg[key] = value
    db.set_config_override(key, value)


def _analyze_confidence_calibration(min_samples: int = 15):
    """v4.2 — Calibration du score de confiance a partir des resultats REELS
    des trades clotures, plutot que de se fier a des poids choisis a la
    main dans le code. Pour chaque indicateur present dans
    confidence_breakdown (macd, bollinger, volume, ema200, ema_mid,
    momentum, consec, breakout), compare le taux de reussite des trades ou
    il etait confirme vs ceux ou il ne l etait pas :
      - Si l ecart (lift) est positif et mesure sur un echantillon
        suffisant dans les deux groupes (>= min_samples), l indicateur a
        vraiment un pouvoir predictif sur CE bot / CES marches -> son poids
        est augmente proportionnellement.
      - Si l ecart est nul/negatif, l indicateur n apporte rien de mesurable
        ici -> son poids diminue (mais ne tombe jamais a zero strict, pour
        eviter de l exclure definitivement sur un echantillon qui pourrait
        encore etre bruite).
      - Si l echantillon est insuffisant dans un des deux groupes, on ne
        touche PAS a son poids actuel (mieux vaut garder le defaut que de
        calibrer sur trop peu de donnees) et on le signale clairement.
    Le total de points redistribue entre indicateurs calibrables est
    preserve, pour que les seuils de confiance en % (65%, 75%, 85%...)
    gardent le meme ordre de grandeur apres calibration.
    """
    trades = db.get_all_closed_trades()
    rows = []
    for t in trades:
        bd = t.get("confidence_breakdown")
        pnl = t.get("pnl")
        if not bd or pnl is None:
            continue
        try:
            bd = json.loads(bd)
        except Exception:
            continue
        rows.append({"breakdown": bd, "win": pnl > 0})

    total = len(rows)
    overall_wins = sum(1 for r in rows if r["win"])
    overall_win_rate = round(overall_wins / total * 100, 1) if total else 0.0

    current_weights = cfg.get("CONFIDENCE_WEIGHTS", {})
    all_keys = set(current_weights.keys())
    for r in rows:
        all_keys |= set(r["breakdown"].keys())

    per_indicator = {}
    for key in sorted(all_keys):
        true_rows  = [r for r in rows if r["breakdown"].get(key) is True]
        false_rows = [r for r in rows if r["breakdown"].get(key) is False]
        n_true, n_false = len(true_rows), len(false_rows)
        wr_true  = round(sum(1 for r in true_rows if r["win"]) / n_true * 100, 1) if n_true else None
        wr_false = round(sum(1 for r in false_rows if r["win"]) / n_false * 100, 1) if n_false else None
        enough_data = n_true >= min_samples and n_false >= min_samples
        lift = round(wr_true - wr_false, 1) if enough_data else None
        per_indicator[key] = {
            "current_weight": current_weights.get(key, 0),
            "n_true": n_true, "n_false": n_false,
            "win_rate_true": wr_true, "win_rate_false": wr_false,
            "lift_pts": lift, "enough_data": enough_data,
        }

    calibratable = [k for k, v in per_indicator.items() if v["enough_data"]]
    new_weights = dict(current_weights)
    if calibratable:
        pool = sum(current_weights.get(k, 0) for k in calibratable)
        raw = {k: max(per_indicator[k]["lift_pts"], 0) + 0.5 for k in calibratable}
        raw_total = sum(raw.values())
        for k in calibratable:
            new_weights[k] = round(raw[k] / raw_total * pool, 1) if raw_total > 0 else current_weights.get(k, 0)
    for k, v in per_indicator.items():
        v["suggested_weight"] = new_weights.get(k, v["current_weight"])

    return {
        "total_closed_trades": len(trades),
        "trades_with_breakdown": total,
        "overall_win_rate": overall_win_rate,
        "min_samples_required": min_samples,
        "indicators": per_indicator,
        "current_weights": current_weights,
        "suggested_weights": new_weights,
        "ready_to_calibrate": len(calibratable) > 0,
    }


def _analyze_confidence_by_asset(min_trades: int = 5):
    """v4.4 — Probabilite de reussite REELLE par actif, calculee a partir de
    l historique des trades clotures (pas une estimation theorique). Pour
    chaque actif ayant deja des trades clotures : nombre de trades, taux de
    reussite, PnL net, confiance moyenne a l entree. min_trades est
    ajustable dynamiquement (parametre de requete) : plus il est bas, plus
    d actifs apparaissent tot, mais avec un echantillon moins fiable."""
    trades = db.get_all_closed_trades()
    by_coin = {}
    for t in trades:
        pnl = t.get("pnl")
        coin = t.get("coin")
        if pnl is None or not coin:
            continue
        by_coin.setdefault(coin, []).append(t)

    results = []
    for coin, rows in by_coin.items():
        n = len(rows)
        wins = [r for r in rows if (r.get("pnl") or 0) > 0]
        win_rate = round(len(wins) / n * 100, 1) if n else 0.0
        net = round(sum(r.get("pnl") or 0 for r in rows), 2)
        confs = [r.get("confidence") for r in rows if r.get("confidence") is not None]
        avg_conf = round(sum(confs) / len(confs), 1) if confs else None
        results.append({
            "coin": coin,
            "n_trades": n,
            "win_rate": win_rate,
            "net_pnl": net,
            "avg_confidence": avg_conf,
            "enough_data": n >= min_trades,
        })

    results.sort(key=lambda r: (r["enough_data"], r["win_rate"]), reverse=True)
    return {
        "min_trades_required": min_trades,
        "total_closed_trades": len(trades),
        "assets": results,
    }


def _open_positions() -> List[Dict[str, Any]]:
    out = []
    # v4.121 — SUR DEMANDE EXPLICITE : Accumulation a desormais son PROPRE
    # emplacement (bot.accum_states), sans quoi ses positions n apparaitraient
    # JAMAIS dans l interface (affichage "Trades ouverts" de tous les
    # onglets, alimente par cette fonction). Combine les deux sources —
    # slot_key identique entre les deux dicts, sans risque de collision
    # dans la liste de sortie (chaque position devient une entree separee).
    combined_states = list(bot.states.items()) + list(bot.accum_states.items())
    for slot_key, state in combined_states:
        pos = state.position
        if not pos:
            continue
        try:
            ticker = be.ticker_from_slot_key(slot_key)
            price = state.current_price or pos["entry"]
            if pos["type"] == "long":
                raw_price_move_pct = (price - pos["entry"]) / pos["entry"] * 100
            else:
                raw_price_move_pct = (pos["entry"] - price) / pos["entry"] * 100
            # v4.189 — historique : bot_engine.py compare ses SEUILS internes
            # (SL, TTP) au mouvement de prix BRUT, jamais leverage-ajuste —
            # le % affiche doit rester BRUT pour correspondre a la decision
            # reelle du bot.
            # v4.229 — tentative d unifier sur un pnl_pct amplifie par le
            # levier, cote bot_engine.py ET ici — ANNULEE en urgence (v4.231)
            # suite a un effet retroactif dangereux sur les positions deja
            # ouvertes au redeploiement (fermetures en cascade cote bot,
            # non repercutees cote Hyperliquid). bot_engine.py est revenu au
            # % BRUT pour ses seuils internes — cet affichage doit donc
            # rester coherent avec CETTE decision reelle, pas avec le ROE%
            # d Hyperliquid (le montant $ ci-dessous, lui, reste correct et
            # leverage-ajuste — seul le % redevient brut).
            # v4.325 — pnl_pct reste BRUT ici (comparable aux seuils internes) ; l interface
            # l affiche en % de marge (x levier) comme Hyperliquid, avec le % de prix a cote.
            leverage_for_pnl = pos.get("leverage", 1)
            pnl_pct = raw_price_move_pct
            pnl = pos["size"] * leverage_for_pnl * pnl_pct / 100

            # opened_at est stocke par bot_engine.py au format "%d/%m/%Y %H:%M:%S"
            # (francais, sans fuseau) — converti en ISO pour que new Date(...) le
            # parse correctement cote navigateur (ambigu sinon selon le moteur JS).
            # v3.2 — FIX : sans le "+00:00" explicite, le navigateur interprete
            # cette heure comme une heure LOCALE (pas UTC), decalant l affichage
            # de plusieurs heures selon le fuseau du visiteur (durees et heures
            # d ouverture incoherentes, ex: "0min" alors que l heure affichee
            # semblait ancienne).
            opened_at_iso = None
            try:
                opened_at_iso = datetime.strptime(pos["opened_at"], "%d/%m/%Y %H:%M:%S").replace(tzinfo=timezone.utc).isoformat()
            except Exception:
                pass

            # Complements (leverage, take_profit1/2) recuperes depuis la ligne DB
            # ouverte correspondante — calcules une seule fois a l entree, voir
            # bot_engine.py (emit "trade_opened").
            action = "LONG" if pos["type"] == "long" else "SHORT"
            leverage = cfg.get("LEVERAGE", 1)
            tp1 = tp2 = None
            try:
                # v4.159 — FIX BUG CRITIQUE : transmet desormais la
                # strategie exacte de CETTE position pour eviter de
                # recuperer par erreur le levier/TP d une position d un
                # AUTRE mode sur le meme coin+action (ex: Normal ET
                # Accumulation shorts simultanes sur le meme actif).
                trade_id = db.get_open_trade_id_by_coin_action(ticker, action, pos.get("strategy"))
                if trade_id:
                    rows = db.get_trades(limit=1000)
                    match = next((r for r in rows if r["id"] == trade_id), None)
                    if match:
                        leverage = match.get("leverage") or leverage
                        tp1 = match.get("take_profit1")
                        tp2 = match.get("take_profit2")
            except Exception as e:
                print(f"[_open_positions] Erreur enrichissement DB pour {ticker}: {e}")

            # v4.15 — Pic de PnL latent atteint jusqu ici pendant la vie du
            # trade (trailing principal ou protection anticipee, selon
            # lequel est actif) — visible dans le panneau "Trades ouverts".
            # v4.188 — FIX BUG CRITIQUE : Spot-Accum a son PROPRE traqueur de
            # pic (state.spot_accum_peak_pnl_pct), separe et JAMAIS mis a
            # jour via peak_pnl_usd/tier0_peak_pnl_usd (utilises par les
            # AUTRES modes uniquement) — donnait un pic errone/perime
            # (parfois INFERIEUR au PnL actuel, incoherent), confirme par
            # une position reelle observee (pic affiche +0.20% alors que le
            # PnL courant etait deja a +0.77%).
            # v4.241 — SUR DEMANDE EXPLICITE, FIX BUG CRITIQUE : ces 4
            # strategies partagent desormais TOUTES le meme mecanisme de
            # sortie unifie, qui met a jour EXCLUSIVEMENT
            # state.spot_accum_peak_pnl_pct — les autres champs (tier0/
            # tier1/absolu, lus dans la branche "else" ci-dessous) ne sont
            # plus jamais mis a jour pour Accumulation/Forex/Funding
            # depuis l unification, risquant d y afficher un pic obsolete
            # ou absent.
            # v4.301 — FIX BUG D AFFICHAGE : une position "top-down" (engine
            # == "mtf") a sa PROPRE gestion de sortie (_manage_mtf, SL/TP sur
            # la structure, breakeven a +1R, suiveur au-dela de +2R) —
            # totalement independante de state.spot_accum_armed / 
            # state.spot_accum_peak_pnl_pct, qui ne sont JAMAIS mis a jour
            # pour ce moteur (voir bot_engine.py, _manage_position_impl
            # retourne vers _manage_mtf avant d atteindre ce mecanisme).
            # Sans ce cas separe, le tableau de bord affichait a tort
            # "Trailing : pas encore arme" en boucle sur des trades top-down
            # deja passes en breakeven/suiveur depuis longtemps — confirme
            # par un cas reel (SL deja remonte au prix d entree +1R, pic en
            # cours depuis des heures, badge pourtant reste "pas encore
            # arme"). Utilise desormais le vrai pic (v4.301, voir
            # _manage_mtf) et l etat reel de breakeven/suiveur de CE trade.
            if pos.get("engine") == "mtf":
                peak_pnl_usd = (
                    state.peak_pnl_usd if state.peak_pnl_usd is not None
                    else state.absolute_peak_pnl_usd
                )
                pos_size = pos.get("size", 0)
                pos_leverage = pos.get("leverage", 1)
                peak_pnl_pct = (
                    round(peak_pnl_usd / (pos_size * pos_leverage) * 100, 3)
                    if peak_pnl_usd is not None and pos_size and pos_leverage
                    else None
                )
            elif pos.get("strategy") in ("spot_accumulation", "accumulation", "forex", "funding_contrarian"):
                peak_pnl_pct = round(state.spot_accum_peak_pnl_pct, 3) if state.spot_accum_peak_pnl_pct is not None else None
                # v4.231 — ROLLBACK URGENT de v4.229 (voir bot_engine.py) :
                # spot_accum_peak_pnl_pct est de nouveau un % BRUT — la
                # multiplication par le levier redevient necessaire ici.
                peak_pnl_usd = (
                    round(pos.get("size", 0) * pos.get("leverage", 1) * peak_pnl_pct / 100, 4)
                    if peak_pnl_pct is not None else None
                )
            else:
                # v4.18 — priorite tier1 > tier0 > pic absolu (des le 1er cycle en
                # profit, meme sous 0.5%) — voir close_position pour la meme logique.
                peak_pnl_usd = (
                    state.peak_pnl_usd if state.peak_pnl_usd is not None
                    else state.tier0_peak_pnl_usd if state.tier0_peak_pnl_usd is not None
                    else state.absolute_peak_pnl_usd
                )
                # v4.231 — ROLLBACK URGENT de v4.229 : peak_pnl_usd reste en
                # dollars reels (incluant le levier) — diviser par
                # (size*leverage) redonne le % BRUT, coherent avec le
                # pnl_pct BRUT restaure dans bot_engine.py.
                pos_size = pos.get("size", 0)
                pos_leverage = pos.get("leverage", 1)
                peak_pnl_pct = (
                    round(peak_pnl_usd / (pos_size * pos_leverage) * 100, 3)
                    if peak_pnl_usd is not None and pos_size and pos_leverage
                    else None
                )

            out.append({
                "id": slot_key,
                "coin": ticker,
                "action": action,
                "entry_price": pos["entry"],
                "current_price": price,
                "size": pos["size"],
                "size_usdc": round(pos["size"], 2),
                "leverage": leverage,
                "stop_loss": pos["sl"],
                "take_profit1": tp1,
                "take_profit2": tp2,
                "opened_at": opened_at_iso,
                "pnl": round(pnl, 4),
                "pnl_pct": round(pnl_pct, 3),
                "roe_pct": round(pnl_pct * (leverage_for_pnl or 1), 3),  # v4.324 : % de MARGE (mouvement de prix x levier), affichage seul
                # v4.293 — rapprochement avec Hyperliquid (positions live)
                "swing": bool(pos.get("mtf_swing")),     # v4.359 : position du profil Swing
                "pnl_hyperliquid": pos.get("hl_unrealized_pnl"),
                "hl_sync_age_sec": round(time.time() - pos["hl_sync_ts"]) if pos.get("hl_sync_ts") else None,
                "fees_est": round(pos["size"] * pos.get("leverage", 1) * 0.0009, 4),
                "pnl_net_est": round(pnl - pos["size"] * pos.get("leverage", 1) * 0.0009, 4),
                "peak_pnl": round(peak_pnl_usd, 4) if peak_pnl_usd is not None else None,
                "peak_pnl_pct": peak_pnl_pct,
                # v4.61 — SUR DEMANDE EXPLICITE : diagnostic precis du
                # mecanisme de trailing REELLEMENT actif sur ce trade, pour
                # eviter de devoir deviner ou chercher dans les logs bruts
                # (cas observe : pic affiche de 1.32% sans sortie declenchee
                # malgre un trailing dynamique cense s armer a 1%).
                "tp_stage": state.tp_stage,  # 0=aucun, 1=arme (tier1)
                "effective_mode": pos.get("effective_mode", "paper"),  # v4.90 — mode reel de CE trade
                # v4.301 — champs dedies au moteur top-down : distincts de
                # spot_accum_armed (jamais mis a jour pour ce moteur, voir
                # plus haut) — reflete l etat REEL de _manage_mtf sur ce
                # trade precis (SL deja remonte a l entree ? suiveur actif ?).
                "mtf_engine": pos.get("engine") == "mtf",
                "mtf_be_done": pos.get("mtf_be_done", False),
                "mtf_target": pos.get("tp"),
                # v4.336 — SL dynamique Forex : niveau courant, pic et etat (affichage)
                "mtf_lock_fraction": cfg.get("MTF_LOCK_FRACTION", 0.5),  # v4.340
                "dsl_on": bool(pos.get("strategy") == "forex" and cfg.get("FOREX_DYNAMIC_SL", 1)),
                "dsl_sl": pos.get("dsl_sl"),
                "dsl_peak": pos.get("dsl_peak"),
                "dsl_arm_pct": cfg.get("FOREX_TTP_ARM_PCT"),
                "spot_accum_armed": state.spot_accum_armed,  # v4.62 — FIX : Spot-Accum a son propre armement, separe de tp_stage
                "spot_accum_arm_pct_used": (cfg.get("FOREX_TTP_ARM_PCT") if pos.get("strategy") == "forex" else cfg.get("SPOT_ACCUM_TTP_ARM_PCT")),  # v4.63 — seuil REELLEMENT lu, pour verifier sans deviner
                "spot_accum_peak_pnl_pct_internal": round(state.spot_accum_peak_pnl_pct, 3) if state.spot_accum_peak_pnl_pct is not None else None,
                "tier0_armed": state.tier0_armed,
                # v4.241 — SUR DEMANDE EXPLICITE, FIX BUG D AFFICHAGE : ces
                # 4 strategies partagent desormais TOUTES le meme mecanisme
                # de sortie unifie (state.spot_accum_armed), pas seulement
                # "spot_accumulation" — l ancienne condition affichait a
                # tort "aucun tier arme" pour Accumulation/Forex/Funding,
                # meme quand un pic avait reellement arme le trailing
                # (confirme par un cas reel : PENDLE short, pic +0.84%,
                # jamais montre comme arme).
                "peak_source": "spot_accum" if pos.get("strategy") in ("spot_accumulation", "accumulation", "forex", "funding_contrarian") else ("tier1" if state.peak_pnl_usd is not None else ("tier0" if state.tier0_peak_pnl_usd is not None else "absolu (aucun tier arme)")),
                # v4.243 — SUR DEMANDE EXPLICITE : tracabilite explicite du
                # mecanisme ayant valide cette entree (flirt, cassure
                # fraiche, volume, cassure ratee, etoile filante, pression
                # directionnelle, signal standard) — memorise a l ouverture,
                # jamais recalcule apres coup.
                "entry_mechanism": pos.get("entry_mechanism", "Non enregistré (position antérieure à ce suivi)"),
                "computed_exit_threshold_pct": (
                    round(peak_pnl_pct - cfg.get("TTP_DYNAMIC_TRAIL_GAP_PCT", 0.5), 3)
                    if state.tp_stage == 1 and peak_pnl_pct is not None and cfg.get("TTP_DYNAMIC_FROM_ARM1", True)
                    else None
                ),
                # v4.30 — seuils SL/TTP REELLEMENT appliques a CE trade (fixes
                # ou adaptatifs a l ATR, figes a l ouverture) — voir bot_engine.py
                # _finalize_open, stockes sur la position elle-meme.
                "sl_pct_used": pos.get("sl_pct_of_e"),
                "ttp_arm1_pct_used": pos.get("ttp_arm1_pct"),
                "ttp_lock1_pct_used": pos.get("ttp_lock1_pct"),
                "ttp_arm2_pct_used": pos.get("ttp_arm2_pct"),
                "ttp_gap_pct_used": pos.get("ttp_gap_pct"),
                "adaptive_sl_ttp": pos.get("adaptive_sl_ttp", False),
                "strategy": pos.get("strategy", "forex"),  # v4.34 — FIX : jamais expose ici avant
                "target_price": pos.get("target_price"),  # v4.47 — objectif Spot-Accum (modifiable)
                "trailing_arm_price": pos.get("trailing_arm_price"),  # v4.49 — seuil structurel d'armement du trailing (modifiable)
            })
        except Exception as e:
            print(f"[_open_positions] Erreur sur la position {slot_key}, ignoree pour cette reponse: {e}")
            continue
    return out


def _trade_row_to_signal(row: Dict[str, Any]) -> Dict[str, Any]:
    # v4.185 — historique : calculait le % amplifie par le levier.
    # v4.250 — SUR DEMANDE EXPLICITE, FIX BUG CRITIQUE : jamais inclus dans
    # le rollback d urgence (v4.231, voir bot_engine.py) qui est revenu au
    # % BRUT pour les positions OUVERTES — creant une incoherence : le
    # meme declenchement (plafond immediat a 0.5% brut) s affichait
    # correctement en position ouverte, mais AMPLIFIE PAR LE LEVIER une
    # fois passe en historique (confirme par un cas reel : plusieurs
    # "STOP LOSS (plafond immediat)" Spot-Accum affichant -2.5% a -3.5%
    # au lieu des ~0.5% reellement declenches, sur des trades a levier
    # x5). Retire la multiplication, coherent avec le % BRUT partout.
    exit_pnl_pct = None
    try:
        entry_p = row["entry_price"]
        exit_p = row["exit_price"]
        if entry_p and exit_p:
            raw_move_pct = ((exit_p - entry_p) / entry_p * 100) if row["action"] == "LONG" else ((entry_p - exit_p) / entry_p * 100)
            exit_pnl_pct = round(raw_move_pct, 3)
    except (TypeError, KeyError, ZeroDivisionError):
        pass
    return {
        "id": row["id"],
        "coin": row["coin"],
        "action": row["action"],
        "confidence": row["confidence"],
        "leverage": row["leverage"],
        "position_size": row["position_size_pct"],
        "risk_reward": row["risk_reward"],
        "timeframe": row["timeframe"],
        "entry": row["entry_price"],
        "price": row["entry_price"],
        "rsi": row["rsi"] if "rsi" in row.keys() else None,
        "entry_reasons": row["entry_reasons"] if "entry_reasons" in row.keys() else None,
        "stop_loss": row["stop_loss"],
        "take_profit1": row["take_profit1"],
        "take_profit2": row["take_profit2"],
        "created_at": row["created_at"],
        "closed_at": row["closed_at"],
        "exit_price": row["exit_price"],
        "pnl": row["pnl"],
        "pnl_pct": exit_pnl_pct,
        "roe_pct": (round(exit_pnl_pct * (row["leverage"] or 1), 3) if exit_pnl_pct is not None else None),  # v4.324 : % de marge, affichage seul
        "reason": row["reason"],
        "strategy": row["strategy"] if "strategy" in row.keys() else "forex",
        "pnl_net": (round(_row_pnl(dict(row)), 4) if row["pnl"] is not None else None),       # v4.358 : net de frais (si FEES_IN_STATS)
        "fee_est": (round(_trade_fee_usd(dict(row)), 4) if row["pnl"] is not None else None),
        "peak_pnl": row["peak_pnl"] if "peak_pnl" in row.keys() else None,
        "peak_pnl_pct": row["peak_pnl_pct"] if "peak_pnl_pct" in row.keys() else None,
        "size_usd": row["size_usd"] if "size_usd" in row.keys() else None,
        "sl_pct_used": row["sl_pct_used"] if "sl_pct_used" in row.keys() else None,
        "ttp_arm1_pct_used": row["ttp_arm1_pct_used"] if "ttp_arm1_pct_used" in row.keys() else None,
        "adaptive_sl_ttp": bool(row["adaptive_sl_ttp"]) if "adaptive_sl_ttp" in row.keys() and row["adaptive_sl_ttp"] is not None else False,
        # v4.294 — resultat REEL Hyperliquid (trades live)
        "trade_mode": row["trade_mode"] if "trade_mode" in row.keys() else None,
        "pnl_real_hl": row["pnl_real_hl"] if "pnl_real_hl" in row.keys() else None,
        "fees_real": row["fees_real"] if "fees_real" in row.keys() else None,
        "pnl_net_real": (row["pnl_real_hl"] - row["fees_real"])
                        if "pnl_real_hl" in row.keys() and row["pnl_real_hl"] is not None and row["fees_real"] is not None else None,
        "fills_status": row["fills_status"] if "fills_status" in row.keys() else None,
    }


# ─────────────────────────────────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────────────────────────────────
class ConfigBody(BaseModel):
    trading_mode: Optional[str] = None
    position_pct: Optional[float] = None
    # v4.0 — champs legacy en $, encore acceptes pour compat avec l interface
    # actuelle : convertis a la volee en % de mouvement de prix (voir put_config).
    max_loss_usd: Optional[float] = None
    quick_profit_usd: Optional[float] = None
    # v4.9 — nouveaux champs natifs, en % de MOUVEMENT DE PRIX (a privilegier)
    sl_pct_of_e: Optional[float] = None
    ttp_arm1_price_pct: Optional[float] = None
    ttp_lock1_price_pct: Optional[float] = None
    ttp_arm2_price_pct: Optional[float] = None
    ttp_trail_gap_price_pct: Optional[float] = None
    max_open_trades: Optional[int] = None
    auto_activate_confidence_pct: Optional[float] = None
    wallet: Optional[str] = None
    api_key: Optional[str] = None
    active_coins: Optional[List[str]] = None


# v3.2 — Reglages avances : whitelist de parametres de STRATEGIE surs a
# exposer/editer librement depuis l interface (indicateurs, filtres,
# session, confiance...). Volontairement separee des reglages "structurels"
# (SYMBOLS, cles API, wallet...) qui ont deja leurs propres formulaires
# dedies et securises — pas question de les rendre modifiables via un
# simple champ numerique generique.
ADVANCED_SETTINGS = {
    "RSI_PERIOD":              {"label": "RSI - Periode",                     "default": 14},
    # v4.266 — flux de transactions (Spot-Accum / Accumulation)
    "ENTRY_FLOW_CONFIRM_MIN_PRESSURE": {"label": "Flux - confirmation exigee a l entree (0 = desactivee, ex: 0.1)", "default": 0.0},
    "ENTRY_FLOW_CONTRADICTION_THRESHOLD": {"label": "Flux - veto si pression contraire au-dela de", "default": 0.3},
    "TRADE_FLOW_WINDOW_SEC":   {"label": "Flux - fenetre d analyse (secondes)", "default": 180},
    # v4.268 — TTP Funding
    "FUNDING_TTP_ARM_PCT":       {"label": "Funding - TTP armement (% de prix)", "default": 0.5},
    # v4.351 — filtre de qualite du marche de Funding (pose en v4.317, jusqu ici modifiable seulement dans le code)
    "FUNDING_MAX_ACTIVITY_RATIO": {"label": "Funding - plafond d activite du marche (x l habitude ; 0 = AUCUN plafond). Au-dela, l entree est refusee ('marche trop actif')", "default": 1.1},
    "FUNDING_MAX_SPREAD_PCT":     {"label": "Funding - plafond de spread (% du prix ; 0 = AUCUN plafond). Au-dela, l entree est refusee ('spread trop large')", "default": 0.02},
    # v4.276 — regime de marche et plages horaires
    "MARKET_REGIME_FILTER_ENABLED": {"label": "Regime de marche - filtre actif (1 = oui, 0 = non)", "default": 0},
    "MARKET_REGIME_BREADTH_PCT": {"label": "Regime de marche - % minimal d actifs dans le meme sens", "default": 60},
    "SITUATION_RULES_ENABLED":         {"label": "Situations de marche fond 1h x court terme 5 min (1) ou regime global (0)", "default": 1},
    "ENTRY_ENGINE_MTF":                {"label": "Moteur TOP-DOWN multi-unites de temps pour Spot-Accum / Accumulation (1/0)", "default": 1},
    "MTF_USE_DAILY":                   {"label": "Top-down - unite majeure Daily (1) ou H4 (0)", "default": 0},
    "MTF_USE_H1":                      {"label": "Top-down - unite du signal H1 (1) ou M15 (0)", "default": 0},
    "MTF_SCENARIO_ON":                 {"label": "Top-down - fourchette et scenario argumente affiches et enregistres (information, 1/0)", "default": 1},
    "MTF_RANGE_BARS":                  {"label": "Top-down - fourchette : nombre de bougies Daily (10 a 60)", "default": 20},
    "ZONEORD_ON":                      {"label": "Ordres sur zone - le bot programme un rebond sur le support / la résistance Daily qu'il vient de quitter, dans le sens de la tendance (1/0)", "default": 1},
    "ZONEORD_REC_TREND_H1":            {"label": "Ordres sur zone (fenêtre récente) : le sens autorisé suit la tendance H1 (1) au lieu de la tendance Daily (0) — le Daily reste affiché", "default": 1},
    "ZONEORD_REC_GRACE_H":             {"label": "Ordres sur zone (fenêtre récente) : grâce avant annulation « le niveau n'est plus dans la fenêtre » (heures depuis la création ; 0 = annuler tout de suite)", "default": 2.0},
    "ZONEORD_RECENT_ON":               {"label": "Ordres sur zone - lecture de la FENÊTRE RÉCENTE (1 : sommet / base des dernières heures en bougies 15 min) ou zones H4 / Daily (0)", "default": 1},
    "ZONEORD_TREND_D1_STRUCT":         {"label": "Mode tendance - 1 = exige aussi un Daily favorable en STRUCTURE (sommets et creux dans le sens du trade, comme la fiche actif), 0 = critère de moyennes seul (avant v4.658)", "default": 1},
    "ZONEORD_TREND_ON":                {"label": "Ordres sur zone - MODE TENDANCE (H1, H4 et Daily alignées dans le sens du trade) : 1 = actif, 0 = désactivé (retour au stop et à l'objectif normaux)", "default": 1},
    "ZONEORD_TREND_SL_PCT":            {"label": "Mode tendance - stop minimal en % du prix (le stop du plan est conservé s'il est plus large)", "default": 2.0},
    "ZONEORD_TREND_TP_PCT":            {"label": "Mode tendance - objectif en % du prix (le trade continue ensuite avec le suiveur)", "default": 6.0},
    "ZONEORD_TREND_LOCK_ARM":          {"label": "Mode tendance - le verrou s'active dès que le gain maximal atteint N % du prix (v4.620 : 2,0 ; avant : 1,5)", "default": 2.0},
    "ZONEORD_TREND_LOCK_FRAC":         {"label": "Mode tendance - part du gain maximal garantie par le verrou (0,5 = 50 %)", "default": 0.5},
    "ZONEORD_TREND_LOCK2_ARM":         {"label": "Mode tendance - second palier du verrou : dès que le gain maximal (prix) atteint N % (v4.628 : 4,0 ; 0 = désactivé)", "default": 4.0},
    "ZONEORD_TREND_LOCK2_FRAC":        {"label": "Mode tendance - part du gain maximal garantie après le second palier (0,8 = 80 %)", "default": 0.8},
    "ZONEORD_TREND_HOLD_H":            {"label": "Mode tendance - durée maximale en heures (un trade en gain passe sur le suiveur au lieu d'être coupé)", "default": 24},
    "ZONEORD_TREND_NO_PEAKLOCK":       {"label": "Mode tendance - 1 = pas de verrou du pic à 80 % (le verrou du mode tendance seul protège), 0 = verrou du pic actif", "default": 1},
    "ZONEORD_REC_HOURS":               {"label": "Ordres sur zone (fenêtre récente) - durée de la fenêtre en heures", "default": 10},
    "ZONEORD_REC_MIN_VISITS":          {"label": "Ordres sur zone (fenêtre récente) - visites minimales du sommet / de la base (2 : un pic isolé ne compte pas)", "default": 2},
    "ZONEORD_REC_MERGE_ATR":           {"label": "Ordres sur zone (fenêtre récente) - deux sommets (ou bases) à moins de N x ATR 15 min forment un même niveau", "default": 0.6},
    "ZONEORD_REC_ZONE_WIDTH_ATR":      {"label": "Ordres sur zone (fenêtre récente) - largeur maximale d'un niveau en ATR 15 min", "default": 2.0},
    "ZONEORD_REC_MAX_DIST_FRAC":       {"label": "Ordres sur zone (fenêtre récente) - distance maximale du prix au niveau, en part de la hauteur de la fenêtre (0,6 = 60 %)", "default": 0.6},
    "ZONEORD_REC_MIN_RANGE_ATR":       {"label": "Ordres sur zone (fenêtre récente) - hauteur minimale de la fenêtre en ATR 15 min (sinon : bruit, pas d'ordre)", "default": 6.0},
    "ZONEORD_REC_SL_ATR":              {"label": "Ordres sur zone (fenêtre récente) - stop au-delà du niveau de N x ATR 15 min", "default": 1.0},
    "ZONEORD_JOURNAL_ON":              {"label": "Ordres sur zone - journal du contexte à l'entrée : tendance H1, panier, flux 5/15/30 min, positions déjà ouvertes dans le même sens (1/0 ; v4.602, observation seule)", "default": 1},
    "ZONEORD_M15_COUNTER_BLOCK":       {"label": "Ordres sur zone - pas d'entrée contre la tendance M15 : vente si M15 haussier, achat si M15 baissier (1/0 ; v4.587)", "default": 1},
    "ZONEORD_REC_BREAK_ATR":           {"label": "Ordres sur zone (fenêtre récente) - niveau considéré cassé au-delà de N x ATR 15 min (ordre annulé)", "default": 1.0},
    "ZONEORD_REC_EXPIRY_H":            {"label": "Ordres sur zone (fenêtre récente) - un ordre non déclenché est annulé après N heures", "default": 4},
    "ZONEORD_LOCK_ON":                 {"label": "Ordres sur zone - verrou progressif du stop : le stop garantit une part du gain maximal (1/0)", "default": 1},
    "ZONEORD_LOCK_ARM_FRAC":           {"label": "Ordres sur zone - le verrou démarre quand le gain maximal atteint cette part de la distance à l'objectif (0,33 = un tiers)", "default": 0.33},
    "ZONEORD_LOCK_FRACTION":           {"label": "Ordres sur zone - part du gain maximal garantie par le stop (0,65 = 65 % ; entre 0,05 et 0,95)", "default": 0.65},
    "ZONEORD_HOLD_H":                  {"label": "Ordres sur zone - durée maximale d'une position en heures (0 = illimitée). En gain à l'échéance, le trade n'est pas coupé : le suiveur s'enclenche et il court tant qu'il progresse", "default": 6},
    "ZONEORD_LIVE":                    {"label": "Ordres sur zone - LIVE (1) ou paper (0). À passer à 1 seulement après avoir jugé les résultats paper", "default": 0},
    "ZONEORD_ZONE_MAX_WIDTH_ATR":      {"label": "Ordres sur zone - largeur maximale d'une zone en ATR Daily (évite qu'une consolidation forme une zone géante ; 0 = réglage Top-Down)", "default": 1.0},
    "ZONEORD_ZONE_H4":                 {"label": "Ordres sur zone - zones calculées sur le H4 (1, réactives : pivot confirmé en 8 h) ou sur le Daily (0, confirmé en 2 jours)", "default": 1},
    "ZONEORD_MIN_TOUCHES":             {"label": "Ordres sur zone - nombre minimal de contacts d'une zone (2 : un pic isolé ne forme pas une zone)", "default": 2},
    "ZONEORD_SL_MAX_ATR":              {"label": "Ordres sur zone - stop au plus à N x ATR Daily au-delà du bord de la zone (0 = au-delà de toute la zone)", "default": 1.0},
    "ZONEORD_MIN_DIST_ATR":            {"label": "Ordres sur zone - distance minimale du prix à la zone, en ATR Daily (0,1 : seul un prix déjà dans la zone est refusé)", "default": 0.1},
    "ZONEORD_MAX_DIST_ATR":            {"label": "Ordres sur zone - distance maximale du prix à la zone, en ATR Daily (1,5 ≈ ce que le prix parcourt en 2 jours ; un ordre plus loin est annulé au-delà de 1,5 fois cette valeur)", "default": 1.5},
    "ZONEORD_CONFIRM_PCT":             {"label": "Ordres sur zone - rebond de confirmation depuis le plus bas / haut après retour au niveau (%)", "default": 0.1},
    "ZONEORD_SL_BUFFER_ATR":           {"label": "Ordres sur zone - stop placé au-delà de la zone de N x ATR Daily", "default": 0.3},
    "ZONEORD_SL_MAX_PCT":              {"label": "Ordres sur zone - stop maximal accepté (% du prix) ; au-delà, pas d'ordre", "default": 6.0},
    "ZONEORD_MIN_RR":                  {"label": "Ordres sur zone - gain visé minimal en multiples du stop", "default": 1.5},
    "ZONEORD_TP_BUFFER_PCT":           {"label": "Ordres sur zone - objectif placé avant la zone opposée (tampon, % du prix)", "default": 0.3},
    "ZONEORD_MAX_RR":                  {"label": "Ordres sur zone - objectif plafonné à N fois le stop (ensuite le suiveur laisse courir)", "default": 4.0},
    "ZONEORD_NOTIONAL_USD":            {"label": "Ordres sur zone - taille de l'ordre (notionnel, $)", "default": 60.0},
    "ZONEORD_LEVERAGE":                {"label": "Ordres sur zone - levier", "default": 3},
    "WS_FAST_CTX_ON":                  {"label": "WebSocket - 1 = s'abonner aussi au canal fastAssetCtxs (remplaçant officiel de allMids, déprécié) pour les prix temps réel ; 0 = allMids seul (avant v4.663)", "default": 1},
    "WS_SOFT_RESUB_ON":                {"label": "WebSocket - 1 = si seul le flux de prix est muet (les autres messages arrivent), se réabonner au flux de prix avant de refaire toute la connexion ; 0 = reconnexion complète directe (avant v4.661)", "default": 1},
    "WS_SOFT_MAX_SEC":                 {"label": "WebSocket - silence du flux de prix (secondes) au-delà duquel on refait la connexion complète même si d'autres messages arrivent", "default": 30},
    "FICHEALERTE_ON":                  {"label": "Alerte de changement de couleur de la fiche (notification téléphone, lecture seule) - 1 = actif, 0 = désactivé", "default": 1},
    "FICHEALERTE_SCAN_SEC":            {"label": "Alerte couleur de la fiche - intervalle entre deux passages (secondes, 60 à 3600)", "default": 300},
    "FICHEALERTE_CONFIRM":             {"label": "Alerte couleur de la fiche - lectures consécutives nécessaires pour confirmer un changement (1 à 5)", "default": 2},
    "FICHEALERTE_LIVE_SCAN_SEC":       {"label": "Alerte couleur de la fiche - intervalle de relecture des actifs de tes trades LIVE ouverts (secondes, 60 à 3600)", "default": 120},
    "FICHEALERTE_CALM_ON":             {"label": "Repère « calme » des trades LIVE perdants : notification « situation inchangée / modifiée » (lecture seule) - 1 = oui, 0 = non", "default": 1},
    "FICHEALERTE_CALM_LEVEL1":         {"label": "Repère « calme » - 1er niveau de perte en % de PRIX contre l'entrée (0 = désactivé)", "default": 0.5},
    "FICHEALERTE_CALM_LEVEL2":         {"label": "Repère « calme » - 2e niveau de perte en % de PRIX contre l'entrée (0 = désactivé)", "default": 0.8},
    "FICHEALERTE_NET_PTS":             {"label": "Alerte couleur de la fiche - avantage net : écart de score minimal entre les deux sens (points, 1 à 12)", "default": 3.0},
    "FICHEALERTE_COOLDOWN_MIN":        {"label": "Alerte couleur de la fiche - délai minimal entre deux alertes du même actif et sens (minutes)", "default": 30},
    "TESTANA_ON":                      {"label": "Test Analyse Actifs (PAPER seulement : le vert de la fiche décide) - 1 = actif, 0 = désactivé", "default": 1},
    "TESTANA_NET_ON":                  {"label": "Test Analyse Actifs - ouvrir aussi quand un sens est « très favorable » (avantage net, non rouge) : 1 = oui, 0 = seulement le vert", "default": 1},
    "TESTANA_NET_PTS":                 {"label": "Test Analyse Actifs - écart de score minimal pour « très favorable » (points, 1 à 12)", "default": 3.0},
    "TESTANA_NOTIONAL_USD":            {"label": "Test Analyse Actifs - taille de l'ordre (notionnel, $)", "default": 60.0},
    "TESTANA_LEVERAGE":                {"label": "Test Analyse Actifs - levier", "default": 3},
    "TESTANA_MAX_OPEN":                {"label": "Test Analyse Actifs - nombre maximal de trades ouverts en même temps", "default": 8},
    "TESTANA_COOLDOWN_H":              {"label": "Test Analyse Actifs - délai (heures) avant de rouvrir le même actif et le même sens", "default": 2.0},
    "TESTANA_HOLD_TREND_H":            {"label": "Test Analyse Actifs - durée maximale du profil Tendance/Swing (heures)", "default": 72.0},
    "TESTANA_HOLD_SCALP_H":            {"label": "Test Analyse Actifs - durée maximale du profil Scalp/Auto zone (heures)", "default": 6.0},
    "CASSURE_ON": {"label": "Cassure de zone (PAPER seulement : cassure d'un niveau / rebond sur le niveau cassé) - 1 = actif, 0 = désactivé", "default": 1},
    "CASSURE_NOTIONAL_USD": {"label": "Cassure de zone - taille de l'ordre (notionnel, $)", "default": 60.0},
    "CASSURE_LEVERAGE": {"label": "Cassure de zone - levier", "default": 3},
    "CASSURE_MAX_OPEN": {"label": "Cassure de zone - nombre maximal de trades ouverts en même temps", "default": 3},
    "CASSURE_COOLDOWN_H": {"label": "Cassure de zone - délai (heures) avant de rouvrir le même actif et le même sens", "default": 4.0},
    "CASSURE_HOLD_H": {"label": "Cassure de zone - durée maximale (heures)", "default": 24.0},
    "CASSURE_ZONE_BARS": {"label": "Cassure de zone - nombre de bougies H1 cloturées qui forment l'accumulation", "default": 24},
    "CASSURE_ZONE_MAX_PCT": {"label": "Cassure de zone - largeur maximale de l'accumulation (% du prix)", "default": 3.5},
    "CASSURE_MARGE_PCT": {"label": "Cassure de zone - marge au-delà du niveau pour parler de cassure (% du prix)", "default": 0.15},
    "CASSURE_MAX_EXT_ATR": {"label": "Cassure de zone - distance maximale au niveau pour entrer au marché (en ATR H1)", "default": 1.5},
    "CASSURE_SL_ATR": {"label": "Cassure de zone - stop au-delà du niveau cassé (en ATR H1)", "default": 0.5},
    "CASSURE_REBOND_ON": {"label": "Cassure de zone - rebond sur le niveau cassé : 1 = actif, 0 = désactivé", "default": 1},
    "CASSURE_REBOND_PCT": {"label": "Cassure de zone - rebond minimal depuis le point le plus bas (haut) du repli (% du prix)", "default": 0.4},
    "ZONEORD_MAX_ORDERS":              {"label": "Ordres sur zone - nombre maximal d'ordres programmés en même temps", "default": 5},
    "ZONEORD_EXPIRY_H":                {"label": "Ordres sur zone - un ordre non déclenché est annulé après N heures", "default": 48},
    "ZONEORD_BREAK_ATR":               {"label": "Ordres sur zone - zone considérée cassée au-delà de N x ATR Daily (ordre annulé)", "default": 0.5},
    "ZONEORD_TRAIL_PCT":               {"label": "Ordres sur zone - suiveur après l'objectif (% du prix, au moins un quart du stop)", "default": 1.0},
    "MTF_RANGE_MAX_ATR":               {"label": "Top-down - fourchette : hauteur maximale en ATR Daily pour parler de consolidation", "default": 7.0},
    "MTF_RISK_PCT":                    {"label": "Top-down - risque par trade (% du capital)", "default": 0.5},
    "MTF_MIN_RR":                      {"label": "Top-down - rapport gain/risque minimal", "default": 1.5},
    "MTF_MAX_NOTIONAL_USD":            {"label": "Top-down - notionnel maximal par trade ($)", "default": 30.0},
    "MTF_MAX_RISK_PCT":                {"label": "Top-down - distance maximale au SL (% du prix)", "default": 4.0},
    # v4.348 — profil d activite (voir _PROFILES)
    # v4.352 — profil Swing (tendance Daily, signal sur figures H4, entree a la cloture)
    # v4.355 — frais integres aux statistiques et a la performance
    "FEES_IN_STATS":               {"label": "Frais dans les statistiques : 1 = performance NETTE de frais (bilan, onglet P/L, performance par mode, win rate) ; 0 = brute. La base garde toujours le PnL brut", "default": 1},
    "FEE_ROUND_TRIP_PCT":          {"label": "Frais aller-retour estimes (% du notionnel) pour les trades sans frais reels. 0,09 = 2 x 0,045 % (ordres au marche)", "default": 0.09},
    # v4.361 — Swing Forex (sous-mode, PAPER uniquement)
    "FXSWING_ENABLED":          {"label": "Swing Forex - active (1) ou eteint (0). PAPER uniquement ; meme logique que le Swing crypto (tendance et zones Daily, signal H4)", "default": 0},
    "FXSWING_RISK_PCT":         {"label": "Swing Forex - perte au stop = N % du capital", "default": 0.5},
    "FXSWING_MAX_NOTIONAL_USD": {"label": "Swing Forex - notionnel maximal par trade ($, paper)", "default": 60.0},
    "FXSWING_LEVERAGE":         {"label": "Swing Forex - levier simule", "default": 3},
    "FXSWING_MAX_TRADES":       {"label": "Swing Forex - swings simultanes au plus", "default": 2},
    "FXSWING_MIN_RISK_PCT":     {"label": "Swing Forex - stop minimal (% du prix) : en dessous, frais et spread mangent le gain", "default": 0.25},
    "FXSWING_MAX_RISK_PCT":     {"label": "Swing Forex - stop maximal (% du prix)", "default": 2.0},
    "FXSWING_MIN_RR":           {"label": "Swing Forex - gain/risque brut minimal", "default": 2.0},
    "FXSWING_MIN_NET_RR":       {"label": "Swing Forex - gain/risque NET de frais et spread minimal", "default": 1.2},
    "FXSWING_SIGNAL_MAX_AGE_SEC": {"label": "Swing Forex - entree dans les N secondes qui suivent la cloture H4", "default": 1800},
    "FXSWING_MAX_SPREAD_PCT":   {"label": "Swing Forex - spread maximal a l entree (%)", "default": 0.05},
    "FXSWING_MAX_HOLD_DAYS":    {"label": "Swing Forex - duree maximale d une position (jours)", "default": 10},
    # v4.362 — Swing Support (crypto, PAPER uniquement)
    "SUPSW_ENABLED":            {"label": "Swing Support · ACTIVATION — 1 = module allumé, 0 = éteint (paper uniquement : retest de support ou balayage de liquidité en tendance Daily haussière)", "default": 0},
    "SUPSW_SL_PCT":             {"label": "Swing Support · STOP FIXE (si « selon le levier » = 0) — distance du stop en % du prix ; sert aussi de plafond quand « selon le levier » = 1", "default": 5.0},
    "SUPSW_TP_PCT":             {"label": "Swing Support · OBJECTIF FIXE (si « selon le levier » = 0) — distance de l'objectif en % du prix", "default": 2.0},
    "SUPSW_RISK_PCT":           {"label": "Swing Support · TAILLE — perte au stop = N % du capital (détermine la taille de la position)", "default": 1.0},
    "SUPSW_MAX_NOTIONAL_USD":   {"label": "Swing Support · TAILLE — notionnel maximal par trade en $ (taille × levier, paper)", "default": 60.0},
    "SUPSW_MAX_TRADES":         {"label": "Swing Support · LIMITE — nombre maximal de positions Swing Support ouvertes en même temps", "default": 3},
    "SUPSW_WINDOW":             {"label": "Swing Support · SIGNAL — nombre de bougies 1 h examinées pour détecter le retest ou le balayage", "default": 5},
    "SUPSW_SIGNAL_MAX_AGE_SEC": {"label": "Swing Support · SIGNAL — délai d'entrée maximal en secondes après la clôture de la bougie 1 h du signal", "default": 900},
    "SUPSW_TRAIL_ON":           {"label": "Swing Support · LAISSER COURIR — 1 = à l'objectif on ne ferme pas : le stop remonte pour verrouiller un gain puis suit le plus haut ; 0 = sortie fixe à l'objectif", "default": 1},
    "SUPSW_TRAIL_LOCK_PCT":     {"label": "Swing Support · LAISSER COURIR — gain verrouillé dès l'objectif atteint (stop remonté à +N % au-dessus de l'entrée)", "default": 0.5},
    "SUPSW_TRAIL_PCT":          {"label": "Swing Support · LAISSER COURIR — le stop suit le plus haut atteint à N % en dessous", "default": 0.5},
    "MTF_PCT_LOCK_ON":          {"label": "Top-down (Spot-Accum, Accumulation, Swing) · VERROU DE GAIN EN % — 1 = dès que le gain atteint le seuil ci-dessous, le stop garantit une part du pic (indépendant du R)", "default": 1},
    "MTF_PCT_LOCK_ARM_PCT":     {"label": "Top-down · VERROU DE GAIN EN % — seuil d'armement : meilleur gain atteint, en % du prix", "default": 1.0},
    "MTF_PCT_LOCK_FRACTION":    {"label": "Top-down · VERROU DE GAIN EN % — part du pic garantie (0,6 = 60 %)", "default": 0.6},
    "MTF_PCT_LOCK_BIG_PCT":     {"label": "Top-down · VERROU DE GAIN EN % — au-delà de ce pic (% du prix), la part garantie est plus élevée", "default": 3.0},
    "MTF_PCT_LOCK_BIG_FRACTION": {"label": "Top-down · VERROU DE GAIN EN % — part du pic garantie au-delà du pic ci-dessus", "default": 0.75},
    "MTF_PCT_LOCK_FLOOR_PCT":   {"label": "Top-down · VERROU DE GAIN EN % — le stop est toujours au moins à +N % de l'entrée (frais couverts)", "default": 0.15},
    "SUPSW_BTC_GATE_ON":        {"label": "Swing Support · PORTE BTC — 1 = pas d'entrée quand BTC est en baisse (variation 24 h sous le minimum ci-dessous, ou tendance H4 non conforme au mode)", "default": 1},
    "SUPSW_BTC24_MIN":          {"label": "Swing Support · PORTE BTC — variation minimale de BTC sur 24 h en % pour accepter l'entrée (0 = BTC au moins stable)", "default": 0.0},
    "SUPSW_BTC_H4_MODE":        {"label": "Swing Support · PORTE BTC — tendance H4 de BTC : 0 = ignorée, 1 = refus si baissière, 2 = haussière exigée", "default": 2},
    "SUPSW_RECENT_ON":          {"label": "Swing Support · DERNIÈRES HEURES — 1 = pas d'entrée pendant une chute en cours (actif ou BTC)", "default": 1},
    "SUPSW_RECENT_HOURS":       {"label": "Swing Support · DERNIÈRES HEURES — fenêtre examinée en heures", "default": 4},
    "SUPSW_RECENT_ASSET_MIN_PCT": {"label": "Swing Support · DERNIÈRES HEURES — refus si l'actif a perdu plus de N % sur la fenêtre", "default": 1.5},
    "SUPSW_RECENT_BTC_MIN_PCT": {"label": "Swing Support · DERNIÈRES HEURES — refus si BTC a perdu plus de N % sur la fenêtre", "default": 0.5},
    "SUPSW_MAX_TOUCHES":        {"label": "Swing Support · ZONE — pas d'entrée si la zone de support a été testée plus de N fois (0 = aucune limite ; les zones très testées ont perdu davantage)", "default": 0},
    "SUPSW_RES_FILTER_ON":      {"label": "Swing Support · RÉSISTANCE — 1 = pas d'entrée si une résistance Daily est trop proche au-dessus du prix (retournement probable)", "default": 1},
    "SUPSW_RES_MIN_PCT":        {"label": "Swing Support · RÉSISTANCE — distance minimale en % du prix entre le prix et le bas de la résistance Daily pour accepter l'entrée", "default": 3.0},
    "SUPSW_RIDE_ON":            {"label": "Swing Support · VISER LA RÉSISTANCE — 1 = l'objectif est la résistance Daily moins un tampon (au lieu de l'objectif fixe) ; le gain est verrouillé dès l'objectif fixe", "default": 1},
    "SUPSW_RES_BUFFER_PCT":     {"label": "Swing Support · VISER LA RÉSISTANCE — tampon sous la résistance en % du prix", "default": 0.3},
    "SUPSW_RIDE_MAX_PCT":       {"label": "Swing Support · VISER LA RÉSISTANCE — objectif maximal en % du prix", "default": 6.0},
    "SUPSW_RIDE_TRAIL_PCT":     {"label": "Swing Support · VISER LA RÉSISTANCE — distance du stop suiveur sous le plus haut pendant la montée (large, pour ne pas être sorti par le bruit)", "default": 1.0},
    "SUPSW_REENTRY_ON":         {"label": "Swing Support · RÉENTRÉE APRÈS GAIN — 1 = après un trade gagnant, on reprend si le prix continue de monter, sinon on attend la fin de la baisse près du support", "default": 1},
    "SUPSW_REENTRY_HOURS":      {"label": "Swing Support · RÉENTRÉE APRÈS GAIN — la règle s'applique pendant N heures après la sortie gagnante", "default": 12},
    "SUPSW_REENTRY_TOL_PCT":    {"label": "Swing Support · RÉENTRÉE APRÈS GAIN — le prix doit être au moins à (prix de sortie − N %) pour reprendre tout de suite", "default": 0.2},
    "SUPSW_MAX_HOLD_DAYS":      {"label": "Swing Support · DURÉE — durée maximale d'une position en jours", "default": 5},
    "SUPSW_EXIT_BUFFER_ATR":    {"label": "Swing Support · SORTIE ANTICIPÉE — tampon : support cassé = clôture 1 h sous le niveau moins N × ATR 1 h", "default": 0.3},
    "SUPSW_EXIT_FLOW":          {"label": "Swing Support · SORTIE ANTICIPÉE — flux de transactions : sortie si le flux est inférieur à N (en plus du support cassé)", "default": -0.4},
    "SUPSW_EXIT_LEVEL":         {"label": "Swing Support · SORTIE ANTICIPÉE — niveau surveillé : 1 = plus bas du retest (borné par les 2 réglages suivants), 0 = bas de la zone Daily", "default": 1},
    "SUPSW_EXIT_MIN_PCT":       {"label": "Swing Support · SORTIE ANTICIPÉE — le niveau surveillé est au moins à N % sous le prix d'entrée", "default": 0.5},
    "SUPSW_EXIT_MAX_PCT":       {"label": "Swing Support · SORTIE ANTICIPÉE — le niveau surveillé est au plus à N % sous le prix d'entrée (toujours maintenu au-dessus du stop)", "default": 3.0},
    "SUPSW_EXIT_REQUIRE_H4_END": {"label": "Swing Support · SORTIE ANTICIPÉE — 1 = exige aussi que la tendance H4 ne soit plus haussière pour sortir, 0 = seulement enregistrée", "default": 0},
    "SUPSW_LEVERAGE":           {"label": "Swing Support · LEVIER — levier utilisé par les trades Swing Support (paper, 1 à 10)", "default": 3},
    "SUPSW_LEVER_SCALE":        {"label": "Swing Support · STOP ET OBJECTIF SELON LE LEVIER — 1 = le stop et l'objectif sont calculés d'après le levier (réglages « SELON LE LEVIER » ci-dessous), 0 = stop et objectif fixes (réglages « FIXE »)", "default": 0},
    "SUPSW_RESERVE_ASSETS":     {"label": "Swing Support · ACTIFS RÉSERVÉS — 1 = les actifs de Swing Support (BTC, ETH, HYPE, TAO, SUI) sont ignorés par Tendance, Accumulation et Spot-Accum pour ne pas se bloquer entre modes, 0 = tous les modes se partagent les actifs", "default": 1},
    "SUPSW_MARGIN_RISK_PCT":    {"label": "Swing Support · SELON LE LEVIER — perte visée au stop en % de la marge ; stop en % du prix = N ÷ levier (plafonné au stop fixe, plancher ci-dessous)", "default": 7.5},
    "SUPSW_MIN_SL_PCT":         {"label": "Swing Support · SELON LE LEVIER — distance minimale du stop en % du prix (évite un stop trop serré aux leviers élevés)", "default": 1.5},
    "SUPSW_TP_LEV1":            {"label": "Swing Support · SELON LE LEVIER — objectif en % du prix quand le levier est ×1", "default": 2.0},
    "SUPSW_TP_LEV2":            {"label": "Swing Support · SELON LE LEVIER — objectif en % du prix quand le levier est ×2", "default": 1.5},
    "SUPSW_TP_LEV3":            {"label": "Swing Support · SELON LE LEVIER — objectif en % du prix quand le levier est ×3 ou plus", "default": 1.0},
    "TRENDF_ENABLED":           {"label": "Tendance - actif (1) ou eteint (0). Paper, ou reel si TRENDF_LIVE_ON = 1 ; entree quand Daily ET H4 confirment, on reste tant que la tendance tient", "default": 0},
    "TRENDF_ALLOW_SHORT":       {"label": "Tendance - autoriser les SHORT quand la tendance confirmee est baissiere (1 = oui)", "default": 1},
    "TRENDF_PARALLEL":          {"label": "Tendance - ouvrir en paper meme si un AUTRE mode tient deja l actif (emplacement separe ; 1 = oui, jamais pour xyz:)", "default": 1},
    "TRENDF_RISK_PCT":          {"label": "Tendance - perte au stop initial = N % du capital (dimensionne la taille)", "default": 1.0},
    "TRENDF_FIXED_NOTIONAL_USD": {"label": "Tendance - notionnel FIXE par trade ($ = marge x levier ; 120 = 40 $ x 3 ; 0 = dimensionnement par le risque)", "default": 120.0},
    "TRENDF_MAX_NOTIONAL_USD":  {"label": "Tendance - notionnel maximal par trade ($, paper)", "default": 60.0},
    "TRENDF_LEVERAGE":          {"label": "Tendance - levier (paper et reel)", "default": 3},
    "TRENDF_LIVE_ON":           {"label": "Tendance - REEL : 1 = Tendance passe de vrais ordres sur Hyperliquid (stop natif suivi automatiquement) ; 0 = paper. A n activer qu apres un echantillon paper suffisant", "default": 0},
    "TRENDF_LIVE_MAX_NOTIONAL_USD": {"label": "Tendance - REEL : notionnel maximal par trade ($, minimum Hyperliquid 10 $)", "default": 15.0},
    "TRENDF_MAX_TRADES":        {"label": "Tendance - positions simultanees au plus", "default": 3},
    "TRENDF_STOP_ATR":          {"label": "Tendance - distance du stop suiveur (multiple de l ATR H4)", "default": 3.0},
    "TRENDF_MIN_STOP_PCT":      {"label": "Tendance - distance minimale du stop (% du prix)", "default": 0.8},
    "TRENDF_MAX_STOP_PCT":      {"label": "Tendance - distance maximale du stop (% du prix) ; v4.672 : 4 au lieu de 6 (6 pertes à −3 % de prix ou pire = presque tout le déficit du 12 au 23/12) ; une valeur déjà enregistrée prime", "default": 4.0},
    "TRENDF_REPLI_GARDE":       {"label": "Tendance - garde « rebond / repli profond » (v4.672) : 1 = pas d'entrée quand H1 est en rebond (short) ou en repli (long) profond, c'est-à-dire quand le segment en cours contre le trade a repris au moins TRENDF_REPLI_FRAC du dernier segment confirmé ; 0 = désactivée", "default": 1},
    "TRENDF_REPLI_FRAC":        {"label": "Tendance - garde rebond profond : part du dernier segment confirmé (0,5 = 50 %)", "default": 0.5},
    "TRENDF_ENTRY_MODE":        {"label": "Tendance - 0 = entree des que la tendance est confirmee (momentum 1 h) ; 1 = exige en plus une cassure du plus haut/bas des N dernieres heures", "default": 0},
    "TRENDF_BREAK_BARS":        {"label": "Tendance - mode cassure : nombre de bougies 1 h de reference", "default": 12},
    "TRENDF_MIN_FLOW":          {"label": "Tendance - flux de transactions minimal dans le sens du trade (0 a 1)", "default": 0.2},
    "TRENDF_MAX_EXT_ATR":       {"label": "Tendance - refuse si le prix est a plus de N ATR Daily de sa moyenne (0 = pas de limite, mesure seulement)", "default": 0.0},
    "TRENDF_MAX_SPREAD_PCT":    {"label": "Tendance - spread maximal (%)", "default": 0.05},
    "TRENDF_MAX_HOLD_DAYS":     {"label": "Tendance - duree maximale d une position (jours)", "default": 30},
    "TRENDF_COOLDOWN_SEC":      {"label": "Tendance - pause sur un actif apres une sortie (secondes)", "default": 14400},
    "TRENDF_EXIT_H4_REVERSE":   {"label": "Tendance - sortie sur H4 : 1 = H4 franchement retournee ; 2 = des que H4 n est plus dans le sens (neutre inclus) ; 0 = ignoree (seulement Daily perdue / stop)", "default": 1},
    "TRENDF_SCALP_UNIVERSE":    {"label": "Tendance - 1 = évalue aussi les cryptos de l'univers du Scalp (suivies par le bot), en plus de la liste habituelle", "default": 0},
    "TRENDF_IGNORE_RESERVE":    {"label": "Tendance - 1 = peut aussi trader les actifs reserves a Swing Support (BTC, ETH, HYPE, TAO, SUI) ; un actif deja ouvert par un autre mode reste exclu", "default": 0},
    "TRENDF_REQUIRE_H1":        {"label": "Tendance - 1 = entree seulement si la tendance H1 (EMA 50/200) est aussi dans le sens (en plus de Daily et H4)", "default": 0},
    "TRENDF_EXIT_H1":           {"label": "Tendance - sortie sur H1 : 1 = H1 franchement retournee ; 2 = des que H1 n est plus dans le sens (neutre inclus) ; 0 = ignoree", "default": 0},
    "TRENDF_LOCK_ARM_PCT":      {"label": "Tendance - gain acquis : une fois le gain maximal atteint N % du prix, on le protege (0 = desactive)", "default": 0.0},
    "TRENDF_LOCK_GIVEBACK_PCT": {"label": "Tendance - gain acquis : on sort si le gain retombe de N % de son maximum (ex. 35)", "default": 35.0},
    "TRENDF_BE_ARM_PCT":        {"label": "Tendance - point d'equilibre : des que le gain maximal atteint N % du prix, le stop remonte au prix d'entree (0 = desactive)", "default": 3.0},
    "TRENDF_TRAIL_ARM_PCT":     {"label": "Tendance - suiveur serre : des que le gain maximal atteint N % du prix, le stop suit le meilleur prix de pres (0 = desactive)", "default": 8.0},
    "TRENDF_TRAIL_TOL_PCT":     {"label": "Tendance - suiveur serre : tolerance en % du prix d'entree sous le meilleur prix (ex. 1)", "default": 1.0},
    "ZONEORD_BTC_TRADE_BLOCK":  {"label": "Auto zone - 1 = pas de trade (hors BTC et or) contraire a un trade BTC Auto zone deja ouvert (v4.643)", "default": 1},
    "SCALP_RADAR_ON":           {"label": "Scalp - radar de grappe (v4.650, observation seule) : 1 = actif", "default": 1},
    "SCALP_RADAR_MIN_N":        {"label": "Scalp - radar de grappe : nombre minimal d'actifs enclenches dans le meme sens (v4.650)", "default": 4},
    "SCALP_RADAR_WINDOW_SEC":   {"label": "Scalp - radar de grappe : fenetre en secondes (v4.650)", "default": 300},
    "SELECTION_PENALTY_ON":     {"label": "Selection - actifs alourdis SOL, LINK, TAO (v4.640) : Scalp = note reduite, Auto zone = gain/risque minimal releve, tous passent en dernier (1 = actif, 0 = desactive)", "default": 1},
    "SCALP_PENALTY_SCORE_PTS":  {"label": "Scalp - points retires a la note des actifs alourdis (v4.640)", "default": 8},
    "ZONEORD_PENALTY_RR_EXTRA": {"label": "Auto zone - points ajoutes au gain/risque minimal des actifs alourdis (v4.640)", "default": 0.5},
    "SCALP_ENTRY_GATE_ON":      {"label": "Scalp - entree quand (v4.638), SHORTS seulement : Kijun M5 qui descend et pas d egaux hauts M15 proches (1 = actif, 0 = desactive)", "default": 1},
    "SCALP_GATE_KIJUN_MAX":     {"label": "Scalp - entree quand : pente maximale de la Kijun M5 (en % du prix sur 5 bougies) pour prendre un short", "default": -0.26},
    "SCALP_GATE_EQH_MIN_PCT":   {"label": "Scalp - entree quand : distance minimale (%) aux egaux hauts M15 au-dessus du prix pour prendre un short", "default": 2.0},
    "TRENDF_LOCK2_ARM_PCT":     {"label": "Tendance - verrou de pic (v4.634) : des que le gain maximal atteint N % du prix, le stop garde une part de ce gain (0 = desactive)", "default": 6.0},
    "TRENDF_ADVERSE_CAP_PCT":   {"label": "Tendance - OPTION limite de perte fixe (v4.646) : tant que le gain maximal est sous le point d'equilibre, le stop reste a au plus N % du prix d'entree (0 = desactive, defaut)", "default": 0.0},
    "TRENDF_STRUCT_EXIT_ON":    {"label": "Tendance - sortie sur changement de situation (v4.647) : 1 = sortie si une bougie H1 cloture au-dela du plus haut (short) / plus bas (long) des N dernieres heures, tant que le gain maximal < point d'equilibre", "default": 1},
    "TRENDF_STRUCT_BARS":       {"label": "Tendance - sortie structure : nombre d'heures (bougies H1) de reference (v4.647)", "default": 24},
    "TRENDF_LOCK2_FRAC":        {"label": "Tendance - verrou de pic : part du gain maximal protegee (ex. 0.7 = 70 %)", "default": 0.7},
    # v4.353 — scalp Forex (sous-mode du Forex, PAPER uniquement)
    "FOREX_SCALP_ENABLED":         {"label": "Scalp Forex - active (1) ou eteint (0). PAPER uniquement ; le mode Forex n est pas modifie", "default": 0},
    "FOREX_SCALP_NOTIONAL_USD":    {"label": "Scalp Forex - notionnel par trade ($, paper)", "default": 30.0},
    "FOREX_SCALP_LEVERAGE":        {"label": "Scalp Forex - levier simule", "default": 3},
    "FOREX_SCALP_MAX_TRADES":      {"label": "Scalp Forex - scalps simultanes au plus", "default": 2},
    "FOREX_SCALP_MAX_HOLD_MIN":    {"label": "Scalp Forex - sortie au temps (minutes)", "default": 20},
    "FOREX_SCALP_COOLDOWN_SEC":    {"label": "Scalp Forex - pause sur un actif apres une perte (secondes)", "default": 300},
    "FOREX_SCALP_DAILY_LOSS_USD":  {"label": "Scalp Forex - perte paper journaliere au-dela de laquelle le scalp s arrete ($)", "default": 1.0},
    "FOREX_SCALP_FEE_PCT":         {"label": "Scalp Forex - frais aller-retour supposes (% du notionnel ; 0,089 = ordres au marche, ~0,03 = ordres limite)", "default": 0.089},
    "FOREX_SCALP_SLIPPAGE_PCT":    {"label": "Scalp Forex - glissement defavorable par jambe (% du prix, en plus du demi-spread)", "default": 0.005},
    "FOREX_SCALP_MIN_NET_RR":      {"label": "Scalp Forex - gain/risque NET de frais et spread minimal pour prendre un setup", "default": 0.3},
    "FOREX_SCALP_MIN_TARGET_PCT":  {"label": "Scalp Forex - objectif minimal (% du prix)", "default": 0.15},
    "FOREX_SCALP_MIN_RISK_PCT":    {"label": "Scalp Forex - stop minimal (% du prix)", "default": 0.06},
    "FOREX_SCALP_MAX_RISK_PCT":    {"label": "Scalp Forex - stop maximal (% du prix)", "default": 0.30},
    "FOREX_SCALP_MAX_SIGNAL_AGE_SEC": {"label": "Scalp Forex - le rejet 5 min doit dater de moins de N secondes", "default": 150},
    "FOREX_SCALP_REQUIRE_1M":      {"label": "Scalp Forex - exiger la confirmation de la bougie 1 min (1/0)", "default": 1},
    "FUNDING_MAX_ANNUAL_PCT":      {"label": "Funding · PLAFOND D'ENTREE - pas d'entree si le funding annualise depasse ce niveau (%, 0 = sans plafond)", "default": 40.0},
    "FUNDING_EXCLUDE_WEAK_COINS":  {"label": "Funding · ACTIFS EXCLUS - ne plus ouvrir de Funding sur GMX et RENDER, resultats negatifs (1 = oui, 0 = non)", "default": 1},
    "FUNDING_BE_ON":               {"label": "Funding · STOP RENTABILITE - sortir quand le gain retombe vers zero apres avoir atteint le seuil d armement (1 = oui, 0 = non)", "default": 1},
    "FUNDING_BE_ARM_PCT":          {"label": "Funding · STOP RENTABILITE - gain maximal d armement (%, meme unite que le pic affiche)", "default": 0.2},
    "FUNDING_BE_LOCK_PCT":         {"label": "Funding · STOP RENTABILITE - on sort quand le gain retombe a ce niveau (%)", "default": 0.05},
    "FUNDING_ASSET_BLOCK_ON":      {"label": "Funding · ACTIF EN MAUVAISE PASSE - ne plus ouvrir sur un actif dont les derniers trades sont mauvais (1 = oui, 0 = non)", "default": 1},
    "FUNDING_ASSET_BLOCK_MIN_TRADES": {"label": "Funding · mauvaise passe - nombre minimal de trades recents", "default": 15},
    "FUNDING_ASSET_BLOCK_WINDOW":  {"label": "Funding · mauvaise passe - nombre de derniers trades examines par actif", "default": 20},
    "FUNDING_ASSET_BLOCK_WINRATE": {"label": "Funding · mauvaise passe - taux de reussite en dessous duquel (%) avec un net negatif", "default": 45},
    "FUNDING_ASSET_BLOCK_HOURS":   {"label": "Funding · mauvaise passe - un essai est permis apres N heures sans trade sur l actif (0 = jamais)", "default": 24},
    "FUNDING_STALE_ENABLED":       {"label": "Funding · SANS PROGRES - sortir un trade qui n'a jamais pris de gain apres un delai (1 = oui, 0 = non)", "default": 1},
    "FUNDING_STALE_MIN":           {"label": "Funding · SANS PROGRES - delai avant de verifier (minutes)", "default": 20},
    "FUNDING_STALE_PEAK_PCT":      {"label": "Funding · SANS PROGRES - sort si le pic de gain est reste sous ce seuil (% du prix)", "default": 0.15},
    "FOREX_SCALP_STALE_ENABLED":   {"label": "Scalp Forex · SANS PROGRES - sortir sans attendre le temps max si le trade n'a jamais pris de gain (1 = oui, 0 = non)", "default": 1},
    "FOREX_SCALP_STALE_MIN":       {"label": "Scalp Forex · SANS PROGRES - delai avant de verifier (minutes)", "default": 10},
    "FOREX_SCALP_STALE_PEAK_PCT":  {"label": "Scalp Forex · SANS PROGRES - sort si le pic de gain est reste sous ce seuil (% du prix)", "default": 0.05},
    "FOREX_SCALP_EARLYFAIL_ENABLED": {"label": "Scalp Forex · ECHEC PRECOCE - couper avant le stop complet un trade qui n'a jamais pris de gain (1 = oui, 0 = non)", "default": 1},
    "FOREX_SCALP_EARLYFAIL_RISK_FRAC": {"label": "Scalp Forex · ECHEC PRECOCE - sort quand la perte atteint cette fraction du stop (0,5 = la moitie)", "default": 0.5},
    "FOREX_SCALP_EARLYFAIL_PEAK_PCT": {"label": "Scalp Forex · ECHEC PRECOCE - uniquement si le pic de gain est reste sous ce seuil (% du prix)", "default": 0.03},
    "MTF_ZONE_MAX_WIDTH_ATR":          {"label": "Top-down - largeur maximale d une zone support/resistance (en ATR de l unite majeure ; 0 = sans limite). Evite les zones de 40-50 % du prix sur les longues consolidations ; 1,5 conseille en Swing", "default": 0.0},
    "MTF_USE_H4_LOWER":                {"label": "Top-down - signal sur bougies H4 (1) ou selon M15/H1 (0). Profil Swing : 1 avec la tendance Daily", "default": 0},
    "MTF_SIGNAL_MAX_AGE_SEC":          {"label": "Top-down - entree seulement dans les N secondes qui suivent la cloture de la bougie du signal (0 = sans limite)", "default": 0},
    "MTF_DOUBLE_PATTERN_ENABLED":      {"label": "Top-down - ajouter double creux / double sommet aux motifs de retournement (1/0)", "default": 0},
    "MTF_TREND_PATH_ENABLED":          {"label": "Top-down - chemin d entree 'tendance' par mesure de mouvement (1/0)", "default": 1},
    "MTF_REQUIRE_FLOW_CONFIRM":        {"label": "Top-down - exiger que le flux de transactions ne soit pas hostile (1/0)", "default": 1},
    "MTF_MIN_FLOW_PRESSURE":           {"label": "Top-down - seuil du flux de transactions (de -1 a +1, mesure sur 3 min). 0 = le flux doit simplement ne pas etre hostile ; -0,4 = refus seulement si le flux est NETTEMENT contraire (veto) ; +0,2 = flux favorable exige", "default": 0.0},
    "MTF_REQUIRE_REAL_TARGET_ZONE":    {"label": "Top-down - exiger un objectif reel, une zone opposee distincte (1 = oui, 0 = entrer sans objectif fixe : sortie par breakeven, verrou et suiveur)", "default": 1},
    "MTF_REQUIRE_H1_STRUCTURE":        {"label": "Top-down - exiger la structure H1 (EMA20 H1 qui repart ou prix repasse au-dessus / en dessous) (1/0)", "default": 1},
    "SPOT_ACCUM_TREND_MODE":           {"label": "Spot-Accum - tendance H4 exigee a l entree (0 = stricte ou repli, 1 = tant que la structure n est pas opposee, 2 = aucune)", "default": 0},
    "ACCUMULATION_TREND_MODE":         {"label": "Accumulation - tendance H4 exigee a l entree (0 = stricte ou repli, 1 = tant que la structure n est pas opposee, 2 = aucune)", "default": 0},
    "MTF_ZONE_TOLERANCE_ATR":          {"label": "Top-down - marge autour d une zone (x ATR majeur)", "default": 0.25},
    "MTF_ZONE_LOOKBACK":               {"label": "Top-down - bougies majeures examinees pour les zones", "default": 120},
    "ENTRY_ENGINE_SIMPLE":             {"label": "Moteur d entree simple Spot-Accum / Accumulation (1) ou ancienne chaine de conditions (0)", "default": 1},
    "SIMPLE_ENGINE_DYNAMIC_LEVERAGE":  {"label": "Moteur simple - levier dynamique 2-5x sur les entrees pres d un niveau (1/0)", "default": 0},
    "FUNDING_MODE_LIVE_ALLOWED":       {"label": "Funding - AUTORISER LE LIVE (verrou de securite : 0 = toujours simule en paper)", "default": 0},
    "LIVE_MIN_NOTIONAL_BUMP":          {"label": "Live - relever les trades sous 10 $ au minimum Hyperliquid (1/0)", "default": 1},
    "SITUATION_ALLOW_COUNTERTREND":    {"label": "Autoriser les trades a contre-tendance de fond (1 = oui, 0 = non)", "default": 0},
    "CONTINUATION_ENABLED":            {"label": "Voie continuation (entree sans proximite d un niveau) (1/0)", "default": 1},
    "CONTINUATION_PAPER_ONLY":         {"label": "Voie continuation en paper seulement, meme si le mode est live (1/0)", "default": 1},
    "CONTINUATION_MIN_FLOW":           {"label": "Continuation - flux minimal (2 lectures)", "default": 0.3},
    "CONTINUATION_MIN_ACTIVITY":       {"label": "Continuation - activite minimale (x habitude)", "default": 1.0},
    "CONTINUATION_MAX_EXTENSION_ATR":  {"label": "Continuation - ecart maximal a l EMA (en ATR 5 min)", "default": 1.5},
    "CONTINUATION_MIN_ROOM_X_SL":      {"label": "Continuation - marge minimale avant le niveau oppose (x le SL)", "default": 2.0},
    "SITUATION_REVERSAL_MIN_FLOW":     {"label": "Fin de repli / fin de rebond - flux minimal dans le sens du trade", "default": 0.2},
    "SITUATION_COUNTERTREND_MIN_FLOW": {"label": "Contre-tendance - flux minimal dans le sens du trade", "default": 0.3},
    "SITUATION_MIN_ROOM_PCT":          {"label": "Contre-tendance - marge minimale avant le niveau 1h oppose (%)", "default": 1.0},
    "COUNTERTREND_TTP_MULT":           {"label": "Contre-tendance - facteur du trailing (0,6 = arme et repli a 60 %)", "default": 0.6},
    "ANTI_RANGE_RELATIVE_ENABLED": {"label": "Anti-range relatif a l actif (1) ou seuils absolus (0)", "default": 1},
    "ANTI_RANGE_REL_MULT":         {"label": "Anti-range relatif - part de l amplitude habituelle exigee", "default": 0.6},
    "MARKET_QUALITY_MIN_VOL_RATIO":      {"label": "Qualite - volatilite minimale (x habitude, 0 = off)", "default": 0.0},
    "MARKET_QUALITY_MIN_ACTIVITY_RATIO": {"label": "Qualite - activite minimale (x habitude, 0 = off)", "default": 0.0},
    "SPOT_ACCUM_MIN_FLOW_CONVICTION":    {"label": "Spot-Accum - conviction minimale du flux |pression| (0 = off)", "default": 0.0},
    "ACCUMULATION_MIN_FLOW_CONVICTION":  {"label": "Accumulation - conviction minimale du flux |pression| (0 = off)", "default": 0.0},
    "FUNDING_MIN_FLOW_CONVICTION":       {"label": "Funding - conviction minimale du flux |pression| (0 = off)", "default": 0.0},
    "FOREX_MIN_FLOW_CONVICTION":         {"label": "Forex - conviction minimale du flux |pression| (0 = off)", "default": 0.0},
    "MARKET_QUALITY_MAX_SPREAD_PCT":     {"label": "Qualite - spread maximal a l entree (% du prix, 0 = off)", "default": 0.0},
    "SPOT_ACCUM_BYPASS_REQUIRE_TREND": {"label": "Spot-Accum - cassures/rebonds exigent la tendance EMA200 (1/0)", "default": 1},
    "SPOT_ACCUM_RISING_SUPPORT_ENABLED": {"label": "Spot-Accum - achat sur repli (support ascendant) (1/0)", "default": 1},
    "SPOT_ACCUM_FRESH_BREAKOUT_COUNTER_TREND":   {"label": "Spot-Accum - cassure fraiche autorisee contre l EMA de tendance (1/0)", "default": 0},
    "ACCUMULATION_FRESH_BREAKOUT_COUNTER_TREND": {"label": "Accumulation - cassure fraiche autorisee contre l EMA de tendance (1/0)", "default": 0},
    "FRESH_BREAKOUT_COUNTER_TREND_MIN_FLOW":     {"label": "Cassure fraiche contre-tendance - flux minimal exige", "default": 0.2},
    "SPOT_ACCUM_PIVOT_CANDLES": {"label": "Spot-Accum - creux : bougies 1h de chaque cote", "default": 2},
    "SPOT_ACCUM_BYPASS_FLOW_VETO":     {"label": "Spot-Accum - cassures/rebonds soumis au veto du flux (1/0)", "default": 1},
    "ACCUMULATION_BYPASS_REQUIRE_TREND": {"label": "Accumulation - cassures/rejets exigent la tendance EMA200 (1/0)", "default": 1},
    "ACCUMULATION_BYPASS_FLOW_VETO":     {"label": "Accumulation - cassures/rejets soumis au veto du flux (1/0)", "default": 1},
    "SPOT_ACCUM_TRADE_HOUR_START_UTC":   {"label": "Spot-Accum - debut plage horaire (h UTC)", "default": 0},
    "SPOT_ACCUM_TRADE_HOUR_END_UTC":     {"label": "Spot-Accum - fin plage horaire (h UTC, 24 = toujours)", "default": 24},
    "ACCUMULATION_TRADE_HOUR_START_UTC": {"label": "Accumulation - debut plage horaire (h UTC)", "default": 0},
    "ACCUMULATION_TRADE_HOUR_END_UTC":   {"label": "Accumulation - fin plage horaire (h UTC, 24 = toujours)", "default": 24},
    "FUNDING_TRADE_HOUR_START_UTC":      {"label": "Funding - debut plage horaire (h UTC)", "default": 0},
    "FUNDING_TRADE_HOUR_END_UTC":        {"label": "Funding - fin plage horaire (h UTC, 24 = toujours)", "default": 24},
    # v4.269 — reglages par mode (vide = herite du reglage general)
    "SPOT_ACCUM_SL_CAP_PCT":     {"label": "Spot-Accum - SL plafond (% de prix, vide = 0,5)", "default": None},
    "SPOT_ACCUM_SL_FLOW_THRESHOLD": {"label": "Spot-Accum - patience SL : pression acheteuse minimale", "default": 0.2},
    "SPOT_ACCUM_SL_FLOW_MAX_PCT":   {"label": "Spot-Accum - patience SL : perte maximale toleree (%)", "default": 1.0},
    "SPOT_ACCUM_SL_FLOW_MAX_WAIT_SEC": {"label": "Spot-Accum - patience SL : duree maximale (s, 0 = desactivee)", "default": 900},
    "SPOT_ACCUM_SL_PATIENCE_REQUIRE_TREND": {"label": "Spot-Accum - patience SL : exiger la tendance EMA200 (1 = oui, 0 = non)", "default": 1},
    "ACCUMULATION_SL_CAP_PCT":   {"label": "Accumulation - SL plafond (% de prix, vide = 0,5)", "default": None},
    "SPOT_ACCUM_ENTRY_FLOW_CONFIRM_MIN": {"label": "Spot-Accum - confirmation flux a l entree (vide = reglage general)", "default": None},
    "ACCUMULATION_ENTRY_FLOW_CONFIRM_MIN": {"label": "Accumulation - confirmation flux a l entree (vide = reglage general)", "default": None},
    "ACCUMULATION_LOSS_COOLDOWN_SEC": {"label": "Accumulation - delai apres perte sur un actif (s, 0 = aucun)", "default": 3600},
    "SPOT_ACCUM_LOSS_COOLDOWN_SEC":   {"label": "Spot-Accum - delai apres perte sur un actif (s, 0 = aucun)", "default": 0},
    "FUNDING_LOSS_COOLDOWN_SEC":      {"label": "Funding - delai apres perte sur un actif (s, 0 = aucun)", "default": 0},
    "ACCUMULATION_MAX_ENTRIES_PER_WINDOW": {"label": "Accumulation - entrees max par fenetre (0 = illimite)", "default": 3},
    "SPOT_ACCUM_MAX_ENTRIES_PER_WINDOW":   {"label": "Spot-Accum - entrees max par fenetre (0 = illimite)", "default": 0},
    "ENTRY_BURST_WINDOW_SEC":    {"label": "Fenetre de comptage des entrees (s)", "default": 600},
    "FUNDING_TTP_TOLERANCE_PCT": {"label": "Funding - TTP repli normal (%)", "default": 0.5},
    "FUNDING_TTP_FLOW_MAX_TOLERANCE_PCT": {"label": "Funding - TTP repli si flux favorable (patience, %)", "default": 0.9},
    "FUNDING_TTP_FLOW_FAST_TOLERANCE_PCT": {"label": "Funding - TTP repli si flux contraire (%)", "default": 0.25},
    "FUNDING_TTP_FLOW_THRESHOLD": {"label": "Funding - TTP seuil de flux favorable/contraire", "default": 0.2},
    "FUNDING_TTP_MIN_LOCK_PCT":  {"label": "Funding - TTP plancher de gain une fois arme (%)", "default": 0.3},
    "RSI_OVERSOLD":            {"label": "RSI - Seuil survente",              "default": 32},
    "RSI_OVERBOUGHT":          {"label": "RSI - Seuil surachat",              "default": 68},
    "RSI_EXTREME_LOW":         {"label": "RSI - Zone survente extreme (no SHORT sous)",  "default": 15},
    "RSI_EXTREME_HIGH":        {"label": "RSI - Zone surachat extreme (no LONG au-dessus)", "default": 85},
    "EMA_SHORT":               {"label": "EMA courte - periode",              "default": 12},
    "EMA_LONG":                {"label": "EMA longue - periode",              "default": 26},
    "EMA_MID_PERIOD":          {"label": "EMA intermediaire - periode (cycles, ~33min a 10s/cycle)", "default": 200},
    "MACD_FAST":               {"label": "MACD - rapide",                    "default": 12},
    "MACD_SLOW":               {"label": "MACD - lent",                      "default": 26},
    "MACD_SIGNAL":             {"label": "MACD - signal",                    "default": 9},
    "BB_PERIOD":               {"label": "Bollinger - periode",              "default": 20},
    "BB_STD":                  {"label": "Bollinger - ecart-type",           "default": 2.0},
    "ATR_PERIOD":              {"label": "ATR - periode (cycles)",           "default": 21},
    "ATR_MIN_PCT":             {"label": "ATR - seuil min % (filtre marche calme)", "default": 0.015},
    "ADX_PERIOD":              {"label": "ADX - periode",                    "default": 14},
    "ADX_TREND_THRESHOLD":     {"label": "ADX - seuil Trend/Reversal",       "default": 25.0},
    "ACCUMULATION_ADX_TREND_THRESHOLD": {"label": "Accumulation - seuil ADX dedie (distinct du mode normal)", "default": 20.0},
    "ACCUMULATION_MIN_ABOVE_SUPPORT_PCT": {"label": "Accumulation - minimum fenetre proximite (% de l'amplitude, dedie)", "default": 5.0},
    "ACCUMULATION_MAX_ABOVE_SUPPORT_PCT": {"label": "Accumulation - maximum fenetre proximite (% de l'amplitude, dedie)", "default": 15.0},
    "ACCUMULATION_ANTI_RANGE_MIN_PCT": {"label": "Accumulation - mouvement minimum requis pour eviter le range (%)", "default": 2.0},
    "ACCUMULATION_MIN_AMPLITUDE_TO_ATR_RATIO": {"label": "Accumulation - amplitude S/R minimale, en multiple de l'ATR", "default": 3.0},
    "ACCUMULATION_ANTI_RANGE_LOOKBACK": {"label": "Accumulation - echantillons pour le detecteur de range (200 = 6h40, aligne sur EMA200)", "default": 200},
    "SPOT_ACCUM_ANTI_RANGE_MIN_PCT": {"label": "Spot-Accum - mouvement minimum requis pour eviter le range (%)", "default": 2.0},
    "SPOT_ACCUM_ANTI_RANGE_LOOKBACK": {"label": "Spot-Accum - echantillons pour le detecteur de range (200 = 6h40, aligne sur EMA200)", "default": 200},
    "SPOT_ACCUM_TREND_STABILITY_CYCLES":   {"label": "Spot-Accum - stabilité tendance requise avant entrée (cycles ~10s)", "default": 24},
    "FOREX_TREND_STABILITY_CYCLES":       {"label": "Forex - stabilité tendance requise avant entrée (cycles ~10s)", "default": 12},
    "FOREX_ANTI_RANGE_MIN_PCT":  {"label": "Forex - mouvement minimal pour ne pas etre en range (%)", "default": 0.25},
    "FOREX_TTP_ARM_PCT":         {"label": "Forex - armement du trailing (% de mouvement de PRIX)", "default": 0.15},
    "FOREX_DYNAMIC_SL":          {"label": "Forex - stop loss dynamique (1 = oui, 0 = non)", "default": 1},
    "FOREX_DSL_FEE_PAD_PCT":     {"label": "Forex - SL dynamique : plancher apres armement = entree + frais (%)", "default": 0.10},
    "FOREX_STALE_ENABLED":       {"label": "Forex · SANS PROGRES - sortir un trade qui n'a jamais pris de gain apres un delai (1 = oui, 0 = non)", "default": 1},
    "FOREX_STALE_MIN":           {"label": "Forex · SANS PROGRES - delai avant de verifier (minutes)", "default": 90},
    "MANUAL_DEFAULT_SWING":      {"label": "Trading manuel - ouvrir par defaut avec les reglages du mode Swing Support (1 = oui, 0 = reglages libres)", "default": 1},
    "ASSET_BT_DAYS":             {"label": "Resume d actif - profondeur de l historique rejoue pour choisir la pre-programmation (jours, 30 a 180)", "default": 90},
    "FOREX_STALE_PEAK_PCT":      {"label": "Forex · SANS PROGRES - sort si le pic de gain est reste sous ce seuil (% du prix)", "default": 0.15},
    "FOREX_DSL_TRAIL_FRACTION":  {"label": "Forex - SL dynamique : distance du suiveur (fraction du gain maximal)", "default": 0.40},
    "FOREX_DSL_WIDE_FROM_PCT":   {"label": "Forex - suiveur plus large a partir de ce pic de gain (% du prix)", "default": 0.30},
    "FOREX_DSL_TRAIL_FRACTION_WIDE": {"label": "Forex - suiveur plus large : distance (fraction du gain maximal)", "default": 0.60},
    "FXSWING_1M_ON":             {"label": "Swing FX - declencheur : rejet confirme sur bougies 1 min dans la zone Daily (1 = oui, 0 = non)", "default": 1},
    "FXSWING_1M_MAX_AGE_SEC":    {"label": "Swing FX - rejet 1 min : age maximal (secondes)", "default": 300},
    "FXSWING_1M_BARS":           {"label": "Swing FX - rejet 1 min : fenetre de bougies 1 min cherchee", "default": 15},
    "PEAK_LOCK_ON":              {"label": "Verrou du pic, tous les modes (1 = oui, 0 = non)", "default": 1},
    "PEAK_LOCK_ARM_PCT":         {"label": "Verrou du pic : gain maximal qui l'arme (% du prix)", "default": 1.0},
    "PEAK_LOCK_FRACTION":        {"label": "Verrou du pic : part du gain maximal garantie (0,8 = 80 %)", "default": 0.8},
    "FOREX_TTP_FLOW_REVERSAL_MIN_PEAK_PCT": {"label": "Forex - pic minimal pour sortie sur retournement de flux (%)", "default": 0.12},
    "FOREX_ENTRY_MIN_PCT":       {"label": "Forex - entree : minimum (% de l'amplitude S/R)", "default": 5.0},
    "FOREX_ENTRY_MAX_PCT":       {"label": "Forex - entree : maximum (% de l'amplitude S/R)", "default": 30.0},
    "FOREX_TREND_HOLD_FILTER_ENABLED": {"label": "Forex - garder la position tant que la tendance tient (1 = oui, 0 = non)", "default": 0},
    "FOREX_LONG_TERM_MOMENTUM_MIN_CHANGE_PCT": {"label": "Forex - momentum long terme minimal (%)", "default": 0.4},
    "ACCUMULATION_TREND_STABILITY_CYCLES": {"label": "Accumulation - stabilité tendance requise avant entrée (cycles ~10s)", "default": 24},
    "SR_PERIOD":               {"label": "Support/Resistance - periode (cycles, repli seulement)", "default": 50},
    "SR_PERIOD_CANDLES":       {"label": "Support/Resistance - periode (bougies ~2min, ex: 100=~3h20)", "default": 100},
    "SL_PCT_OF_E":                {"label": "Stop Loss (% de E)", "default": 1.0},
    "EXCHANGE_SAFETY_SL_MULT":    {"label": "SL Hyperliquid - multiple du Stop Loss bot", "default": 2.0},
    "TTP_ARM1_PRICE_PCT":          {"label": "TTP - 1er seuil d'armement (% de mouvement de prix)", "default": 1.0},
    "TTP_LOCK1_PRICE_PCT":         {"label": "TTP - seuil de sortie initial (% de mouvement de prix)", "default": 0.8},
    "TTP_ARM2_PRICE_PCT":          {"label": "TTP - 2e seuil, active le trailing continu (% de mouvement de prix)", "default": 1.3},
    "TTP_TRAIL_GAP_PRICE_PCT":     {"label": "TTP - marge de repli continue sous le pic (% de mouvement de prix)", "default": 0.3},
    "TTP_DYNAMIC_TRAIL_GAP_PCT":   {"label": "TTP - marge du trailing dynamique dès l'armement (%)", "default": 0.5},
    "ACCUMULATION_MAX_TRADES":     {"label": "Accumulation - trades simultanes max", "default": 3},
    "ACCUMULATION_PROXIMITY_PCT":  {"label": "Accumulation - proximite support/resistance (%)", "default": 1.0},
    "SL_ATR_MULTIPLIER":       {"label": "SL/TTP adaptatif - multiplicateur ATR", "default": 2.0},
    "SL_PCT_MIN":              {"label": "SL/TTP adaptatif - plancher de securite (%)", "default": 0.3},
    "SL_MIN_PRICE_MOVE_PCT":   {"label": "SL - mouvement de prix minimum garanti, compense par le levier (%)", "default": 0.3},
    "TTP_MIN_ARM_PCT_FLOOR":   {"label": "TTP - plancher strict d'armement, anti trades microscopiques (%)", "default": 0.3},
    "TTP_MAX_GIVEBACK_PCT_OF_PEAK": {"label": "TTP - plafond de redonnage maximum du pic, même tendance intacte (%)", "default": 20.0},
    "TTP_MAX_GIVEBACK_MIN_PEAK_PCT": {"label": "TTP - pic minimum requis avant que le plafond de redonnage s'applique (%)", "default": 1.0},
    "TTP_SMALL_PEAK_GIVEBACK_PCT": {"label": "TTP - plafond de redonnage pour petits pics, si repli soutenu (%)", "default": 50.0},
    "TTP_SMALL_PEAK_GIVEBACK_MIN_CYCLES": {"label": "TTP - cycles consecutifs de repli requis avant fermeture (petits pics)", "default": 5},
    "TTP_MAX_GIVEBACK_PCT_SMALL_PEAK": {"label": "TTP - plafond de redonnage pour petits pics, sous le seuil ci-dessus (%)", "default": 50.0},
    "TIER0_ARM_RATIO_OF_SL":   {"label": "TTP - ratio fixe tier0 armement / SL", "default": 0.5},
    "TIER0_GAP_RATIO_OF_SL":   {"label": "TTP - ratio fixe tier0 marge de repli / SL", "default": 0.42},
    "TIER0_REARM_HYSTERESIS_PCT": {"label": "TTP - marge d'hysteresis anti-oscillation tier1->tier0 (%)", "default": 15.0},
    "SL_PCT_MAX":              {"label": "SL/TTP adaptatif - plafond de securite (%)", "default": 3.0},
    "FUNDING_ANNUAL_THRESHOLD_PCT": {"label": "Funding Contrarian - seuil annualise (%)", "default": 25.0},
    "FUNDING_MODE_MAX_TRADES":      {"label": "Funding Contrarian - trades simultanes max", "default": 3},
    "FUNDING_REFRESH_SEC":          {"label": "Funding Contrarian - frequence de rafraichissement (s)", "default": 300},
    "SR_EMA200_PROXIMITY_PCT":      {"label": "Separation S/R vs EMA200 - proximite (%)", "default": 0.5},
    "UNIFIED_MIN_ABOVE_SUPPORT_PCT":   {"label": "Base commune - minimum au-dessus du niveau (% de l'amplitude S/R)", "default": 5.0},
    "UNIFIED_MAX_ABOVE_SUPPORT_PCT":   {"label": "Base commune - maximum au-dessus du niveau (% de l'amplitude S/R)", "default": 10.0},
    "UNIFIED_MIN_SR_AMPLITUDE_PCT":    {"label": "Base commune - amplitude minimale fourchette S/R (%)", "default": 4.0},
    "SPOT_ACCUM_MAX_TRADES":            {"label": "Spot-Accum - trades simultanes max", "default": 3},
    "SPOT_ACCUM_MIN_ABOVE_SUPPORT_PCT": {"label": "Spot-Accum - minimum au-dessus du support (% de l'amplitude S/R)", "default": 5.0},
    "SPOT_ACCUM_MIN_SR_AMPLITUDE_PCT": {"label": "Spot-Accum - amplitude minimale fourchette S/R (%)", "default": 2.0},
    "SPOT_ACCUM_MAX_ABOVE_SUPPORT_PCT": {"label": "Spot-Accum - maximum au-dessus du support (% de l'amplitude S/R)", "default": 10.0},
    "SPOT_ACCUM_TTP_ARM_PCT":           {"label": "Spot-Accum - TTP armement (% de PnL)", "default": 1.0},
    "SPOT_ACCUM_TTP_TOLERANCE_PCT":     {"label": "Spot-Accum - TTP marge de repli depuis le pic (%)", "default": 0.5},
    "SPOT_ACCUM_TARGET_SR_PCT":         {"label": "Spot-Accum - objectif (% distance support-resistance)", "default": 80.0},
    "SPOT_ACCUM_TRAILING_ARM_SR_PCT":   {"label": "Spot-Accum - armement trailing (% distance support-résistance)", "default": 70.0},
    "SPOT_ACCUM_SL_PCT_OF_PNL":         {"label": "Spot-Accum - SL simple (% du PnL)", "default": 1.5},
    "SPOT_ACCUM_HARD_SL_PCT":           {"label": "Spot-Accum - plafond dur (% du PnL, ferme sans condition)", "default": 5.0},
    "SPOT_ACCUM_REVERSAL_CONFIRM_CYCLES":    {"label": "Spot-Accum - retournement confirmé (cycles, ~10s chacun)", "default": 180},
    "SPOT_ACCUM_REVERSAL_MIN_EMA_MATURITY":  {"label": "Spot-Accum - maturité EMA200 minimale (bougies)", "default": 100},
    "ACCUMULATION_REVERSAL_CONFIRM_CYCLES":    {"label": "Accumulation - retournement confirmé (cycles, ~10s chacun)", "default": 180},
    "ACCUMULATION_REVERSAL_MIN_EMA_MATURITY":  {"label": "Accumulation - maturité EMA200 minimale (bougies)", "default": 100},
    "VOLUME_MIN_RATIO":        {"label": "Volume - ratio minimum vs moyenne","default": 1.2},
    "MOMENTUM_PERIOD":         {"label": "Momentum - periode (cycles)",      "default": 4},
    "MOMENTUM_THRESHOLD_PCT":  {"label": "Momentum - seuil %",               "default": 0.20},
    "CONFIDENCE_MIN_PCT":      {"label": "Confiance - seuil minimum %",      "default": 65.0},
    "CONFIDENCE_STEP_PCT":     {"label": "Confiance - pas d ajustement %",   "default": 5.0},
    "CONFIDENCE_MAX_PCT":      {"label": "Confiance - plafond dynamique %",  "default": 87.0},
    "CONFIDENCE_RESET_HOURS":  {"label": "Confiance - decroissance auto apres (h)", "default": 2.0},
    "AUTO_ACTIVATE_CONFIDENCE_PCT": {"label": "Auto-activation - seuil %",   "default": 80.0},
    "CRYPTO_OFFPEAK_HOUR_START_UTC": {"label": "Heures creuses - debut (UTC)", "default": 21},
    "CRYPTO_OFFPEAK_HOUR_END_UTC":   {"label": "Heures creuses - fin (UTC)",   "default": 23},
    "CPI_BLACKOUT_BEFORE_MIN": {"label": "Blackout CPI - minutes avant",     "default": 15},
    "CPI_BLACKOUT_AFTER_MIN":  {"label": "Blackout CPI - minutes apres",     "default": 30},

    # v4.42 — SUR DEMANDE EXPLICITE : jeu de seuils SL/TTP DEDIE au mode
    # Accumulation (LONG et SHORT confondus). default=None : Accumulation
    # continue de retomber sur les reglages du mode normal tant que rien
    # n est explicitement defini ici — ne rien toucher = aucun changement.
    "ACCUMULATION_SL_PCT_OF_E":             {"label": "Accumulation - SL (% de E)", "default": None},
    "ACCUMULATION_TTP_ARM1_PRICE_PCT":      {"label": "Accumulation - TTP armement (% de prix)", "default": None},
    "ACCUMULATION_TTP_LOCK1_PRICE_PCT":     {"label": "Accumulation - TTP verrou initial (% de prix)", "default": None},
    "ACCUMULATION_TTP_ARM2_PRICE_PCT":      {"label": "Accumulation - TTP palier 2 (% de prix)", "default": None},
    "ACCUMULATION_TTP_TRAIL_GAP_PRICE_PCT": {"label": "Accumulation - TTP marge de repli (% de prix)", "default": None},
    "ACCUMULATION_SL_ATR_MULTIPLIER":       {"label": "Accumulation - multiplicateur ATR (mode adaptatif)", "default": None},
    "FUNDING_SL_PCT_OF_E":             {"label": "Funding - SL (% de E)", "default": None},
    "FUNDING_TTP_ARM1_PRICE_PCT":      {"label": "Funding - TTP armement (% de prix)", "default": None},
    "FUNDING_TTP_LOCK1_PRICE_PCT":     {"label": "Funding - TTP verrou initial (% de prix)", "default": None},
    "FUNDING_TTP_ARM2_PRICE_PCT":      {"label": "Funding - TTP palier 2 (% de prix)", "default": None},
    "FUNDING_TTP_TRAIL_GAP_PRICE_PCT": {"label": "Funding - TTP marge de repli (% de prix)", "default": None},
    "ACCUMULATION_TTP_DYNAMIC_TRAIL_GAP_PCT": {"label": "Accumulation - marge du trailing dynamique dès l'armement (%)", "default": None},
    "FUNDING_TTP_DYNAMIC_TRAIL_GAP_PCT": {"label": "Funding - marge du trailing dynamique dès l'armement (%)", "default": None},
    "FUNDING_SL_ATR_MULTIPLIER":       {"label": "Funding - multiplicateur ATR (mode adaptatif)", "default": None},
}


@app.get("/api/config/advanced")
def get_advanced_config(email: str = Depends(require_user)):
    return {
        key: {"value": cfg.get(key, meta["default"]), "label": meta["label"], "default": meta["default"]}
        for key, meta in ADVANCED_SETTINGS.items()
    }


# v4.264 — FIX BUG CRITIQUE : le corps de requete type les valeurs en float,
# donc RSI_PERIOD=14 devenait 14.0 — et `prices[-(period + 1):]` leve alors
# TypeError (slice indices must be integers) : modifier une periode depuis
# l interface cassait l analyse de TOUS les actifs. Les reglages entiers
# (periodes, cycles, compteurs, heures) sont desormais convertis en int et
# bornes ; None n est accepte que pour les reglages "herite" (defaut None).
_RSI_FLOAT_THRESHOLDS = {"RSI_OVERSOLD", "RSI_OVERBOUGHT", "RSI_EXTREME_LOW", "RSI_EXTREME_HIGH"}
_ZERO_ALLOWED_INT_KEYS = {"TESTANA_NET_ON","FICHEALERTE_ON","FICHEALERTE_CALM_ON","CASSURE_ON","CASSURE_REBOND_ON","WS_FAST_CTX_ON","WS_SOFT_RESUB_ON","TESTANA_ON","ZONEORD_TREND_D1_STRUCT","TRENDF_STRUCT_EXIT_ON","TRENDF_REPLI_GARDE","SCALP_ENTRY_GATE_ON","SCALP_RADAR_ON","SELECTION_PENALTY_ON","ZONEORD_BTC_TRADE_BLOCK","SCALP_PENALTY_SCORE_PTS","ZONEORD_TREND_ON","ZONEORD_TREND_NO_PEAKLOCK","ZONEORD_REC_GRACE_H","ZONEORD_REC_TREND_H1","FUNDING_BE_ON","FUNDING_ASSET_BLOCK_ON","FUNDING_ASSET_BLOCK_HOURS","TRENDF_LIVE_ON","SUPSW_TRAIL_ON","SUPSW_REENTRY_ON","SUPSW_BTC_GATE_ON","SUPSW_RECENT_ON","SUPSW_RES_FILTER_ON","SUPSW_RIDE_ON","SUPSW_BTC_H4_MODE","SUPSW_MAX_TOUCHES","FUNDING_EXCLUDE_WEAK_COINS","FUNDING_STALE_ENABLED","FOREX_STALE_ENABLED","MANUAL_DEFAULT_SWING","FOREX_SCALP_STALE_ENABLED","FOREX_SCALP_EARLYFAIL_ENABLED","FXSWING_ENABLED","SUPSW_LEVER_SCALE","SUPSW_RESERVE_ASSETS","TRENDF_ENABLED","TRENDF_ALLOW_SHORT","TRENDF_PARALLEL","TRENDF_ENTRY_MODE","TRENDF_EXIT_H4_REVERSE","TRENDF_SCALP_UNIVERSE","TRENDF_IGNORE_RESERVE","TRENDF_REQUIRE_H1","TRENDF_EXIT_H1","TRENDF_COOLDOWN_SEC","SUPSW_ENABLED","SUPSW_EXIT_REQUIRE_H4_END","SUPSW_EXIT_LEVEL","FEES_IN_STATS","FOREX_SCALP_ENABLED", "FOREX_SCALP_REQUIRE_1M", "FOREX_SCALP_COOLDOWN_SEC","MTF_USE_H4_LOWER", "MTF_SIGNAL_MAX_AGE_SEC", "MTF_DOUBLE_PATTERN_ENABLED", "MTF_TREND_PATH_ENABLED", "MTF_REQUIRE_FLOW_CONFIRM", "MTF_REQUIRE_REAL_TARGET_ZONE", "MTF_REQUIRE_H1_STRUCTURE", "SPOT_ACCUM_TREND_MODE", "ACCUMULATION_TREND_MODE",
                          "CRYPTO_OFFPEAK_HOUR_START_UTC", "CRYPTO_OFFPEAK_HOUR_END_UTC",
                          "CPI_BLACKOUT_BEFORE_MIN", "CPI_BLACKOUT_AFTER_MIN",
                          "ACCUMULATION_LOSS_COOLDOWN_SEC", "SPOT_ACCUM_LOSS_COOLDOWN_SEC", "FUNDING_LOSS_COOLDOWN_SEC",
                          "ACCUMULATION_MAX_ENTRIES_PER_WINDOW", "SPOT_ACCUM_MAX_ENTRIES_PER_WINDOW",
                          "SPOT_ACCUM_SL_FLOW_MAX_WAIT_SEC", "SPOT_ACCUM_SL_PATIENCE_REQUIRE_TREND",
                          "MARKET_REGIME_FILTER_ENABLED", "SPOT_ACCUM_TRADE_HOUR_START_UTC", "ANTI_RANGE_RELATIVE_ENABLED", "SITUATION_RULES_ENABLED", "SITUATION_ALLOW_COUNTERTREND", "CONTINUATION_ENABLED", "CONTINUATION_PAPER_ONLY", "ENTRY_ENGINE_SIMPLE", "SIMPLE_ENGINE_DYNAMIC_LEVERAGE", "FUNDING_MODE_LIVE_ALLOWED", "LIVE_MIN_NOTIONAL_BUMP",
                          "ENTRY_ENGINE_MTF", "MTF_USE_DAILY", "MTF_USE_H1", "MTF_SCENARIO_ON", "ZONEORD_ON", "ZONEORD_LIVE", "ZONEORD_ZONE_H4", "ZONEORD_RECENT_ON", "ZONEORD_LOCK_ON", "ZONEORD_HOLD_H",
                          "SPOT_ACCUM_BYPASS_REQUIRE_TREND", "SPOT_ACCUM_BYPASS_FLOW_VETO", "SPOT_ACCUM_RISING_SUPPORT_ENABLED",
                          "SPOT_ACCUM_FRESH_BREAKOUT_COUNTER_TREND", "ACCUMULATION_FRESH_BREAKOUT_COUNTER_TREND",
                          "ACCUMULATION_BYPASS_REQUIRE_TREND", "ACCUMULATION_BYPASS_FLOW_VETO", "ACCUMULATION_TRADE_HOUR_START_UTC",
                          "FUNDING_TRADE_HOUR_START_UTC", "SPOT_ACCUM_TRADE_HOUR_END_UTC", "ACCUMULATION_TRADE_HOUR_END_UTC",
                          "FUNDING_TRADE_HOUR_END_UTC"}


def _is_int_setting(key: str) -> bool:
    default = ADVANCED_SETTINGS.get(key, {}).get("default")
    return isinstance(default, int) and not isinstance(default, bool) and key not in _RSI_FLOAT_THRESHOLDS


def _coerce_advanced_value(key: str, value):
    """Retourne (True, valeur_propre) ou (False, raison)."""
    default = ADVANCED_SETTINGS[key]["default"]
    if value is None:
        return (True, None) if default is None else (False, "valeur vide refusee pour ce reglage")
    if value != value or value in (float("inf"), float("-inf")):
        return False, "valeur invalide"
    if (key.startswith("ENTRY_FLOW_") or key.endswith("_FLOW_THRESHOLD") or key.endswith("_ENTRY_FLOW_CONFIRM_MIN") or key == "FRESH_BREAKOUT_COUNTER_TREND_MIN_FLOW") and not 0 <= value <= 1:
        return False, "doit etre entre 0 et 1 (pression de -1 a +1)"
    if key.endswith("_MIN_FLOW_CONVICTION") and not 0 <= value <= 1:
        return False, "entre 0 et 1"
    if key in ("SITUATION_RULES_ENABLED", "SITUATION_ALLOW_COUNTERTREND", "CONTINUATION_ENABLED", "CONTINUATION_PAPER_ONLY", "ENTRY_ENGINE_SIMPLE", "SIMPLE_ENGINE_DYNAMIC_LEVERAGE", "FUNDING_MODE_LIVE_ALLOWED", "LIVE_MIN_NOTIONAL_BUMP", "CONTINUATION_ENABLED", "CONTINUATION_PAPER_ONLY", "ENTRY_ENGINE_MTF", "MTF_USE_DAILY", "MTF_USE_H1") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key in ("SITUATION_REVERSAL_MIN_FLOW", "SITUATION_COUNTERTREND_MIN_FLOW") and not 0 <= value <= 1:
        return False, "entre 0 et 1"
    if key == "COUNTERTREND_TTP_MULT" and not 0.2 <= value <= 1:
        return False, "entre 0,2 et 1"
    if key == "MARKET_QUALITY_MAX_SPREAD_PCT" and not 0 <= value <= 5:
        return False, "entre 0 et 5 %"
    if key in ("MARKET_QUALITY_MIN_VOL_RATIO", "MARKET_QUALITY_MIN_ACTIVITY_RATIO") and not 0 <= value <= 5:
        return False, "entre 0 et 5"
    if key == "ANTI_RANGE_REL_MULT" and not 0.1 <= value <= 3:
        return False, "entre 0,1 et 3"
    if (key == "MARKET_REGIME_FILTER_ENABLED" or key == "ANTI_RANGE_RELATIVE_ENABLED" or "_BYPASS_" in key or key == "SPOT_ACCUM_RISING_SUPPORT_ENABLED" or key.endswith("_FRESH_BREAKOUT_COUNTER_TREND")) and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key.endswith("_TRADE_HOUR_START_UTC") and not 0 <= value <= 23:
        return False, "heure entre 0 et 23"
    if key.endswith("_TRADE_HOUR_END_UTC") and not 0 <= value <= 24:
        return False, "heure entre 0 et 24"
    if key == "MARKET_REGIME_BREADTH_PCT" and not 50 <= value <= 100:
        return False, "entre 50 et 100 %"
    if key == "SPOT_ACCUM_SL_PATIENCE_REQUIRE_TREND" and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key in ("MTF_REQUIRE_REAL_TARGET_ZONE", "MTF_REQUIRE_H1_STRUCTURE", "MTF_USE_H4_LOWER", "MTF_DOUBLE_PATTERN_ENABLED",
               "MTF_TREND_PATH_ENABLED", "MTF_REQUIRE_FLOW_CONFIRM") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key == "FEES_IN_STATS" and value not in (0, 1):
        return False, "1 (frais inclus) ou 0 (brut)"
    if key == "FEE_ROUND_TRIP_PCT" and not 0 <= value <= 1:
        return False, "entre 0 et 1 % du notionnel"
    if key == "FXSWING_ENABLED" and value not in (0, 1):
        return False, "1 (actif) ou 0 (eteint)"
    if key == "FXSWING_RISK_PCT" and not 0.05 <= value <= 3:
        return False, "entre 0,05 et 3 % du capital"
    if key == "FXSWING_MAX_NOTIONAL_USD" and not 5 <= value <= 300:
        return False, "entre 5 $ et 300 $"
    if key == "FXSWING_LEVERAGE" and not 1 <= value <= 10:
        return False, "entre 1 et 10"
    if key == "FXSWING_MAX_TRADES" and not 1 <= value <= 5:
        return False, "entre 1 et 5"
    if key in ("FXSWING_MIN_RISK_PCT", "FXSWING_MAX_RISK_PCT", "FXSWING_MAX_SPREAD_PCT") and not 0.01 <= value <= 10:
        return False, "entre 0,01 et 10 %"
    if key in ("FXSWING_MIN_RR", "FXSWING_MIN_NET_RR") and not 0.5 <= value <= 10:
        return False, "entre 0,5 et 10"
    if key == "FXSWING_MAX_HOLD_DAYS" and not 1 <= value <= 60:
        return False, "entre 1 et 60 jours"
    if key in ("SUPSW_EXIT_MIN_PCT", "SUPSW_EXIT_MAX_PCT") and not 0.1 <= value <= 10:
        return False, "entre 0,1 et 10 %"
    if key == "SUPSW_LEVERAGE" and not 1 <= value <= 10:
        return False, "entre 1 et 10"
    if key in ("SUPSW_LEVER_SCALE", "SUPSW_RESERVE_ASSETS") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key == "SUPSW_MARGIN_RISK_PCT" and not 1 <= value <= 30:
        return False, "entre 1 et 30 % de la marge"
    if key == "SUPSW_MIN_SL_PCT" and not 0.3 <= value <= 10:
        return False, "entre 0,3 et 10 %"
    if key in ("SUPSW_TP_LEV1", "SUPSW_TP_LEV2", "SUPSW_TP_LEV3",
               "SUPSW_TRAIL_PCT", "SUPSW_REENTRY_HOURS", "SUPSW_REENTRY_TOL_PCT",
               "SUPSW_RECENT_HOURS", "SUPSW_RECENT_ASSET_MIN_PCT", "SUPSW_RECENT_BTC_MIN_PCT",
               "SUPSW_RES_MIN_PCT", "SUPSW_RES_BUFFER_PCT", "SUPSW_RIDE_MAX_PCT", "SUPSW_RIDE_TRAIL_PCT") and not 0.3 <= value <= 15:
        return False, "entre 0,3 et 15 %"
    if key in ("SUPSW_ENABLED", "SUPSW_EXIT_REQUIRE_H4_END", "SUPSW_EXIT_LEVEL", "SUPSW_TRAIL_ON", "SUPSW_REENTRY_ON", "SUPSW_BTC_GATE_ON", "SUPSW_RECENT_ON", "SUPSW_RES_FILTER_ON", "SUPSW_RIDE_ON") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key == "SUPSW_BTC24_MIN" and not -20 <= value <= 20:
        return False, "entre -20 et 20 %"
    if key == "SUPSW_BTC_H4_MODE" and value not in (0, 1, 2):
        return False, "0, 1 ou 2"
    if key == "SUPSW_TRAIL_LOCK_PCT" and not 0 <= value <= 15:
        return False, "entre 0 et 15 %"
    if key == "SUPSW_MAX_TOUCHES" and not 0 <= value <= 50:
        return False, "entre 0 (aucune limite) et 50"
    if key == "SUPSW_SL_PCT" and not 0.5 <= value <= 15:
        return False, "entre 0,5 et 15 %"
    if key == "SUPSW_TP_PCT" and not 0.3 <= value <= 15:
        return False, "entre 0,3 et 15 %"
    if key == "SUPSW_RISK_PCT" and not 0.05 <= value <= 3:
        return False, "entre 0,05 et 3 % du capital"
    if key == "SUPSW_MAX_NOTIONAL_USD" and not 5 <= value <= 300:
        return False, "entre 5 $ et 300 $"
    if key == "SUPSW_MAX_TRADES" and not 1 <= value <= 5:
        return False, "entre 1 et 5"
    if key == "SUPSW_WINDOW" and not 3 <= value <= 12:
        return False, "entre 3 et 12 bougies"
    if key == "SUPSW_SIGNAL_MAX_AGE_SEC" and not 60 <= value <= 3600:
        return False, "entre 60 et 3600 secondes"
    if key == "SUPSW_MAX_HOLD_DAYS" and not 1 <= value <= 30:
        return False, "entre 1 et 30 jours"
    if key == "SUPSW_EXIT_BUFFER_ATR" and not 0 <= value <= 3:
        return False, "entre 0 et 3"
    if key == "SUPSW_EXIT_FLOW" and not -1 <= value <= 1:
        return False, "entre -1 et 1"
    if key in ("TRENDF_ENABLED", "TRENDF_ALLOW_SHORT", "TRENDF_PARALLEL", "TRENDF_ENTRY_MODE", "TRENDF_SCALP_UNIVERSE", "TRENDF_IGNORE_RESERVE", "TRENDF_REQUIRE_H1") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key in ("TRENDF_EXIT_H4_REVERSE", "TRENDF_EXIT_H1") and value not in (0, 1, 2):
        return False, "0 (ignoree), 1 (franchement retournee) ou 2 (n est plus dans le sens)"
    if key == "TRENDF_LOCK_ARM_PCT" and not 0 <= value <= 50:
        return False, "entre 0 et 50 % (0 = desactive)"
    if key == "TRENDF_LOCK_GIVEBACK_PCT" and not 5 <= value <= 100:
        return False, "entre 5 et 100 %"
    if key in ("TRENDF_BE_ARM_PCT", "TRENDF_TRAIL_ARM_PCT") and not 0 <= value <= 50:
        return False, "entre 0 et 50 % (0 = desactive)"
    if key == "SCALP_RADAR_ON" and value not in (0, 1):
        return False, "0 ou 1"
    if key == "SCALP_RADAR_MIN_N" and not 2 <= value <= 20:
        return False, "entre 2 et 20"
    if key == "SCALP_RADAR_WINDOW_SEC" and not 60 <= value <= 1800:
        return False, "entre 60 et 1800 s"
    if key in ("SELECTION_PENALTY_ON", "ZONEORD_BTC_TRADE_BLOCK") and value not in (0, 1):
        return False, "0 ou 1"
    if key == "SCALP_PENALTY_SCORE_PTS" and not 0 <= value <= 40:
        return False, "entre 0 et 40 points"
    if key == "ZONEORD_PENALTY_RR_EXTRA" and not 0 <= value <= 3:
        return False, "entre 0 et 3"
    if key == "SCALP_ENTRY_GATE_ON" and value not in (0, 1):
        return False, "0 ou 1"
    if key == "SCALP_GATE_KIJUN_MAX" and not (-5 <= value <= 0):
        return False, "entre -5 et 0"
    if key == "SCALP_GATE_EQH_MIN_PCT" and not (0 <= value <= 10):
        return False, "entre 0 et 10 %"
    if key == "TRENDF_LOCK2_ARM_PCT" and not (value == 0 or 1 <= value <= 50):
        return False, "0 (desactive) ou entre 1 et 50 %"
    if key == "TRENDF_REPLI_GARDE" and value not in (0, 1):
        return False, "0 ou 1"
    if key == "TRENDF_REPLI_FRAC" and not 0.2 <= value <= 1.5:
        return False, "entre 0,2 et 1,5"
    if key == "TRENDF_STRUCT_EXIT_ON" and value not in (0, 1):
        return False, "0 ou 1"
    if key == "TRENDF_STRUCT_BARS" and not 6 <= value <= 120:
        return False, "entre 6 et 120 heures"
    if key == "TRENDF_ADVERSE_CAP_PCT" and not 0 <= value <= 6:
        return False, "entre 0 (desactive) et 6 % du prix"
    if key == "TRENDF_LOCK2_FRAC" and not 0.1 <= value <= 0.95:
        return False, "entre 0,1 et 0,95"
    if key == "TRENDF_TRAIL_TOL_PCT" and not 0.1 <= value <= 10:
        return False, "entre 0,1 et 10 %"
    if key == "TRENDF_RISK_PCT" and not 0.05 <= value <= 3:
        return False, "entre 0,05 et 3 % du capital"
    if key == "TRENDF_FIXED_NOTIONAL_USD" and not (value == 0 or 10 <= value <= 600):
        return False, "0 (desactive) ou entre 10 et 600 $"
    if key in ("ZONEORD_TREND_ON", "ZONEORD_TREND_NO_PEAKLOCK", "ZONEORD_TREND_D1_STRUCT", "TESTANA_ON", "TESTANA_NET_ON", "FICHEALERTE_ON", "FICHEALERTE_CALM_ON", "WS_SOFT_RESUB_ON", "WS_FAST_CTX_ON", "CASSURE_ON", "CASSURE_REBOND_ON") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key == "FICHEALERTE_SCAN_SEC" and not 60 <= value <= 3600:
        return False, "entre 60 et 3600 secondes"
    if key == "FICHEALERTE_LIVE_SCAN_SEC" and not 60 <= value <= 3600:
        return False, "entre 60 et 3600 secondes"
    if key in ("FICHEALERTE_CALM_LEVEL1", "FICHEALERTE_CALM_LEVEL2") and not 0 <= value <= 5:
        return False, "entre 0 (désactivé) et 5 % de prix"
    if key == "TESTANA_NET_PTS" and not 1 <= value <= 12:
        return False, "entre 1 et 12 points"
    if key == "FICHEALERTE_NET_PTS" and not 1 <= value <= 12:
        return False, "entre 1 et 12 points"
    if key == "FICHEALERTE_CONFIRM" and not 1 <= value <= 5:
        return False, "entre 1 et 5 lectures"
    if key == "FICHEALERTE_COOLDOWN_MIN" and not 1 <= value <= 1440:
        return False, "entre 1 et 1440 minutes"
    if key == "CASSURE_ZONE_MAX_PCT" and not 0.5 <= value <= 10:
        return False, "entre 0,5 et 10 %"
    if key == "CASSURE_MARGE_PCT" and not 0 <= value <= 1:
        return False, "entre 0 et 1 %"
    if key == "CASSURE_REBOND_PCT" and not 0.1 <= value <= 3:
        return False, "entre 0,1 et 3 %"
    if key == "CASSURE_ZONE_BARS" and not 8 <= value <= 48:
        return False, "entre 8 et 48 bougies"
    if key == "ZONEORD_TREND_SL_PCT" and not 0.3 <= value <= 10:
        return False, "entre 0,3 et 10 %"
    if key == "ZONEORD_TREND_TP_PCT" and not 1 <= value <= 30:
        return False, "entre 1 et 30 %"
    if key == "ZONEORD_TREND_LOCK_ARM" and not 0.2 <= value <= 20:
        return False, "entre 0,2 et 20 %"
    if key == "ZONEORD_TREND_LOCK2_ARM" and value != 0 and not 0.5 <= value <= 20:
        return False, "entre 0,5 et 20 % (0 = désactivé)"
    if key == "ZONEORD_TREND_LOCK2_FRAC" and not 0.1 <= value <= 0.95:
        return False, "entre 0,1 et 0,95"
    if key == "ZONEORD_TREND_LOCK_FRAC" and not 0.1 <= value <= 0.95:
        return False, "entre 0,1 et 0,95"
    if key == "ZONEORD_TREND_HOLD_H" and not 1 <= value <= 72:
        return False, "entre 1 et 72 heures"
    if key == "TRENDF_MAX_NOTIONAL_USD" and not 5 <= value <= 300:
        return False, "entre 5 $ et 300 $"
    if key == "TRENDF_LIVE_ON" and value not in (0, 1):
        return False, "1 (reel) ou 0 (paper)"
    if key == "TRENDF_LIVE_MAX_NOTIONAL_USD" and not 10.5 <= value <= 300:
        return False, "entre 10,5 $ et 300 $"
    if key == "TRENDF_LEVERAGE" and not 1 <= value <= 10:
        return False, "entre 1 et 10"
    if key == "TRENDF_MAX_TRADES" and not 1 <= value <= 8:
        return False, "entre 1 et 8"
    if key == "TRENDF_STOP_ATR" and not 0.5 <= value <= 10:
        return False, "entre 0,5 et 10 ATR"
    if key in ("TRENDF_MIN_STOP_PCT", "TRENDF_MAX_STOP_PCT") and not 0.1 <= value <= 20:
        return False, "entre 0,1 et 20 %"
    if key == "TRENDF_BREAK_BARS" and not 3 <= value <= 48:
        return False, "entre 3 et 48 bougies"
    if key == "TRENDF_MIN_FLOW" and not 0 <= value <= 1:
        return False, "entre 0 et 1"
    if key == "TRENDF_MAX_EXT_ATR" and not 0 <= value <= 20:
        return False, "entre 0 et 20 (0 = pas de limite)"
    if key == "TRENDF_MAX_SPREAD_PCT" and not 0.005 <= value <= 1:
        return False, "entre 0,005 et 1 %"
    if key == "TRENDF_MAX_HOLD_DAYS" and not 1 <= value <= 120:
        return False, "entre 1 et 120 jours"
    if key == "TRENDF_COOLDOWN_SEC" and not 0 <= value <= 172800:
        return False, "entre 0 et 172800 secondes"
    if key in ("FOREX_SCALP_ENABLED", "FOREX_SCALP_REQUIRE_1M", "FOREX_SCALP_STALE_ENABLED", "FOREX_SCALP_EARLYFAIL_ENABLED") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key in ("FUNDING_BE_ON", "FUNDING_ASSET_BLOCK_ON") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key == "FUNDING_BE_ARM_PCT" and not 0.05 <= value <= 2:
        return False, "entre 0,05 et 2"
    if key == "FUNDING_BE_LOCK_PCT" and not -0.2 <= value <= 1:
        return False, "entre -0,2 et 1"
    if key == "FUNDING_ASSET_BLOCK_MIN_TRADES" and not 5 <= value <= 100:
        return False, "entre 5 et 100"
    if key == "FUNDING_ASSET_BLOCK_WINDOW" and not 5 <= value <= 200:
        return False, "entre 5 et 200"
    if key == "FUNDING_ASSET_BLOCK_WINRATE" and not 10 <= value <= 90:
        return False, "entre 10 et 90 %"
    if key == "FUNDING_ASSET_BLOCK_HOURS" and not 0 <= value <= 720:
        return False, "entre 0 et 720 heures"
    if key in ("FUNDING_EXCLUDE_WEAK_COINS", "FUNDING_STALE_ENABLED", "FOREX_STALE_ENABLED") and value not in (0, 1):
        return False, "1 (oui) ou 0 (non)"
    if key == "FUNDING_MAX_ANNUAL_PCT" and not 0 <= value <= 1000:
        return False, "entre 0 (sans plafond) et 1000 %"
    if key == "MANUAL_DEFAULT_SWING" and value not in (0, 1):
        return False, "0 ou 1"
    if key == "ASSET_BT_DAYS" and not 30 <= value <= 180:
        return False, "entre 30 et 180 jours"
    if key == "FOREX_STALE_MIN" and not 10 <= value <= 720:
        return False, "entre 10 et 720 minutes"
    if key == "FOREX_STALE_PEAK_PCT" and not 0 <= value <= 1:
        return False, "entre 0 et 1 % du prix"
    if key == "FUNDING_STALE_MIN" and not 5 <= value <= 240:
        return False, "entre 5 et 240 minutes"
    if key == "FUNDING_STALE_PEAK_PCT" and not 0 <= value <= 1:
        return False, "entre 0 et 1 % du prix"
    if key == "FOREX_SCALP_STALE_MIN" and not 2 <= value <= 60:
        return False, "entre 2 et 60 minutes"
    if key in ("FOREX_SCALP_STALE_PEAK_PCT", "FOREX_SCALP_EARLYFAIL_PEAK_PCT") and not 0 <= value <= 1:
        return False, "entre 0 et 1 % du prix"
    if key == "FOREX_SCALP_EARLYFAIL_RISK_FRAC" and not 0.1 <= value <= 1:
        return False, "entre 0,1 et 1"
    if key == "FOREX_SCALP_FEE_PCT" and not 0 <= value <= 1:
        return False, "entre 0 et 1 % du notionnel"
    if key == "FOREX_SCALP_NOTIONAL_USD" and not 5 <= value <= 200:
        return False, "entre 5 $ et 200 $"
    if key == "FOREX_SCALP_LEVERAGE" and not 1 <= value <= 10:
        return False, "entre 1 et 10"
    if key == "FOREX_SCALP_MAX_TRADES" and not 1 <= value <= 5:
        return False, "entre 1 et 5"
    if key == "MTF_ZONE_MAX_WIDTH_ATR" and not 0 <= value <= 10:
        return False, "entre 0 (sans limite) et 10 ATR"
    if key == "MTF_MIN_FLOW_PRESSURE" and not -1 <= value <= 1:
        return False, "entre -1 et +1"
    if key == "MTF_SIGNAL_MAX_AGE_SEC" and not 0 <= value <= 86400:
        return False, "entre 0 (sans limite) et 86 400 secondes"
    if key == "MTF_MAX_RISK_PCT" and not 0.5 <= value <= 20:
        return False, "entre 0,5 % et 20 %"
    if key.endswith("_TREND_MODE") and value not in (0, 1, 2):
        return False, "0, 1 ou 2"
    if key == "FUNDING_MAX_ACTIVITY_RATIO" and not 0 <= value <= 20:
        return False, "entre 0 (aucun plafond) et 20"
    if key == "FUNDING_MAX_SPREAD_PCT" and not 0 <= value <= 5:
        return False, "entre 0 (aucun plafond) et 5 %"
    if key == "MTF_MIN_RR" and not 0.5 <= value <= 5:
        return False, "entre 0,5 et 5"
    if key == "MTF_RISK_PCT" and not 0.05 <= value <= 2:
        return False, "entre 0,05 % et 2 % du capital"
    if key.endswith("_SL_CAP_PCT") and not 0.2 <= value <= 5:
        return False, "doit etre entre 0,2 et 5 %"
    if _is_int_setting(key):
        value = int(round(value))
        if key.endswith("_UTC") and not key.endswith("_END_UTC") and not 0 <= value <= 23:
            return False, "heure hors plage 0-23"
        if value < (0 if key in _ZERO_ALLOWED_INT_KEYS else 1):
            return False, "doit etre >= 1" if key not in _ZERO_ALLOWED_INT_KEYS else "doit etre >= 0"
    return True, value


def _normalize_loaded_advanced_settings():
    """Corrige les valeurs deja enregistrees en base (floats 14.0 ecrits par
    les versions precedentes) au chargement."""
    for key in ADVANCED_SETTINGS:
        if key in cfg and cfg[key] is not None and _is_int_setting(key):
            try:
                cfg[key] = int(round(float(cfg[key])))
            except (TypeError, ValueError):
                cfg[key] = ADVANCED_SETTINGS[key]["default"]


_normalize_loaded_advanced_settings()


class AdvancedConfigBody(BaseModel):
    # v4.42 — Optional[float] (pas juste float) : autorise l envoi explicite
    # de None pour REINITIALISER un reglage Accumulation dedie et revenir a
    # l heritage du mode normal (voir ACCUMULATION_SL_PCT_OF_E etc.).
    values: Dict[str, Optional[float]]


@app.put("/api/config/advanced")
def put_advanced_config(body: AdvancedConfigBody, email: str = Depends(require_user)):
    applied, ignored = {}, []
    for key, value in body.values.items():
        if key not in ADVANCED_SETTINGS:
            ignored.append(key)
            continue
        ok, clean = _coerce_advanced_value(key, value)
        if not ok:
            ignored.append(f"{key} ({clean})")
            continue
        _apply_and_persist(key, clean)
        applied[key] = clean
    return {"ok": True, "applied": applied, "ignored": ignored}


@app.get("/api/config")
def get_config(email: str = Depends(require_user)):
    return _public_config()


@app.put("/api/config")
def put_config(body: ConfigBody, email: str = Depends(require_user)):
    if body.trading_mode is not None:
        if bot.trading_enabled:
            raise HTTPException(400, "Arretez le bot avant de changer de mode (paper/live)")
        if body.trading_mode not in ("paper", "live"):
            raise HTTPException(400, "trading_mode doit etre 'paper' ou 'live'")
        _apply_and_persist("MODE", body.trading_mode)

    if body.position_pct is not None:
        _apply_and_persist("POSITION_SIZE_PCT", body.position_pct)

    # v4.10 — moteur ASYMETRIQUE : SL en % de E (perte $ plafonnee), TP en %
    # de mouvement de prix (gain $ amplifie par le levier). Les champs $
    # legacy (max_loss_usd, quick_profit_usd) restent acceptes pour compat
    # avec l interface actuelle : convertis a la volee via une estimation de
    # E a levier x1 (capital/POSITION_SIZE_PCT courants).
    e_estimate = cfg["CAPITAL_USD"] * cfg["POSITION_SIZE_PCT"] / 100

    if body.max_loss_usd is not None:
        if e_estimate > 0:
            _apply_and_persist("SL_PCT_OF_E", body.max_loss_usd / e_estimate * 100)
        else:
            raise HTTPException(400, "Capital/position_pct invalides pour convertir max_loss_usd en %")

    if body.quick_profit_usd is not None:
        if e_estimate > 0:
            _apply_and_persist("TTP_ARM1_PRICE_PCT", body.quick_profit_usd / e_estimate * 100)
        else:
            raise HTTPException(400, "Capital/position_pct invalides pour convertir quick_profit_usd en %")

    if body.sl_pct_of_e is not None:
        _apply_and_persist("SL_PCT_OF_E", body.sl_pct_of_e)

    if body.ttp_arm1_price_pct is not None:
        _apply_and_persist("TTP_ARM1_PRICE_PCT", body.ttp_arm1_price_pct)

    if body.ttp_lock1_price_pct is not None:
        _apply_and_persist("TTP_LOCK1_PRICE_PCT", body.ttp_lock1_price_pct)

    if body.ttp_arm2_price_pct is not None:
        _apply_and_persist("TTP_ARM2_PRICE_PCT", body.ttp_arm2_price_pct)

    if body.ttp_trail_gap_price_pct is not None:
        _apply_and_persist("TTP_TRAIL_GAP_PRICE_PCT", body.ttp_trail_gap_price_pct)

    if body.max_open_trades is not None:
        clamped = max(1, min(body.max_open_trades, len(SUPPORTED_TICKERS)))
        _apply_and_persist("MAX_OPEN_TRADES", clamped)

    if body.auto_activate_confidence_pct is not None:
        clamped_conf = max(50.0, min(body.auto_activate_confidence_pct, 100.0))
        _apply_and_persist("AUTO_ACTIVATE_CONFIDENCE_PCT", clamped_conf)

    # v3.2 — FIX : ignore une chaine vide plutot que d ecraser un wallet deja
    # enregistre — un formulaire n envoyant pas de wallet ne doit jamais
    # pouvoir effacer celui deja configure (defense en profondeur, en plus
    # du fix cote interface qui ne l envoie plus vide).
    if body.wallet:
        _apply_and_persist("WALLET_ADDRESS", be._clean_hex_secret(body.wallet))

    if body.api_key and not body.api_key.startswith("****"):
        _apply_and_persist("PRIVATE_KEY", be._clean_hex_secret(body.api_key))

    if body.active_coins is not None:
        valid = [c for c in body.active_coins if c in SUPPORTED_TICKERS]
        ignored = [c for c in body.active_coins if c not in SUPPORTED_TICKERS]
        old_active = set(cfg.get("ACTIVE_COINS") or SUPPORTED_TICKERS)
        new_active = set(valid)
        removed = old_active - new_active  # actifs que l utilisateur vient de desactiver
        added    = new_active - old_active  # actifs que l utilisateur vient de reactiver
        # v4.3 — une desactivation manuelle depuis l onglet Marches est une
        # exclusion EXPLICITE : elle doit tenir meme si la confiance de cet
        # actif remonte tres haut ensuite (voir _gate_active_or_auto_activate
        # dans bot_engine.py). Une reactivation manuelle leve cette exclusion.
        manual_exclude = set(cfg.get("MANUAL_EXCLUDE_COINS", []))
        manual_exclude |= removed
        manual_exclude -= added
        _apply_and_persist("ACTIVE_COINS", valid)
        _apply_and_persist("MANUAL_EXCLUDE_COINS", sorted(manual_exclude))
        if removed:
            _push_log("warn", f"Actifs desactives manuellement (ne seront plus jamais auto-reactives) : {', '.join(sorted(removed))}")
        if ignored:
            _push_log("warn", f"Actifs ignores (non supportes par ce bot) : {', '.join(ignored)}")

    return _public_config()


class HyperliquidBody(BaseModel):
    # v3.2 — FIX : l interface (index.html) envoie ces champs sous les noms
    # "hl_wallet" / "hl_api_key" a cet endpoint precis (un autre formulaire,
    # sur /api/config, utilise "wallet"/"api_key" — les deux sont donc geres
    # ici par securite). Le mismatch precedent faisait que la requete
    # "reussissait" (200 OK) sans rien enregistrer reellement.
    wallet: Optional[str] = None
    api_key: Optional[str] = None
    hl_wallet: Optional[str] = None
    hl_api_key: Optional[str] = None


@app.put("/api/config/hyperliquid")
def put_hyperliquid(body: HyperliquidBody, email: str = Depends(require_user)):
    wallet = body.wallet or body.hl_wallet
    api_key = body.api_key or body.hl_api_key
    if wallet:
        _apply_and_persist("WALLET_ADDRESS", be._clean_hex_secret(wallet))
    if api_key and not api_key.startswith("****"):
        _apply_and_persist("PRIVATE_KEY", be._clean_hex_secret(api_key))
    return {"ok": True, "note": "Prend effet au prochain demarrage du bot (arret puis demarrage)."}


class FinnhubBody(BaseModel):
    finnhub_key: str


@app.put("/api/config/finnhub")
def put_finnhub(body: FinnhubBody, email: str = Depends(require_user)):
    _apply_and_persist("FINNHUB_API_KEY", body.finnhub_key)
    return {"ok": True}


MODE_ACTIVE_COINS_KEY = {
    "accumulation": "ACCUMULATION_ACTIVE_COINS",
    "funding_contrarian": "FUNDING_ACTIVE_COINS",
    "spot_accumulation": "SPOT_ACCUM_ACTIVE_COINS",
}


class ModeCoinBody(BaseModel):
    mode: str
    ticker: str
    active: bool


@app.put("/api/config/mode-coins")
def put_mode_coins(body: ModeCoinBody, email: str = Depends(require_user)):
    """v4.44 — SUR DEMANDE EXPLICITE : bascule un actif ON/OFF pour un mode
    PRECIS (Accumulation/Funding/Spot-Accum), en un clic, independamment de
    la liste globale (Marches). Au premier reglage pour un mode, initialise
    sa liste dediee a partir de la liste globale ACTIVE_COINS actuelle
    (pour ne pas desactiver silencieusement tout le reste d un coup)."""
    key = MODE_ACTIVE_COINS_KEY.get(body.mode)
    if not key:
        raise HTTPException(400, f"Mode inconnu : {body.mode}")
    current = cfg.get(key)
    if current is None:
        current = list(cfg.get("ACTIVE_COINS") or [])
    else:
        current = list(current)
    ticker = _norm_ticker(body.ticker)
    if body.active and ticker not in current:
        current.append(ticker)
    elif not body.active and ticker in current:
        current.remove(ticker)
    _apply_and_persist(key, current)
    return {"ok": True, "mode": body.mode, "active_coins": current}


class StrategyModeBody(BaseModel):
    strategy: str  # "forex" | "accumulation" | "funding_contrarian" | "spot_accumulation"
    value: Optional[str] = None  # "paper" | "live" | None (suit le mode global)


@app.put("/api/config/strategy-mode")
def put_strategy_mode(body: StrategyModeBody, email: str = Depends(require_user)):
    """v4.87 — SUR DEMANDE EXPLICITE : bascule un mode precis entre paper et
    live, independamment du mode global du bot et des 3 autres modes.
    value=None retire la personnalisation (retombe sur le mode global)."""
    valid_strategies = ("forex", "accumulation", "funding_contrarian", "spot_accumulation")
    if body.strategy not in valid_strategies:
        raise HTTPException(400, f"Mode inconnu : {body.strategy}")
    if body.value is not None and body.value not in ("paper", "live"):
        raise HTTPException(400, "value doit etre 'paper', 'live', ou absent")
    current = cfg.get("STRATEGY_MODE_OVERRIDE") or {}
    current = dict(current)
    current[body.strategy] = body.value
    _apply_and_persist("STRATEGY_MODE_OVERRIDE", current)
    return {"ok": True, "strategy": body.strategy, "value": body.value}


class StrategyTradingEnabledBody(BaseModel):
    strategy: str  # "forex" | "accumulation" | "funding_contrarian" | "spot_accumulation"
    enabled: bool


@app.put("/api/config/strategy-trading-enabled")
def put_strategy_trading_enabled(body: StrategyTradingEnabledBody, email: str = Depends(require_user)):
    """v4.106 — SUR DEMANDE EXPLICITE : Marche/Arret INDEPENDANT par mode —
    enabled=False bloque UNIQUEMENT l ouverture de nouveaux trades pour ce
    mode precis ; les positions deja ouvertes de ce mode continuent d etre
    gerees normalement (SL/TTP/retournement) jusqu a leur fermeture."""
    valid_strategies = ("forex", "accumulation", "funding_contrarian", "spot_accumulation")
    if body.strategy not in valid_strategies:
        raise HTTPException(400, f"Mode inconnu : {body.strategy}")
    current = cfg.get("STRATEGY_TRADING_ENABLED") or {}
    current = dict(current)
    current[body.strategy] = body.enabled
    _apply_and_persist("STRATEGY_TRADING_ENABLED", current)
    _push_log("ok" if body.enabled else "warn", f"{'▶️' if body.enabled else '⏸️'} Mode {body.strategy} {'redemarre' if body.enabled else 'arrete'} — {'nouveaux trades autorises' if body.enabled else 'nouveaux trades bloques, positions ouvertes gerees normalement'}.")
    return {"ok": True, "strategy": body.strategy, "enabled": body.enabled}


class StrategyGoLiveBody(BaseModel):
    strategy: str  # "forex" | "accumulation" | "funding_contrarian" | "spot_accumulation"


@app.post("/api/config/strategy-go-live")
def post_strategy_go_live(body: StrategyGoLiveBody, email: str = Depends(require_user)):
    """v4.88 — SUR DEMANDE EXPLICITE : bascule un mode precis en LIVE, en
    une seule action combinee (le frontend demande deja confirmation avant
    d appeler cet endpoint, vu son caractere irreversible) :
      1) Ferme TOUTES les positions actuellement ouvertes pour ce mode
      2) Efface l historique (trades fermes) de ce mode uniquement
      3) Si des identifiants Hyperliquid sont configures, synchronise le
         capital reel du compte (remplace le capital local — attention,
         ce capital est PARTAGE entre tous les modes, meme ceux restes en
         paper, car le bot n a qu un seul pot de capital)
      4) Force enfin ce mode sur "live" via STRATEGY_MODE_OVERRIDE
    """
    valid_strategies = ("forex", "accumulation", "funding_contrarian", "spot_accumulation")
    if body.strategy not in valid_strategies:
        raise HTTPException(400, f"Mode inconnu : {body.strategy}")

    # v4.298 — FIX : la bascule en live ne ferme plus que les positions PAPER
    # de ce mode et N EFFACE PLUS AUCUN historique (les statistiques live
    # sont de toute facon calculees sur les seuls trades live). Avant, chaque
    # aller-retour paper/live effacait les trades REELS du mode, et leurs
    # pertes disparaissaient des bilans.
    closed_count = bot._close_all_trades_for_strategy(body.strategy, paper_only=True)
    deleted_count = 0
    if db.get_meta(f"live_since_{body.strategy}") is None:
        db.set_meta(f"live_since_{body.strategy}", db.now_iso())

    capital_synced = False
    new_capital = None
    if bot.info is not None and cfg.get("WALLET_ADDRESS"):
        real_balance = be.sync_capital_from_hyperliquid(bot.info, cfg["WALLET_ADDRESS"])
        if real_balance is not None and real_balance > 0:
            # v4.89 — FIX : alimente le pot LIVE separe, plus jamais le
            # capital paper partage — les deux ne se melangent plus.
            bot.live_capital_base = real_balance
            if db.get_meta("live_initial_balance") is None:  # v4.298 — capital de depart du live, fige une fois
                db.set_meta("live_initial_balance", str(real_balance))
            capital_synced = True
            new_capital = real_balance
            _push_log("ok", f"💰 Capital LIVE synchronise depuis Hyperliquid suite au passage de {body.strategy} en live : ${real_balance:.2f} (capital paper des autres modes inchange)")

    current = cfg.get("STRATEGY_MODE_OVERRIDE") or {}
    current = dict(current)
    current[body.strategy] = "live"
    _apply_and_persist("STRATEGY_MODE_OVERRIDE", current)

    _push_log("warn", f"🔴 Mode {body.strategy} bascule en LIVE — {closed_count} position(s) paper fermee(s), historique conserve.")

    return {
        "ok": True,
        "strategy": body.strategy,
        "closed_positions": closed_count,
        "deleted_history": deleted_count,
        "capital_synced": capital_synced,
        "new_capital": new_capital,
    }


@app.post("/api/config/strategy-clear-only")
def post_strategy_clear_only(body: StrategyGoLiveBody, email: str = Depends(require_user)):
    """v4.165 — SUR DEMANDE EXPLICITE : version SANS le passage en live de
    strategy-go-live — ferme toutes les positions ouvertes pour ce mode et
    efface son historique, mais NE TOUCHE PAS a son statut paper/live
    (contrairement a strategy-go-live, qui force le passage en live comme
    etape finale). Utile pour repartir sur une base propre (ex: mode
    Normal reoriente vers un nouvel univers d actifs) sans forcer d
    engagement en argent reel."""
    valid_strategies = ("forex", "accumulation", "funding_contrarian", "spot_accumulation")
    if body.strategy not in valid_strategies:
        raise HTTPException(400, f"Mode inconnu : {body.strategy}")

    closed_count = bot._close_all_trades_for_strategy(body.strategy)
    deleted_count = db.clear_trades_by_strategy(body.strategy, keep_live=True)  # v4.298 : jamais les trades live

    _push_log("info", f"🧹 Nettoyage {body.strategy} — {closed_count} position(s) fermee(s), {deleted_count} trade(s) PAPER efface(s) (historique live conserve). Statut paper/live inchange.")

    return {
        "ok": True,
        "strategy": body.strategy,
        "closed_positions": closed_count,
        "deleted_history": deleted_count,
    }


class ModeCoinResetBody(BaseModel):
    mode: str


@app.put("/api/config/mode-coins/reset")
def reset_mode_coins(body: ModeCoinResetBody, email: str = Depends(require_user)):
    """v4.52 — SUR DEMANDE EXPLICITE : reinitialise la liste d actifs d un
    mode PRECIS pour qu elle revienne a heriter de la liste globale
    (Marches) — corrige le cas ou un mode etait reste bloque sur une liste
    personnalisee figee (ex: 5 actifs), sans plus jamais suivre les
    changements faits dans Marches, faute d un moyen de revenir en arriere."""
    key = MODE_ACTIVE_COINS_KEY.get(body.mode)
    if not key:
        raise HTTPException(400, f"Mode inconnu : {body.mode}")
    _apply_and_persist(key, None)
    return {"ok": True, "mode": body.mode, "active_coins": None}


class FiltersBody(BaseModel):
    filter_hours: Optional[bool] = None
    filter_weekend: Optional[bool] = None
    filter_macro: Optional[bool] = None
    accumulation_enabled: Optional[bool] = None
    accumulation_require_trend_confirm: Optional[bool] = None
    sl_ttp_adaptive_enabled: Optional[bool] = None
    funding_mode_enabled: Optional[bool] = None
    funding_mode_live_allowed: Optional[bool] = None
    require_sr_ema200_separation: Optional[bool] = None
    unified_simplified_mode: Optional[bool] = None
    unified_full_simplified_mode: Optional[bool] = None
    unified_require_sr_amplitude: Optional[bool] = None
    ttp_trend_hold_filter_enabled: Optional[bool] = None
    unified_require_adx_confirm: Optional[bool] = None
    ttp_dynamic_from_arm1: Optional[bool] = None
    spot_accum_enabled: Optional[bool] = None
    spot_accum_sl_enabled: Optional[bool] = None
    spot_accum_require_adx_confirm: Optional[bool] = None
    accumulation_reversal_exit_enabled: Optional[bool] = None
    spot_accum_hard_sl_enabled: Optional[bool] = None


@app.put("/api/config/filters")
def put_filters(body: FiltersBody, email: str = Depends(require_user)):
    # filter_hours  -> heures creuses crypto (CRYPTO_OFFPEAK_ENABLED)
    # filter_weekend-> fermeture Forex sur PAXG (FOREX_SYMBOLS)
    # filter_macro  -> blackout CPI Finnhub (CPI_BLACKOUT_ENABLED)
    if body.filter_hours is not None:
        _apply_and_persist("CRYPTO_OFFPEAK_ENABLED", body.filter_hours)
    if body.filter_weekend is not None:
        _apply_and_persist("FOREX_SYMBOLS", ["PAXG"] if body.filter_weekend else [])
    if body.filter_macro is not None:
        _apply_and_persist("CPI_BLACKOUT_ENABLED", body.filter_macro)
    # v4.8 — mode Accumulation (LONG pres du support / SHORT pres de la
    # resistance, independant de la logique RSI/tendance normale)
    if body.accumulation_enabled is not None:
        _apply_and_persist("ACCUMULATION_ENABLED", body.accumulation_enabled)
    if body.accumulation_require_trend_confirm is not None:
        _apply_and_persist("ACCUMULATION_REQUIRE_TREND_CONFIRM", body.accumulation_require_trend_confirm)
    # v4.24 — SL/TTP adaptatifs a l ATR reel (unique/global : un seul
    # multiplicateur pour tous les actifs, mais le resultat differe par
    # actif car chacun a sa propre ATR au moment de l entree — voir
    # SL_ATR_MULTIPLIER/SL_PCT_MIN/SL_PCT_MAX dans Parametres avances).
    if body.sl_ttp_adaptive_enabled is not None:
        _apply_and_persist("SL_TTP_ADAPTIVE_ENABLED", body.sl_ttp_adaptive_enabled)
    # v4.33 — mode Funding Contrarian : source de signal differente
    # (desequilibre de position via le funding rate, pas RSI/MACD/EMA).
    # funding_mode_live_allowed reste False par defaut : meme active, ce
    # mode simule ses trades (paper) tant que ce deuxieme interrupteur n est
    # pas leve manuellement, quel que soit le mode global du bot — protege
    # un capital de trading deja fragilise pendant la phase de validation.
    if body.funding_mode_enabled is not None:
        _apply_and_persist("FUNDING_MODE_ENABLED", body.funding_mode_enabled)
    if body.funding_mode_live_allowed is not None:
        _apply_and_persist("FUNDING_MODE_LIVE_ALLOWED", body.funding_mode_live_allowed)
    # v4.37 — bloque un LONG/SHORT si le support/resistance est proche ET du
    # mauvais cote de l EMA200 (marche en range pur, sans separation nette
    # de sa moyenne longue) — DESACTIVE par defaut.
    if body.require_sr_ema200_separation is not None:
        _apply_and_persist("REQUIRE_SR_EMA200_SEPARATION", body.require_sr_ema200_separation)
    # v4.58 — mode SIMPLIFIE : 3 conditions communes (tendance+ADX,
    # proximite 1-5%, amplitude S/R) remplacent la complexite empilee sur le
    # mode normal, et s ajoutent a Accumulation. ACTIF par defaut.
    if body.unified_simplified_mode is not None:
        _apply_and_persist("UNIFIED_SIMPLIFIED_MODE", body.unified_simplified_mode)
    if body.unified_full_simplified_mode is not None:
        _apply_and_persist("UNIFIED_FULL_SIMPLIFIED_MODE", body.unified_full_simplified_mode)
    if body.unified_require_sr_amplitude is not None:
        _apply_and_persist("UNIFIED_REQUIRE_SR_AMPLITUDE", body.unified_require_sr_amplitude)
    if body.ttp_trend_hold_filter_enabled is not None:
        _apply_and_persist("TTP_TREND_HOLD_FILTER_ENABLED", body.ttp_trend_hold_filter_enabled)
    if body.unified_require_adx_confirm is not None:
        _apply_and_persist("UNIFIED_REQUIRE_ADX_CONFIRM", body.unified_require_adx_confirm)
    if body.ttp_dynamic_from_arm1 is not None:
        _apply_and_persist("TTP_DYNAMIC_FROM_ARM1", body.ttp_dynamic_from_arm1)
    # v4.43 — mode Spot-Accumulation (achat d actif esprit spot, aucun SL
    # par defaut, levier toujours x1). spot_accum_sl_enabled ajoute un SL
    # optionnel en % du PnL (voir SPOT_ACCUM_SL_PCT_OF_PNL dans Parametres avances).
    if body.spot_accum_enabled is not None:
        _apply_and_persist("SPOT_ACCUM_ENABLED", body.spot_accum_enabled)
    if body.spot_accum_sl_enabled is not None:
        _apply_and_persist("SPOT_ACCUM_SL_ENABLED", body.spot_accum_sl_enabled)
    if body.spot_accum_require_adx_confirm is not None:
        _apply_and_persist("SPOT_ACCUM_REQUIRE_ADX_CONFIRM", body.spot_accum_require_adx_confirm)
    if body.accumulation_reversal_exit_enabled is not None:
        _apply_and_persist("ACCUMULATION_REVERSAL_EXIT_ENABLED", body.accumulation_reversal_exit_enabled)
    if body.spot_accum_hard_sl_enabled is not None:
        _apply_and_persist("SPOT_ACCUM_HARD_SL_ENABLED", body.spot_accum_hard_sl_enabled)
    return {"ok": True}


class AiContinuousBody(BaseModel):
    enabled: bool


@app.put("/api/config/ai-continuous")
def put_ai_continuous(body: AiContinuousBody, email: str = Depends(require_user)):
    # Aucun equivalent fonctionnel dans ce bot (pas de couche IA generative
    # de signaux) — stocke pour compatibilite avec l interface, sans effet.
    db.set_config_override("ai_continuous", body.enabled)
    return {"ok": True, "note": "Reserve — sans effet sur ce bot (pas de moteur IA continu)."}


# ─────────────────────────────────────────────────────────────────────────
#  CONTROLE DU BOT
# ─────────────────────────────────────────────────────────────────────────
@app.post("/api/bot/start")
def bot_start(email: str = Depends(require_user)):
    if bot.trading_enabled:
        raise HTTPException(400, "Le trading tourne deja")
    # v3.2 : la cle API + le wallet Hyperliquid sont obligatoires (paper ET
    # live) — on le verifie ici pour repondre immediatement plutot que de
    # laisser le thread du bot echouer silencieusement en arriere-plan.
    if not cfg.get("PRIVATE_KEY") or not cfg.get("WALLET_ADDRESS"):
        raise HTTPException(
            400,
            "Cle API et wallet Hyperliquid obligatoires (paper et live). "
            "Configurez-les via /api/config/hyperliquid ou les variables "
            "d environnement HYPERBOT_PRIVATE_KEY / HYPERBOT_WALLET_ADDRESS."
        )
    bot.start()
    _mark_running_start()
    db.set_meta("bot_desired_state", "running")
    return {"ok": True}


@app.post("/api/bot/stop")
def bot_stop(email: str = Depends(require_user)):
    bot.stop()
    _mark_running_stop_and_accumulate()
    # Persiste explicitement l intention d arret : le TRADING ne redemarrera
    # pas tout seul apres un redeploiement/redemarrage Railway tant que
    # quelqu un n aura pas reclique sur DEMARRER (voir _auto_start_if_desired).
    # v4.14 — le MOTEUR (collecte/WebSocket), lui, redemarre toujours
    # automatiquement des que le process reboote, meme si le trading reste
    # arrete — seule la persistance de nouveaux trades depend de cet etat.
    db.set_meta("bot_desired_state", "stopped")
    return {"ok": True}


@app.post("/api/bot/force-recollect")
def force_recollect(email: str = Depends(require_user)):
    """Force une collecte d indicateurs entierement fraiche pour tous les
    actifs, sans attendre un redeploiement — utile si un probleme est
    suspecte sur les indicateurs restaures (reprise rapide < 90s). Ne touche
    ni aux positions ouvertes, ni au capital, ni a l historique."""
    bot.force_fresh_collection()
    return {"ok": True, "message": "Collecte fraiche forcee pour tous les actifs — les indicateurs vont se reconstruire progressivement."}


@app.post("/api/bot/reset-confidence")
def reset_confidence(email: str = Depends(require_user)):
    """Reinitialisation CIBLEE des seuils de confiance dynamiques par actif —
    ne touche ni aux positions ouvertes, ni au capital, ni a l historique.
    Utile quand de nombreux actifs sont "au frigo" (seuil eleve suite a des
    pertes), sans avoir a attendre la decroissance automatique ni a faire
    une reinitialisation complete destructrice."""
    bot.reset_confidence_penalties()
    return {"ok": True, "message": "Toutes les penalites de confiance ont ete reinitialisees — chaque actif repart au seuil de base."}


@app.get("/api/confidence/calibration")
def get_confidence_calibration(email: str = Depends(require_user)):
    """v4.2 — Analyse (sans rien modifier) le pouvoir predictif reel de
    chaque indicateur du score de confiance, a partir de l historique des
    trades clotures. Permet de voir AVANT d appliquer si les poids actuels
    sont corrects, sur-estimes ou sous-estimes par rapport aux resultats
    reellement observes sur ce compte."""
    return _analyze_confidence_calibration()


@app.post("/api/confidence/calibration/apply")
def apply_confidence_calibration(email: str = Depends(require_user)):
    """v4.2 — Recalcule ET applique les poids de CONFIDENCE_WEIGHTS a partir
    de l historique reel. Refuse si aucun indicateur n a assez de donnees
    (evite de calibrer sur du bruit). Les indicateurs sans assez de donnees
    gardent leur poids actuel inchange ; seuls ceux avec un echantillon
    suffisant (>= min_samples dans les deux groupes) sont ajustes."""
    print(f"[AUDIT] /api/confidence/calibration/apply appele par {email} a {datetime.now(timezone.utc).isoformat()}")
    analysis = _analyze_confidence_calibration()
    if not analysis["ready_to_calibrate"]:
        raise HTTPException(
            400,
            f"Pas assez de donnees pour calibrer (minimum {analysis['min_samples_required']} trades "
            f"dans chaque groupe 'confirme'/'non confirme' par indicateur). "
            f"Trades clotures avec detail disponible : {analysis['trades_with_breakdown']}."
        )
    _apply_and_persist("CONFIDENCE_WEIGHTS", analysis["suggested_weights"])
    return {"ok": True, "applied_weights": analysis["suggested_weights"], "analysis": analysis}


@app.get("/api/confidence/by-asset")
def get_confidence_by_asset(min_trades: int = 5, email: str = Depends(require_user)):
    """v4.4 — Probabilite de reussite reelle par actif, a partir de
    l historique des trades clotures. min_trades ajustable dynamiquement
    depuis l interface (bouton dans l onglet Historique)."""
    return _analyze_confidence_by_asset(min_trades=min_trades)


@app.get("/api/ws/events")
def get_ws_events(email: str = Depends(require_user)):
    """v4.6 — Journal des evenements WebSocket (connexion, deconnexion,
    echec/succes de reconnexion) des 7 derniers jours, persiste en base
    (survit aux redemarrages, contrairement au log en memoire)."""
    events = db.get_ws_events(days=7)
    return {
        "events": events,
        "currently_healthy": bot._is_ws_healthy() if bot.info is not None else False,
        "currently_connected": bot.info is not None,
    }


@app.get("/api/bot/logs")
def bot_logs(persistent: bool = Query(False), limit: int = Query(200), search: str = Query(None), email: str = Depends(require_user)):
    if persistent:
        # Lit la fin du fichier de log sur disque (persiste entre redemarrages
        # si HYPERBOT_DATA_DIR pointe vers un Volume Railway).
        # v3.2 — FIX : le fichier contient des lignes texte brutes
        # ("YYYY-MM-DD HH:MM:SS [LEVEL   ] message"), mais l interface attend
        # des objets {time, level, message} comme pour les logs en direct —
        # sans ce parsing, les logs persistants s affichaient vides.
        # v3.2 — FIX #2 : la limite par defaut (200 lignes) etait bien trop
        # basse compte tenu du volume de log genere (jusqu a 30 actifs
        # values a chaque cycle de 10s) — elle ne couvrait parfois que 2-3
        # minutes reelles, alors que le fichier lui-meme garde 24h. Un
        # parametre "search" permet desormais de filtrer par mot-cle (ex: un
        # ticker precis) AVANT d appliquer la limite, pour retrouver un
        # evenement precis n importe ou dans la fenetre de 24h — pas
        # seulement dans les dernieres minutes.
        import re
        pattern = re.compile(r"^(\S+ \S+) \[(\w+)\s*\] (.*)$")
        try:
            with open(be.LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                all_lines = f.readlines()
            if search:
                all_lines = [l for l in all_lines if search.lower() in l.lower()]
            lines = all_lines[-limit:]
            parsed = []
            for line in lines:
                line = line.rstrip("\n")
                m = pattern.match(line)
                if m:
                    time_str, level_str, msg = m.groups()
                    parsed.append({
                        "time": time_str,
                        "level": _LEVEL_MAP.get(level_str.lower(), "info"),
                        "message": msg,
                    })
                else:
                    parsed.append({"time": "", "level": "info", "message": line})
            return {"logs": parsed}
        except FileNotFoundError:
            return {"logs": []}
    return {"logs": list(log_buffer)[-limit:]}


@app.get("/api/bot/logs/history")
def bot_logs_history(limit: int = Query(200), before_id: int = Query(None), level: str = Query(None), email: str = Depends(require_user)):
    """v4.244 — SUR DEMANDE EXPLICITE : journal PERSISTANT en base de
    donnees (survit aux redemarrages, retention 30 jours) — distinct du
    buffer en memoire (quelques heures) et du fichier 24h existant
    (?persistent=true sur /api/bot/logs). Pagination via before_id (id du
    plus ancien deja recu, pour charger la page precedente/plus ancienne).
    Filtre optionnel par niveau (warn/error/ok/win/loss)."""
    try:
        rows = db.query_log_history(limit=min(limit, 500), before_id=before_id, level=level)
        return {"logs": rows, "has_more": len(rows) == min(limit, 500)}
    except Exception as e:
        return {"logs": [], "has_more": False, "error": str(e)}


# ─────────────────────────────────────────────────────────────────────────
#  DONNEES DE MARCHE / POSITIONS / SIGNAUX
# ─────────────────────────────────────────────────────────────────────────
@app.get("/api/prices")
def get_prices(email: str = Depends(require_user)):
    # v3.2 : priorite au cache WebSocket complet (bot.all_mids, alimente par
    # le flux allMids — couvre potentiellement TOUS les actifs Hyperliquid,
    # pas seulement ceux tradés par ce bot). Complete avec les prix suivis
    # individuellement (state.current_price) pour nos symboles, au cas ou
    # le WebSocket ne serait pas encore actif (repli cycle REST).
    prices = {}
    try:
        for ticker, raw in (bot.all_mids or {}).items():
            try:
                prices[ticker] = float(raw)
            except (TypeError, ValueError):
                continue
    except Exception:
        pass
    for k, s in bot.states.items():
        ticker = be.ticker_from_slot_key(k)
        if s.current_price and ticker not in prices:
            prices[ticker] = s.current_price
    return {"prices": prices}


@app.get("/api/volatility")
def get_volatility(email: str = Depends(require_user)):
    """Classement en direct de la volatilite (ATR%) des actifs suivis — aide
    a identifier ou le mouvement de prix est le plus fort a l instant present
    (donc le potentiel de capture le plus eleve avec les seuils actuels).
    Inclut aussi l ADX (force de la tendance) et le mode detecte
    (trend/reversal) pour chaque actif."""
    active_coins = cfg.get("ACTIVE_COINS") or SUPPORTED_TICKERS
    adx_threshold = cfg.get("ADX_TREND_THRESHOLD", 25.0)
    manual_modes = cfg.get("SYMBOL_RSI_MODE", {})
    rows = []
    for slot_key, state in bot.states.items():
        ticker = be.ticker_from_slot_key(slot_key)
        if state.current_atr_pct is None:
            continue
        adx = state.current_adx
        if manual_modes.get(ticker):
            mode = manual_modes[ticker]
        elif adx is not None:
            mode = "trend" if adx >= adx_threshold else "reversal"
        else:
            # v3.2 — FIX : le bot bascule sur "trend" par defaut si l ADX
            # n est pas encore calculable (collecte insuffisante) — l API
            # doit refleter EXACTEMENT ce meme comportement, sinon
            # l interface affichait aucun badge, donnant l impression
            # trompeuse d un actif "non tradable" alors qu il l est deja.
            mode = "trend"
        rows.append({
            "coin": ticker,
            "atr_pct": round(state.current_atr_pct, 4),
            "adx": round(adx, 1) if adx is not None else None,
            "mode": mode,
            "price": state.current_price,
            "active": ticker in active_coins,
            "has_position": bool(state.position),
        })
    rows.sort(key=lambda r: r["atr_pct"], reverse=True)
    return {"ranking": rows, "updated_at": datetime.now(timezone.utc).isoformat()}


@app.get("/api/positions")
def get_positions(email: str = Depends(require_user)):
    return {"positions": _open_positions()}


@app.get("/api/indicators/{ticker}")
def get_indicator_history(ticker: str, email: str = Depends(require_user)):
    """v4.21 — Historique des indicateurs (RSI, MACD, EMA200, ATR,
    support/resistance) d un actif, pour affichage en graphe cote
    interface. Cherche parmi TOUS les slots (BTC_0, BTC_1...) portant ce
    ticker et retourne celui qui a le plus de donnees (le plus actif)."""
    ticker = _norm_ticker(ticker)
    best_state = None
    best_len = -1
    for slot_key, state in bot.states.items():
        if be.ticker_from_slot_key(slot_key) == ticker:
            n = len(state.indicator_history)
            if n > best_len:
                best_len = n
                best_state = state
    if best_state is None:
        raise HTTPException(404, f"Actif inconnu ou non suivi : {ticker}")
    return {"ticker": ticker, "history": list(best_state.indicator_history)}


@app.get("/api/atr-summary")
def get_atr_summary(email: str = Depends(require_user)):
    """v4.38 — SUR DEMANDE EXPLICITE : resume de l ATR (vrai calcul haut/bas
    de Wilder, avec repli sur l ancien calcul cloture-a-cloture si pas
    encore assez de bougies accumulees) de TOUS les actifs suivis, a la
    demande — pour recalibrer ATR_MIN_PCT sur des donnees reelles plutot
    que de scanner des dizaines de lignes eparpillees dans les logs."""
    cfg = bot.cfg
    atr_period = cfg.get("ATR_PERIOD", 14)
    results = []
    for slot_key, state in bot.states.items():
        ticker = be.ticker_from_slot_key(slot_key)
        atr_pct_val = None
        source = None
        if len(state.candle_history) >= atr_period + 1:
            _, atr_pct_val = be.calc_true_range_atr(list(state.candle_history), atr_period)
            source = "haut/bas (vrai)"
        if atr_pct_val is None and len(state.price_history) >= atr_period + 1:
            _, atr_pct_val = be.calc_atr(list(state.price_history), atr_period)
            source = "cloture-a-cloture (repli)"
        results.append({
            "ticker": ticker,
            "atr_pct": round(atr_pct_val, 4) if atr_pct_val is not None else None,
            "source": source,
            "candles_collected": len(state.candle_history),
            "active": ticker in cfg.get("ACTIVE_COINS", []),
        })
    results.sort(key=lambda r: (r["atr_pct"] is None, -(r["atr_pct"] or 0)))
    return {"atr_period": atr_period, "results": results}


@app.get("/api/trend-summary")
def get_trend_summary(email: str = Depends(require_user)):
    """v4.59 — SUR DEMANDE EXPLICITE : classe chaque actif suivi en
    "haussier franc" / "baissier franc" / "indecis", a la demande — meme
    logique que la base commune des 3 modes (_unified_trend_confirmed) :
    EMA200 pour la direction, ADX >= seuil pour la force (une direction
    sans force n est pas consideree franche)."""
    cfg = bot.cfg
    adx_period = cfg.get("ADX_PERIOD", 14)
    adx_threshold = cfg.get("ADX_TREND_THRESHOLD", 25.0)
    results = []
    for slot_key, state in bot.states.items():
        ticker = be.ticker_from_slot_key(slot_key)
        price = state.current_price
        prices = list(state.price_history)
        ema200 = be.calc_ema(list(state.mtf_prices), 200) if len(state.mtf_prices) >= 5 else None
        adx = be.calc_adx(prices, adx_period) if len(prices) >= adx_period + 1 else None
        if price is None or ema200 is None or adx is None:
            label = "donnees insuffisantes"
        else:
            strong = adx >= adx_threshold
            if price > ema200 and strong:
                label = "haussier franc"
            elif price < ema200 and strong:
                label = "baissier franc"
            else:
                label = "indecis"
        results.append({
            "ticker": ticker,
            "price": price,
            "ema200": round(ema200, 6) if ema200 is not None else None,
            "adx": round(adx, 1) if adx is not None else None,
            "adx_threshold": adx_threshold,
            "label": label,
            "active": ticker in (cfg.get("ACTIVE_COINS") or []),
        })
    order = {"haussier franc": 0, "baissier franc": 1, "indecis": 2, "donnees insuffisantes": 3}
    results.sort(key=lambda r: (order.get(r["label"], 9), r["ticker"]))
    return {"adx_threshold": adx_threshold, "results": results, "refreshed_at": time.time()}


@app.get("/api/strategy-performance/{strategy}")
def get_strategy_performance(strategy: str, email: str = Depends(require_user)):
    """v4.43 — SUR DEMANDE EXPLICITE : performance d un MODE precis
    (normal/accumulation/funding_contrarian/spot_accumulation), calculee a
    la demande depuis l historique reel en base — pour le bouton
    "Performance" de chaque sous-onglet de l onglet Paper Trading."""
    all_closed = db.get_all_closed_trades(since=db.get_meta("stats_reset_at"))  # v4.306 — point de reinitialisation
    filtered = [t for t in all_closed if (t.get("strategy") or "forex") == strategy]
    # v4.355 — net de frais si FEES_IN_STATS : gagnant / perdant jugees APRES frais (un +0,02 $ qui coute 0,03 $ de
    # frais est une perte), sommes nettes ; le brut reste disponible (net_pnl_gross).
    wins = [t for t in filtered if _row_pnl(t) > 0]
    losses = [t for t in filtered if _row_pnl(t) <= 0]
    total_pnl = sum(_row_pnl(t) for t in filtered)
    win_pnl = sum(_row_pnl(t) for t in wins)
    loss_pnl = sum(_row_pnl(t) for t in losses)
    gross_total = sum((t.get("pnl") or 0) for t in filtered)
    # v4.186 — SUR DEMANDE EXPLICITE : total des frais REELS estimes payes
    # a Hyperliquid pour ce mode — uniquement les trades LIVE ont un frais
    # non-None (voir bot_engine.py close_position), le paper n en a jamais.
    total_fees = sum((t.get("fees_paid") or 0) for t in filtered)
    open_count = sum(1 for st in bot.states.values() if st.position and (st.position.get("strategy") or "forex") == strategy)
    # v4.121 — SUR DEMANDE EXPLICITE : Accumulation a desormais son PROPRE
    # emplacement (bot.accum_states), jamais compte ci-dessus.
    if strategy == "accumulation":
        open_count += sum(1 for st in bot.accum_states.values() if st.position)
    # v4.350 — SUR DEMANDE EXPLICITE (le panneau paraissait fige) : periode couverte, heure de calcul et net
    # apres frais estimes. Rappel : seuls les trades fermes depuis le point de reinitialisation des
    # statistiques sont comptes ("since"), pas "depuis le debut".
    closed_times = [t.get("closed_at") for t in filtered if t.get("closed_at")]
    fee_pct = float(cfg.get("FEE_ROUND_TRIP_PCT", _ROUND_TRIP_FEE_RATE * 100))
    fees_est = sum(_trade_fee_usd(t) for t in filtered)
    manual_summary = None
    if strategy in _MANUAL_DIR_BY_MODE:
        want = _MANUAL_DIR_BY_MODE[strategy]
        mt = [t for t in all_closed if (t.get("strategy") or "") == "manual" and t.get("action") == want]
        mnet = [_row_pnl(t) for t in mt]
        mopen = 0
        try:
            mopen = sum(1 for it in bot.manual.items.values()
                        if it.get("status") in ("open", "opening", "closing") and it.get("direction") == want.lower())
        except Exception:
            pass
        manual_summary = {"direction": want, "n": len(mt), "wins": sum(1 for x in mnet if x > 0), "net": round(sum(mnet), 4),
                          "gross": round(sum((t.get("pnl") or 0) for t in mt), 4), "fees": round(sum(_trade_fee_usd(t) for t in mt), 4),
                          "open": mopen}
    return {
        "manual": manual_summary,
        "fees_on": _fees_on(), "net_pnl_gross": round(gross_total, 4),
        "since": db.get_meta("stats_reset_at"),
        "first_closed_at": min(closed_times) if closed_times else None,
        "last_closed_at": max(closed_times) if closed_times else None,
        "fees_estimated": round(fees_est, 4), "fee_pct": round(fee_pct, 3),
        "net_after_fees_est": round(gross_total - fees_est, 4),
        "strategy": strategy,
        "total_trades": len(filtered),
        "open_trades": open_count,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(filtered) * 100, 1) if filtered else 0,
        "net_pnl": round(total_pnl, 4),
        "win_pnl": round(win_pnl, 4),
        "loss_pnl": round(loss_pnl, 4),
        "total_fees_paid": round(total_fees, 4),
        "refreshed_at": time.time(),
    }


@app.get("/api/strategy-performance/{strategy}/trades")
def get_strategy_performance_trades(strategy: str, email: str = Depends(require_user)):
    """v4.615 : liste des trades fermes comptes dans la carte Performance d'un mode (memes filtres que /api/strategy-performance/{strategy} :
    depuis le point de reinitialisation des statistiques), pour affichage et export CSV. Lecture seule."""
    all_closed = db.get_all_closed_trades(since=db.get_meta("stats_reset_at"))
    rows = []
    for t in all_closed:
        if (t.get("strategy") or "forex") != strategy:
            continue
        fee = _trade_fee_usd(t)
        gross = t.get("pnl") or 0.0
        rows.append({"id": t.get("id"), "actif": t.get("coin"), "sens": t.get("action"), "mode": t.get("trade_mode"),
                     "ouverture": t.get("created_at"), "fermeture": t.get("closed_at"), "entree": t.get("entry_price"), "sortie": t.get("exit_price"),
                     "taille_usd": t.get("size_usd"), "levier": t.get("leverage"), "pnl_brut": round(gross, 4), "frais": round(fee, 4),
                     "net": round(_row_pnl(t), 4), "pic_gain_pct": t.get("peak_pnl_pct"), "creux_pct": t.get("pnl_min_pct"), "motif": t.get("reason")})
    if strategy == "trend_follow":      # v4.672 : export Tendance enrichi (creux du trade, gain apres la sortie, contexte H1 / M5 / flux) depuis trendf_events ; meme jeu de colonnes pour toutes les lignes
        try:
            ev = {e.get("trade_uid"): e for e in db.trendf_events_since(0, 5000) if e.get("trade_uid")}
        except Exception:
            ev = {}
        _x = ("hold_h", "peak_pct", "trough_pct", "fin1h", "fin4h", "fin24h", "after_mfe", "after_mae", "obs_h1_gain", "obs_h1_pic", "obs_m5_gain", "obs_flux_gain", "obs_h4_gain", "obs_etat_sortie")
        for r, t in zip(rows, [t for t in all_closed if (t.get("strategy") or "forex") == strategy]):
            e = ev.get(t.get("trade_uid")) or {}
            if r.get("creux_pct") in (None, "") and e.get("trough_pct") is not None:
                r["creux_pct"] = e.get("trough_pct")
            for k in _x:
                r["ev_" + k] = e.get(k)
    rows.reverse()      # le plus recent d'abord
    return {"strategy": strategy, "n": len(rows), "net": round(sum(r["net"] for r in rows), 4), "since": db.get_meta("stats_reset_at"), "trades": rows}


# ── v4.627 — Onglet « TEST EN COURS » : tous les tests (mesures) en cours, avec leur avancement et un CSV des resultats concernes ──
# Lecture seule : aucune decision de trading n en depend. Les dates « depuis » sont celles des depots (heure Marigot, UTC-4).
def _loc_ts(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone(timedelta(hours=-4))).timestamp()


def _iso_ts(v):
    try:
        if v is None or v == "":
            return None
        if isinstance(v, (int, float)):
            return float(v)
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _fmt_loc(v):
    t = _iso_ts(v)
    return "" if t is None else datetime.fromtimestamp(t, timezone(timedelta(hours=-4))).strftime("%Y-%m-%d %H:%M:%S")


def _flat(d, prefix="", out=None, depth=0):
    out = {} if out is None else out
    for k, v in (d or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and depth < 3:
            _flat(v, key + ".", out, depth + 1)
        elif isinstance(v, (list, tuple)):
            out[key] = json.dumps(v, default=str)[:300]
        else:
            out[key] = v
    return out


_TEST_CACHE = {"t": 0, "rows": None}


def _test_manual_rows():
    if _TEST_CACHE["rows"] is None or time.time() - _TEST_CACHE["t"] > 45:
        rows = []
        for h in bot.manual._history_rows(full=True):
            if h.get("status") != "closed" or h.get("mode") == "live" or not h.get("closed_at"):
                continue
            rows.append(h)
        _TEST_CACHE.update(t=time.time(), rows=rows)
    return _TEST_CACHE["rows"]


def _is_scalp_row(h):
    return h.get("strategy_source") == "scalp_crypto" or bool(h.get("scalp"))


def _tests_registry():
    t620, t619, t_prot, t_obs, t627 = _loc_ts(2026, 12, 10, 12), _loc_ts(2026, 12, 10, 0), _loc_ts(2026, 12, 10, 20, 30), _loc_ts(2026, 12, 12, 16), _loc_ts(2026, 12, 13, 12)
    t628 = _loc_ts(2026, 12, 14, 21, 30)
    t629 = _loc_ts(2026, 12, 15, 0, 30)
    t630 = _loc_ts(2026, 12, 15, 10, 45)
    t633 = _loc_ts(2026, 12, 15, 19, 30)
    t634 = _loc_ts(2026, 12, 16, 18, 30)
    t635 = _loc_ts(2026, 12, 16, 22, 30)
    t637 = _loc_ts(2026, 12, 17, 21, 30)
    t638 = _loc_ts(2026, 12, 17, 21, 30)
    t640 = _loc_ts(2026, 12, 17, 22, 0)
    t679 = _loc_ts(2026, 12, 30, 20, 30)
    t641 = _loc_ts(2026, 12, 17, 22, 30)
    t644 = _loc_ts(2026, 12, 18, 9, 30)
    t653 = _loc_ts(2026, 12, 19, 0, 30)
    t646 = _loc_ts(2026, 12, 18, 12, 0)
    return [
        {"id": "autozone_tendance", "nom": "Auto zone — mode tendance (verrou à +2 %, avant v4.628)", "version": "v4.620", "depuis": t620, "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("zone_order")) and bool(h.get("trend_mode")) and t620 <= (_iso_ts(h.get("opened_at")) or 0) < t628,
         "hyp": "Dans le mode tendance (H1, H4, Daily alignés), le verrou armé à +2 % (garde 50 %) fait mieux que l'ancien réglage à +1,5 %.",
         "ref": "Avant : 11 trades, −0,98 $, 64 % de gagnants, gain moyen 0,59 $, perte moyenne 1,28 $ (il faut ≈ 68 % de gagnants).",
         "juge": "À ≥ 40 trades, longs et shorts séparés, par vague.", "extras": ["trend_mode", "zone_order.", "lock", "tp_run"]},
        {"id": "autozone_lock80", "nom": "Auto zone — mode tendance : verrou à 80 % dès +4 % de pic", "version": "v4.628", "depuis": t628, "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("zone_order")) and bool(h.get("trend_mode")) and (_iso_ts(h.get("opened_at")) or 0) >= t628,
         "hyp": "Une fois le pic de prix à +4 %, garantir 80 % du pic (au lieu de 50 %) améliore le résultat des trades du mode tendance.",
         "ref": "Rejeu H1 200 j (513 entrées simulées) : 50 % seul −0,075 %/trade ; 80 % dès +4 % −0,004 % ; 67 trades à pic ≥ 4 % : +3,47 → +4,02 %. Exploratoire.",
         "juge": "Au plus tôt à ≥ 40 trades du mode tendance, dont ceux à pic ≥ 4 % (rares) : comparer avec le rejeu du verrou à 50 % sur les mêmes trades (colonnes trend_obs.pk / pk_min / cr).", "extras": ["trend_mode", "trend_obs", "lock2"]},
        {"id": "autozone_retournement", "nom": "Auto zone — mode tendance : reconnaître le retournement avant le stop de −2 %", "version": "v4.630", "depuis": t630, "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("zone_order")) and bool(h.get("trend_mode")) and (_iso_ts(h.get("opened_at")) or 0) >= t630,
         "hyp": "Un retournement progressif (3 clôtures H1 contre + H1 sous l'EMA20, confirmé ou non par M5, H4, Daily et le flux) permet de sortir d'un trade qui a gagné avant le stop de −2 %, avec un meilleur résultat que d'attendre.",
         "ref": "Rejeu H1 200 j (4 actifs, 513 entrées simulées) : ce signal arrive sur 19 % des trades à pic ≥ 1 % ; 26 % de ceux-ci vont jusqu'à −2 % ; sortir au signal gagne ≈ +0,02 point par trade (instable entre les deux moitiés). Seuil de rentabilité estimé ≈ 40 % de continuation.",
         "juge": "≥ 40 trades du mode tendance : pour chaque signal (colonnes trend_obs.sig_*_g / _pk / _min et trend_obs.ev), comparer le gain au premier passage du signal avec le résultat final réel ; part des trades signalés qui vont au stop ; M5 et flux, impossibles à rejouer sur l'historique, sont mesurés ici pour la première fois. v4.632 : Ichimoku H1 / M15 ajouté (sig_ih_kij, sig_ih_nuage, sig_ih_tk, sig_im_*, sig_c3_ih_kij ; état à l'ouverture dans trend_obs.ich0) : à lire seulement parmi les trades ouverts depuis la v4.632.", "extras": ["trend_obs", "trend_mode"]},
        {"id": "autozone_geometrie", "nom": "Auto zone — géométrie A / B / C : le rapport gain visé / stop sépare-t-il les trades ?", "version": "v4.633", "depuis": t633, "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("zone_order")) and bool((h.get("zone_order") or {}).get("geo")) and (_iso_ts(h.get("opened_at")) or 0) >= t633,
         "hyp": "Les trades dont la cible B (zone opposée) est au moins 2 fois plus loin que le stop A (R brut ≥ 2, entrée C proche de A : place de C ≤ 33 % du segment A–B) ont un meilleur résultat net que ceux à R brut < 2. Partition fixée à l'avance : R brut ≥ 2 contre < 2 ; seuil de place de C : 33 %.",
         "ref": "Aucune mesure avant : la place avant la zone suivante et la largeur de zone n'étaient enregistrées sur aucun des 559 trades Auto zone. Repères : à R = 1 il faut > 50 % de gagnants (frais compris), à R = 2 environ 37 % ; référence historique 56 % de gagnants, net moyen −0,065 % par trade.",
         "juge": "≥ 40 trades avec géométrie, longs et shorts séparés, par vague ; comparer net par trade, part de gagnants et part de stops entre R brut ≥ 2 et < 2 (colonnes geo_R_brut, geo_R, geo_pos_C_pct, geo_B_type ; le mode tendance impose son propre stop / objectif : lire geo_sl_final_pct / geo_tp_final_pct).", "extras": ["zone_order.", "trend_mode"]},
        {"id": "autozone_entrees_manquees", "nom": "Auto zone — entrées non prises en tendance (cible : 14 jours d'observation)", "version": "v4.629", "depuis": t629, "cible": 14, "source": "zonemiss",
         "filtre": None, "unite": "jours",
         "hyp": "En tendance persistante (H1, H4, Daily alignés), les occasions perdues viennent surtout de l'absence de zone, pas du plafond d'ordres ni de l'actif déjà pris.",
         "ref": "Aucune mesure avant : jamais plus de 5 trades ouverts en même temps ; 18 ordres annulés « position déjà ouverte » depuis fin octobre.",
         "juge": "≥ 14 jours : par catégorie de refus, combien de passages en tendance alignée, et ce que le prix a fait ensuite (prix début / fin / haut / bas de l'heure). Sert à dessiner la règle « ouvrir plus de trades corrélés ».", "extras": []},
        {"id": "autozone_zones", "nom": "Auto zone — zones, stop élargi et lecture A", "version": "v4.619", "depuis": t619, "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("zone_order")) and (_iso_ts(h.get("opened_at")) or 0) >= t619,
         "hyp": "Lecture A : un stop à 1,1 × la distance au bord de la zone ; et un stop élargi (×1,5 / ×2) qui aurait fait mieux sur les STOP LOSS qui reviennent.",
         "ref": "3 STOP LOSS du 10/12 : retour à l'entrée en 9–31 min, objectif atteint en 39–126 min (×1,5 : +1,66 / +1,31 / −0,82 %).",
         "juge": "≥ 40 trades avec zone ; ≥ 30 STOP LOSS pour la partie stop élargi ; plancher en ATR à prévoir.", "extras": ["zone_order.", "stop_h", "stop_survivant", "rv042"]},
        {"id": "autozone_rv042", "nom": "Auto zone — sortie « +0,42 % puis −0,42 % »", "version": "v4.619", "depuis": t619, "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("zone_order")) and h.get("rv042") is not None and (_iso_ts(h.get("opened_at")) or 0) >= t619,
         "hyp": "Couper un trade qui touche +0,42 % puis revient à −0,42 % protège les perdants sans trop couper les gagnants.",
         "ref": "Rejeu de 190 trades : +1,54 $ à ±0,42 %, mais fragile (±0,30 % : −2,81 $).", "juge": "≥ 40 cas observés (la sortie n'est pas active).",
         "extras": ["rv042", "zone_order."]},
        {"id": "autozone_nouveaux", "nom": "Auto zone — nouveaux actifs SOL, LINK, AAVE", "version": "v4.60x", "depuis": _loc_ts(2026, 12, 8), "cible": 40, "source": "manual", "par_actif": True,
         "filtre": lambda h: bool(h.get("zone_order")) and h.get("ticker") in ("SOL", "LINK", "AAVE") and (_iso_ts(h.get("opened_at")) or 0) >= _loc_ts(2026, 12, 8),
         "hyp": "L'Auto zone fonctionne aussi sur SOL, LINK et AAVE.", "ref": "Aucune référence : actifs récents.", "juge": "≥ 40 trades PAR actif, par sens.", "extras": ["zone_order."]},
        {"id": "scalp_obs", "nom": "Scalp — gain à +2 / +5 / +10 / +15 min et heure du pic", "version": "v4.627", "depuis": t627, "cible": 200, "source": "manual",
         "filtre": lambda h: _is_scalp_row(h) and bool(h.get("scalp_obs")) and (_iso_ts(h.get("opened_at")) or 0) >= t627,
         "hyp": "Une sortie plus rapide des trades qui ne progressent pas réduit la perte (44 % des trades Scalp n'atteignent jamais +0,3 % et perdent −267,7 $ sur 1 500).",
         "ref": "1 500 trades : brut +2,60 $, frais −107,51 $, net −104,91 $ ; rebond avec H1 et H4 pour : −0,07 $ par trade.",
         "juge": "≥ 200 trades, par type de setup et par sens ; la règle reste à définir sur ces mesures.", "extras": ["scalp_obs.", "scalp.kind", "scalp.score"]},
        {"id": "tendance_protections", "nom": "Tendance — protections actives (point d'équilibre +3 %, suiveur serré +8 %)", "version": "v4.616 / v4.622", "depuis": t_prot, "cible": 40, "source": "tendance",
         "filtre": None, "hyp": "Les protections gardent une partie des gains sans couper les tendances.",
         "ref": "Avant (44 trades, sans protection) : +5,39 $, 36 % de gagnants, gain moyen 1,24 $, perte moyenne 0,51 $. Les trades ouverts avant le 10/12 20:30 sont marqués « hérité ».",
         "juge": "≥ 40 trades ouverts après le dépôt, par sens et par vague.", "extras": []},
        {"id": "tendance_verrou70", "nom": "Tendance — verrou de pic : 70 % du gain maximal gardés dès +6 % de pic", "version": "v4.634", "depuis": t634, "cible": 40, "source": "tendance",
         "filtre": None, "hyp": "Dès +6 % de pic de prix, garder 70 % du pic protège les gains dans la zone 6 à 8 % (où le suiveur serré n'est pas armé) sans couper les tendances qui continuent. Choix de l'utilisateur ; non décidé par le rejeu.",
         "ref": "Rejeu 32 trades Tendance (BTC, ETH, TAO, SUI, shorts, baisse de 7 semaines ; exploratoire) : 70 % dès 6 % = +0,14 point par trade, 1 seul trade concerné ; 70 % dès 5 % = −0,47 point (7 trades, 5 pires). Deux cas ETH observés en direct (pic 6,64 % et 6,29 %) avec 0,64 % puis 0,29 % de gain garanti.",
         "juge": "≥ 40 trades ouverts après le dépôt, par sens et par vague ; compter les trades dont le pic dépasse 6 % (motif « verrou 70 % du pic »), le gain obtenu et le pic atteint ensuite (les trades coupés auraient-ils continué ?). Annulation : TRENDF_LOCK2_ARM_PCT = 0.", "extras": []},
        {"id": "tendance_structure", "nom": "Tendance — sortie sur changement de situation : clôture H1 au-delà du plus haut / plus bas des 24 h (résistance ou support déplacé contre le trade)", "version": "v4.647", "depuis": t646, "cible": 20, "source": "tendance",
         "filtre": None, "hyp": "Quand une bougie H1 clôture au-delà de l'extrême des 24 h précédentes contre le trade, avant que le gain maximal atteigne +3 %, la situation a changé : sortir limite les grosses pertes sans couper les futurs gagnants.",
         "ref": "Rejeu exploratoire sur 32 trades Tendance (BTC, ETH, TAO, SUI, PAXG ; 17/11–17/12 ; bougies H1 reconstruites depuis l'enregistreur de flux) : 8 déclenchements, tous sur des perdants, 0 gagnant coupé, +4,5 $ ; 12 h : 11 déclenchements, +5,4 $ (1 gagnant coupé −1,2 $) ; 48 h : +3,6 $. Autres signaux testés et rejetés : clôture H4 contre l'EMA50 (−1,9 $, coupe un gagnant de +8,5 $), flux net 12 h contre le trade (−7,9 $, 7 gagnants coupés), retournement H1 EMA50 (souvent déjà vrai à l'entrée). BTC #13434 non évalué (flux arrêté avant sa fin).",
         "juge": "≥ 20 trades après le dépôt : sorties « SORTIE STRUCTURE », leur net comparé au stop qui aurait suivi (le trade serait-il revenu ?), gagnants coupés ; confirmer dans les deux moitiés. Retour arrière : TRENDF_STRUCT_EXIT_ON = 0. Option fixe : TRENDF_ADVERSE_CAP_PCT (0 par défaut).", "extras": ["motif"]},
        {"id": "auto_croise_btc", "nom": "Auto zone — trade alt croisant un trade BTC de sens opposé (sortie anticipée ?)", "version": "v4.644", "depuis": t644, "cible": 20, "source": "manual",
         "filtre": lambda h: bool(h.get("btc_cross")) and (_iso_ts(h.get("opened_at")) or 0) >= t644,
         "hyp": "Un trade Auto zone alt qui évolue contre lui pendant qu'un trade BTC Auto zone de sens opposé est ouvert va plus souvent jusqu'au stop de −2 % ; le sortir tôt (ex. à −1 %) coûterait moins que le laisser courir.",
         "ref": "286 trades Auto zone : 7 trades alt ont croisé un BTC opposé (−0,75 $, 3 gagnants / 4 perdants, pire creux −1,6 %) contre +6,57 $ pour 235 autres. n trop petit ; sorties anticipées déjà testées ailleurs : neutres ou négatives. Aucune règle de sortie posée.",
         "juge": "≥ 20 cas : pour chaque trade, comparer le résultat final au résultat qu'aurait eu une sortie au 1er passage à −1 % (colonnes bx_*, bx_m1 = minutes à −1 %) ; n'envisager une règle que si la sortie bat le trade laissé courir dans les deux moitiés.", "extras": ["btc_cross."]},
        {"id": "fiche_couleurs", "nom": "Fiche actif — taux de réussite réel par couleur (rouge / orange / vert) et par sens (hors Scalp)", "version": "v4.653", "depuis": t653, "cible": 40, "source": "manual",
         "filtre": lambda h: bool((h.get("fiche") or {}).get("c")) and not _is_scalp_row(h) and (_iso_ts(h.get("opened_at")) or 0) >= t653,
         "groupe": lambda r: f"{r.get('sens')} · {r.get('fiche.c')}",
         "hyp": "Les couleurs de la fiche (alignement des signaux) séparent les trades : plus de gagnants et un meilleur net en vert qu'en rouge, pour un même sens.",
         "ref": "Aucune : la couleur n'avait jamais été mesurée sur des résultats. Les seuils (vert ≥ 7,5 sans blocage, rouge ≤ −3 ou blocage) sont des règles fixes, non étalonnées.",
         "juge": "≥ 40 trades, avec au moins 10 par couleur et par sens avant toute conclusion, par vague ; comparer le net moyen et le taux de gagnants vert / orange / rouge (colonnes fiche_*). Le bot n'utilise PAS la couleur pour décider. Si le vert ne bat pas le rouge dans les deux moitiés, les règles de la fiche sont à revoir.", "extras": ["fiche."]},
        {"id": "fiche_couleurs_scalp", "nom": "Fiche actif — taux de réussite réel par couleur et par sens, Scalp seul", "version": "v4.659", "depuis": t653, "cible": 40, "source": "manual",
         "filtre": lambda h: bool((h.get("fiche") or {}).get("c")) and _is_scalp_row(h) and (_iso_ts(h.get("opened_at")) or 0) >= t653,
         "groupe": lambda r: f"{r.get('sens')} · {r.get('fiche.c')}",
         "hyp": "Pour le Scalp, l'alignement H4 / H1 / M15 (Daily en bonus) lu par la fiche sépare les trades : plus de gagnants et un meilleur net en vert qu'en rouge, pour un même sens.",
         "ref": "Avant v4.670 : 17 scalps seulement avec une couleur (du 19 au 24/12), dont 4 rouges (net −1,6 % cumulé) : trop peu. Depuis v4.670 (SCALP_FICHE_ON) le Scalp REFUSE les entrées à fiche rouge : il n'y aura plus de rouge à comparer, les refus sont dans le journal (code « fiche », résultat fantôme).",
         "juge": "≥ 40 scalps, avec au moins 10 par couleur et par sens, par vague ; comparer net moyen et taux de gagnants vert / orange / rouge (colonnes fiche_*). Le Scalp déclenche rarement : prévoir plusieurs semaines. Une règle « H4 + H1 + M15 alignés exigés » ne se décide qu'après.", "extras": ["fiche."]},
        {"id": "cassure_zone", "nom": "Cassure de zone — cassure d'un niveau et rebond sur le niveau cassé (paper), Daily non contraire", "version": "v4.667", "depuis": _loc_ts(2026, 12, 22, 20, 0), "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("cassure")),
         "groupe": lambda r: f"{r.get('sens')} · {r.get('cassure.type')}",
         "hyp": "Quand le prix franchit le sommet (ou la base) d'une accumulation de 24 h, dans le sens non contraire du Daily, entrer au franchissement du niveau (ou au rebond sur ce niveau) puis protéger le gain donne un net positif. 22/12 : 5 longs déclenchés à la main sur la cassure de BTC, 5 gagnants, +2,75 $ (un seul événement).",
         "ref": "Test sur 60 jours de bougies H1 (12 actifs, 2 clôtures hors zone) : cassures haussières −1,2 à −2,4 % par trade (20-26 % de gagnants), baissières +0,1 à +0,8 % (52-57 %) : dépend du régime (BTC −45 %). Exploratoire.",
         "juge": "≥ 40 événements DISTINCTS (les entrées simultanées d'une même cassure comptent pour un seul), longs et shorts séparés, cassure et rebond séparés, par vague ; net moyen et taux de gagnants. Aucun autre mode n'est modifié par ce module.", "extras": ["cassure.", "fiche."]},
        {"id": "test_analyse_actifs", "nom": "Test Analyse Actifs — le vert de la fiche décide (paper), par profil et par sens", "version": "v4.660", "depuis": _loc_ts(2026, 12, 20, 21, 0), "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("test_ana")),
         "groupe": lambda r: f"{r.get('sens')} · {r.get('test_ana.profil')}",
         "hyp": "Quand la fiche d'un actif est VERTE pour un sens, un trade ouvert à ce moment (stop sur « Idée fausse », sortie si la fiche devient rouge) fait mieux que les modes existants dont la fiche n'était jamais verte (19-20/12 : 19 trades, 0 vert, 6 gagnants, −9,8 $).",
         "ref": "Auto zone et Scalp du 19-20/12 : 0 vert sur 19 trades (14 orange, 5 rouge), 6 gagnants, −9,79 $. Le vert n'a jamais été mesuré sur des résultats.",
         "juge": "≥ 40 trades, avec au moins 10 par profil et par sens, par vague ; net moyen et taux de gagnants par profil (Tendance/Swing, Scalp/Auto zone). Le vert est rare : prévoir plusieurs semaines. Aucun autre mode n'est modifié par ce module.", "extras": ["test_ana.", "fiche."]},
        {"id": "paxg_autozone", "nom": "PAXG (or) en Auto zone — évaluation de l'actif, en parallèle d'un trade Top-Down ou manuel", "version": "v4.641", "depuis": t641, "cible": 30, "source": "manual",
         "filtre": lambda h: str(h.get("ticker") or "").upper() == "PAXG" and bool(h.get("zone_order")) and (_iso_ts(h.get("opened_at")) or 0) >= t641,
         "hyp": "Les zones Auto zone fonctionnent aussi sur l'or (PAXG) : mêmes règles, sans filtre BTC (l'or ne suit pas BTC), un trade Auto zone par actif même si Top-Down ou un trade manuel est ouvert.",
         "ref": "Aucune : PAXG n'a jamais été tradé en Auto zone. Évaluation de l'actif, paper seulement.",
         "juge": "≥ 30 trades, longs et shorts séparés, par vague ; comparer le net et le taux de gagnants à ceux des autres actifs Auto zone (17/11–17/12 : 129 trades, +7,01 $). Réglage : ZONEORD_COEXIST_ASSETS.", "extras": ["zone_order.kind", "motif"]},
        {"id": "selection_alourdis", "nom": "Sélection — actifs alourdis SOL, LINK, TAO (note Scalp −8, gain/risque Auto zone +0,5, passage en dernier)", "version": "v4.640", "depuis": t640, "cible": 30, "source": "manual",
         "filtre": lambda h: str(h.get("ticker") or "").upper() in ("SOL", "LINK", "TAO") and (_iso_ts(h.get("opened_at")) or 0) >= t640 and (_is_scalp_row(h) or bool(h.get("zone_order"))),
         "hyp": "SOL, LINK et TAO perdent plus que les autres actifs (Auto zone : −5,10 $ pour 59 trades contre +12,11 $ pour 70 autres ; Scalp : TAO −5,34 $ à 17 % de gagnants). Les rendre plus difficiles à prendre et les faire passer après les autres dans les grappes améliore le résultat de ces actifs et du total.",
         "ref": "17/11–17/12 : Auto zone SOL −2,58 $ (43 % de gagnants), LINK −3,59 $ (47 %), TAO −1,30 $ (64 %) ; Scalp TAO −5,34 $ dans les deux moitiés, SOL et LINK instables d'une moitié à l'autre. Exploratoire : 11 à 19 trades par actif en Auto zone ; choix décidé par l'utilisateur.",
         "juge": "≥ 30 trades de ces trois actifs après le dépôt, par mode et par vague : net, gagnants, nombre de trades par jour (avant : SOL+LINK+TAO ≈ 4 par jour en Auto zone) ; si leur résultat reste négatif dans les deux moitiés, on les exclut ; sinon on lève l'alourdissement (SELECTION_PENALTY_ON = 0). Suivi par actif : /api/suivi/actifs.", "extras": ["scalp.penal.", "scalp.kind"]},
        {"id": "trades_en_difficulte", "nom": "Trades en difficulté — état du marché au 1er passage à −0,5 % puis −1 % contre le trade", "version": "v4.640", "depuis": t640, "cible": 40, "source": "manual",
         "filtre": lambda h: bool(h.get("stress5") or h.get("stress10")) and (_iso_ts(h.get("opened_at")) or 0) >= t640,
         "hyp": "L'état du marché (CVD, carnet pour BTC/ETH/PAXG, déplacement, FVG, session) au moment où un trade passe à −0,5 % ou −1 % distingue les trades qui reviennent de ceux qui vont au stop de −2 %.",
         "ref": "Sur 38 trades Auto zone passés par −1 % (17/11–16/12) : 23 finis en stop (−27,89 $), 12 récupérés (+8,38 $) ; le flux des 15 min avant ne les sépare pas (corrélation −0,04) ; stop à 1 % : −2,3 points ; flux, BTC, bougies H1 contre : aucun effet. Exploratoire.",
         "juge": "≥ 40 trades passés par −1 % après le dépôt, longs et shorts séparés, par vague : comparer les variables mesurées (colonnes st5_* et st10_*) entre les trades récupérés et ceux finis en stop ; une variable n'est retenue que si elle sépare dans les deux moitiés.", "extras": ["stress5.", "stress10.", "motif"]},
        {"id": "autozone_structure", "nom": "Auto zone — repères de structure pendant le trade (clôtures 15 min contre nous, temps passé contre, flux) : « le prix ne reviendra pas » est-il détectable ?", "version": "v4.679", "depuis": t679, "cible": 80, "source": "manual",
         "filtre": lambda h: bool(h.get("zone_order")) and bool(h.get("struct")) and (_iso_ts(h.get("opened_at")) or 0) >= t679,
         "hyp": "Les trades qui finissent en stop se distinguent de ceux qui reviennent par : plusieurs clôtures 15 min consécutives contre l'entrée, plus de temps passé contre, un flux acheteur/vendeur contre le trade au premier quart d'heure contre nous.",
         "ref": "Rejeu 5 min (544 trades, 17/11–30/12, exploratoire, précision ±5 $) : sortie sur clôture 5/15/30 min au-delà de 35–70 % du stop = −0,2 à −7,8 $ ; stop sur clôture 15 min = −3,5 à −6,6 $ (gagnants 49 → 60 %, mais pertes plus lourdes). Le prix seul ne sépare pas les retours des vraies cassures ; le flux n'est pas dans les bougies.",
         "juge": "≥ 40 perdants (STOP LOSS) et ≥ 40 gagnants ou sorties protégées, longs et shorts séparés, par vague : comparer sx_n15 / sx_nb, sx_worst15, sx_first_min, sx_first_peak, sx_t_adv, sx_rec, sx_flow_first / sx_flow5 (flux acheteur 0–1 : contre un long = bas, contre un short = haut) et sx_mi_*. N'envisager une règle que si une variable sépare les deux groupes dans les deux moitiés ; elle passerait alors en témoin avant tout effet. Aucune règle posée.", "extras": ["struct."]},
        {"id": "scalp_gate_short", "nom": "Scalp — « entrée quand » des shorts : Kijun M5 qui descend (≤ −0,26 %) et pas d'égaux hauts M15 à moins de 2 % au-dessus", "version": "v4.638", "depuis": t638, "cible": 40, "source": "manual",
         "filtre": lambda h: _is_scalp_row(h) and str(h.get("direction") or "").lower() == "short" and (h.get("scalp") or {}).get("gate") is not None and (_iso_ts(h.get("opened_at")) or 0) >= t638,
         "hyp": "En paper, les shorts Scalp pris seulement quand la Kijun M5 descend nettement et qu'aucune zone de liquidité (égaux hauts M15) n'est proche au-dessus font un meilleur résultat par trade que l'ensemble des shorts, sans tomber sous 3 trades par jour.",
         "ref": "Historique 17/11–16/12 (exploratoire, seuils tirés de ces données) : 521 shorts, 50 % de gagnants, brut +0,018 %, net −33,8 $ ; avec les deux conditions : 160 trades (5,2 par jour), 57 % de gagnants, brut +0,171 %, net +11,7 $ (moitiés +0,193 / +0,154).",
         "juge": "≥ 40 shorts pris après le dépôt, par vague : gagnants, brut par trade, net, trades par jour ; comparer aux signaux écartés (motif « e_gate », résultat à 60 min). Si moins de 3 trades par jour sans amélioration, assouplir (seuils SCALP_GATE_KIJUN_MAX / SCALP_GATE_EQH_MIN_PCT). Longs non touchés.", "extras": ["scalp.gate.", "scalp.kind"]},
        {"id": "scalp_entree", "nom": "Scalp — l'entrée : géométrie A / B / C, chemin déjà fait, microstructure (flux, carnet, FVG, sessions, macro)", "version": "v4.637", "depuis": t637, "cible": 200, "source": "manual",
         "filtre": lambda h: _is_scalp_row(h) and bool((h.get("scalp") or {}).get("geo") or (h.get("scalp") or {}).get("mi")) and (_iso_ts(h.get("opened_at")) or 0) >= t637,
         "hyp": "Mesure seule : quelles variables de géométrie (position de C dans la zone, distance au niveau, stop face à l'ATR) et de microstructure (flux, carnet, FVG, sessions, macro) séparent les scalps gagnants des perdants ? Corrigé v4.640 : l'hypothèse « entrées en poursuite » (run1h grand) n'est PAS confirmée par les données du 17/11 au 16/12 (run1h élevé ≈ égal ou légèrement meilleur).",
         "ref": "5 jours (12–17/12, 44 trades) : 39 trades sur 44 en « continuation » (46 % de gagnants) ; 21 stops dont 7 jamais en gain (pic < 0,1) et seulement 2 au-dessus de +0,3 ; 40 trades sur 44 avec stop < 1 ATR M15. Aucune référence pour run1h / pos_c / flux : exploratoire.",
         "juge": "≥ 200 trades, par type de setup (continuation / rebond) et par sens, par vague ; une variable n'est retenue que si elle sépare dans les deux moitiés du temps. Colonnes sg_* (géométrie) et mi_s_* (microstructure) de l'historique.", "extras": ["scalp.geo.", "scalp.mi.", "scalp.kind"]},
        {"id": "micro_contexte", "nom": "Microstructure à l'ordre Auto zone (création + déclenchement) et à l'entrée Tendance — CVD, carnet, déplacement, FVG, sessions, macro", "version": "v4.635", "depuis": t635, "cible": 200, "source": "manual",
         "filtre": lambda h: bool((h.get("zone_order") or {}).get("mi_create") or (h.get("zone_order") or {}).get("mi_fire")) and (_iso_ts(h.get("opened_at")) or 0) >= t635,
         "hyp": "Un contexte de flux (CVD qui diverge du prix, carnet déséquilibré, déplacement récent, vide de juste valeur, ouverture de Londres / New York, annonce macro proche) sépare les trades gagnants des perdants mieux que le hasard. MESURE SEULE : aucune règle ne le lit.",
         "ref": "Aucune référence pour ces mesures. Tris précédents à hasard : flux 5/15/30 min seul (Scalp 1 792 trades : −0,087 % dans le sens vs −0,078 % contre), Ichimoku, ZigZag. Piste non confirmée (exploratoire) : flux CONTRE le sens du trade à la création, +0,19 % (n = 106) vs −0,07 % dans le sens.",
         "juge": "≥ 200 trades avec mesure (colonnes mi_c_* à la création, mi_f_* au déclenchement), longs et shorts séparés, par vague et par actif (BTC / ETH / PAXG à part) ; une variable n'est retenue que si elle sépare dans les deux moitiés du temps. Empreinte par niveau : /api/research/flow/export.csv?what=fp.", "extras": ["zone_order.mi_create.", "zone_order.mi_fire."]},
        {"id": "tendance_obs", "nom": "Tendance — état D1/H4/H1/M5 et flux pendant le trade", "version": "v4.625 / v4.626", "depuis": t_obs, "cible": 40, "source": "events",
         "filtre": None, "hyp": "Un retournement H1, M5 ou flux (état « probable » ou « confirmé ») annonce la fin d'un rebond et permet une protection ciblée.",
         "ref": "Rejeu H1 (200 j) : sortie ou verrou au retournement H1 après pic ≥ 2 % ≈ −0,05 %/trade ; « perte + retournement » ≈ 0 (±0,03 %). Flux et M5 non testables.",
         "juge": "≥ 40 trades observés, par sens et par vague.", "extras": []},
    ]


def _test_rows(t):
    """Lignes (dict plat) d'un test."""
    if t["source"] == "manual":
        out = []
        for h in _test_manual_rows():
            try:
                if not t["filtre"](h):
                    continue
            except Exception:
                continue
            f = _flat({k: v for k, v in h.items() if k not in ("history", "log", "events")})
            keep = {}
            for k, v in f.items():
                if any(k == e or (e.endswith(".") and k.startswith(e)) or (not e.endswith(".") and k.startswith(e)) for e in t["extras"]):
                    keep[k] = v
            net = h.get("pnl_net")
            out.append({"id": h.get("id"), "actif": h.get("ticker"), "sens": h.get("direction"), "mode": h.get("mode"), "source": h.get("strategy_label"),
                        "ouverture": _fmt_loc(h.get("opened_at") or h.get("created_at")), "fermeture": _fmt_loc(h.get("closed_at")), "entree": h.get("entry_price"), "sortie": h.get("exit_price"),
                        "taille_usd": h.get("notional_usd"), "net": net, "pic_pct": h.get("peak_pct"), "creux_pct": h.get("trough_pct"), "motif": h.get("reason"), **keep})
        out.sort(key=lambda r: str(r.get("fermeture") or ""))
        return out
    if t["source"] == "tendance":
        out = []
        for tr in db.get_all_closed_trades():
            if (tr.get("strategy") or "") != "trend_follow":
                continue
            fee = _trade_fee_usd(tr)
            o = _iso_ts(tr.get("created_at"))
            out.append({"id": tr.get("id"), "actif": tr.get("coin"), "sens": tr.get("action"), "mode": tr.get("trade_mode"),
                        "ouverture": tr.get("created_at"), "fermeture": tr.get("closed_at"), "entree": tr.get("entry_price"), "sortie": tr.get("exit_price"),
                        "taille_usd": tr.get("size_usd"), "net": round(_row_pnl(tr), 4), "pic_pct": tr.get("peak_pnl_pct"), "creux_pct": tr.get("pnl_min_pct"),
                        "motif": tr.get("reason"), "protections": "actives" if (o or 0) >= t["depuis"] else "hérité (ouvert avant le dépôt)", "frais": round(fee, 4),
                        "rattrapage": "oui" if "rattrapage" in str(tr.get("reason") or "") else ""})
        return out
    if t["source"] == "zonemiss":
        out = []
        for e in db.zoneord_miss_since(int(t["depuis"] * 1000)):
            hr = e["hour_ms"] / 1000.0
            pf, pl = e.get("price_first"), e.get("price_last")
            mv = (round((pl - pf) / pf * 100, 3) if pf and pl else None)
            out.append({"heure_locale": _fmt_loc(hr), "actif": e["symbol"], "sens": e["side"], "categorie": e["cat"], "passages": e["n"],
                        "passages_tendance_alignee": e["n_aligned"], "trades_auto_zone_ouverts_meme_sens_max": e["same_dir_open"],
                        "prix_debut": pf, "prix_fin": pl, "prix_haut": e.get("price_hi"), "prix_bas": e.get("price_lo"), "mouvement_heure_pct": mv})
        return out
    if t["source"] == "events":
        ev = db.trendf_events_since(int(t["depuis"] * 1000), limit=20000)
        cols = ["asset", "side", "trade_uid", "decision", "price", "entry_ref", "sl", "exit_ts", "exit_price", "exit_reason", "pnl_pct", "hold_h", "peak_pct",
                "d1_trend", "h4_trend", "obs_n", "obs_h1_gain", "obs_h1_pic", "obs_m5_gain", "obs_m5_pic", "obs_flux_gain", "obs_flux_pic", "obs_h4_gain",
                "obs_h4_pic", "obs_etat_etendu_gain", "obs_etat_etendu_pic", "obs_etat_probable_gain", "obs_etat_probable_pic", "obs_etat_confirme_gain",
                "obs_etat_confirme_pic", "obs_etat_sortie", "mi_json", "obs_json"]
        out = []
        for e in reversed(ev):
            if e.get("obs_n") is None or e.get("exit_ts") is None:
                continue
            row = {c: e.get(c) for c in cols}
            row["cloture_signal_utc"] = datetime.fromtimestamp(e["signal_t"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
            row["exit_ts"] = datetime.fromtimestamp(e["exit_ts"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
            out.append(row)
        return out
    return []


def _test_summary(t):
    rows = _test_rows(t)
    if t["source"] == "zonemiss":
        jours = {str(r.get("heure_locale"))[:10] for r in rows}
        cats = {}
        for r in rows:
            if int(r.get("passages_tendance_alignee") or 0) > 0:
                cats[r["categorie"]] = cats.get(r["categorie"], 0) + int(r["passages_tendance_alignee"])
        return {"id": t["id"], "nom": t["nom"], "version": t["version"], "depuis": t["depuis"], "cible": t["cible"], "n": len(jours), "unite": "jours",
                "net": None, "moy_pct": None, "gagnants_pct": None, "par_sens": {}, "refus_en_tendance_par_categorie": cats,
                "total_lignes_csv": len(rows), "hypothese": t["hyp"], "reference": t["ref"], "jugement": t["juge"],
                "statut": "prêt à juger" if len(jours) >= t["cible"] else "en cours"}
    cnt = rows
    if t["id"] == "tendance_protections":
        cnt = [r for r in rows if r.get("protections") == "actives"]
    n = len(cnt)
    vals = [float(r["net"]) for r in cnt if r.get("net") is not None]
    if t["source"] == "events":
        vals = [float(r["pnl_pct"]) for r in cnt if r.get("pnl_pct") is not None]
    wins = sum(1 for v in vals if v > 0)
    side = {}
    for r in cnt:
        k = str(r.get("sens") or r.get("side") or "?")
        side[k] = side.get(k, 0) + 1
    out = {"id": t["id"], "nom": t["nom"], "version": t["version"], "depuis": t["depuis"], "cible": t["cible"], "n": n,
           "net": round(sum(vals), 3) if vals and t["source"] != "events" else None,
           "moy_pct": round(sum(vals) / len(vals), 3) if vals and t["source"] == "events" else None,
           "gagnants_pct": round(wins / len(vals) * 100, 1) if vals else None, "par_sens": side,
           "total_lignes_csv": len(rows), "hypothese": t["hyp"], "reference": t["ref"], "jugement": t["juge"],
           "statut": "prêt à juger" if n >= t["cible"] else "en cours"}
    if t.get("groupe"):      # v4.653 : resultats par groupe (ex. sens + couleur de la fiche)
        gr = {}
        for r in cnt:
            try:
                k = str(t["groupe"](r))
            except Exception:
                k = "?"
            d = gr.setdefault(k, {"n": 0, "net": 0.0, "g": 0})
            d["n"] += 1
            if r.get("net") is not None:
                d["net"] += float(r["net"])
                d["g"] += 1 if float(r["net"]) > 0 else 0
        out["par_groupe"] = {k: {"n": d["n"], "net": round(d["net"], 3), "gagnants_pct": round(d["g"] / d["n"] * 100, 1)} for k, d in sorted(gr.items())}
    if t.get("par_actif"):
        pa = {}
        for r in cnt:
            pa[r.get("actif")] = pa.get(r.get("actif"), 0) + 1
        out["par_actif"] = pa
        out["statut"] = "prêt à juger" if pa and len(pa) >= 3 and min(pa.values()) >= t["cible"] else "en cours"
    if t["id"] == "autozone_zones":
        out["stop_loss"] = sum(1 for r in cnt if "STOP LOSS" in str(r.get("motif") or "").upper())
    if t["id"] == "tendance_protections":
        out["herites"] = len(rows) - n
    return out


def _suivi_actifs_calc(since_ts, min_n=30):
    """v4.640 : resultat par actif et par mode (paper) : n, net, gagnants, par trade, moitiés de période (coupure = médiane des ouvertures du mode)."""
    groups = {"Auto zone": [], "Scalp": [], "Tendance": []}
    for h in _test_manual_rows():
        o = _iso_ts(h.get("opened_at") or h.get("created_at")) or 0
        if o < since_ts or h.get("pnl_net") is None:
            continue
        g = "Scalp" if _is_scalp_row(h) else ("Auto zone" if h.get("zone_order") else None)
        if g:
            groups[g].append((o, str(h.get("ticker") or "?"), float(h["pnl_net"])))
    for tr in db.get_all_closed_trades():
        if (tr.get("strategy") or "") != "trend_follow" or tr.get("trade_mode") == "live":
            continue
        o = _iso_ts(tr.get("created_at")) or 0
        if o >= since_ts:
            groups["Tendance"].append((o, str(tr.get("coin") or "?"), float(_row_pnl(tr))))
    out = {}
    for g, rows in groups.items():
        if not rows:
            out[g] = {"n": 0, "net": 0.0, "actifs": []}
            continue
        ts = sorted(r[0] for r in rows)
        mid = ts[len(ts) // 2]
        by = {}
        for o, t, v in rows:
            by.setdefault(t, []).append((o, v))
        acts = []
        for t, lst in by.items():
            n = len(lst)
            net = sum(v for _, v in lst)
            h1 = sum(v for o, v in lst if o <= mid)
            h2 = sum(v for o, v in lst if o > mid)
            stable = n >= min_n and ((h1 > 0 and h2 > 0) or (h1 < 0 and h2 < 0))
            acts.append({"actif": t, "n": n, "net": round(net, 2), "gagnants_pct": round(sum(1 for _, v in lst if v > 0) / n * 100), "par_trade": round(net / n, 3),
                         "moitie1": round(h1, 2), "moitie2": round(h2, 2),
                         "verdict": ("confirmé négatif" if stable and net < 0 else ("confirmé positif" if stable and net > 0 else ("à surveiller" if n >= min_n else f"n < {min_n}")))})
        acts.sort(key=lambda a: a["net"])
        out[g] = {"n": len(rows), "net": round(sum(r[2] for r in rows), 2), "actifs": acts}
    return out


@app.get("/api/suivi/actifs")
def suivi_actifs(since: str = "2026-11-17", min_n: int = 30, email: str = Depends(require_user)):
    """v4.640 : suivi du résultat par actif (lecture seule). Un actif n'est « confirmé » qu'avec au moins min_n trades et le même signe dans les deux moitiés de la période."""
    try:
        d = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except Exception:
        raise HTTPException(400, "date attendue : AAAA-MM-JJ")
    return {"depuis": since, "min_n": int(min_n), "modes": _suivi_actifs_calc(d.timestamp(), max(1, int(min_n))), "genere": time.time(),
            "regle": "Confirmé = au moins min_n trades ET même signe du net dans les deux moitiés de la période (coupure = médiane des ouvertures du mode). Paper seulement."}


@app.get("/api/tests")
def tests_list(email: str = Depends(require_user)):
    tests = []
    for t in _tests_registry():
        try:
            tests.append(_test_summary(t))
        except Exception as e:
            tests.append({"id": t["id"], "nom": t["nom"], "version": t["version"], "erreur": f"{type(e).__name__}: {e}"})
    return {"tests": tests, "genere": time.time(), "fuseau": "America/Marigot (UTC-4)"}


@app.get("/api/tests/{test_id}/csv")
def tests_csv(test_id: str, email: str = Depends(require_user)):
    import csv
    import io
    t = next((x for x in _tests_registry() if x["id"] == test_id), None)
    if t is None:
        raise HTTPException(404, "Test inconnu")
    rows = _test_rows(t)
    cols = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(cols)
    for r in rows:
        w.writerow(["" if r.get(c) is None else (str(r[c]).replace(".", ",") if isinstance(r[c], float) else r[c]) for c in cols])
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%Hh%M")
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="test_{test_id}_{stamp}.csv"'})


@app.get("/api/entry-diagnostics")
def get_entry_diagnostics_all(email: str = Depends(require_user)):
    """v4.40 — SUR DEMANDE EXPLICITE, suite a un ecart de 13h sans aucun
    trade jamais explique faute de logs disponibles : instantane de l etat
    de TOUTES les portes d entree (RSI, MACD, amplitude, niveaux, fraicheur,
    confirmation post-trade, separation EMA200...) pour TOUS les actifs
    suivis, a la demande — capture a chaque cycle cote bot_engine, donc
    toujours a jour au moment de l appel, quelle que soit la retention des
    logs. Vue d ensemble compacte : pour le detail complet d un actif, voir
    /api/entry-diagnostics/{ticker}."""
    results = []
    for slot_key, state in bot.states.items():
        ticker = be.ticker_from_slot_key(slot_key)
        snap = state.last_gate_snapshot or {}
        has_position = state.position is not None
        # v4.40 — resume compact : identifie le PREMIER obstacle qui bloque
        # chaque sens, pour un coup d oeil rapide sans lire les 20 champs.
        blocker_long = None
        if has_position:
            blocker_long = "position deja ouverte"
        elif not snap:
            blocker_long = "pas encore de donnees"
        # v4.134 — FIX BUG CRITIQUE : en mode simplifie (unified_mode_active),
        # la VRAIE decision n utilise plus du tout rsi_buy/ema_bull/trend_up
        # individuellement — seulement long_level_ok_final (tendance+ADX+
        # proximite combines). Ce gate obsolete bloquait AVANT MEME d
        # atteindre la logique correcte du mode simplifie (deja codee plus
        # bas, mais jamais atteinte) — expliquant "signal de base non
        # reuni" en quasi-permanence, meme quand le signal simplifie etait
        # en realite tout pres de qualifier.
        elif not snap.get("unified_mode_active") and not (snap.get("rsi_buy") and snap.get("ema_bull") and snap.get("trend_up")):
            blocker_long = "signal de base non reuni (RSI/EMA/tendance)"
        elif snap.get("long_signal_stale"):
            blocker_long = "signal pas encore renouvele (fraicheur)"
        elif not snap.get("long_level_ok_final"):
            # v4.58 — SUR DEMANDE EXPLICITE : raisons COHERENTES avec le mode
            # actif — le mode simplifie (base commune) n a plus rien a voir
            # avec MACD/amplitude ATR/separation EMA200/confirmation post-trade.
            if snap.get("unified_mode_active"):
                if not snap.get("unified_trend_confirmed_long"):
                    blocker_long = "tendance/ADX pas assez forte"
                elif not snap.get("unified_proximity_long_ok"):
                    blocker_long = "hors fenetre 1-5% du support (et pas de cassure)"
                elif not snap.get("unified_amplitude_ok"):
                    blocker_long = "fourchette S/R trop etroite"
                else:
                    blocker_long = "base commune non reunie (raison indeterminee)"
            elif not snap.get("direction_confirmed_long"):
                blocker_long = "MACD ne confirme pas"
            elif not snap.get("amplitude_coherent"):
                blocker_long = "amplitude ATR incoherente"
            elif not snap.get("sr_ema_long_ok"):
                blocker_long = "support trop proche de l EMA200"
            elif snap.get("post_win_confirm_long"):
                blocker_long = f"confirmation post-trade en attente ({snap.get('confirm_count_long',0)}/18 cycles, {snap.get('post_win_wait_long',0)}/180 max)"
            else:
                blocker_long = "niveau (support/resistance) non respecte"
        else:
            blocker_long = None  # rien ne bloque, devrait trader au prochain signal
        blocker_short = None
        if has_position:
            blocker_short = "position deja ouverte"
        elif not snap:
            blocker_short = "pas encore de donnees"
        # v4.134 — FIX BUG CRITIQUE : meme correctif que blocker_long.
        elif not snap.get("unified_mode_active") and not (snap.get("rsi_sell") and snap.get("ema_bear") and snap.get("trend_down")):
            blocker_short = "signal de base non reuni (RSI/EMA/tendance)"
        elif snap.get("short_signal_stale"):
            blocker_short = "signal pas encore renouvele (fraicheur)"
        elif not snap.get("short_level_ok_final"):
            if snap.get("unified_mode_active"):
                if not snap.get("unified_trend_confirmed_short"):
                    blocker_short = "tendance/ADX pas assez forte"
                elif not snap.get("unified_proximity_short_ok"):
                    blocker_short = "hors fenetre 1-5% de la resistance (et pas de cassure)"
                elif not snap.get("unified_amplitude_ok"):
                    blocker_short = "fourchette S/R trop etroite"
                else:
                    blocker_short = "base commune non reunie (raison indeterminee)"
            elif not snap.get("direction_confirmed_short"):
                blocker_short = "MACD ne confirme pas"
            elif not snap.get("amplitude_coherent"):
                blocker_short = "amplitude ATR incoherente"
            elif not snap.get("sr_ema_short_ok"):
                blocker_short = "resistance trop proche de l EMA200"
            elif snap.get("post_win_confirm_short"):
                blocker_short = f"confirmation post-trade en attente ({snap.get('confirm_count_short',0)}/18 cycles, {snap.get('post_win_wait_short',0)}/180 max)"
            else:
                blocker_short = "niveau (support/resistance) non respecte"
        else:
            blocker_short = None
        # v4.55 — SUR DEMANDE EXPLICITE : le diagnostic ne couvrait jusqu ici
        # que le mode normal — ajoute Spot-Accumulation, dont la logique
        # d entree est completement differente (LONG uniquement, fenetre de
        # distance au support, amplitude S/R, confirmation ADX...).
        spot_snap = state.spot_accum_gate_snapshot or {}
        if has_position and state.position.get("strategy") == "spot_accumulation":
            blocker_spot_accum = "position deja ouverte"
        elif not spot_snap:
            blocker_spot_accum = "pas encore de donnees"
        else:
            blocker_spot_accum = spot_snap.get("blocker", "pas encore de donnees")
        # v4.80 — SUR DEMANDE EXPLICITE : meme diagnostic pour Accumulation,
        # qui n en avait aucun jusqu ici.
        # v4.121 — FIX : Accumulation a desormais son PROPRE emplacement
        # (bot.accum_states), independant de bot.states — lit depuis le bon
        # endroit, verifie sa PROPRE position (pas celle du mode normal).
        accum_state = bot.accum_states.get(slot_key)
        accum_snap = (accum_state.accumulation_gate_snapshot if accum_state else None) or {}
        if accum_state and accum_state.position is not None:
            blocker_accumulation = "position deja ouverte"
            blocker_accumulation_long = blocker_accumulation
            blocker_accumulation_short = blocker_accumulation
        elif not accum_snap:
            blocker_accumulation = "pas encore de donnees"
            blocker_accumulation_long = blocker_accumulation
            blocker_accumulation_short = blocker_accumulation
        else:
            blocker_accumulation = accum_snap.get("blocker", "pas encore de donnees")
            # v4.136 — SUR DEMANDE EXPLICITE : expose desormais separement
            # LONG et SHORT pour Accumulation (comme le mode normal),
            # au lieu d un seul champ combine qui masquait si un seul des
            # deux sens etait en realite bloque.
            blocker_accumulation_long = accum_snap.get("blocker_long", blocker_accumulation)
            blocker_accumulation_short = accum_snap.get("blocker_short", blocker_accumulation)
        # v4.272 — les lignes LONG/SHORT sont celles du mode FOREX : il ne
        # trade que FOREX_MODE_SYMBOLS (devises xyz + PAXG). Pour une crypto,
        # "aucun obstacle" etait trompeur — et pour une devise, le filtre
        # anti-range (blocage le plus frequent) n apparaissait pas.
        if ticker not in cfg.get("FOREX_MODE_SYMBOLS", []) and not bot._forex_crypto_eligible(ticker):
            if cfg.get("FOREX_CRYPTO_ENABLED", 0):
                _sc = getattr(bot, "_asset_win_rates_all", {}).get(ticker)
                _why = (f"score {_sc['win_rate']:.0f}% sur {_sc['n']} trades < {cfg.get('FOREX_CRYPTO_MIN_WIN_RATE', 55.0)}%"
                        if _sc else f"score non etabli (moins de {cfg.get('FOREX_CRYPTO_MIN_TRADES', 10)} trades)")
                blocker_long = blocker_short = f"non concerne (crypto non eligible au mode Forex : {_why})"
            else:
                blocker_long = blocker_short = "non concerne (crypto : le mode Forex ne trade que les devises et PAXG)"
        elif not has_position and (snap.get("forex_ranging") or snap.get("quality_block")):
            range_txt = snap.get("quality_block") or snap.get("forex_range_text") or "marche en range"
            blocker_long = blocker_long or range_txt
            blocker_short = blocker_short or range_txt
        # v4.264 — raison EXACTE d un blocage anticipe (collecte, forex
        # ferme, chauffe, prix indisponible, horaires...) au lieu de "pas
        # encore de donnees" — cas permanent des actifs forex jusqu ici.
        blocked_reason = snap.get("blocked_reason")
        if blocked_reason and not has_position and ticker in cfg.get("FOREX_MODE_SYMBOLS", []):
            blocker_long = blocker_short = blocked_reason
        is_forex_row = ticker in cfg.get("FOREX_MODE_SYMBOLS", []) and ticker.startswith("xyz:")
        if is_forex_row:
            # Les marches forex HIP-3 sont reserves au mode Forex : les autres
            # modes ne les evaluent jamais (isolation v4.163).
            blocker_spot_accum = "non concerne (actif forex, mode Forex uniquement)"
            blocker_accumulation = blocker_accumulation_long = blocker_accumulation_short = blocker_spot_accum
        elif blocked_reason:
            if blocker_spot_accum == "pas encore de donnees":
                blocker_spot_accum = blocked_reason
            if blocker_accumulation == "pas encore de donnees":
                blocker_accumulation = blocker_accumulation_long = blocker_accumulation_short = blocked_reason
        try:  # v4.281 — qualite du marche (relative aux habitudes de l actif)
            quality = bot.market_quality(ticker, state)
        except Exception:
            quality = None
        _sr = getattr(state, "sr_display", None) or {}
        levels = {  # v4.283 — valeurs exactes, verifiables sur le graphique Hyperliquid
            "trend_ema": getattr(state, "trend_ema_value", None),
            "trend_ema_source": getattr(state, "trend_ema_source", None),
            "support": _sr.get("support"), "resistance": _sr.get("resistance"), "sr_source": _sr.get("source"),
            "price": (lambda v: float(v) if v else state.current_price)((bot.all_mids or {}).get(ticker)),
            # v4.286 — niveaux de STRUCTURE 1h
            "support_1h": bot._structural_support(state), "resistance_1h": bot._structural_resistance(state),
        }
        try:
            _px = None
            try:
                _px = float((bot.all_mids or {}).get(ticker) or 0) or None
            except (TypeError, ValueError):
                pass
            situation = bot.situation(state, _px) if ":" not in ticker else None
        except Exception:
            situation = None
        _fs = getattr(state, "funding_gate_snapshot", None) or {}
        if not cfg.get("FUNDING_MODE_ENABLED", False):
            blocker_funding = "mode desactive"
        elif not _fs:
            blocker_funding = snap.get("blocked_reason") or "pas encore evalue"
        elif _fs.get("blocker"):
            blocker_funding = _fs["blocker"]
        else:
            blocker_funding = f"signal {(_fs.get('direction') or '').upper()} ({_fs.get('annual_pct')}%/an) — candidat genere"
        mtf_line = None
        scenario_line = None
        if ":" not in ticker and cfg.get("ENTRY_ENGINE_MTF", 1):
            try:  # v4.299 — lecture top-down (bougies en cache uniquement : diagnostic instantane)
                _p = float((bot.all_mids or {}).get(ticker) or 0) or state.current_price
                mv = bot.mtf_view(ticker, _p, cache_only=True) if _p else None
                if mv and mv.get("ok"):
                    M = {"4h": "H4", "1d": "Daily"}.get(mv["major_tf"], mv["major_tf"])
                    where = ("prix DANS la zone de support" if mv["in_support"] else
                             "prix DANS la zone de resistance" if mv["in_resistance"] else "prix entre deux zones")
                    # v4.307 — FIX BUG CONFIRME : quand le prix est a l
                    # interieur d une zone UNIQUE, mtf.nearest_zones()
                    # renvoie cette meme zone comme support ET resistance
                    # (les deux conditions sont vraies a la fois) — l
                    # affichage montrait alors "support X · resistance X"
                    # avec les MEMES bornes, laissant croire a 2 zones
                    # distinctes alors qu il n y en a qu une. Confirme sur 8
                    # actifs reels (AAVE, BTC, CRV, ETH, INJ, PENDLE, SUSHI,
                    # WIF). Ce cas a aussi un impact reel sur le calcul de l
                    # objectif (voir bot_engine._mtf_entry, meme version) —
                    # ici, seul l affichage est corrige.
                    if mv["support"] is mv["resistance"] and mv["support"] is not None:
                        mtf_line = (f"tendance {M} {mv['trend']} · zone unique {M} {bot._zone_txt(mv['support'])} "
                                    f"(support ET resistance, aucune zone opposee distincte) · {where}")
                    else:
                        mtf_line = (f"tendance {M} {mv['trend']} · support {M} {bot._zone_txt(mv['support'])} · "
                                    f"resistance {M} {bot._zone_txt(mv['resistance'])} · {where}")
                    # v4.341 — SUR DEMANDE EXPLICITE : signale des bougies H4 ecartees du reel
                    if not mv.get("data_fresh", True):
                        mtf_line += (f" · ⚠️ DONNEES {M} PERIMEES (derniere bougie cloturee : "
                                     f"{datetime.fromtimestamp(mv['last_closed_t'] / 1000, timezone.utc).strftime('%d/%m %H:%M')} UTC)")
                elif mv:
                    mtf_line = mv.get("why")
            except Exception as e_m:
                mtf_line = f"indisponible ({e_m})"
            try:   # v4.512 — fourchette + scenario argumente (cache seul, information)
                scenario_line = bot.mtf_scenario(ticker, _p)
            except Exception:
                scenario_line = None
        results.append({
            "mtf": mtf_line,
            "scenario": scenario_line,
            "blocker_funding": blocker_funding,
            "situation": situation,
            "levels": levels,
            "quality": quality,
            "blocked_reason": blocked_reason,
            "ticker": ticker,
            "has_position": has_position,
            "snapshot_age_sec": round(time.time() - snap["ts"], 1) if snap.get("ts") else None,
            "blocker_long": blocker_long,
            "blocker_short": blocker_short,
            "scalp": _scalp_diag_line(ticker, state),   # v4.353
            "scalpc": (lambda: bot.manual.scalp.diag_line(ticker))() if ticker and not str(ticker).startswith("xyz:") else None,
            "scalp_ctx": (lambda: bot.manual.scalp.ctx_line(ticker))() if ticker and not str(ticker).startswith("xyz:") else None,
            "scalp_flow": (lambda: bot.manual.scalp.flow_line(ticker))() if ticker and not str(ticker).startswith("xyz:") else None,      # v4.575 : flux tel que le lit le Scalp (affichage seul)      # v4.570   # v4.470 : Scalp crypto
            "fxswing": _fxswing_diag_line(ticker, state),   # v4.361
            "supsw": _supsw_diag_line(ticker, state),       # v4.362
            "trendf": _trendf_diag_line(ticker, state),     # v4.365
            "blocker_spot_accum": blocker_spot_accum,
            "spot_accum_detail": spot_snap if spot_snap else None,
            "blocker_accumulation": blocker_accumulation,
            "blocker_accumulation_long": blocker_accumulation_long,
            "blocker_accumulation_short": blocker_accumulation_short,
            "accumulation_detail": accum_snap if accum_snap else None,
            # v4.255 — SUR DEMANDE EXPLICITE : expose directement le flux de
            # transactions calcule en interne — auparavant jamais visible
            # nulle part, empechant toute verification concrete que ce
            # mecanisme fonctionne reellement (donnees recuperees, calcul
            # correct) plutot que de rester une simple affirmation
            # theorique. None = pas encore de lecture disponible pour cet
            # actif a cet instant (historique insuffisant ou echec API).
            # v4.261 — SUR DEMANDE EXPLICITE, FIX BUG D AFFICHAGE : lisait
            # auparavant "entry_flow_pressure" (snap), calcule UNIQUEMENT
            # quand la logique d entree ATTEINT cette verification precise
            # — si un actif est bloque PLUS TOT (tendance, proximite...),
            # ce calcul n est jamais execute, affichant a tort "pas encore
            # de donnees" meme quand le mecanisme fonctionne normalement.
            # Lit desormais depuis state.trade_flow_history, alimente en
            # CONTINU par _maybe_refresh_trade_flow (tourne a chaque cycle,
            # independamment des conditions d entree) — la VRAIE source
            # utilisee par la pression soutenue et la sortie acceleree.
            # v4.266 — derniere lecture seulement si elle date de moins de 5 min
            "trade_flow_pressure": (round(list(state.trade_flow_history)[-1], 3)
                                    if getattr(state, "trade_flow_history", None)
                                    and getattr(state, "trade_flow_ts_history", None)
                                    and time.time() - list(state.trade_flow_ts_history)[-1] < 300
                                    else None),
            "trend_persistence_confirmed": snap.get("trend_persistence_confirmed") or (accum_snap.get("trend_persistence_confirmed") if accum_snap else None) or (spot_snap.get("trend_persistence_confirmed") if spot_snap else None),
        })
    results.sort(key=lambda r: r["ticker"])
    _rg = bot.market_regime()
    return {"results": results, "market_regime": {"regime": _rg.get("regime"), "detail": _rg.get("detail"),
                                                  "filter_enabled": bool(cfg.get("MARKET_REGIME_FILTER_ENABLED", 1))}}


# ─────────────────────────────────────────────────────────────────────────
#  v4.276 — REGIME DE MARCHE + STATISTIQUES PAR TRANCHE HORAIRE
# ─────────────────────────────────────────────────────────────────────────
@app.get("/api/market-regime")
def get_market_regime(email: str = Depends(require_user)):
    r = dict(bot.market_regime())
    r["filter_enabled"] = bool(cfg.get("MARKET_REGIME_FILTER_ENABLED", 1))
    r["blocks"] = {"haussier": "Accumulation (shorts) bloque", "baissier": "Spot-Accum (achats) bloque"}.get(r["regime"], "aucun blocage")
    return r


@app.get("/api/stats/hours")
def stats_by_hour(days: int = Query(14, ge=1, le=90), email: str = Depends(require_user)):
    """Resultats par mode et par tranche de 4 h UTC (trades fermes)."""
    labels = {"spot_accumulation": "Spot-Accum", "accumulation": "Accumulation", "funding_contrarian": "Funding", "forex": "Forex", "manual": "Manuel"}
    days_cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    reset_at = db.get_meta("stats_reset_at")  # v4.306 — point de reinitialisation des statistiques (onglet Historique)
    out = {}
    for t in db.get_all_closed_trades(since=reset_at):
        if not t.get("closed_at") or (t.get("created_at") or "") < days_cutoff or t.get("pnl") is None:
            continue
        try:
            h = datetime.fromisoformat(t["created_at"]).astimezone(timezone.utc).hour
        except (TypeError, ValueError):
            continue
        mode = labels.get(t.get("strategy") or "forex", t.get("strategy"))
        block = f"{h // 4 * 4:02d}-{h // 4 * 4 + 4:02d}"
        fees = _trade_fee_usd(t)                       # v4.355 : meme calcul des frais partout
        b = out.setdefault(mode, {}).setdefault(block, {"n": 0, "wins": 0, "pnl": 0.0, "net": 0.0})
        b["n"] += 1
        b["wins"] += 1 if t["pnl"] > 0 else 0
        b["pnl"] += t["pnl"]
        b["net"] += t["pnl"] - fees
    for mode in out.values():
        for b in mode.values():
            b["win_rate"] = round(b["wins"] / b["n"] * 100, 1)
            b["pnl"], b["net"] = round(b["pnl"], 3), round(b["net"], 3)
    return {"days": days, "blocks_utc": ["00-04", "04-08", "08-12", "12-16", "16-20", "20-24"], "modes": out}


# ─────────────────────────────────────────────────────────────────────────
#  v4.292 — CONTROLE DE SYNCHRONISATION BOT <-> HYPERLIQUID
# ─────────────────────────────────────────────────────────────────────────
@app.get("/api/live-sync")
def live_sync_report(email: str = Depends(require_user)):
    rep = getattr(bot, "live_sync_report", None)
    return rep or {"ts": None, "rows": [], "ok": None, "info": "premier controle dans les 2 minutes suivant le demarrage"}


@app.post("/api/live-sync/run")
def live_sync_run(email: str = Depends(require_user)):
    if bot.info is None or not cfg.get("WALLET_ADDRESS"):
        raise HTTPException(400, "Connexion Hyperliquid indisponible")
    return bot.run_live_sync()


# ─────────────────────────────────────────────────────────────────────────
#  v4.273 — TRADING MANUEL
# ─────────────────────────────────────────────────────────────────────────
class ManualOrderBody(BaseModel):
    strategy: str
    ticker: str
    direction: str
    market: str = "perp"
    mode: str = "paper"
    execution: str = "now"
    notional_usd: float
    leverage: int = 1
    sl_pct: float
    tp_pct: Optional[float] = None
    ttp_arm_pct: Optional[float] = None
    ttp_trail_pct: Optional[float] = None
    trigger_price: Optional[float] = None
    trigger_time: Optional[float] = None
    confirm_pct: Optional[float] = None      # v4.419 : rebond / repli confirme (% depuis le point bas / haut)
    expiry_hours: Optional[float] = None
    require_valid: bool = True
    confirm_live: bool = False
    # v4.343 — ordre libre : verrou progressif du SL + criteres de tendance (choix manuels)
    lock_arm_pct: Optional[float] = None
    lock_fraction: Optional[float] = None
    trend_entry: Optional[str] = None     # None | "haussiere" | "baissiere" | "neutre"
    trend_exit: Optional[str] = None      # None | "opposee" | "perdue"
    tp_run: Optional[bool] = None         # v4.395 : laisser courir au TP (gain verrouille puis stop suiveur)
    tp_run_lock_pct: Optional[float] = None
    tp_run_trail_pct: Optional[float] = None
    tp1_pct: Optional[float] = None       # v4.404 : TP1 (cloture partielle), le TP devient le TP2
    tp1_close_pct: Optional[float] = None
    tp1_be: Optional[bool] = None
    be_arm_pct: Optional[float] = None      # v4.445/454 : stop au seuil de rentabilite (tickets Scalp)
    be_lock_pct: Optional[float] = None


class ManualModifyBody(BaseModel):
    sl_price: Optional[float] = None
    tp_price: Optional[float] = None
    clear_tp: bool = False
    ttp_arm_pct: Optional[float] = None
    ttp_trail_pct: Optional[float] = None
    clear_ttp: bool = False
    lock_arm_pct: Optional[float] = None    # v4.343
    lock_fraction: Optional[float] = None
    clear_lock: bool = False
    trend_exit: Optional[str] = None
    clear_trend_exit: bool = False
    tp_run: Optional[bool] = None            # v4.395 : laisser courir au TP
    tp_run_lock_pct: Optional[float] = None
    tp_run_trail_pct: Optional[float] = None
    # v4.400 : modification d'un ordre PROGRAMME (pourcentages, comme a la creation)
    sl_pct: Optional[float] = None
    tp_pct: Optional[float] = None
    notional_usd: Optional[float] = None
    leverage: Optional[int] = None
    trigger_price: Optional[float] = None
    trigger_time: Optional[float] = None
    confirm_pct: Optional[float] = None      # v4.419 : rebond / repli confirme
    expiry_hours: Optional[float] = None
    strategy_source: Optional[str] = None    # v4.487 : ordre programme, changer le type (libre / swing_support / scalp_crypto)
    direction: Optional[str] = None          # v4.401 : ordre programme, changer le sens ("long"/"short")
    mode: Optional[str] = None               # v4.401 : ordre programme, "paper"/"live"
    confirm_live: bool = False
    execution: Optional[str] = None          # v4.402 : critere d'entree d'un ordre programme
    trend_entry: Optional[str] = None        # "" = aucune condition de tendance
    require_valid: Optional[bool] = None
    be_arm_pct: Optional[float] = None       # v4.455 : stop au seuil de rentabilite (0 = aucun)
    be_lock_pct: Optional[float] = None
    tp1_price: Optional[float] = None        # v4.404 : position ouverte
    tp1_pct: Optional[float] = None          # v4.404 : ordre programme
    clear_tp1: bool = False
    tp1_close_pct: Optional[float] = None
    tp1_be: Optional[bool] = None


def _manual_call(fn, *args):
    try:
        return fn(*args)
    except manual_trading.ManualError as e:
        raise HTTPException(400, str(e))


@app.get("/api/manual/state")
def manual_state(hv: Optional[str] = None, hist: int = 1, email: str = Depends(require_user)):
    """v4.677 : hv = derniere version de l'historique connue du client (l'historique n'est renvoye que s'il a change) ; hist=0 : jamais d'historique (positions seulement)."""
    return bot.manual.snapshot(hv=hv, hist=bool(hist))


@app.get("/api/manual/history_full")
def manual_history_full(email: str = Depends(require_user)):
    """v4.578 : historique complet (affichage / export CSV seulement : aucune decision de trading). Compresse a la main (gzip) : plusieurs milliers de lignes."""
    import gzip as _gz
    ent = bot.manual._hist_cache.get("full_gz")      # v4.677 : octets compresses gardes 20 s (le meme historique etait recalcule et recompresse a chaque appel)
    if ent and time.time() - ent[0] < 20:
        gz = ent[1]
    else:
        raw = json.dumps({"history": bot.manual._history_rows(full=True)}, default=str).encode("utf-8")
        gz = _gz.compress(raw, 5)
        bot.manual._hist_cache["full_gz"] = (time.time(), gz)
    return Response(content=gz, media_type="application/json", headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


# ── v4.421 — Mode Scalp crypto ──────────────────────────────────────────────
_SCALP_NUM = {   # cle : (min, max, entier ?)
    "SCALP_LEVERAGE": (1, 10, True), "SCALP_NOTIONAL_USD": (10, 5000, False), "SCALP_SL_PCT": (0.2, 10, False),
    "SCALP_TP_PCT": (0.1, 10, False), "SCALP_TOP_N": (0, 100, True), "SCALP_MIN_SCORE": (0, 100, False), "SCALP_SHORT_MIN_SCORE": (0, 100, False), "SCALP_TREND_MODE": (0, 1, True), "SCALP_CONFIRM_BARS": (0, 12, True), "SCALP_NOISE_ATR": (0, 5, False),
    "SCALP_MIN_ATR15_PCT": (0, 2, False), "SCALP_MIN_ATR5_PCT": (0, 2, False), "SCALP_M15_COUNTER_BLOCK": (0, 1, True), "SCALP_REFUS_JOURNAL_ON": (0, 1, True), "SCALP_ZZ_JOURNAL_ON": (0, 1, True), "SCALP_FLUX_JOURNAL_ON": (0, 1, True), "SCALP_RAFALE_JOURNAL_ON": (0, 1, True), "SCALP_FICHE_ON": (0, 1, True), "SCALP_H1STRONG_ON": (0, 1, True), "SCALP_H1STRONG_MIN": (0, 3, True), "SCALP_H1STRONG_SLOPE": (0, 5, False), "SCALP_H1STRONG_CLOUD": (0, 50, False), "SCALP_H1STRONG_CHIKOU": (0, 50, False), "SCALP_H1STRONG_ROOM": (0, 20, False), "SCALP_SL_CAP_PCT": (0, 3, False), "SCALP_TP_RR": (0, 6, False), "ZONEORD_BTC_ON": (0, 1, True), "ZONEORD_TREND_ON": (0, 1, True), "ZONEORD_TREND_NO_PEAKLOCK": (0, 1, True), "ZONEORD_TREND_SL_PCT": (0.5, 6, False), "ZONEORD_TREND_TP_PCT": (1, 20, False), "ZONEORD_TREND_LOCK_ARM": (0.2, 6, False), "ZONEORD_TREND_LOCK_FRAC": (0.2, 0.95, False), "ZONEORD_TREND_LOCK2_ARM": (0, 20, False), "ZONEORD_TREND_LOCK2_FRAC": (0.1, 0.95, False), "ZONEORD_TREND_HOLD_H": (1, 72, False), "ZONEORD_HES_ON": (0, 1, True), "ZONEORD_HES_MIN": (0, 240, False), "ZONEORD_HES_PEAK_PCT": (0, 2, False), "ZONEORD_HES_DROP_PCT": (0, 3, False), "SCALP_M5_COUNTER_BLOCK": (0, 1, True), "SCALP_MOVE1M_ON": (0, 1, True), "SCALP_BASKET_CHASE_ON": (0, 1, True), "SCALP_BASKET_CHASE_PCT": (0, 3, False), "SCALP_CHASE_TREND_EXEMPT_ON": (0, 1, True), "SCALP_CHASE_TREND_ER": (0, 1, False), "SCALP_H4_VETO_ON": (0, 1, True), "SCALP_NOPROG_ON": (0, 1, True), "SCALP_BASE_MIN_TOUCHES": (1, 6, True), "SCALP_BASE_BARS": (3, 15, True), "SCALP_BASE_RANGE_ATR": (0.2, 3, False), "SCALP_BASE_PRESS_ATR": (0.1, 2, False), "SCALP_BASE_MARGIN_ATR": (0, 1, False), "SCALP_BASE_VOL_MULT": (0, 5, False), "SCALP_BASE_MAX_EXT_ATR": (0.1, 3, False), "SCALP_BASE_SL_PAD_ATR": (0, 1, False), "SCALP_BASE_SL_MIN_PCT": (0.1, 2, False), "SCALP_BASE_SL_MAX_PCT": (0.3, 3, False), "SCALP_BASE_KILL_N": (0, 100, True), "SCALP_BASE_KILL_USD": (0, 100, False), "SCALP_BASE_KILL_HOURS": (0, 72, False), "SCALP_CTX_ON": (0, 1, True), "SCALP_CTX_MODE": (1, 2, True), "SCALP_CONF_ZONE_MAX_ATR": (0.3, 10, False), "SCALP_CONF_SL_ATR": (0, 5, False), "SCALP_SL_ATR_FLOOR_ON": (0, 1, True), "SCALP_SL_ATR_FLOOR": (0, 5, False), "SCALP_SL_FLOOR_MAX_PCT": (0.3, 5, False), "SCALP_SL_FLOOR_RR": (0.5, 5, False), "SCALP_CONF_ON": (0, 1, True), "SCALP_CONF_SHADOW_ON": (0, 1, True), "SCALP_CONF_MIN": (1, 3, True), "SCALP_CONF_MIN_TOUCHES": (1, 6, True), "SCALP_CONF_RSI": (10, 50, False), "SCALP_CONF_RR": (0.5, 5, False), "SCALP_CONF_MIN_RR": (0.1, 5, False), "SCALP_CONF_SL_MIN_PCT": (0.1, 3, False), "SCALP_CONF_SL_MAX_PCT": (0.2, 5, False), "SCALP_CONF_FEE_PCT": (0, 1, False), "SCALP_CONF_H1_STRICT": (0, 1, True), "SCALP_CONF_PAD_ATR": (0, 2, False), "SCALP_CONF_TOL_ATR": (0.1, 3, False), "SCALP_CONF_HOLD_BARS": (2, 288, True), "SCALP_FIXED_ON": (0, 1, True), "SCALP_FIXED_MARGIN_USD": (1, 1000, False), "SCALP_COMPOUND_FROM_USD": (0, 100000, False), "SCALP_FIXED_COMPOUND_PCT": (0, 50, False), "SCALP_SUS_ENTRY_END_ON": (0, 1, True), "SCALP_SUS_ENTRY_END_FRAC": (0, 1.5, False), "SCALP_NOPROG_SMART_ON": (0, 1, True), "SCALP_NOPROG_REV_MIN": (1, 30, True), "SCALP_NOPROG_MAX_MIN": (0, 240, False), "SCALP_NOPROG_FLOW_PCT": (50, 90, False), "SCALP_NOPROG_MIN": (0, 240, False), "SCALP_NOPROG_PEAK_PCT": (0, 2, False), "SCALP_PEAK_LOCK_ARM_PCT": (0, 10, False), "SCALP_PEAK_LOCK_FRACTION": (0, 1, False), "SCALP_BTC_SCALE1M_ON": (0, 1, True), "SCALP_DISP_BLOCK_ON": (0, 1, True), "SCALP_DISP_REB_H1_ON": (0, 1, True), "SCALP_BE_ARM_CONT_PCT": (0, 3, False), "SCALP_BE_ARM_REB_PCT": (0, 3, False), "SCALP_BE_ARM_CASS_PCT": (0, 3, False), "SCALP_CALM_ON": (0, 1, True), "SCALP_CALM_AMP5_PCT": (0, 2, False), "SCALP_CALM_ACC": (1, 10, False), "SCALP_CALM_DIR_PCT": (0, 2, False), "SCALP_CALM_EFF": (0, 1, False), "SCALP_MIN_ROOM_PCT": (0, 10, False), "SCALP_BREAK_VOL_MULT": (1, 10, False),
    "SCALP_MAX_CHASE_PCT": (0.05, 3, False), "SCALP_MAX_OPEN": (0, 100, True), "SCALP_MAX_PER_DAY": (0, 500, True),
    "SCALP_DAILY_LOSS_USD": (0, 10000, False), "SCALP_PAUSE_AFTER_LOSSES": (0, 20, True), "SCALP_PAUSE_MIN": (1, 1440, True),
    "SCALP_COOLDOWN_MIN": (0, 1440, True), "SCALP_ZONE_COOLDOWN_MIN": (0, 1440, True), "SCALP_SHORT_BTC_BLOCK": (0, 1, True), "SCALP_SHORT_BTC_MAX_PCT": (-2, 3, False), "SCALP_RUN_ENABLED": (0, 1, True), "SCALP_CORR_WINDOW_MIN": (30, 275, True), "SCALP_CORR_HIGH": (0.1, 0.95, False), "SCALP_BREADTH_MIN": (50, 95, True),
    "SCALP_CORR_DIR_ON": (0, 1, True), "SCALP_CORR_RELSTR_ON": (0, 1, True), "SCALP_CLUSTER_MAX": (0, 20, True), "SCALP_CLUSTER_WINDOW_MIN": (5, 240, True), "SCALP_CLUSTER_RETRACE_PCT": (0, 3, False),
    "SCALP_DAY_OFFSET_H": (-12, 14, True), "SCALP_COMPOUND_ON": (0, 1, True), "SCALP_SLOTS": (0, 20, True), "SCALP_BETA_SIZE_ON": (0, 1, True), "SCALP_BETA_REF": (0.3, 3, False), "SCALP_BETA_MIN_FACTOR": (0.1, 1, False), "SCALP_BETA_CAP_PCT": (0, 1000, False), "SCALP_DEFENSE_LOSSES": (0, 20, True), "SCALP_DEFENSE_MIN": (5, 720, True), "SCALP_DEFENSE_SOFT": (0, 1, True), "SCALP_ASC_ON": (0, 1, True), "SCALP_ASC_ER_MAX": (0.05, 0.9, False), "SCALP_SLOPE_FILTER_ON": (0, 1, True), "SCALP_SLOPE_BARS": (6, 60, True), "SCALP_SLOPE_MIN_R2": (0, 1, False), "SCALP_ASC_ENTRY_ON": (0, 1, True), "SCALP_ASC_NEAR_LINE_PCT": (0, 3, False), "SCALP_BREAKOUT_ON": (0, 1, True), "SCALP_CONT_ON": (0, 1, True), "SCALP_CONT_SL_PCT": (0.05, 3, False), "SCALP_CONT_TP_PCT": (0.1, 5, False), "SCALP_CONT_MARGIN_PCT": (2, 100, False), "SCALP_CONT_MAX_OPEN": (0, 20, True), "SCALP_CONT_FANOUT_ON": (0, 1, True), "SCALP_CONT_BREADTH_MIN": (0, 100, False), "SCALP_CONT_PEER_CORR": (-1, 1, False), "SCALP_CONT_BARS": (6, 24, True), "SCALP_CONT_PB_MIN_ATR": (0, 5, False), "SCALP_CONT_PB_MAX_ATR": (0.3, 10, False), "SCALP_CONT_MIN_MOVE_PCT": (0, 10, False), "SCALP_CONT_MIN_R2": (0, 1, False), "SCALP_CONT_MAX_EXT_ATR": (0.5, 10, False), "SCALP_CONT_RSI_MAX": (55, 95, False), "SCALP_CONT_MOMENTUM_ON": (0, 1, True), "SCALP_CONT_FLOW_MIN": (0, 0.9, False), "SCALP_CONT_MIN_ROOM_PCT": (0, 5, False), "SCALP_CONT_VOL_MULT": (0, 5, False), "SCALP_CONT_MAX_HOLD_MIN": (5, 600, False), "SCALP_CONT_EARLY_ON": (0, 1, True), "SCALP_CONT_SHORT_ON": (0, 1, True), "SCALP_CONT_SL_ATR_ON": (0, 1, True), "SCALP_CONT_LEADER_BREADTH_ON": (0, 1, True), "SCALP_CONT_SHADOW_ON": (0, 1, True), "SCALP_LAB_ON": (0, 1, True), "SCALP_LIQ_JOURNAL_ON": (0, 1, True), "SCALP_HOLD_RUN_ON": (0, 1, True), "SCALP_SUS_ON": (0, 1, True), "SCALP_CONT_H1_BLOCK": (0, 1, True), "SCALP_SUS_MIN": (10, 120, True), "SCALP_SUS_MIN_MOVE_PCT": (0.05, 5, False), "SCALP_SUS_MIN_MOVE_ATR": (0.5, 10, False), "SCALP_SUS_MIN_ER": (0.2, 1, False), "SCALP_SUS_MAX_PB_ATR": (0.2, 5, False), "SCALP_SUS_MAX_EXT_ATR": (1, 15, False), "SCALP_SUS_RSI_MAX": (60, 99, False), "SCALP_SUS_SL_ATR": (0.5, 5, False), "SCALP_SUS_SL_MIN": (0.1, 2, False), "SCALP_SUS_SL_MAX": (0.2, 3, False), "SCALP_SUS_SL_NOISE_K": (0.5, 4, False), "SCALP_SUS_RR": (1, 6, False), "SCALP_SUS_END_PB_ATR": (0.3, 5, False), "SCALP_SUS_END_TRAIL_PCT": (0.05, 2, False), "SCALP_SUS_END_HOLD_MIN": (1, 240, True), "SCALP_LADDER_ON": (0, 1, True), "SCALP_LADDER_TP1": (0.1, 5, False), "SCALP_LADDER_TP2": (0.1, 5, False), "SCALP_LADDER_TP3": (0.1, 10, False), "SCALP_LADDER_PROG_PCT": (0, 0.5, False), "SCALP_CONT_SL_ATR": (0.5, 5, False), "SCALP_CONT_SL_MAX_PCT": (0.2, 5, False), "SCALP_CONT_TP_RR": (1, 6, False), "SCALP_CONT_TREND_BARS": (18, 72, True), "SCALP_CONT_MIN_R2_5M": (0, 1, False), "SCALP_NOSIG_ON": (0, 1, True), "SCALP_MACRO_ON": (0, 1, True), "SCALP_MACRO_BEFORE_MIN": (0, 120, True), "SCALP_MACRO_AFTER_MIN": (0, 240, True), "SCALP_NOSIG_MIN": (5, 720, True), "SCALP_NOSIG_MOVE_PCT": (0, 10, False), "SCALP_OSC_ON": (0, 1, True), "SCALP_OSC_ER_MAX": (0.02, 0.5, False), "SCALP_OSC_BOX_BARS": (6, 24, True), "SCALP_OSC_MIN_AMP_PCT": (0.2, 3, False), "SCALP_OSC_MAX_AMP_PCT": (0.5, 10, False), "SCALP_OSC_EDGE_PCT": (10, 50, False), "SCALP_OSC_EDGE_MIN_PCT": (0, 40, False), "SCALP_OSC_SL_OVERSHOOT_AMP_PCT": (0, 100, False), "SCALP_OSC_TP_SHARE_PCT": (20, 100, False), "SCALP_OSC_MIN_TP_PCT": (0.15, 2, False), "SCALP_OSC_MAX_TP_PCT": (0.3, 5, False), "SCALP_OSC_SL_MAX_PCT": (0.3, 3, False), "SCALP_OSC_RUN_TRAIL_PCT": (0.05, 2, False), "SCALP_OSC_MAX_HOLD_MIN": (5, 240, False), "SCALP_ASSET_BLOCK_ON": (0, 1, True), "SCALP_ASSET_BLOCK_MIN_TRADES": (5, 100, True), "SCALP_ASSET_BLOCK_WINRATE": (10, 80, False), "SCALP_ASSET_BLOCK_HOURS": (0, 720, False), "SCALP_ASC_CLOSE_STOP_ASC_ONLY": (0, 1, True), "SCALP_SHORT_BTC_SOFT_MAX_PCT": (0, 3, False), "SCALP_SHORT_BTC_SOFT_SIZE_PCT": (10, 100, False), "SCALP_SHORT_BTC_SOFT_FLOW": (0, 100, False), "SCALP_ASC_SL_ON": (0, 1, True), "SCALP_ASC_SL_ATR": (0.5, 5, False), "SCALP_ASC_SL_MAX_PCT": (0.3, 5, False), "SCALP_ASC_CLOSE_STOP_ON": (0, 1, True), "SCALP_ASC_HARD_MULT": (1, 5, False), "SCALP_GOAL_INCLUDE_MANUAL": (0, 1, True), "SCALP_DEFENSE_COUNTER": (0, 1, True), "SCALP_DEFENSE_COUNTER_SIZE_PCT": (10, 100, False), "SCALP_DEFENSE_SIZE_PCT": (10, 100, False), "SCALP_DEFENSE_ROOM_X": (0, 10, False), "SCALP_DEFENSE_SL_ATR": (0, 10, False), "SCALP_DEFENSE_DAY_PCT": (0, 50, False), "SCALP_SLOTS_USE_PCT": (5, 100, False), "SCALP_CAPITAL_USD": (10, 100000, False), "SCALP_COMPOUND_PCT": (10, 300, False), "SCALP_CAPITAL_FROM_HL": (0, 1, True), "SCALP_CAPITAL_CAP_USD": (0, 1000000, False),
    "SCALP_GOAL_PCT": (0, 50, False), "SCALP_GOAL_STOP_ALL": (0, 1, True), "SCALP_SAFE_WINDOW": (5, 100, True), "SCALP_SAFE_MIN_TRADES": (3, 100, True),
    "SCALP_SAFE_MIN_WINRATE": (30, 100, False), "SCALP_SAFE_REBOND_ONLY": (0, 1, True), "SCALP_SAFE_MAX_SCORE": (0, 100, False), "SCALP_SAFE_MIN_TOUCHES": (0, 10, True), "SCALP_SAFE_MIN_ROOM_PCT": (0, 10, False),
    "SCALP_CORR_SIZE_PCT": (10, 100, True), "SCALP_PEER_MIN": (0, 5, True), "SCALP_PEER_WINDOW_MIN": (5, 120, True), "SCALP_CORR_BASKET_EXIT_ON": (0, 1, True),
    "SCALP_BASKET_EXIT_PCT": (50, 100, True), "SCALP_RUN_TRAIL_PCT": (0.05, 5, False), "SCALP_TTP_ON": (0, 1, True), "SCALP_TTP_ARM_PCT": (0, 5, False), "SCALP_TTP_TRAIL_PCT": (0.05, 5, False), "SCALP_BE_ENABLED": (0, 1, True), "SCALP_FLOW_ALL_ON": (0, 1, True), "SCALP_FLOW_ALL_MIN": (0.5, 0.9, False), "SCALP_FLOW_ALL_MIN_TRADES": (5, 500, True), "SCALP_RETEST_ON": (0, 1, True), "SCALP_RETEST_BARS": (1, 24, True), "SCALP_RETEST_TOL_ATR": (0.05, 2, False), "SCALP_RETEST_BOUNCE_ATR": (0.05, 2, False), "SCALP_PEER_CORR_ONLY": (0, 1, True), "SCALP_BE_ARM_PCT": (0.1, 5, False), "SCALP_BE_LOCK_PCT": (0, 1, False), "SCALP_COUNTER_ENABLED": (0, 1, True), "SCALP_COUNTER_MIN_SCORE": (0, 100, False),
    "SCALP_COUNTER_FLOW_MIN": (0.5, 0.95, False), "SCALP_COUNTER_MIN_TRADES": (5, 1000, True), "SCALP_MAX_HOLD_MIN": (0, 1440, True),
}


class ScalpConfigBody(BaseModel):
    enabled: Optional[bool] = None
    mode: Optional[str] = None            # "paper" / "live"
    confirm_live: bool = False
    hours_utc: Optional[str] = None
    values: Optional[dict] = None
    reset_capital: bool = False           # v4.460 : le capital compose repart du capital de depart, a partir de maintenant


@app.get("/api/scalp/liq_events")
def scalp_liq_events(email: str = Depends(require_user)):
    """v4.583 : journal des ruptures de liquidite M5 (observation seule)."""
    return {"events": bot.manual.scalp.liq_events(), "summary": bot.manual.scalp.liq_summary()}


_CANDLE_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


_ICHI_TFS = (("15m", "m15", 120), ("1h", "h1", 230), ("4h", "h4", 230), ("1d", "d1", 120))


@app.get("/api/ichimoku/etat")
def ichimoku_etat(tickers: str = "", email: str = Depends(require_user)):
    """v4.632 : ICHIMOKU PAR ACTIF (LECTURE SEULE, aucun ordre, aucune regle). Pour chaque actif (PAXG toujours inclus) et chaque unite M15 / H1 / H4 / D1 :
    construit l Ichimoku 9 / 26 / 52 sur les bougies CLOTUREES Hyperliquid (aucune donnee future) : nuage actuel et projete, Tenkan-Kijun, Kijun, Chikou,
    et la lecture synthetique (haussier / baissier / dans_nuage / mixte). tickers : liste separee par des virgules (30 au plus) ; vide = PAXG, BTC, puis les actifs suivis."""
    import time as _t
    import mtf_analysis as _mtf
    if bot.info is None:
        raise HTTPException(status_code=503, detail="Connexion Hyperliquid indisponible")
    req = [x.strip() for x in (tickers or "").split(",") if x.strip()]
    if not req:
        req = ["PAXG", "BTC"] + sorted({be.ticker_from_slot_key(x) for x in bot.cfg.get("SYMBOLS", [])})
    tk, seen = [], set()
    for x in req:
        x = x if ":" in x else x.upper()
        if x not in seen:
            seen.add(x)
            tk.append(x)
    if "PAXG" not in seen:
        tk.insert(0, "PAXG")
    tk = tk[:30]
    now_ms = int(_t.time() * 1000)
    out, errors = [], {}
    for t in tk:
        row = {"actif": t, "prix": (getattr(bot, "all_mids", None) or {}).get(t)}
        px = None
        try:
            px = float(row["prix"]) if row["prix"] else None
        except Exception:
            px = None
        n_ok = 0
        for tf, key, cnt in _ICHI_TFS:
            try:
                step = _CANDLE_MS[tf]
                end = (now_ms // step) * step                       # derniere bougie CLOTUREE seulement
                raw = bot.info.post("/info", {"type": "candleSnapshot", "req": {"coin": t, "interval": tf, "startTime": int(end - (cnt + 2) * step), "endTime": now_ms}})
                cs = [{"o": float(c["o"]), "h": float(c["h"]), "l": float(c["l"]), "c": float(c["c"])} for c in (raw or []) if int(c["t"]) < end][-cnt:]
                f = _mtf.ichimoku_features(cs, px)
                if f:
                    f["lecture"] = (_mtf.ichimoku_lecture(f) or {}).get("lecture")
                    row[key] = f
                    n_ok += 1
                _t.sleep(0.08)
            except Exception as e:
                errors.setdefault(t, f"{tf}: {type(e).__name__}")
        if n_ok == 0:
            errors.setdefault(t, "aucune bougie")
        lec = [(row.get(k) or {}).get("lecture") for _, k, _ in _ICHI_TFS]
        row["haussier_n"] = sum(1 for x in lec if x == "haussier")
        row["baissier_n"] = sum(1 for x in lec if x == "baissier")
        out.append(row)
    return {"ts": now_ms, "tfs": [k for _, k, _ in _ICHI_TFS], "assets": out, "errors": errors, "version": be.BOT_VERSION}


# ───────────────────── v4.651 — FICHE ACTIF (LECTURE SEULE) ─────────────────────
_FICHE_TFS = (("15m", "m15", 220, "M15"), ("1h", "h1", 260, "H1"), ("4h", "h4", 260, "H4"), ("1d", "d1", 120, "Daily"))   # v4.652 : rien au-dela du Daily, et 120 jours maximum d historique
_FICHE_CACHE = {}
_FICHE_CANDLES = {}                       # v4.653 : bougies deja recuperees (ticker, cadre) -> (heure, bougies) : un nouvel appel ne redemande que les cadres manquants / perimes
_FICHE_CANDLES_TTL = {"m15": 75, "h1": 240, "h4": 900, "d1": 3600}


def _fiche_rsi(cs, n=14):
    cl = [c["c"] for c in cs]
    if len(cl) < n + 2:
        return None
    g = l = 0.0
    for i in range(1, n + 1):
        d = cl[i] - cl[i - 1]
        g += max(d, 0)
        l += max(-d, 0)
    g, l = g / n, l / n
    for i in range(n + 1, len(cl)):
        d = cl[i] - cl[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
    return round(100 - 100 / (1 + g / l), 1) if l > 0 else 100.0


# v4.654 : PROFIL PAR ACTIF de la fiche. Valeurs par defaut pour tous les actifs ; une surcharge par actif n est ajoutee QUE lorsqu une fiche reelle en montre le besoin,
# avec sa raison dans _FICHE_HISTORIQUE (et une verification dans le banc de controle). Aucune valeur inventee.
_FICHE_PROFIL_DEFAUT = {
    "m15_atr_min_pct": 0.05,      # ATR M15 (en % du prix) sous lequel le M15 est « neutre » (bruit)
    "zone_max_width_atr": 2.0,    # largeur maximale d une zone support / resistance, en ATR
    "nuage_demi_pct": 0.3,        # prix a moins de ce % du bord du nuage : demi-poids
    "rsi_haut": 70.0, "rsi_bas": 30.0,      # RSI etire (achat tardif / vente tardive)
    "place_min_atr": 1.0,         # place (en ATR H1) en dessous de laquelle « peu de place »
    "invalid_min_atr": 1.0,       # distance minimale (en ATR H1) entre le prix et l'« Idée fausse » (evite un niveau colle au prix en range)
}
_FICHE_PROFILS = {
    # Aucune surcharge a ce jour : les valeurs par defaut ont suffi pour BTC, PAXG (M15 neutre sous 0,05 % d ATR) et SOL.
    # Format : "SOL": {"rsi_haut": 75.0}  (n ajouter qu avec la raison dans _FICHE_HISTORIQUE)
}


def _fiche_profil(ticker):
    t = str(ticker or "").upper().split(":")[-1]
    p = dict(_FICHE_PROFIL_DEFAUT)
    sp = _FICHE_PROFILS.get(t) or {}
    p.update(sp)
    p["_specifique"] = sorted(k for k, v in sp.items() if v != _FICHE_PROFIL_DEFAUT.get(k)) if sp else []
    p["_actif"] = t
    return p


# v4.654 : HISTORIQUE des corrections de la fiche, par actif (l actif dont la fiche a revele le defaut ; « tous » = regle generale).
_FICHE_HISTORIQUE = [
    {"date": "27/12 22:24", "actif": "PAXG", "version": "4.675", "probleme": "Stop (« Idée fausse ») de la fiche PAXG short à 3595,14 alors que l'entrée était à 3591,8–3595,0 : soit 0,14 % au-dessus de l'entrée (environ 0,4 ATR). La distance minimale de 1 ATR était mesurée depuis le PRIX ACTUEL, pas depuis le bord d'entrée ; en plus, la fiche n'indiquait aucun objectif ni rapport gain / risque.",
     "correction": "La distance minimale (1 ATR H1) est maintenant mesurée depuis le bord d'entrée (côté stop), ou depuis le prix si celui-ci est plus loin. Nouvelle ligne « Objectif » par sens : bord proche de la zone opposée la plus proche au-delà de l'entrée (H1, H4 ou Daily, 2 contacts minimum) et rapport gain / risque ; affichage et CSV seulement. Couleurs, scores et raisons inchangés (vérifié sur 60 lectures de fiches reçues)."},
    {"date": "28/12 19:34", "actif": "BTC", "version": "4.674", "probleme": "Fiche BTC de 19:33 « pas claire par rapport au marché » : tendance structure neutre sur les 4 cadres, couleurs orange des deux côtés, alors que le graphique H1 montrait un rebond de +2,5 % depuis 47 700 ; rien ne reliait le fond (Daily / H4), le court terme (H1 / M15) et le niveau à attendre.",
     "correction": "Ajout d'un RÉSUMÉ EN 3 LIGNES (fond, court terme, à attendre) construit par règles fixes à partir des tendances, du nuage et de la zone H1 de la fiche ; AFFICHÉ et exporté en CSV (lignes resume_fond, resume_court_terme, resume_a_attendre) seulement. Aucune couleur, aucun score ni aucune entrée modifié ; le bot n'en tient aucun compte."},
    {"date": "24/12 19:44", "actif": "PAXG", "version": "4.671", "probleme": "Fiche PAXG de 19:28 jugée en décalage avec le graphique H1 : H1 « neutre / segment baissier » alors que le mouvement venait de se terminer (rebond 3 555 → 3 640 puis repli puis plat), H4 « baissière » malgré un segment haussier. La lecture longue (150 bougies, pivots à 2 ATR) est lente pour un scalp, qui doit anticiper avec les bougies récentes.",
     "correction": "Ajout d'une LECTURE COURTE par cadre (Daily 40, H4 48, H1 48, M15 64 bougies ; pivots à 1 ATR ; cassure de structure ; repli profond ≥ 50 % lu neutre), AFFICHÉE et ENREGISTRÉE seulement (fiche : ligne « lecture courte » et colonnes CSV ; trades : colonne fiche_tendances_courtes) ; la conclusion de la fiche et le bot ne la lisent pas. Mesure hors ligne (60 j H1, 12 actifs, paramètres fixés d'avance) : la lecture courte prédit moins bien que la longue (+6 h : −0,09 % contre +0,07 % dans le sens lu) ; elle ne sera utilisée qu'après comparaison sur ≥ 40 scalps réels."},
    {"date": "23/12 00:17", "actif": "BTC", "version": "4.669", "probleme": "H1 et M15 lus « haussière » alors que le graphique montrait un repli de −5 à −6 % depuis le sommet 49 593 (sommets et creux de plus en plus bas sur les dernières bougies). La structure confirmée (pivots à 2 ATR) n'a pas encore de creux confirmé après un sommet : le segment baissier en cours (colonne « segment en cours » = baissier) n'entrait pas dans la conclusion et bloquait le short (« H4 ET H1 contre le sens »).",
     "correction": "Repli profond (H1 et M15 seulement) : si le segment en cours va contre la structure confirmée et a déjà repris au moins 50 % du dernier segment confirmé (seuil fixé d'avance), la structure est lue « neutre » (ni favorable ni contraire) ; symétrique pour un rebond profond. Détail affiché et colonne CSV « repli_structure » (en dernier). Mesure sur 60 jours de bougies H1 (12 actifs, 15 300 barres) : 33-34 % des barres haussières ou baissières basculent ; dans le sens de la structure confirmée, les barres basculées font moins bien (baissière +6 h : −0,29 % contre +0,29 % ; haussière +12 h : −0,92 % contre −0,36 %), avec des seuils de 70 % presque aussi nets (25 % de bascule) et aucun effet à 100 % pour la haussière. Exploratoire : un seul régime baissier, actifs liés."},
    {"date": "22/12 17:38", "actif": "BTC", "version": "4.665", "probleme": "H1 et M15 lus « neutre » (verdict « Pas de tendance nette ») alors que le prix venait de casser le dernier sommet de +3 à 4 % (capture : 45 300 → 47 700), au-dessus des nuages, RSI 69 / 87 : la structure ne lit que les pivots CONFIRMÉS (recul de 2 ATR), donc le sommet franchi restait « plus bas ».",
     "correction": "Cassure de structure : si le segment en cours a dépassé le dernier sommet (creux) confirmé et que le prix reste à plus de 1 ATR au-delà, la structure neutre est lue haussière (baissière) ; une structure opposée devient neutre. Mention « cassure » dans la carte et colonne `cassure_structure` du CSV. Le ZigZag lu par le bot (hs / ls) est inchangé."},
    {"date": "22/12 11:50", "actif": "BTC", "version": "4.664", "probleme": "Long et Short portaient la même étiquette (« signaux partagés : penche défavorable ») alors que leurs scores différaient (−2 contre −1) : l'écart était invisible.",
     "correction": "Ligne « Léger avantage short (−1,0 contre −2,0) » quand les deux sens ont la même couleur (« Équilibré » si l'écart est < 1 point, « avantage net » à partir de 3 points). Affichage seul : aucune couleur ni score modifié ; ligne `avantage` dans le CSV."},
    {"date": "18/12 22:49", "actif": "BTC", "version": "4.652", "probleme": "Tendance EMA50 / EMA200 trop lente : Long « fortement déconseillé » juste après un rebond de +5,7 %, « aucun trade avant : Daily haussier » irréaliste.",
     "correction": "Tendance lue sur la structure du prix (sommets / creux ZigZag), fond EMA gardé à titre d'information ; Daily limité à 120 bougies, rien au-delà du Daily ; « Aucun trade avant » réécrit."},
    {"date": "19/12 03:08", "actif": "BTC", "version": "4.652", "probleme": "Support et résistance H1 = même zone (1 contact) avec le prix dedans ; entrée proposée dans les deux sens.",
     "correction": "Support = zone sous le prix, résistance = zone au-dessus ; prix dans une zone = « attendre une sortie de zone » ; bords de zone utilisés comme obstacle, cassure et invalidation."},
    {"date": "19/12 03:08", "actif": "BTC", "version": "4.652", "probleme": "Zone H1 de 17 contacts sur 4,6 % de large, inutilisable comme entrée.",
     "correction": "Zones limitées à 2 ATR de large ; zones à 1 contact écartées des entrées ; entrées triées de la plus proche à la plus lointaine."},
    {"date": "19/12 03:16", "actif": "BTC", "version": "4.652", "probleme": "« Idée fausse » placée sur le niveau d'entrée lui-même.", "correction": "Invalidation placée au-delà de la zone d'entrée."},
    {"date": "19/12 03:25", "actif": "PAXG", "version": "4.652", "probleme": "M15 « haussier » sur des bougies de 1,3 $ (ATR 0,035 %) : verdict « tendances contraires » dû à du bruit ; invalidation appuyée sur une zone à 1 contact.",
     "correction": "M15 neutre quand son ATR est sous le seuil du profil (0,05 %) ; invalidation : zones à 2 contacts minimum."},
    {"date": "19/12 03:33", "actif": "PAXG", "version": "4.652", "probleme": "Verdict « Pas de tendance nette » alors que H4 et H1 étaient baissiers.", "correction": "Verdict « Baisse sur H1 + H4 (autres cadres neutres) »."},
    {"date": "19/12 03:42", "actif": "SOL", "version": "4.652", "probleme": "H1 sans résistance : un mur H4 à 0,9 ATR n'était pas vu ; support H4 et H1 listés deux fois.",
     "correction": "« Peu de place » = obstacle le plus proche parmi H1, H4 et Daily ; un même niveau vu sur deux cadres n'apparaît qu'une fois."},
    {"date": "19/12 03:49", "actif": "SOL", "version": "4.653", "probleme": "Daily, H1 et M15 manquants (limite de débit probable) mais couleurs affichées sur le seul H4.",
     "correction": "3 essais par cadre, bougies gardées par cadre (M15 75 s, H1 4 min, H4 15 min, Daily 1 h), « données incomplètes » sans couleur, rien d'enregistré dans les trades."},
    {"date": "19/12 04:01", "actif": "BTC", "version": "4.653", "probleme": "« Idée fausse sous 46 780 » alors que l'entrée était 45 652–46 535.", "correction": "Invalidation au-delà de la zone d'entrée la plus lointaine."},
    {"date": "19/12 04:07", "actif": "SOL", "version": "4.653", "probleme": "« Idée fausse au-dessus de 69,088 » pour un short à 60,3 (15 % du prix).", "correction": "Invalidation au-delà de la zone d'entrée la plus proche, étendue aux zones qui la chevauchent."},
    {"date": "19/12 04:26", "actif": "BTC", "version": "4.654", "probleme": "Prix « dans une zone clé » alors que la zone n'avait qu'un contact (46 780–46 940) : entrées proposées sur ses bords et « 0,0 ATR de place ».",
     "correction": "Une zone à 1 contact n'est plus une zone clé du prix (ni dans la fiche, ni dans la conclusion) ; accord « 1 contact »."},
    {"date": "19/12 04:30", "actif": "BTC", "version": "4.654", "probleme": "Une zone H1 à 1 contact écartée des entrées servait encore à « peu de place » et au niveau de cassure (règle non uniforme).",
     "correction": "Un obstacle (support / résistance) doit avoir au moins 2 contacts, sur tous les cadres de temps, pour « peu de place », la cassure et l'invalidation. Effet mesuré sur les 14 fiches du banc : aucune couleur ni score modifié."},
    {"date": "19/12 20:46", "actif": "BTC", "version": "4.654", "probleme": "Marché en range : « Idée fausse » à 0,5 % du prix (0,8 ATR H1), niveau touché par le simple bruit.",
     "correction": "Distance minimale entre le prix et l'invalidation : 1 ATR H1 (réglage du profil `invalid_min_atr`). Aucune couleur ni score modifié."},
    {"date": "19/12 21:50", "actif": "PAXG", "version": "4.656", "probleme": "H1 en compression (ATR H1 0,051 %) : « Idée fausse » à 0,06 % du prix et « place » gonflée (5,9 ATR) : mesures en ATR H1 devenues trop petites.",
     "correction": "ATR de référence = max(ATR H1, moitié de l'ATR H4) pour la « place » et la distance minimale d'invalidation. Ne change que les fiches où l'H1 est calme (BTC en range, PAXG)."},
    {"date": "19/12 22:07", "actif": "PAXG", "version": "4.656", "probleme": "La fiche ne détectait pas que le marché Forex / Or était fermé (samedi soir) : ATR H1 0,05 %, 52 transactions en 10 min, structure et zones issues d'un carnet fin, présentés comme une lecture normale.",
     "correction": "Bandeau « Marché FERMÉ » dans la fiche et ligne `marche_ferme` dans le CSV (même règle que le bot : is_forex_open). Affichage seul : aucune couleur ni score modifié ; l'état est aussi enregistré à l'ouverture d'un trade pour mesurer ces trades à part."},
    {"date": "19/12 04:20", "actif": "tous", "version": "4.654", "probleme": "Chaque correction faisait apparaître un nouveau défaut sur un autre actif (testée sur la seule dernière fiche).",
     "correction": "Banc de contrôle rejouant toutes les fiches reçues, par actif (12 fiches BTC / PAXG / SOL) avant chaque correction ; profil par actif (valeurs par défaut + surcharges documentées) ; cet historique."},
]


_FICHE_REPLI_FRAC = 0.5      # v4.669 : part du dernier segment confirme deja reprise par le segment contraire en cours (H1 / M15)


_COURTE_FEN = {"Daily": 40, "H4": 48, "H1": 48, "M15": 64}      # v4.671 : fenetres de la LECTURE COURTE (nombre de bougies recentes), fixees d avance, non reglees sur les donnees
_COURTE_DEV = 1.0                                               # seuil de confirmation des pivots (ATR) : 1 au lieu de 2
_COURTE_REPLI = 0.5


def _fiche_lecture_courte(cs, price, label):
    """v4.671 — MESURE / AFFICHAGE SEULS (aucune decision n en depend, la conclusion de la fiche ne la lit pas). Lecture « courte » d un cadre : memes principes que la lecture longue
    (structure des pivots confirmes + cassure de structure + repli profond >= 50 % lu neutre) mais sur les bougies RECENTES seulement (_COURTE_FEN) et avec des pivots confirmes a 1 ATR :
    elle reagit plus vite aux mouvements du jour, au prix d un peu plus de bruit. Retourne {tendance, fenetre, structure, segment, amplitude_pct, depuis, raison}."""
    import mtf_analysis as _mtf
    W = _COURTE_FEN.get(label, 48)
    try:
        zz = _mtf.zigzag_features(cs[-W:], price, dev_atr=_COURTE_DEV)
    except Exception:
        zz = None
    if not zz:
        return {"tendance": "inconnue", "fenetre": W}
    hs, ls = zz.get("hs"), zz.get("ls")
    st = "haussiere" if (hs == "hh" and ls == "hl") else ("baissiere" if (hs == "lh" and ls == "ll") else "neutre")
    leg, amp, pv, bos = zz.get("leg"), abs(zz.get("leg_pct") or 0), zz.get("prev_pct"), zz.get("bos") or 0
    why = None
    if bos:
        t, why = ("haussiere" if bos == 1 else "baissiere"), "cassure"
    elif st in ("haussiere", "baissiere"):
        contre = (st == "haussiere" and leg == -1) or (st == "baissiere" and leg == 1)
        if contre and pv and pv > 0 and amp >= _COURTE_REPLI * pv:
            t, why = "neutre", "repli"
        else:
            t = st
    else:
        t = "neutre"
    return {"tendance": t, "fenetre": W, "structure": st, "segment": "haussier" if leg == 1 else "baissier", "amplitude_pct": zz.get("leg_pct"), "depuis": zz.get("pp"), "raison": why}


def _fiche_tf(cs, price, label, prof=None):
    """Lecture d un cadre de temps a partir de bougies CLOTUREES (aucune donnee future)."""
    import mtf_analysis as _mtf
    out = {"label": label, "bougies": len(cs)}
    if len(cs) < 30:
        out["erreur"] = "historique insuffisant"
        return out
    closes = [c["c"] for c in cs]
    tr, ef, es = _mtf.trend(cs, 50, 200)
    base = "EMA50 / EMA200"
    if tr == "inconnue":                       # actif recent : pas assez de bougies pour l EMA200
        tr, ef, es = _mtf.trend(cs, 20, 50)
        base = "EMA20 / EMA50"
    out["tendance_fond"] = tr                  # v4.652 : lecture lente (EMA), gardee a titre d information seulement
    out["tendance_base"] = base if tr != "inconnue" else None
    # v4.652 : la TENDANCE est lue sur la STRUCTURE du prix (sommets / creux confirmes), pas sur des moyennes lentes
    try:
        zz = _mtf.zigzag_features(cs[-150:], price)
    except Exception:
        zz = None
    st = "inconnue"
    if zz:
        hs, ls = zz.get("hs"), zz.get("ls")
        if hs == "hh" and ls == "hl":
            st = "haussiere"
        elif hs == "lh" and ls == "ll":
            st = "baissiere"
        else:
            st = "neutre"
        out["structure"] = {"sommets": {"hh": "plus hauts", "lh": "plus bas"}.get(hs), "creux": {"hl": "plus hauts", "ll": "plus bas"}.get(ls),
                            "segment": "haussier" if zz.get("leg") == 1 else "baissier", "dernier_pivot": zz.get("pp"), "dernier_pivot_type": "sommet" if zz.get("last") == "H" else "creux"}
    # v4.665 : cassure de structure en cours (fiche seulement) : structure neutre + sommet confirme depasse -> haussiere ; structure opposee + niveau depasse -> neutre (symetrique)
    bos = (zz or {}).get("bos") or 0
    if zz and bos and st in ("neutre", "haussiere", "baissiere"):
        st_av = st
        if bos == 1 and st != "haussiere":
            st = "haussiere" if st == "neutre" else "neutre"
        elif bos == -1 and st != "baissiere":
            st = "baissiere" if st == "neutre" else "neutre"
        if st != st_av:
            out["structure"]["cassure"] = {"sens": "haussière" if bos == 1 else "baissière", "niveau": zz.get("bos_niveau"), "avant": st_av}
    # v4.669 : REPLI / REBOND PROFOND EN COURS (H1 et M15 seulement, fiche seulement). La structure confirmee (pivots a 2 ATR) a du retard sur un repli profond : apres un sommet
    # confirme, le segment baissier peut deja avoir efface la moitie de la hausse sans qu aucun creux ne soit confirme. Si le segment en cours va CONTRE la structure confirmee et
    # a deja repris au moins _FICHE_REPLI_FRAC (50 %, seuil fixe d avance) du dernier segment confirme, la structure vaut « neutre » (ni favorable ni contraire) et le detail est
    # affiche. Daily et H4 ne sont pas touches, ni les autres modules (zone_orders, scalp_crypto, zigzag_obs : mtf_analysis est inchange).
    if zz and label in ("H1", "M15") and st in ("haussiere", "baissiere"):
        _leg, _lp, _pv = zz.get("leg"), abs(zz.get("leg_pct") or 0), zz.get("prev_pct")
        if _pv and _pv > 0 and ((st == "haussiere" and _leg == -1) or (st == "baissiere" and _leg == 1)) and _lp >= _FICHE_REPLI_FRAC * _pv:
            out["structure"]["repli"] = {"sens": "baissier" if _leg == -1 else "haussier", "avant": st, "depuis": zz.get("pp"), "amplitude_pct": zz.get("leg_pct"),
                                         "part_pct": round(_lp / _pv * 100)}
            st = "neutre"
    out["tendance"] = st if st != "inconnue" else tr
    try:
        out["lecture_courte"] = _fiche_lecture_courte(cs, price, label)      # v4.671 : affichage / mesure seulement
    except Exception:
        pass
    out["ema_rapide"], out["ema_lente"] = (round(ef, 6) if ef else None), (round(es, 6) if es else None)
    a = _mtf.atr(cs[-60:]) or 0
    out["atr_pct"] = round(a / price * 100, 3) if price and a else None
    out["rsi"] = _fiche_rsi(cs)
    prof = prof or _FICHE_PROFIL_DEFAUT
    if label == "M15" and out["atr_pct"] is not None and out["atr_pct"] < prof["m15_atr_min_pct"] and out["tendance"] != "inconnue":
        out["tendance"] = "neutre"          # v4.652 : ATR M15 < 0,05 % : bougies trop petites, la structure n est que du bruit
        out["bruit"] = True
    try:
        zones = _mtf.find_zones(cs, pivot=2, lookback=120, merge_atr=0.6, max_width_atr=prof["zone_max_width_atr"])   # v4.652 : zone limitee a 2 ATR de large (pas de « zone unique » de 17 contacts sur 4,6 %)
        sups = [z for z in zones if z["high"] <= price]
        ress = [z for z in zones if z["low"] >= price]
        sup = max(sups, key=lambda z: z["high"]) if sups else None
        res = min(ress, key=lambda z: z["low"]) if ress else None
        dedans = next((z for z in zones if z["low"] < price < z["high"] and z["touches"] >= 2), None)      # v4.654 : une zone a 1 contact n est pas une zone cle
        def zj(z, sens):
            if not z:
                return None
            edge = z["high"] if sens == "sup" else z["low"]
            return {"bas": round(z["low"], 6), "haut": round(z["high"], 6), "contacts": z["touches"], "dist_pct": round((edge / price - 1) * 100, 2)}
        out["support"], out["resistance"] = zj(sup, "sup"), zj(res, "res")
        out["dans_zone"] = bool(dedans)
        out["zone_prix"] = ({"bas": round(dedans["low"], 6), "haut": round(dedans["high"], 6), "contacts": dedans["touches"],
                             "dist_haut_pct": round((dedans["high"] / price - 1) * 100, 2), "dist_bas_pct": round((dedans["low"] / price - 1) * 100, 2)} if dedans else None)
    except Exception:
        out["support"] = out["resistance"] = None
    try:
        f = _mtf.ichimoku_features(cs, price)
        if f:
            pos = f.get("nuage_pos")
            out["nuage"] = {"position": {1: "au-dessus du nuage", 0: "DANS le nuage", -1: "sous le nuage"}.get(pos), "pos": pos, "dist_pct": f.get("nuage_dist_pct"),
                            "epaisseur_pct": f.get("nuage_epais_pct"), "couleur": {1: "haussier (vert)", -1: "baissier (rouge)"}.get(f.get("nuage_couleur")),
                            "futur": {1: "au-dessus du nuage futur", 0: "dans le nuage futur", -1: "sous le nuage futur"}.get(f.get("nuage_proj_pos")),
                            "futur_couleur": {1: "haussier", -1: "baissier"}.get(f.get("nuage_proj_couleur")),
                            "prix_vs_kijun_pct": f.get("p_kijun_pct"), "prix_vs_tenkan_pct": f.get("p_tenkan_pct"), "tenkan_vs_kijun_pct": f.get("tk_pct"),
                            "chikou_pct": f.get("chikou_pct"), "lecture": (_mtf.ichimoku_lecture(f) or {}).get("lecture")}
    except Exception:
        pass
    try:
        out["haut_bas"] = {"haut_20": round(max(c["h"] for c in cs[-20:]), 6), "bas_20": round(min(c["l"] for c in cs[-20:]), 6)}
    except Exception:
        pass
    return out


def _fiche_atr_eff(tfs):
    """v4.656 : ATR de reference pour « place » et distance d invalidation = max(ATR H1, moitie de l ATR H4).
    Quand l H1 se comprime (bougies minuscules), son ATR devient trop petit : un stop a 0,05 % serait balaye par le bruit."""
    a1 = (tfs.get("h1") or {}).get("atr_pct")
    a4 = (tfs.get("h4") or {}).get("atr_pct")
    if a1 and a4:
        return max(a1, a4 / 2)
    return a1


def _fiche_conclusion(tfs, side, prof=None, prix=None):
    """v4.652 : conclusion PAR SENS (long / short) a partir de l alignement des signaux. Regles FIXES et lisibles ; ce n est PAS une probabilite mesuree
    (aucun etalonnage sur des resultats reels n a ete fait) : « vert » = signaux alignes, rien de plus."""
    prof = prof or _FICHE_PROFIL_DEFAUT
    sg = 1 if side == "long" else -1
    nom = "long" if sg == 1 else "short"
    contre = "baissier" if sg == 1 else "haussier"
    pour = "haussier" if sg == 1 else "baissier"
    pts, raisons, veto, plafond = 0.0, [], [], []      # plafond : situations qui empechent le « vert » (au mieux orange)
    W = {"d1": ("Daily", 2.0), "h4": ("H4", 2.0), "h1": ("H1", 2.0), "m15": ("M15", 1.0)}
    contre_tf, pour_tf = [], []
    for k, (lab, w) in W.items():
        t = (tfs.get(k) or {}).get("tendance")
        v = 1 if t == "haussiere" else (-1 if t == "baissiere" else 0)
        if v == 0:
            continue
        if v == sg:
            pts += w
            pour_tf.append(lab)
        else:
            pts -= w
            contre_tf.append(lab)
    if contre_tf:
        raisons.append(f"{' + '.join(contre_tf)} {contre} : à contre-courant d'un {nom}")
    if pour_tf:
        raisons.append(f"{' + '.join(pour_tf)} {pour} : dans le sens du {nom}")
    if "Daily" in contre_tf and "H4" in contre_tf:
        veto.append("Daily ET H4 contre le sens")
    if "H4" in contre_tf and "H1" in contre_tf:
        veto.append("H4 ET H1 contre le sens")
    NW = {"d1": 1.0, "h4": 1.0, "h1": 1.0, "m15": 0.5}
    dans = []
    for k, w in NW.items():
        n = (tfs.get(k) or {}).get("nuage") or {}
        p = n.get("pos")
        if p is None:
            continue
        dd = abs(n.get("dist_pct") or 0)
        wn = w * (0.5 if 0 < dd < prof["nuage_demi_pct"] else 1.0)        # v4.652 : prix a moins de 0,3 % du bord du nuage = demi-poids (pas un oui / non)
        if p == 0:
            dans.append(W[k][0])
        elif p == sg:
            pts += wn
        else:
            pts -= wn
    if dans:
        raisons.append(f"Prix DANS le nuage ({', '.join(dans)}) : situation indécise")
    ok_n = [W[k][0] for k in ("d1", "h4", "h1") if ((tfs.get(k) or {}).get("nuage") or {}).get("pos") == sg]
    ko_n = [W[k][0] for k in ("d1", "h4", "h1") if ((tfs.get(k) or {}).get("nuage") or {}).get("pos") == -sg]
    if ok_n:
        raisons.append(f"Prix {'au-dessus du' if sg == 1 else 'sous le'} nuage ({', '.join(ok_n)}) : favorable")
    if ko_n:
        raisons.append(f"Prix {'sous le' if sg == 1 else 'au-dessus du'} nuage ({', '.join(ko_n)}) : défavorable")
    for k in ("h1", "h4"):
        n = (tfs.get(k) or {}).get("nuage") or {}
        tk = n.get("tenkan_vs_kijun_pct")
        if tk:
            pts += 0.5 if (tk > 0) == (sg == 1) else -0.5
    h1 = tfs.get("h1") or {}
    atr = _fiche_atr_eff(tfs)
    cand = []                      # v4.652 : obstacle le plus proche parmi H1 / H4 / Daily (H1 seul laissait passer un mur H4 a 0,9 ATR)
    for k in ("h1", "h4", "d1"):
        zk = (tfs.get(k) or {}).get("resistance" if sg == 1 else "support")
        if zk and zk["contacts"] >= 2:      # v4.654 : meme regle pour tous les cadres : un obstacle doit avoir au moins 2 contacts
            cand.append(dict(zk, tf=W[k][0]))
    opp = min(cand, key=lambda z: abs(z["dist_pct"])) if cand else None
    zpx = h1.get("zone_prix") if ((h1.get("zone_prix") or {}).get("contacts") or 0) >= 2 else None
    if zpx:                       # prix DANS une zone : son bord (haut pour un long, bas pour un short) est l obstacle le plus proche
        dz = zpx["dist_haut_pct"] if sg == 1 else zpx["dist_bas_pct"]
        if dz is not None and (sg == 1) == (dz >= 0) and (not opp or abs(dz) < abs(opp["dist_pct"])):
            opp = {"dist_pct": dz, "bord_zone": True}
    if opp and atr:
        room = abs(opp["dist_pct"]) / atr
        if room < prof["place_min_atr"]:
            plafond.append("peu de place")
            pts -= 1.5
            raisons.append(f"{('Haut de la zone H1' if sg == 1 else 'Bas de la zone H1') if opp.get('bord_zone') else (('Résistance ' if sg == 1 else 'Support ') + opp.get('tf', 'H1'))} très proche ({abs(opp['dist_pct'])} % = {room:.1f} ATR) : peu de place")
        elif room < 2:
            pts -= 0.5
            raisons.append(f"{'Résistance' if sg == 1 else 'Support'} {opp.get('tf', 'H1')} à {abs(opp['dist_pct'])} % ({room:.1f} ATR)")
        elif room >= 3:
            pts += 0.5
            raisons.append(f"De la place avant {'la résistance' if sg == 1 else 'le support'} {opp.get('tf', 'H1')} ({abs(opp['dist_pct'])} % = {room:.1f} ATR)")
    rsi = h1.get("rsi")
    if rsi is not None:
        if sg == 1 and rsi > prof["rsi_haut"]:
            plafond.append("RSI")
            pts -= 1.0
            raisons.append(f"RSI H1 {rsi} : suracheté, achat tardif")
        elif sg == -1 and rsi < prof["rsi_bas"]:
            plafond.append("RSI")
            pts -= 1.0
            raisons.append(f"RSI H1 {rsi} : survendu, vente tardive")
    for k in ("h4", "d1"):
        rk = (tfs.get(k) or {}).get("rsi")
        if rk is not None and ((sg == 1 and rk > prof["rsi_haut"]) or (sg == -1 and rk < prof["rsi_bas"])):
            plafond.append("RSI")
            pts -= 0.5
            raisons.append(f"RSI {W[k][0]} {rk} : {'suracheté' if sg == 1 else 'survendu'}, entrée tardive")
    zp = (tfs.get("h1") or {}).get("zone_prix")
    zp = zp if (zp or {}).get("contacts", 0) >= 2 else None
    if zp:
        plafond.append("zone")
        raisons.append(f"Prix DANS une zone clé H1 ({zp['bas']}–{zp['haut']}, {zp['contacts']} contact{'s' if zp['contacts'] > 1 else ''}) : attendre une sortie de zone")
    n_h1, n_h4 = (tfs.get("h1") or {}).get("nuage") or {}, (tfs.get("h4") or {}).get("nuage") or {}
    if n_h1.get("pos") == 0 and n_h4.get("pos") == 0:
        veto.append("prix dans le nuage H1 ET H4")
    if veto:
        raisons.insert(0, "Blocage : " + " ; ".join(veto))
    if pts <= -3.0 or any(v.startswith("Daily ET H4") or v.startswith("H4 ET H1") for v in veto):
        col, lib = "rouge", f"FORTEMENT DÉCONSEILLÉ : à contre-courant des signaux ({nom})"
    elif pts >= 7.5 and not veto and not plafond:
        col, lib = "vert", f"FAVORABLE : signaux alignés ({nom})"
    else:
        # v4.655 : « risqué » ne voulait rien dire (tout trade est risque) et « 50/50 » annoncait une probabilite jamais mesuree : on decrit l etat des signaux
        _nuance = "penche défavorable" if pts < 2 else ("penche favorable" if pts >= 5 else "sans avantage net")
        col, lib = "orange", f"SIGNAUX PARTAGÉS : {_nuance} ({nom})"
    meta = {}
    entrees, avant = _fiche_entrees(tfs, sg, col, contre_tf, plafond, prof, prix, meta)
    return {"couleur": col, "libelle": lib, "score": round(pts, 1), "max": 12.5, "raisons": raisons[:6], "entrees": entrees, "aucun_trade_avant": avant,
            "objectif": _fiche_objectif(tfs, sg, meta.get("entree"), meta.get("inval"))}      # v4.675 : affichage seul


def _fiche_entrees(tfs, sg, col, contre_tf, plafond, prof=None, prix=None, meta=None):
    """v4.652 : points d entree possibles (« Entrée à ») et situation attendue (« Aucun trade avant »). Niveaux = zones support / resistance
    des cadres de temps (aucune donnee future). Indication de lecture, pas une consigne."""
    nom = "long" if sg == 1 else "short"
    ent, avant = [], []
    seen, seen_r, entry_zs = set(), [], []
    _ref = None      # v4.675 : niveau d'entree (cote stop) a partir duquel on mesure la distance minimale de l'« Idée fausse »
    def zone(k):
        return (tfs.get(k) or {}).get("support" if sg == 1 else "resistance")
    def zopp(k):
        zz_ = (tfs.get(k) or {}).get("resistance" if sg == 1 else "support")
        return zz_ if zz_ and zz_["contacts"] >= 2 else None
    lab = {"m15": "M15", "h1": "H1", "h4": "H4", "d1": "Daily"}
    # 1) entree sur retest : bord de la zone ccote prix (haut du support pour un long, bas de la resistance pour un short)
    zp = (tfs.get("h1") or {}).get("zone_prix")
    zp = zp if (zp or {}).get("contacts", 0) >= 2 else None
    if zp:
        bord = zp["bas"] if sg == 1 else zp["haut"]
        _ref = bord
        ent.append(f"Entrée à {bord} : {'bas' if sg == 1 else 'haut'} de la zone H1 où se trouve le prix ({zp['bas']}–{zp['haut']}, {zp['contacts']} contact{'s' if zp['contacts'] > 1 else ''}), sur rebond / rejet confirmé")
    zl = sorted([(abs((zone(k) or {}).get("dist_pct", 1e9)), k) for k in ("h1", "h4", "m15", "d1") if zone(k) and zone(k)["contacts"] >= 2])
    for _, k in zl:
        z = zone(k)
        key = (z["bas"], z["haut"])
        if key in seen:
            continue
        dup = None
        for (b0, h0, i0) in list(seen_r):
            ov = min(h0, z["haut"]) - max(b0, z["bas"])
            if ov > 0.5 * min(h0 - b0, z["haut"] - z["bas"]):
                dup = i0
                break
        if dup is not None:                 # meme niveau vu sur deux cadres de temps : une seule ligne, les deux cadres cites
            ent[dup] = ent[dup].replace(" : " + ("support " if sg == 1 else "résistance "), " : " + ("support " if sg == 1 else "résistance "), 1).replace(" (", f" + {lab[k]} (", 1) if f"+ {lab[k]}" not in ent[dup] else ent[dup]
            continue
        seen.add(key)
        entry_zs.append(z)
        seen_r.append((z["bas"], z["haut"], len(ent)))
        ent.append(f"Entrée à {z['bas']}–{z['haut']} : {'support' if sg == 1 else 'résistance'} {lab[k]} ({z['contacts']} contact{'s' if z['contacts'] > 1 else ''}, {z['dist_pct']} % du prix), sur rebond / rejet confirmé")
        if len(ent) >= 3:
            break
    # 2) entree sur cassure : sortie de la zone adverse H1
    zo = zopp("h1") or zopp("h4")
    kk = "H1" if zopp("h1") else "H4"
    if zp:                                  # prix dans une zone : la cassure est celle du bord de la zone
        niv = zp["haut"] if sg == 1 else zp["bas"]
        ent.append(f"Entrée sur cassure : clôture H1 {'au-dessus de' if sg == 1 else 'sous'} {niv} ({'haut' if sg == 1 else 'bas'} de la zone H1)")
    elif zo:
        niv = zo["haut"] if sg == 1 else zo["bas"]
        ent.append(f"Entrée sur cassure : clôture {kk} {'au-dessus de' if sg == 1 else 'sous'} {niv} ({'résistance' if sg == 1 else 'support'} {kk})")
    # invalidation : sous le support H1 (long) / au-dessus de la resistance H1 (short)
    if zp:     # invalidation AU-DELA de l entree (bord de zone) : prochaine zone derriere lui, sinon 0,5 ATR H1
        cands = [z for z in (zone("h1"), zone("h4"), zone("d1")) if z and z["contacts"] >= 2]
        if sg == 1:
            low = [z["bas"] for z in cands if z["bas"] < zp["bas"]]
            niv = max(low) if low else None
        else:
            hi = [z["haut"] for z in cands if z["haut"] > zp["haut"]]
            niv = min(hi) if hi else None
        if niv is None:
            a_ = (tfs.get("h1") or {}).get("atr_pct") or 0.5
            niv = round(zp["bas"] * (1 - a_ * 0.5 / 100), 2) if sg == 1 else round(zp["haut"] * (1 + a_ * 0.5 / 100), 2)
        ent.append(f"Idée fausse si clôture H1 {'sous' if sg == 1 else 'au-dessus de'} {niv} (au-delà de l'entrée et du bord de zone)")
    elif entry_zs:     # invalidation au-dela de la zone d entree la PLUS PROCHE (premiere listee), etendue aux zones qui la chevauchent (meme niveau vu sur un autre cadre)
        z0 = entry_zs[0]
        ext = z0["bas"] if sg == 1 else z0["haut"]
        _ref = ext
        for zc in (zone("h1"), zone("h4"), zone("d1")):
            if zc and zc["contacts"] >= 2:
                ov = min(z0["haut"], zc["haut"]) - max(z0["bas"], zc["bas"])
                if ov > 0.5 * min(z0["haut"] - z0["bas"], zc["haut"] - zc["bas"]):
                    ext = min(ext, zc["bas"]) if sg == 1 else max(ext, zc["haut"])
        ent.append(f"Idée fausse si clôture H1 {'sous' if sg == 1 else 'au-dessus de'} {ext} (au-delà de la zone d'entrée la plus proche)")
    else:
        z1 = zone("h1") or zone("h4")
        if z1:
            niv = z1["bas"] if sg == 1 else z1["haut"]
            ent.append(f"Idée fausse si clôture H1 {'sous' if sg == 1 else 'au-dessus de'} {niv}")
    # v4.654 : distance minimale entre le prix et l invalidation (1 ATR H1 par defaut) : en range, un niveau colle au prix serait touche par le simple bruit
    _k = (prof or _FICHE_PROFIL_DEFAUT).get("invalid_min_atr", 1.0)
    _a = _fiche_atr_eff(tfs)
    if prix and _a and _k:
        _base = prix if _ref is None else (min(prix, _ref) if sg == 1 else max(prix, _ref))      # v4.675 : mesure depuis le BORD D'ENTREE (cote stop), pas depuis le prix : sinon un stop collé à l'entrée passait
        lim = _base * (1 - _a * _k / 100) if sg == 1 else _base * (1 + _a * _k / 100)
        for i_, e_ in enumerate(ent):
            if e_.startswith("Idée fausse"):
                m_ = re.search(r"(?:sous|au-dessus de) ([\d.]+)", e_)
                if m_:
                    v_ = float(m_.group(1))
                    if (sg == 1 and v_ > lim) or (sg == -1 and v_ < lim):
                        ent[i_] = f"Idée fausse si clôture H1 {'sous' if sg == 1 else 'au-dessus de'} {round(lim, 4 if lim < 10 else 2)} (distance minimale : {_k:g} ATR {'de l entrée' if _ref is not None else 'du prix'} = {_a * _k:.2f} %, le niveau de zone {v_:g} est trop proche)"
    if meta is not None:      # v4.675 : niveau d'entree (bord le plus proche du prix) et invalidation numerique, pour la ligne « Objectif »
        if zp:
            meta["entree"] = zp["bas"] if sg == 1 else zp["haut"]
        elif entry_zs:
            meta["entree"] = entry_zs[0]["haut"] if sg == 1 else entry_zs[0]["bas"]
        for e_ in ent:
            m_ = re.match(r"Idée fausse si clôture H1 (?:sous|au-dessus de) ([\d.]+)", e_) if e_.startswith("Idée fausse") else None
            if m_:
                meta["inval"] = float(m_.group(1))
    # « Aucun trade avant »
    if contre_tf and col == "rouge":              # en orange, un cadre contraire est une raison de prudence, pas une condition d attente
        avant.append(f"structure {' / '.join(contre_tf)} retournée {'à la hausse (creux plus haut puis sommet plus haut)' if sg == 1 else 'à la baisse (sommet plus bas puis creux plus bas)'}")
    for k in ("h1", "h4"):
        p = ((tfs.get(k) or {}).get("nuage") or {}).get("pos")
        if p is not None and p != sg:
            avant.append(f"prix {'au-dessus du' if sg == 1 else 'sous le'} nuage {lab[k]} en clôture ({'actuellement dans le nuage' if p == 0 else 'actuellement du mauvais côté'})")
    if "peu de place" in plafond and zo:
        avant.append(f"{'résistance' if sg == 1 else 'support'} {kk} {'dégagée' if sg == 1 else 'dégagé'} en clôture, ou retour vers le niveau d'entrée ci-dessus")
    if "RSI" in plafond:
        avant.append("RSI revenu entre 30 et 70 (pas de poursuite d'un mouvement étiré)")
    if "zone" in plafond:
        avant.append("sortie de la zone H1 où se trouve le prix (clôture H1 au-dessus pour un long, en dessous pour un short)")
    if col == "vert":
        z = zone("h1")
        a = (tfs.get("h1") or {}).get("atr_pct")
        if z and a and abs(z["dist_pct"]) > a:
            avant.append(f"retour vers {z['bas']}–{z['haut']} : le prix est à plus d'1 ATR H1 de l'entrée, ne pas poursuivre")
        else:
            avant.append("rien d'autre : signaux alignés, entrée possible sur le niveau ci-dessus")
    if not avant:
        avant.append("confirmation sur le niveau d'entrée ci-dessus (clôture M15 / H1 dans le sens du " + nom + ")")
    return ent, avant


def _fiche_objectif(tfs, sg, entree, inval):
    """v4.675 : OBJECTIF et rapport gain / risque (AFFICHAGE SEUL, aucune couleur ni decision). Objectif = bord proche de la zone OPPOSEE la plus proche au-dela de l'entree
    (H1, H4 ou Daily, 2 contacts minimum) ; rapport = (objectif - entree) / (entree - idee fausse). None si l'entree ou l'invalidation manque."""
    try:
        if not entree or not inval:
            return None
        risque = abs(entree - inval)
        if risque <= 0:
            return None
        lab = {"h1": "H1", "h4": "H4", "d1": "Daily"}
        cands = []
        for k in ("h1", "h4", "d1"):
            z = (tfs.get(k) or {}).get("resistance" if sg == 1 else "support")
            if z and z.get("contacts", 0) >= 2:
                niv = z["bas"] if sg == 1 else z["haut"]
                if (sg == 1 and niv > entree) or (sg == -1 and niv < entree):
                    cands.append((abs(niv - entree), niv, k, z))
        if not cands:
            return {"texte": "Objectif : aucune zone opposée (H1 / H4 / Daily, 2 contacts minimum) identifiée au-delà de l'entrée ; pas de rapport gain / risque calculable.", "niveau": None, "rr": None}
        _, niv, k, z = min(cands)
        gain = abs(niv - entree)
        rr = gain / risque
        fmt = lambda v: f"{v:g}"
        txt = (f"Objectif : {fmt(niv)} ({'résistance' if sg == 1 else 'support'} {lab[k]}, {z['contacts']} contacts, {gain / entree * 100:.2f} % de l'entrée) ; "
               f"rapport gain / risque ≈ {rr:.1f} (gain {gain / entree * 100:.2f} % pour un risque de {risque / entree * 100:.2f} % entre l'entrée {fmt(entree)} et l'idée fausse {fmt(inval)})")
        if rr < 1:
            txt += " : inférieur à 1, le risque dépasse le gain visé"
        return {"texte": txt, "niveau": niv, "rr": round(rr, 2)}
    except Exception:
        return None


def _fiche_resume(tfs, concl):
    """v4.674 : RESUME EN 3 LIGNES (AFFICHAGE SEUL, aucun effet sur les couleurs, les scores ni les decisions) : fond (Daily / H4), court terme (H1 / M15), ce qu'il faut attendre.
    Regles fixes, lues dans la fiche elle-meme. None si un cadre manque."""
    try:
        d1, h4, h1, m15 = (tfs.get(k) or {} for k in ("d1", "h4", "h1", "m15"))
        if any(x.get("erreur") or not x.get("tendance") for x in (d1, h4, h1, m15)):
            return None
        T = {"haussiere": "haussier", "baissiere": "baissier", "neutre": "neutre", "inconnue": "inconnu"}
        N = {1: "au-dessus du nuage", 0: "dans le nuage", -1: "sous le nuage"}
        g = lambda v: f"{v:g}"
        tD, t4, t1, tM = (T.get(x.get("tendance"), "inconnu") for x in (d1, h4, h1, m15))
        nD, n4 = (d1.get("nuage") or {}).get("pos"), (h4.get("nuage") or {}).get("pos")
        if nD == -1 and t4 == "baissier":
            fond = "baissier"
        elif nD == 1 and t4 == "haussier":
            fond = "haussier"
        else:
            fond = "partagé"
        l1 = (f"Fond (Daily / H4) : {fond}. Daily {tD}" + (f", {N[nD]}" if nD in N else "") + f" ; H4 {t4}" + (f", {N[n4]}" if n4 in N else "") + ".")
        if t1 == tM and t1 in ("haussier", "baissier"):
            ct = t1
            l2 = f"Court terme (H1 / M15) : H1 et M15 {t1}s."
        elif {t1, tM} == {"haussier", "baissier"}:
            ct = tM
            l2 = (f"Court terme (H1 / M15) : H1 {t1}, M15 {tM} : le prix se retourne ou rebondit à courte échelle ; la structure H1 (pivots confirmés) a du retard sur la bougie en cours.")
        else:
            ct = None
            l2 = f"Court terme (H1 / M15) : H1 {t1}, M15 {tM} : pas d'alignement."
        cas = ((m15.get("structure") or {}).get("cassure") or {}).get("sens")
        if cas:
            l2 += f" Cassure de structure {cas} sur M15."
        if ct and fond in ("baissier", "haussier") and ct != fond:
            l2 += f" Mouvement {'de rebond' if fond == 'baissier' else 'de repli'} dans un fond {fond}."
        z = h1.get("zone_prix")
        if z:
            l3 = (f"À attendre : le prix est DANS la zone H1 {g(z['bas'])}–{g(z['haut'])} ({z['contacts']} contacts) : clôture H1 au-dessus de {g(z['haut'])} (côté long) ou sous {g(z['bas'])} (côté short).")
        else:
            cols = {k: (concl.get(k) or {}).get("couleur") for k in ("long", "short")}
            if "vert" in cols.values():
                l3 = "À attendre : une des deux couleurs est verte, voir « Entrée à » et « Idée fausse » du sens concerné."
            else:
                l3 = "À attendre : pas de zone H1 autour du prix ; voir « Entrée à » et « Aucun trade avant » pour chaque sens."
        return [{"t": "Fond", "x": l1}, {"t": "Court terme", "x": l2}, {"t": "À attendre", "x": l3}]
    except Exception:
        return None


def _fiche_avantage(concl):
    """v4.664 : AFFICHAGE SEUL. Quand LONG et SHORT ont la meme couleur (donc la meme etiquette), dit lequel des deux a le meilleur score et de combien
    (l'etiquette seule cache l'ecart). Aucune couleur ni aucun score modifie ; le bot n'en tient aucun compte. None si les couleurs different ou si un score manque."""
    try:
        cl, cs = concl["long"], concl["short"]
        if cl.get("couleur") != cs.get("couleur") or cl.get("couleur") == "gris" or cl.get("score") is None or cs.get("score") is None:
            return None
        sl, ss = float(cl["score"]), float(cs["score"])
        f = lambda x: f"{x:+.1f}".replace(".", ",").replace("-", "\u2212")
        d = ss - sl
        if abs(d) < 1:
            return f"Équilibré : long {f(sl)} contre short {f(ss)} (écart < 1 point)."
        cote = "short" if d > 0 else "long"
        pl = {"orange": "orange", "rouge": "rouges", "vert": "verts"}.get(cl["couleur"], cl["couleur"])
        return f"{'Léger avantage' if abs(d) < 3 else 'Avantage net'} {cote} : {f(max(sl, ss))} contre {f(min(sl, ss))} ({f(abs(d))[1:]} pt) ; les deux restent {pl}. Écart d'alignement des signaux, pas une probabilité de gain."
    except Exception:
        return None


def _fiche_marche_ferme(t):
    """v4.656 : True si l actif suit un marche Forex / Or (PAXG, devises xyz) et que ce marche est ferme (week-end, nuit).
    Meme regle que le bot (be.is_forex_open). Affichage seul : aucune couleur ni score modifie."""
    try:
        cfg = bot.cfg
        fx = set()
        for k in ("FOREX_SYMBOLS", "FOREX_SCALP_SYMBOLS", "FXSWING_SYMBOLS", "FOREX_MODE_SYMBOLS"):
            fx |= {str(x).upper().split(":")[-1] for x in (cfg.get(k) or [])}
        fx |= {"PAXG"}
        return t in fx and not be.is_forex_open()
    except Exception:
        return False


def fiche_pour_trade(ticker, direction):
    """v4.653 — OBSERVATION SEULE : couleur de la fiche pour le sens d un trade (et pour l autre sens, a titre de comparaison) + tendances par cadre de temps. None si indisponible."""
    try:
        res = actif_fiche(ticker, "bot")
    except Exception:
        return None
    sd = "long" if direction == "long" else "short"
    od = "short" if sd == "long" else "long"
    c = res.get("conclusion") or {}
    a_, o_ = c.get(sd) or {}, c.get(od) or {}
    ab = {"haussiere": "h", "baissiere": "b", "neutre": "n"}
    if a_.get("couleur") not in ("vert", "orange", "rouge"):
        return None                    # fiche incomplete : rien n est enregistre
    return {"c": a_.get("couleur"), "s": a_.get("score"), "co": o_.get("couleur"), "so": o_.get("score"),
            "t": {k: ab.get((v or {}).get("tendance"), "?") for k, v in (res.get("tfs") or {}).items() if isinstance(v, dict)},
            "tc": {k: ab.get(((v or {}).get("lecture_courte") or {}).get("tendance"), "?") for k, v in (res.get("tfs") or {}).items() if isinstance(v, dict)},      # v4.671 : lecture courte (mesure seule)
            "mf": 1 if res.get("marche_ferme") else 0,
            "z": 1 if ((res.get("tfs") or {}).get("h1") or {}).get("zone_prix") else 0, "age": int(time.time() - (res.get("ts") or 0) / 1000)}


@app.get("/api/actif/historique")
def actif_historique(ticker: str = "", email: str = Depends(require_user)):
    """v4.654 : historique des corrections de la fiche (celles de cet actif + les regles generales) et profil applique."""
    t = str(ticker or "").upper().split(":")[-1]
    h = [e for e in _FICHE_HISTORIQUE if not t or e["actif"] in (t, "tous")]
    return {"ticker": t, "profil": {k: v for k, v in _fiche_profil(t).items() if not k.startswith("_")}, "surcharges": _fiche_profil(t)["_specifique"],
            "profil_defaut": dict(_FICHE_PROFIL_DEFAUT), "historique": list(reversed(h)), "total_corrections": len(_FICHE_HISTORIQUE)}


@app.get("/api/cassure/etat")
def cassure_etat(email: str = Depends(require_user)):
    """v4.667 : etat du module « Cassure de zone » (lecture seule) : zones armees, cassures en cours, trades ouverts."""
    cz = getattr(bot.manual, "cassure", None)
    if cz is None:
        return {"ok": False}
    ouverts = [{"id": i.get("id"), "ticker": i.get("ticker"), "sens": i.get("direction"), "type": (i.get("cassure") or {}).get("type"),
                "niveau": (i.get("cassure") or {}).get("niveau"), "stop_pct": i.get("sl_pct"), "ouvert_ts": i.get("opened_at")} for i in cz.items_test(("opening", "open"))]
    return {"ok": True, "actif": bool(int(float(cz.c("CASSURE_ON")))), "symboles": cz.symbols(), "etat": cz.etat, "ouverts": ouverts, "scan_sec": cz.c("CASSURE_SCAN_SEC"),
            "regle": "Paper seulement. Accumulation de 24 h étroite ; entrée quand le prix franchit le niveau (pas après N bougies) ; Daily favorable ou neutre, jamais contraire ; rebond mesuré en prix sur le niveau cassé ; stop = niveau reperdu."}


@app.get("/api/testana/etat")
def testana_etat(email: str = Depends(require_user)):
    """v4.660 : etat du module « Test Analyse Actifs » (lecture seule) : dernier passage, couleur de chaque actif suivi, raison de l absence d entree, trades ouverts."""
    ta = getattr(bot.manual, "testana", None)
    if ta is None:
        return {"ok": False}
    ouverts = [{"id": i.get("id"), "ticker": i.get("ticker"), "sens": i.get("direction"), "profil": (i.get("test_ana") or {}).get("profil"),
                "stop_pct": i.get("sl_pct"), "inval": (i.get("test_ana") or {}).get("inval"), "ouvert_ts": i.get("opened_at")} for i in ta.items_test(("opening", "open"))]
    return {"ok": True, "actif": bool(int(float(ta.c("TESTANA_ON")))), "symboles": ta.symbols(), "etat": ta.etat, "ouverts": ouverts, "scan_sec": ta.c("TESTANA_SCAN_SEC"),
            "regle": "Paper seulement. Vert de la fiche pour un sens (ou avantage net, non rouge) → trade au marché ; stop sur « Idée fausse » ; sortie si la fiche devient rouge ; durée maximale du profil."}


_TF_CACHE = {"ts": 0.0, "d": None}


def _tf_stats(rows):
    """v4.681 : statistiques d un groupe de trades Test fiche (net de frais)."""
    n = len(rows)
    if not n:
        return {"n": 0, "gagnants_pct": None, "net": 0.0, "moyen": None, "evenements": 0}
    nets = [float(r["net"]) for r in rows]
    ev = {(r["ticker"], r["sens"], int(float(r["ouvert_ts"] or 0) // 21600)) for r in rows}      # evenements distincts : meme actif, meme sens, meme tranche de 6 h
    return {"n": n, "gagnants_pct": round(sum(1 for x in nets if x > 0) / n * 100), "net": round(sum(nets), 2), "moyen": round(sum(nets) / n, 3), "evenements": len(ev)}


@app.get("/api/testfiche/tableau")
def testfiche_tableau(email: str = Depends(require_user)):
    """v4.681 : onglet « Test fiche » (lecture seule) : trades ouverts, historique et statistiques du module « Test Analyse Actifs » (paper seulement). Cache 20 s."""
    now = time.time()
    if _TF_CACHE["d"] is not None and now - _TF_CACHE["ts"] < 20:
        return _TF_CACHE["d"]
    ta = getattr(bot.manual, "testana", None)
    if ta is None:
        return {"ok": False}
    ouverts = []
    for i in ta.items_test(("opening", "open", "closing")):
        pub = bot.manual.public(i)
        t = i.get("test_ana") or {}
        ouverts.append({"id": i.get("id"), "ticker": i.get("ticker"), "sens": i.get("direction"), "profil": t.get("profil"), "declencheur": t.get("declencheur") or "vert",
                        "couleur": t.get("couleur"), "score": t.get("score"), "entree": i.get("entry_price"), "prix": pub.get("price") or i.get("last_price"), "move_pct": pub.get("move_pct"),
                        "pnl": pub.get("pnl"), "stop_pct": i.get("sl_pct"), "inval": t.get("inval"), "ouvert_ts": i.get("opened_at"), "max_hold_h": i.get("max_hold_h")})
    hist = []
    try:
        for r in db.manual_history(6000, "paper"):
            d = r["data"]
            if not d.get("test_ana") or r["status"] in ("cancelled", "expired", "failed"):
                continue
            t = d["test_ana"]
            fe = float(d.get("fees_est") or 0) or float(d.get("notional_usd") or 0) * 0.0009
            pnl = d.get("pnl")
            net = (float(pnl) - fe) if pnl is not None else None
            if net is None:
                continue
            hist.append({"id": r["id"], "ticker": d.get("ticker"), "sens": d.get("direction"), "profil": t.get("profil"), "declencheur": t.get("declencheur") or "vert",
                         "couleur": t.get("couleur"), "score": t.get("score"), "entree": d.get("entry_price"), "sortie": d.get("exit_price"), "net": round(net, 3),
                         "motif": d.get("reason"), "ouvert_ts": d.get("opened_at"), "ferme_ts": d.get("closed_at"), "pic_pct": d.get("peak_pct"), "creux_pct": d.get("trough_pct"),
                         "tendances": t.get("tendances"), "score_autre": t.get("score_autre")})
    except Exception as e:
        return {"ok": False, "erreur": f"{type(e).__name__}: {e}"}
    hist.sort(key=lambda x: float(x.get("ferme_ts") or 0), reverse=True)
    def grp(key):
        g = {}
        for r in hist:
            g.setdefault(str(r.get(key) or "—"), []).append(r)
        return {k: _tf_stats(v) for k, v in sorted(g.items())}
    out = {"ok": True, "actif": bool(int(float(ta.c("TESTANA_ON")))), "net_actif": bool(int(float(ta.c("TESTANA_NET_ON")))), "ouverts": ouverts, "historique": hist[:400],
           "stats": {"total": _tf_stats(hist), "declencheur": grp("declencheur"), "couleur": grp("couleur"), "profil": grp("profil"), "sens": grp("sens"), "actif_": grp("ticker")},
           "etat": ta.etat, "scan_sec": ta.c("TESTANA_SCAN_SEC"), "max_open": ta.c("TESTANA_MAX_OPEN"), "cooldown_h": ta.c("TESTANA_COOLDOWN_H")}
    _TF_CACHE.update({"ts": now, "d": out})
    return out


@app.get("/api/fichealerte/etat")
def fichealerte_etat(email: str = Depends(require_user)):
    """v4.675 : etat de l'alerte de changement de couleur de la fiche (lecture seule) : dernier passage, couleur de reference par actif et sens, derniers changements."""
    fa = getattr(bot.manual, "fichealerte", None)
    if fa is None:
        return {"ok": False}
    return {"ok": True, "actif": bool(int(float(fa.c("FICHEALERTE_ON")))), "symboles": fa.symbols(), "scan_sec": fa.c("FICHEALERTE_SCAN_SEC"), "confirmation": fa.c("FICHEALERTE_CONFIRM"),
            "delai_min": fa.c("FICHEALERTE_COOLDOWN_MIN"), "ecart_net_pts": fa.c("FICHEALERTE_NET_PTS"), "live_scan_sec": fa.c("FICHEALERTE_LIVE_SCAN_SEC"), "etat": fa.etat, "reference": {f"{k[0]}|{k[1]}": v for k, v in fa.base.items()}, "journal": list(fa.journal),
            "regle": "Lecture seule : aucun ordre. Trade live ouvert : tout changement de couleur du sens du trade. Autres actifs : passage au vert, ou avantage net d'un sens. Chaque changement doit rester confirmé sur plusieurs lectures consécutives."}


@app.get("/api/actif/liste")
def actif_liste(email: str = Depends(require_user)):
    """v4.651 : actifs proposes dans la fiche actif (PAXG, BTC, puis les actifs suivis)."""
    seen, out = set(), []
    for x in ["PAXG", "BTC"] + sorted({be.ticker_from_slot_key(x) for x in bot.cfg.get("SYMBOLS", [])}):
        x = x if ":" in x else x.upper()
        if x not in seen:
            seen.add(x)
            out.append(x)
    return {"actifs": out}


@app.get("/api/actif/fiche")
def actif_fiche(ticker: str, email: str = Depends(require_user)):
    """v4.651 : FICHE ACTIF (LECTURE SEULE, aucun ordre, aucune regle) pour decider a la main : par cadre de temps (M15, H1, H4, Daily) la tendance (haussiere / baissiere / neutre),
    le support et la resistance les plus proches (zones de pivots), la position du prix par rapport au nuage Ichimoku (au-dessus / dans / sous), Tenkan / Kijun / Chikou, RSI et ATR ;
    plus la variation sur 24 h / 7 j et le flux d achats recent. Bougies cloturees uniquement. Mise en cache 60 s."""
    import time as _t
    if bot.info is None:
        raise HTTPException(status_code=503, detail="Connexion Hyperliquid indisponible")
    t = (ticker or "").strip()
    t = t if ":" in t else t.upper()
    if not t or len(t) > 24:
        raise HTTPException(status_code=400, detail="Actif invalide")
    hit = _FICHE_CACHE.get(t)
    if hit and _t.time() - hit[0] < 60:
        return hit[1]
    now_ms = int(_t.time() * 1000)
    px = (getattr(bot, "all_mids", None) or {}).get(t)
    try:
        px = float(px) if px else None
    except Exception:
        px = None
    tfs, errors, candles = {}, {}, {}
    for tf, key, cnt, label in _FICHE_TFS:
        _hit = _FICHE_CANDLES.get((t, key))
        if _hit and _t.time() - _hit[0] < _FICHE_CANDLES_TTL.get(key, 60):
            candles[key] = _hit[1]
            if px is None and key == "m15" and _hit[1]:
                px = _hit[1][-1]["c"]
            continue
        for essai in range(3):                  # v4.653 : 3 essais (pause 0,7 s puis 1,6 s) : une limite de debit passagere (429) ne doit pas vider un cadre de temps
            try:
                step = _CANDLE_MS[tf]
                end = (now_ms // step) * step
                raw = bot.info.post("/info", {"type": "candleSnapshot", "req": {"coin": t, "interval": tf, "startTime": int(end - (cnt + 2) * step), "endTime": now_ms}})
                cs = [{"t": int(c["t"]), "o": float(c["o"]), "h": float(c["h"]), "l": float(c["l"]), "c": float(c["c"])} for c in (raw or []) if int(c["t"]) < end][-cnt:]
                if not cs:
                    raise ValueError("aucune bougie")
                candles[key] = cs
                _FICHE_CANDLES[(t, key)] = (_t.time(), cs)
                errors.pop(key, None)
                if px is None and cs and key == "m15":
                    px = cs[-1]["c"]
                break
            except Exception as e:
                errors[key] = f"{type(e).__name__}: {str(e)[:70]}"
                _t.sleep(0.7 if essai == 0 else 1.6)
        _t.sleep(0.08)
    if not px:
        raise HTTPException(status_code=404, detail=f"Aucun prix / aucune bougie pour {t}")
    for tf, key, cnt, label in _FICHE_TFS:
        if key in candles:
            tfs[key] = _fiche_tf(candles[key], px, label, _fiche_profil(t))
        else:
            tfs[key] = {"label": label, "erreur": errors.get(key, "indisponible")}
    var = {}
    try:
        h1 = candles.get("h1") or []
        if len(h1) >= 25:
            var["h24_pct"] = round((px / h1[-25]["c"] - 1) * 100, 2)
            w = h1[-24:]
            var["haut_24h"], var["bas_24h"] = round(max(c["h"] for c in w), 6), round(min(c["l"] for c in w), 6)
        h4 = candles.get("h4") or []
        if len(h4) >= 43:
            var["j7_pct"] = round((px / h4[-43]["c"] - 1) * 100, 2)
    except Exception:
        pass
    flux = None
    try:
        flux = bot.manual.scalp.flow_line(t, 10)
    except Exception:
        pass
    tend = {k: (v.get("tendance") if isinstance(v, dict) else None) for k, v in tfs.items()}
    ups = sum(1 for v in tend.values() if v == "haussiere")
    dns = sum(1 for v in tend.values() if v == "baissiere")
    ich = {k: ((v.get("nuage") or {}).get("pos") if isinstance(v, dict) else None) for k, v in tfs.items()}
    if ups >= 3 and dns == 0:
        verdict = "Tendances alignées à la HAUSSE"
    elif dns >= 3 and ups == 0:
        verdict = "Tendances alignées à la BAISSE"
    elif ups and dns:
        verdict = "Tendances CONTRAIRES entre cadres de temps (prudence)"
    elif dns >= 2 and ups == 0:
        verdict = "Baisse sur " + " + ".join(v["label"] for v in tfs.values() if isinstance(v, dict) and v.get("tendance") == "baissiere") + " (autres cadres neutres)"
    elif ups >= 2 and dns == 0:
        verdict = "Hausse sur " + " + ".join(v["label"] for v in tfs.values() if isinstance(v, dict) and v.get("tendance") == "haussiere") + " (autres cadres neutres)"
    else:
        verdict = "Pas de tendance nette"
    manq = [v["label"] for v in tfs.values() if isinstance(v, dict) and v.get("erreur")]
    if manq:       # v4.653 : cadre(s) manquant(s) : AUCUNE couleur (une conclusion sur un seul cadre de temps serait trompeuse)
        verdict = "Données incomplètes : " + ", ".join(manq) + " indisponible(s)"
        _g = {"couleur": "gris", "libelle": "DONNÉES INCOMPLÈTES : pas de conclusion", "score": None, "max": 12.5, "entrees": [], "aucun_trade_avant": [],
              "raisons": ["Cadres de temps manquants : " + ", ".join(manq) + " (limite de débit Hyperliquid probable) : relance l'analyse dans quelques secondes."]}
        concl = {"long": dict(_g), "short": dict(_g)}
    else:
        _pf = _fiche_profil(t)
        concl = {"long": _fiche_conclusion(tfs, "long", _pf, px), "short": _fiche_conclusion(tfs, "short", _pf, px)}
    res = {"ticker": t, "prix": px, "variation": var, "flux": flux, "tfs": tfs, "verdict": verdict, "conclusion": concl,
           "profil": {k: v for k, v in _fiche_profil(t).items() if not k.startswith("_")}, "profil_specifique": _fiche_profil(t)["_specifique"],
           "ichimoku_resume": {k: {1: "au-dessus", 0: "dans", -1: "sous"}.get(v) for k, v in ich.items()},
           "avantage": None if manq else _fiche_avantage(concl),
           "resume": None if manq else _fiche_resume(tfs, concl),      # v4.674 : affichage seul      # v4.664 : affichage seul
           "marche_ferme": ("Marché Forex / Or FERMÉ (week-end ou nuit) : PAXG continue de s'échanger sur Hyperliquid mais sur un carnet fin et sans l'or de référence. "
                            "Volatilité (ATR), structure, zones et flux peu fiables ; risque de saut (gap) à la réouverture du marché.") if _fiche_marche_ferme(t) else None,
           "erreurs": errors or None, "ts": now_ms, "version": be.BOT_VERSION,
           "avertissement": "Lecture de données publiques, aucune consigne de trading ; le bot n'en tient aucun compte. Les couleurs mesurent l'alignement des signaux (règles fixes), PAS une probabilité de gain mesurée."}
    if not manq:                       # un resultat incomplet n est jamais garde en cache
        _FICHE_CACHE[t] = (_t.time(), res)
    return res


@app.get("/api/candles/export")
def candles_export(tickers: str, tf: str = "1h", days: int = 30, email: str = Depends(require_user)):
    """v4.597 : EXPORT DE BOUGIES EN LECTURE SEULE (aucun ordre, aucune regle) pour rejouer les signaux avec l ordre exact des mouvements.
    tickers : liste separee par des virgules (12 au plus) ; tf : 1m (3 jours au plus, limite Hyperliquid) / 5m / 15m / 1h / 4h / 1d ; days : 1 a 400. Bougies cloturees uniquement. 120 000 lignes au plus."""
    import time as _t
    if bot.info is None:
        raise HTTPException(status_code=503, detail="Connexion Hyperliquid indisponible")
    if tf not in _CANDLE_MS:
        raise HTTPException(status_code=400, detail="tf : 1m, 5m, 15m, 1h, 4h ou 1d")
    tk = [x.strip().upper() for x in (tickers or "").split(",") if x.strip()][:12]
    if not tk:
        raise HTTPException(status_code=400, detail="Aucun actif")
    days = max(1, min(int(days), 400))
    if tf == "1m":
        days = min(days, 3)          # v4.631 : Hyperliquid ne garde qu'environ les 5 000 dernieres bougies d'une minute (≈ 3,4 jours)
    step = _CANDLE_MS[tf]
    now_ms = int(_t.time() * 1000)
    end_all = (now_ms // step) * step                 # derniere bougie CLOTUREE : on exclut la bougie en cours
    start_all = end_all - days * 86_400_000
    rows, errors = [], {}
    for t in tk:
        cur = start_all
        n0 = len(rows)
        try:
            while cur < end_all and len(rows) < 120_000:
                chunk_end = min(end_all, cur + 4500 * step)
                raw = bot.info.post("/info", {"type": "candleSnapshot", "req": {"coin": t, "interval": tf, "startTime": int(cur), "endTime": int(chunk_end)}})
                if not isinstance(raw, list) or not raw:
                    cur = chunk_end
                    continue
                for c in raw:
                    if int(c["t"]) < end_all:
                        rows.append([t, tf, int(c["t"]), c["o"], c["h"], c["l"], c["c"], c.get("v")])
                cur = max(int(raw[-1]["t"]) + step, chunk_end if len(raw) < 4500 else int(raw[-1]["t"]) + step)
                _t.sleep(0.15)
        except Exception as e:
            errors[t] = f"{type(e).__name__}: {e}"
        if len(rows) == n0 and t not in errors:
            errors[t] = "aucune bougie"
    seen, out = set(), []
    for r in rows:
        k = (r[0], r[2])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return {"tf": tf, "days": days, "n": len(out), "rows": out, "errors": errors}


@app.get("/api/scalp/zz_events")
def scalp_zz_events(email: str = Depends(require_user)):
    """v4.597 : pivots ZigZag confirmes M15 / H1 + rendement apres confirmation (observation seule)."""
    return {"events": bot.manual.scalp.zz_events(), "summary": bot.manual.scalp.zz_summary()}


@app.get("/api/scalp/radar")
def scalp_radar(email: str = Depends(require_user)):
    """v4.650 : radar de grappe du Scalp (observation seule) : evenements + resume (ce que le bot a vu, pris ou non, et le rendement a 15 / 30 / 60 min)."""
    ev = bot.manual.scalp.radar_events()
    rows = [a for e in ev for a in e["a"]]
    def agg(sel):
        r60 = [a["r60"] for a in sel if a.get("r60") is not None]
        return {"n": len(sel), "n60": len(r60), "moy60_pct": round(sum(r60) / len(r60), 3) if r60 else None, "gagnants60_pct": round(sum(1 for x in r60 if x > 0) / len(r60) * 100) if r60 else None}
    return {"events": ev, "summary": {"grappes": len(ev), "tous": agg(rows), "pris": agg([a for a in rows if a.get("taken")]), "non_pris": agg([a for a in rows if not a.get("taken")])}}


@app.get("/api/scalp/refus_events")
def scalp_refus_events(email: str = Depends(require_user)):
    """v4.590 : signaux refuses + test fantome + descripteurs de regime (observation seule)."""
    return {"events": bot.manual.scalp.refus_events(), "summary": bot.manual.scalp.refus_summary()}


@app.get("/api/scalp")
def scalp_status(email: str = Depends(require_user)):
    out = bot.manual.scalp.snapshot()
    out["config"] = {k: cfg.get(k) for k in list(_SCALP_NUM) + ["SCALP_HOURS_UTC", "SCALP_ENABLED", "SCALP_MODE"]}
    out["live_available"] = bot.exchange is not None
    return out


@app.get("/api/scalp/confluence")
def scalp_confluence_report(email: str = Depends(require_user)):
    """v4.568 : test fantome + dernier backtest des principes."""
    return bot.manual.scalp.conf_report()


class ConfBtBody(BaseModel):
    days: float = 14
    n: int = 30


@app.post("/api/scalp/confluence/backtest")
def scalp_confluence_backtest(body: ConfBtBody, email: str = Depends(require_user)):
    """v4.568 : lance le backtest des principes en tache de fond (jours 1-16, nombre d actifs)."""
    return bot.manual.scalp.conf_backtest_start(max(1.0, min(float(body.days), 16.0)), max(1, min(int(body.n), 80)))


@app.get("/api/scalp/nosig")
def scalp_nosig(email: str = Depends(require_user)):
    """v4.506 : etat de l alerte « aucun signal » (leger, interroge par la page sur tous les onglets)."""
    return bot.manual.scalp.nosig_state()


@app.get("/api/zone-orders")
def zone_orders_state(email: str = Depends(require_user)):
    """v4.517 : ordres sur zone : bilan paper / live et raison de chaque decision par actif."""
    z = bot.manual.zones
    now = time.time()
    return {"on": bool(int(z.c("ZONEORD_ON"))), "live": bool(int(z.c("ZONEORD_LIVE"))), "summary": z.summary(),
            "diag": {t: {"age_s": round(now - v[0]), "txt": v[1]} for t, v in list(z.diag.items())}}


@app.get("/api/server/status")
def server_status(email: str = Depends(require_user)):
    """v4.515 : version en cours et etat du serveur (leger, interroge par la page toutes les 15 s)."""
    now = time.time()
    out = {"version": be.BOT_VERSION, "build": be.BOT_BUILD, "boot_count": BOOT_COUNT, "data_dir": _DATA_DIR, "data_dir_configured": bool(_DATA_DIR_CONFIGURED),
           "started_at": _PROC_START, "uptime_s": round(now - _PROC_START), "server_utc": datetime.now(timezone.utc).strftime("%d/%m %H:%M:%S"),
           "bot_running": bool(bot.running), "trading_enabled": bool(bot.trading_enabled)}
    try:
        lt = getattr(bot, "_last_ws_tick", None)
        out["ws"] = {"connected": bot.info is not None, "healthy": bool(bot._is_ws_healthy()) if bot.info is not None else False,
                     "last_tick_age_s": round(now - lt, 1) if lt else None, "stale_after_s": bot.cfg.get("WS_STALE_AFTER_SEC", 20),
                     "diag": bot.ws_diag(), "resume": bot._ws_diag_resume()}
        lc = getattr(bot, "_last_cycle_ts", None)
        out["last_cycle_age_s"] = round(now - lc, 1) if lc else None
        out["cycle_interval_s"] = bot.cfg.get("CYCLE_INTERVAL", 10)
        try:
            out["cycle_stats"] = bot.cycle_stats()      # v4.580
        except Exception:
            out["cycle_stats"] = None
    except Exception as e:
        out["ws_error"] = f"{type(e).__name__}: {e}"
    try:
        out["db_mb"] = round(os.path.getsize(db.DB_PATH) / 1048576, 1)
    except Exception:
        out["db_mb"] = None
    try:
        import shutil
        out["disk_free_mb"] = round(shutil.disk_usage(_DATA_DIR if os.path.isdir(_DATA_DIR) else ".").free / 1048576)
    except Exception:
        out["disk_free_mb"] = None
    try:
        import resource
        out["mem_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    except Exception:
        out["mem_mb"] = None
    try:      # v4.605 : diagnostics de cout (mesure seule)
        out["egress"] = _egress_report(now - _PROC_START)
        out["mem_report"] = _mem_report()
        out["proc_stats"] = bot.proc_stats()
    except Exception as e:
        out["diag_error"] = f"{type(e).__name__}"
    try:
        s = bot.manual.scalp
        out["scalp"] = {"enabled": bool(int(bot.cfg.get("SCALP_ENABLED", 0))), "mode": bot.cfg.get("SCALP_MODE", "paper"),
                        "last_scan_age_s": round(now - s._last_tick, 1) if getattr(s, "_last_tick", 0) else None,
                        "last_error": s.last_error, "macro": (s.macro.status() if getattr(s, "macro", None) else None),
                        "open": s._open_count() if hasattr(s, "_open_count") else None}
    except Exception as e:
        out["scalp"] = {"error": f"{type(e).__name__}: {e}"}
    return out


@app.get("/api/scalp/corr-btc")
def scalp_corr_btc(refresh: int = 0, email: str = Depends(require_user)):
    """v4.478 : correlation de chaque actif du Scalp avec BTC (rendements 1 h)."""
    return bot.manual.scalp.corr_btc(force=bool(refresh))


@app.post("/api/scalp/config")
def scalp_config(body: ScalpConfigBody, email: str = Depends(require_user)):
    import scalp_crypto as _sc
    if body.mode is not None:
        if body.mode not in ("paper", "live"):
            raise HTTPException(400, "Mode invalide (paper ou live).")
        if body.mode == "live":
            if not body.confirm_live:
                raise HTTPException(400, "Confirmation LIVE requise.")
            if bot.exchange is None:
                raise HTTPException(400, "Connexion Hyperliquid indisponible : le live est impossible pour le moment.")
        _apply_and_persist("SCALP_MODE", body.mode)
        bot.manual.scalp._stats_cache = (0, None, None)
        bot.manual.scalp.paused_until = 0
    if body.enabled is not None:
        _apply_and_persist("SCALP_ENABLED", 1 if body.enabled else 0)
    if body.hours_utc is not None:
        txt = body.hours_utc.strip()
        if txt and not _sc.parse_hours(txt):
            raise HTTPException(400, "Tranches horaires invalides (exemple : 7-11,13-21, heures UTC).")
        _apply_and_persist("SCALP_HOURS_UTC", txt)
    top_changed = False
    for k, v in (body.values or {}).items():
        if k not in _SCALP_NUM:
            raise HTTPException(400, f"Reglage inconnu : {k}")
        lo, hi, as_int = _SCALP_NUM[k]
        try:
            x = float(str(v).strip().replace(",", ".")) if isinstance(v, str) else float(v)      # v4.561 : virgule decimale acceptee
        except (TypeError, ValueError):
            raise HTTPException(400, f"{k} : nombre attendu.")
        if not lo <= x <= hi:
            raise HTTPException(400, f"{k} : entre {lo} et {hi}.")
        if k == "SCALP_TOP_N" and int(round(x)) != int(float(bot.manual.scalp.cfg.get("SCALP_TOP_N", 0) or 0)):
            top_changed = True
        _apply_and_persist(k, int(round(x)) if as_int else x)
    if body.reset_capital:
        _apply_and_persist("SCALP_COMPOUND_SINCE", time.time())
    bot.manual.scalp._rows_cache = (0, None, None)
    bot.manual.scalp._rec_cache = (0, None, None)
    if top_changed:      # v4.564 : le classement des actifs n est relu que si le nombre d actifs (SCALP_TOP_N) a change (limite de requetes 429)
        bot.manual.scalp._uni_ts = 0
    return scalp_status(email)


class ManualHistDeleteBody(BaseModel):
    ids: List[int]


@app.post("/api/manual/history/delete")
def manual_history_delete(body: ManualHistDeleteBody, email: str = Depends(require_user)):
    """v4.426 — supprime de l historique du Trading manuel les elements termines selectionnes (jamais une position ouverte)."""
    if not body.ids:
        raise HTTPException(400, "Aucun element selectionne.")
    if len(body.ids) > 1000:
        raise HTTPException(400, "Trop d elements a la fois (1000 au maximum).")
    n = db.manual_delete_finished(body.ids)
    try:
        bot.manual.invalidate_history()      # v4.677
    except Exception:
        pass
    try:
        bot.manual.scalp._stats_cache = (0, None, None)      # les statistiques du Scalp sont recalculees depuis cet historique
    except Exception:
        pass
    return {"deleted": n}


@app.post("/api/manual/history/import-hl")
def manual_history_import_hl(days: int = 10, email: str = Depends(require_user)):
    """v4.443 — compare l historique Live du bot aux remplissages Hyperliquid et ajoute les trades manquants."""
    try:
        _r = bot.manual.import_missing_from_hl(max(1, min(int(days), 30)))
        bot.manual.invalidate_history()      # v4.677
        return _r
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


@app.get("/api/manual/leverage-check")
def manual_leverage_check(email: str = Depends(require_user)):
    """v4.414 — diagnostic du levier reel (ce que renvoie Hyperliquid) + alignement immediat du suivi."""
    return bot.manual.leverage_check()


@app.get("/api/manual/proposal")
def manual_proposal(strategy: str, ticker: str, direction: str, market: str = "perp",
                    email: str = Depends(require_user)):
    t = _norm_ticker(ticker)
    p = _manual_call(bot.manual.propose, strategy, t, direction, market)
    try:       # v4.417 : levier maximal Hyperliquid de l actif, affiche sur le ticket
        if isinstance(p, dict) and market != "spot":
            p["max_leverage"] = bot.manual._asset_max_leverage(t)
    except Exception:
        pass
    return p


@app.get("/api/manual/preset")
def manual_preset(preset: str, ticker: str, direction: str, market: str = "perp", email: str = Depends(require_user)):
    """v4.455 — reglages par defaut d un mode, applicables a un ticket / ordre programme / position."""
    return _manual_call(bot.manual.preset, preset, _norm_ticker(ticker), direction, market)


@app.post("/api/manual/orders")
def manual_submit(body: ManualOrderBody, email: str = Depends(require_user)):
    params = body.model_dump()
    params["ticker"] = _norm_ticker(params["ticker"])
    item = _manual_call(bot.manual.submit, params)
    if item.get("status") == "failed":
        raise HTTPException(400, f"Ouverture impossible : {item.get('error')}")
    return item


@app.post("/api/manual/orders/{item_id}/fire")
def manual_fire_now(item_id: int, body: dict = Body(default=None), email: str = Depends(require_user)):
    """v4.666 : declenche un ordre programme MAINTENANT au prix actuel (action volontaire ; un ordre « reel » ouvre un vrai trade).
    v4.668 : body {"check": true} = renvoie les avertissements sans declencher ; {"force": true} = declenche malgre les avertissements (apres confirmation)."""
    b = body or {}
    return _manual_call(bot.manual.fire_now, item_id, bool(b.get("force")), bool(b.get("check")))


@app.delete("/api/manual/orders/{item_id}")
def manual_cancel(item_id: int, email: str = Depends(require_user)):
    return _manual_call(bot.manual.cancel, item_id)


@app.put("/api/manual/positions/{item_id}")
def manual_modify(item_id: int, body: ManualModifyBody, email: str = Depends(require_user)):
    changes = {}
    if body.sl_price:
        changes["sl_price"] = body.sl_price
    if body.clear_tp:
        changes["tp_price"] = None
        changes["tp_pct"] = None
    elif body.tp_price:
        changes["tp_price"] = body.tp_price
    if not body.clear_tp and body.tp_pct:
        changes["tp_pct"] = body.tp_pct
    for _k in ("sl_pct", "notional_usd", "leverage", "trigger_price", "trigger_time", "confirm_pct", "expiry_hours", "direction", "mode", "be_arm_pct", "be_lock_pct"):
        if getattr(body, _k) is not None:
            changes[_k] = getattr(body, _k)
    if body.clear_ttp:
        changes["ttp_arm_pct"] = changes["ttp_trail_pct"] = None
    else:
        if body.ttp_arm_pct:
            changes["ttp_arm_pct"] = body.ttp_arm_pct
        if body.ttp_trail_pct:
            changes["ttp_trail_pct"] = body.ttp_trail_pct
    # v4.343 — verrou progressif + regle de sortie sur la tendance
    if body.clear_lock:
        changes["lock_arm_pct"] = changes["lock_fraction"] = None
    else:
        if body.lock_arm_pct:
            changes["lock_arm_pct"] = body.lock_arm_pct
        if body.lock_fraction:
            changes["lock_fraction"] = body.lock_fraction
    if body.confirm_live:
        changes["confirm_live"] = True
    if body.clear_tp1:
        changes["tp1_price"] = None
        changes["tp1_pct"] = None
    else:
        if body.tp1_price:
            changes["tp1_price"] = body.tp1_price
        if body.tp1_pct:
            changes["tp1_pct"] = body.tp1_pct
    if body.tp1_close_pct is not None:
        changes["tp1_close_pct"] = body.tp1_close_pct
    if body.tp1_be is not None:
        changes["tp1_be"] = body.tp1_be
    if body.strategy_source:
        changes["strategy_source"] = body.strategy_source
    if body.execution:
        changes["execution"] = body.execution
    if body.trend_entry is not None:
        changes["trend_entry"] = body.trend_entry
    if body.require_valid is not None:
        changes["require_valid"] = body.require_valid
    if body.tp_run is not None:
        changes["tp_run"] = body.tp_run
    if body.tp_run_lock_pct is not None:
        changes["tp_run_lock_pct"] = body.tp_run_lock_pct
    if body.tp_run_trail_pct is not None:
        changes["tp_run_trail_pct"] = body.tp_run_trail_pct
    if body.clear_trend_exit:
        changes["trend_exit"] = None
    elif body.trend_exit:
        changes["trend_exit"] = body.trend_exit
    return _manual_call(bot.manual.modify, item_id, changes)


@app.get("/api/manual/trend")
def manual_trend(ticker: str, email: str = Depends(require_user)):
    """v4.343 — tendance de fond H4 d un actif (affichee sur le ticket d ordre libre)."""
    return bot.manual.trend_info(_norm_ticker(ticker))


@app.get("/api/asset/summary")
def asset_summary_ep(ticker: str, email: str = Depends(require_user)):
    """v4.406 — resume instantane d un actif (tendance, supports / resistances H1-H4-D1, conseil). Lecture seule."""
    t = _norm_ticker(ticker)
    if not t:
        raise HTTPException(status_code=400, detail="actif manquant")
    try:
        return bot.manual.asset_summary(t)
    except Exception as e:
        return {"ok": False, "why": f"{type(e).__name__}: {e}"}


class ManualResizeBody(BaseModel):
    action: str                         # "add" ou "reduce"
    notional_usd: Optional[float] = None
    pct: Optional[float] = None         # reduce : pourcentage de la position
    confirm_live: bool = False


@app.post("/api/manual/positions/{item_id}/resize")
def manual_resize(item_id: int, body: ManualResizeBody, email: str = Depends(require_user)):
    """v4.458 — ajoute a une position ouverte ou la reduit (paper et live)."""
    return _manual_call(bot.manual.resize, item_id, body.action, body.notional_usd, body.pct, body.confirm_live)


@app.post("/api/manual/positions/{item_id}/close")
def manual_close(item_id: int, email: str = Depends(require_user)):
    return _manual_call(bot.manual.close, item_id)


# ─────────────────────────────────────────────────────────────────────────
#  v4.265 — EXPORT CSV DU SUIVI DES TRADES SPOT-ACCUM / ACCUMULATION
# ─────────────────────────────────────────────────────────────────────────
_EXPORT_STRATEGY_LABEL = {"spot_accumulation": "Spot-Accum", "accumulation": "Accumulation", "funding_contrarian": "Funding", "manual": "Manuel", "forex_scalp": "Forex scalp", "forex_swing": "Forex swing", "swing_support": "Swing Support", "trend_follow": "Tendance"}
_ROUND_TRIP_FEE_RATE = 0.0009  # 2 x 0,045 % (taker) — estimation quand les frais reels manquent


# ───────────────── v4.355 — FRAIS INTEGRES AUX STATISTIQUES (calcul unique, partout pareil) ─────────────────
# La base garde le PnL BRUT de chaque trade (piste d audit, exports). Les frais sont retires a l AGREGATION :
#   * trade LIVE avec frais reels connus (fees_real, issus des fills Hyperliquid) -> ces frais ;
#   * sinon frais estimes du bot a la fermeture (fees_paid, live) ;
#   * sinon (paper) notionnel x frais aller-retour : FEE_ROUND_TRIP_PCT (0,09 %), ou FOREX_SCALP_FEE_PCT
#     pour le scalp (qui modelise ses propres frais) ;
#   notionnel = marge x levier. Un seul interrupteur : FEES_IN_STATS.
def _fees_on():
    return bool(cfg.get("FEES_IN_STATS", 1))


def _fee_pct_for(t):
    if (t.get("strategy") or "") == "forex_scalp":
        return float(cfg.get("FOREX_SCALP_FEE_PCT", 0.089))
    return float(cfg.get("FEE_ROUND_TRIP_PCT", _ROUND_TRIP_FEE_RATE * 100))


def _trade_fee_usd(t):
    if t.get("fees_real") is not None:
        return float(t["fees_real"])
    if t.get("fees_paid") is not None:
        return float(t["fees_paid"])
    notional = (t.get("size_usd") or 0) * (t.get("leverage") or 1)
    return notional * _fee_pct_for(t) / 100


def _row_pnl(t):
    """PnL utilise par les statistiques : net de frais si FEES_IN_STATS, sinon brut."""
    g = t.get("pnl") or 0.0
    return g - _trade_fee_usd(t) if _fees_on() else g


def _fees_all_closed():
    """Frais cumules de TOUS les trades fermes (pour ajuster capital et solde affiches)."""
    try:
        return sum(_trade_fee_usd(t) for t in db.get_all_closed_trades())
    except Exception:
        return 0.0



def _resolve_tz(tz_name):
    """v4.269 — fuseau horaire de l utilisateur (transmis par le navigateur),
    UTC si inconnu ou invalide."""
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(tz_name), tz_name
        except Exception:
            pass
    return timezone.utc, "UTC"


def _local_time(iso_str, tz):
    if not iso_str:
        return ""
    try:
        return datetime.fromisoformat(iso_str).astimezone(tz).strftime("%d/%m/%Y %H:%M:%S")
    except (TypeError, ValueError):
        return ""


_SIM_LABEL = {"entree": "revenu a l entree", "sl": "SL touche", "aucun": "ni l un ni l autre (2 h)"}


def _fr(v, nd=4):
    """Nombre au format Excel francais (virgule decimale), vide si inconnu."""
    if v is None:
        return ""
    try:
        return f"{float(v):.{nd}f}".replace(".", ",")
    except (TypeError, ValueError):
        return ""


def _export_row(t, tz=timezone.utc):
    sign = 1 if t.get("action") == "LONG" else -1
    entry, exit_p = t.get("entry_price"), t.get("exit_price")
    lev = t.get("leverage") or 1
    E = t.get("size_usd")
    notional = E * lev if E else None
    try:
        opened = datetime.fromisoformat(t["created_at"])
        closed = datetime.fromisoformat(t["closed_at"]) if t.get("closed_at") else None
        duration = round((closed - opened).total_seconds() / 60, 1) if closed else None
    except (TypeError, ValueError, KeyError):
        duration = None
    move_pct = sign * (exit_p - entry) / entry * 100 if entry and exit_p else None
    fees_est = notional * _ROUND_TRIP_FEE_RATE if notional else None
    is_live = t.get("trade_mode") == "live"
    fees_used = t.get("fees_real") if t.get("fees_real") is not None else fees_est
    if is_live and t.get("pnl_real_hl") is not None and t.get("fees_real") is not None:
        pnl_net, net_src = t["pnl_real_hl"] - t["fees_real"], "reel Hyperliquid"
    elif t.get("pnl") is not None and fees_est is not None:
        pnl_net, net_src = t["pnl"] - fees_est, ("estime" if is_live else "estime (si live)")
    else:
        pnl_net, net_src = None, ""

    def after(p):
        return sign * (p - exit_p) / exit_p * 100 if p and exit_p else None
    best_60 = None
    back_to_entry = ""
    if exit_p and t.get("high_60m") is not None and t.get("low_60m") is not None:
        best_60 = (t["high_60m"] - exit_p) / exit_p * 100 if sign > 0 else (exit_p - t["low_60m"]) / exit_p * 100
        if entry and move_pct is not None and move_pct < 0:  # utile pour les pertes (SL trop serre ?)
            back_to_entry = "oui" if (t["high_60m"] >= entry if sign > 0 else t["low_60m"] <= entry) else "non"
    best_from_entry = None
    if entry and t.get("high_60m") is not None and t.get("low_60m") is not None:
        best_from_entry = (t["high_60m"] - entry) / entry * 100 if sign > 0 else (entry - t["low_60m"]) / entry * 100
    return [
        t.get("id"), _EXPORT_STRATEGY_LABEL.get(t.get("strategy"), t.get("strategy") or ""),
        t.get("coin", ""), t.get("action", ""), t.get("trade_mode") or "",
        _local_time(t.get("created_at"), tz), _local_time(t.get("closed_at"), tz), _fr(duration, 1),
        t.get("reason") or ("ouvert" if not t.get("closed_at") else ""),
        _fr(t.get("confidence"), 1), _fr(lev, 0), _fr(E, 2), _fr(notional, 2),
        _fr(entry, 6), _fr(exit_p, 6), t.get("exit_price_source") or "",
        _fr(move_pct, 3), _fr(t.get("peak_pnl_pct"), 3), _fr(t.get("pnl"), 4),
        _fr(fees_used, 4), "reels" if t.get("fees_real") is not None else (("estimes" if is_live else "estimes (si live)") if fees_used is not None else ""),
        _fr(t.get("pnl_real_hl"), 4), _fr(pnl_net, 4), net_src,
        _fr(t.get("price_after_30m"), 6), _fr(after(t.get("price_after_30m")), 3),
        _fr(t.get("price_after_60m"), 6), _fr(after(t.get("price_after_60m")), 3),
        _fr(best_60, 3), back_to_entry,
        _SIM_LABEL.get(t.get("sim_sl_075"), ""), _SIM_LABEL.get(t.get("sim_sl_100"), ""), _SIM_LABEL.get(t.get("sim_sl_150"), ""),
        _SIM_LABEL.get(t.get("sim_sl_200"), ""), _fr(t.get("sl_back_min"), 1), _fr(t.get("sl_mae_pct"), 3), _fr(t.get("sl_mark_120_pct"), 3),
        t.get("followup_status") or ("en attente" if t.get("closed_at") else ""),
        (t.get("entry_reasons") or "").replace(";", ","),
        _fr(t.get("vol_ratio"), 2), _fr(t.get("activity_ratio"), 2), _fr(t.get("flow_at_entry"), 2), _fr(t.get("spread_at_entry"), 4),
        t.get("trade_uid") or "",
        {1: "oui", 0: "non"}.get(t.get("mtf_trend_intact_at_close"), ""),  # v4.310
        # v4.342 — chemin du PnL pendant le trade + mouvement MAX depuis l ENTREE jusqu a 1 h apres la sortie
        _fr(t.get("pnl_min_pct"), 3), _fr(t.get("pnl_min_after_touch_pct"), 3), _fr(t.get("peak_at_min_after_pct"), 3),
        _fr(t.get("touch_delay_sec"), 0), {1: "oui", 0: "non (partiel)"}.get(t.get("path_complete"), ""),
        _fr(best_from_entry, 3),
    ]


_EXPORT_HEADER = [
    "id", "mode", "actif", "sens", "paper/live", "ouverture (Paris)", "fermeture (Paris)", "duree (min)",
    "motif de sortie", "confiance %", "levier", "marge E ($)", "notionnel ($)",
    "prix entree", "prix sortie", "source prix sortie", "mouvement de prix %", "pic %", "PnL brut ($)",
    "frais ($)", "type frais", "PnL Hyperliquid hors frais ($)", "PnL net ($)", "source PnL net",
    "prix +30 min", "evolution +30 min % (dans le sens du trade)",
    "prix +60 min", "evolution +60 min % (dans le sens du trade)",
    "meilleur mouvement dans l heure suivant la sortie %", "trade perdant : prix revenu a l entree dans l heure",
    "si SL a 0,75 % : issue", "si SL a 1 % : issue", "si SL a 1,5 % : issue",
    "si SL a 2 % : issue", "apres SL : minutes avant retour a l entree", "apres SL : pire recul depuis l entree avant retour %",
    "apres SL : prix 2 h apres vs entree %",
    "statut du suivi", "raisons d entree",
    "volatilite a l entree (x habitude)", "activite a l entree (x habitude)", "flux a l entree", "spread a l entree %",
    "identifiant trade",
    "tendance H4 encore intacte a la sortie (top-down)",  # v4.310
    "PnL minimal pendant le trade %", "PnL minimal APRES avoir touche +0,5 %", "pic atteint au moment de ce minimum %",
    "delai jusqu a +0,5 % (s)", "suivi complet du trade",
    "mouvement max depuis l ENTREE jusqu a 1 h apres la sortie % (dans le sens du trade)",  # v4.342
]


# ─────────────────────────────────────────────────────────────────────────
#  v4.290 — ANALYSE STATISTIQUE DES STOP LOSS (elargir le SL ? patienter ?)
# ─────────────────────────────────────────────────────────────────────────
_SL_LEVELS = (("0,75 %", "sim_sl_075", 0.75), ("1 %", "sim_sl_100", 1.0), ("1,5 %", "sim_sl_150", 1.5), ("2 %", "sim_sl_200", 2.0))


def _pctl(values, q):
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def _sl_analysis(days=None):
    rows = [t for t in db.get_trades_for_export(days=days)
            if t.get("closed_at") and (t.get("reason") or "").upper().startswith(("STOP LOSS", "SL "))
            and (t.get("sim2_status") or "").startswith("ok")]
    groups = {}
    for t in rows:
        groups.setdefault(_EXPORT_STRATEGY_LABEL.get(t.get("strategy"), t.get("strategy")), []).append(t)
    if len(groups) > 1:
        groups["Tous les modes"] = rows
    out = []
    for mode, ts in groups.items():
        n = len(ts)
        backs = [t["sl_back_min"] for t in ts if t.get("sl_back_min") is not None]
        maes_back = [t["sl_mae_pct"] for t in ts if t.get("sl_back_min") is not None and t.get("sl_mae_pct") is not None]
        actual = []
        for t in ts:
            sign = 1 if t.get("action") == "LONG" else -1
            if t.get("entry_price") and t.get("exit_price"):
                actual.append(sign * (t["exit_price"] - t["entry_price"]) / t["entry_price"] * 100)
        actual_total = sum(actual)
        levels = []
        for label, col, pct in _SL_LEVELS:
            back = sum(1 for t in ts if t.get(col) == "entree")
            hit = sum(1 for t in ts if t.get(col) == "sl")
            none = [t for t in ts if t.get(col) == "aucun"]
            simulated = -pct * hit + sum(max(t.get("sl_mark_120_pct") or 0.0, -pct) for t in none)
            levels.append({"sl": label, "revenu_entree": back, "sl_touche": hit, "ni_l_un_ni_l_autre": len(none),
                           "pct_revenu_entree": round(back / n * 100, 1) if n else None,
                           "resultat_simule_pts": round(simulated, 2), "resultat_reel_pts": round(actual_total, 2),
                           "gain_estime_pts": round(simulated - actual_total, 2)})
        out.append({
            "mode": mode, "nb_sl": n,
            "retour_entree_30min_pct": round(sum(1 for b in backs if b <= 30) / n * 100, 1) if n else None,
            "retour_entree_60min_pct": round(sum(1 for b in backs if b <= 60) / n * 100, 1) if n else None,
            "retour_entree_120min_pct": round(len(backs) / n * 100, 1) if n else None,
            "delai_median_retour_min": _pctl(backs, 0.5),
            "delai_p75_retour_min": _pctl(backs, 0.75),
            "recul_median_avant_retour_pct": _pctl(maes_back, 0.5),
            "recul_p75_avant_retour_pct": _pctl(maes_back, 0.75),
            "recul_p90_avant_retour_pct": _pctl(maes_back, 0.9),
            "niveaux": levels,
        })
    return out


@app.get("/api/stats/sl-analysis")
def sl_analysis(days: Optional[int] = Query(None, ge=1, le=3650), email: str = Depends(require_user)):
    return {"days": days, "modes": _sl_analysis(days)}


@app.get("/api/export/sl-analysis.csv")
def export_sl_analysis(days: Optional[int] = Query(None, ge=1, le=3650), email: str = Depends(require_user)):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["mode", "nb SL analyses", "revenu a l entree en 30 min %", "en 60 min %", "en 2 h %",
                "delai median de retour (min)", "delai 75e centile (min)",
                "pire recul median avant retour %", "75e centile %", "90e centile %",
                "SL simule", "revenu a l entree d abord", "SL simule touche", "ni l un ni l autre",
                "% revenu a l entree", "resultat reel des SL (pts de %)", "resultat simule (pts de %)", "gain estime (pts de %)"])
    for m in _sl_analysis(days):
        for lv in m["niveaux"]:
            w.writerow([m["mode"], m["nb_sl"], _fr(m["retour_entree_30min_pct"], 1), _fr(m["retour_entree_60min_pct"], 1),
                        _fr(m["retour_entree_120min_pct"], 1), _fr(m["delai_median_retour_min"], 1), _fr(m["delai_p75_retour_min"], 1),
                        _fr(m["recul_median_avant_retour_pct"], 3), _fr(m["recul_p75_avant_retour_pct"], 3), _fr(m["recul_p90_avant_retour_pct"], 3),
                        lv["sl"], lv["revenu_entree"], lv["sl_touche"], lv["ni_l_un_ni_l_autre"], _fr(lv["pct_revenu_entree"], 1),
                        _fr(lv["resultat_reel_pts"], 2), _fr(lv["resultat_simule_pts"], 2), _fr(lv["gain_estime_pts"], 2)])
    stamp = datetime.now().strftime("%Y-%m-%d_%Hh%M")
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="analyse_stop_loss_{stamp}.csv"'})


@app.get("/api/export/accumulation-trades.csv")
def export_accumulation_trades(days: Optional[int] = Query(None, ge=1, le=3650),
                               tz: Optional[str] = Query(None, max_length=64),
                               email: str = Depends(require_user)):
    """v4.265 — Suivi complet des trades Spot-Accum, Accumulation, Funding et (v4.323) Forex, au format
    CSV lisible directement par Excel (separateur ;, virgule decimale).
    Les colonnes +30/+60 min se remplissent automatiquement environ une
    heure apres chaque fermeture (bougies Hyperliquid) ; pour le live, frais
    et PnL reels proviennent des remplissages Hyperliquid."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    tzinfo, tz_label = _resolve_tz(tz)
    header = [h.replace("(Paris)", f"({tz_label})") for h in _EXPORT_HEADER]
    w.writerow(header)
    for t in db.get_trades_for_export(days=days):
        w.writerow(_export_row(t, tzinfo))
    stamp = datetime.now(tzinfo).strftime("%Y-%m-%d_%Hh%M")
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="suivi_trades_{stamp}.csv"'})


@app.get("/api/stats/streaks")
def get_streaks(strategy: str = Query(..., pattern="^(funding_contrarian|spot_accumulation|accumulation|forex)$"),
                email: str = Depends(require_user)):
    """v4.316/v4.318 — SUR DEMANDE EXPLICITE : detecte la plus longue serie de
    gains consecutifs et la plus longue serie de pertes consecutives, et
    compare les conditions moyennes a l entree entre les deux — flux,
    volatilite/activite relatives, spread, score de confiance, heure UTC,
    repartition par actif. v4.318 : generalise a n importe laquelle des 3
    strategies top-down/funding (auparavant reserve a Funding Contrarian
    seul) — meme logique, un seul endpoint parametre par `strategy`."""
    trades = [t for t in db.get_all_closed_trades() if t.get("strategy") == strategy and t.get("pnl") is not None]
    trades.sort(key=lambda t: t.get("closed_at") or t.get("created_at") or "")

    streaks = []
    current = None
    for t in trades:
        is_win = _row_pnl(t) > 0          # v4.355 : gagnant = gagnant APRES frais (si FEES_IN_STATS)
        if current and current["is_win"] == is_win:
            current["trades"].append(t)
        else:
            current = {"is_win": is_win, "trades": [t]}
            streaks.append(current)
    win_streaks = [s for s in streaks if s["is_win"]]
    loss_streaks = [s for s in streaks if not s["is_win"]]
    longest_win = max(win_streaks, key=lambda s: len(s["trades"])) if win_streaks else None
    longest_loss = max(loss_streaks, key=lambda s: len(s["trades"])) if loss_streaks else None

    def summarize(streak):
        if not streak:
            return None
        rows = streak["trades"]

        # v4.326 — SUR DEMANDE EXPLICITE : nombre de trades REELLEMENT utilises
        # pour chaque moyenne (les colonnes d entree — flux, volatilite,
        # activite, spread — sont vides pour les trades ouverts avant leur
        # enregistrement : une moyenne calculee sur 1 trade sur 5 ne doit pas
        # se lire comme une moyenne de la serie entiere).
        sample_n = {}

        def avg(key):
            vals = [r.get(key) for r in rows if r.get(key) is not None]
            sample_n[key] = len(vals)
            return round(sum(vals) / len(vals), 3) if vals else None

        hour_counts = {}
        for r in rows:
            try:
                h = datetime.fromisoformat(r["created_at"]).hour
                hour_counts[h] = hour_counts.get(h, 0) + 1
            except (TypeError, ValueError, KeyError):
                pass
        coin_counts = {}
        for r in rows:
            c = r.get("coin")
            if c:
                coin_counts[c] = coin_counts.get(c, 0) + 1
        reason_counts = {}
        for r in rows:
            rs = r.get("reason") or "?"
            reason_counts[rs] = reason_counts.get(rs, 0) + 1
        return {
            "length": len(rows),
            "start": rows[0].get("created_at"),
            "end": rows[-1].get("closed_at"),
            "total_pnl": round(sum(_row_pnl(r) for r in rows), 4),
            "avg_confidence": avg("confidence"),
            "avg_flow_at_entry": avg("flow_at_entry"),
            "avg_vol_ratio": avg("vol_ratio"),
            "avg_activity_ratio": avg("activity_ratio"),
            "avg_spread_at_entry": avg("spread_at_entry"),
            "avg_peak_pnl_pct": avg("peak_pnl_pct"),
            "sample_n": sample_n,  # v4.326 : {colonne: nb de trades avec une valeur}
            "hour_distribution_utc": dict(sorted(hour_counts.items())),
            "coin_distribution": dict(sorted(coin_counts.items(), key=lambda x: -x[1])),
            "reason_distribution": reason_counts,
            "trades": [{"id": r.get("id"), "coin": r.get("coin"), "action": r.get("action"), "pnl": r.get("pnl"), "pnl_net": round(_row_pnl(r), 4),
                       "reason": r.get("reason"), "created_at": r.get("created_at"), "closed_at": r.get("closed_at")}
                      for r in rows],
        }

    return {
        "strategy": strategy,
        "total_trades_closed": len(trades),
        "n_win_streaks": len(win_streaks),
        "n_loss_streaks": len(loss_streaks),
        "longest_win_streak": summarize(longest_win),
        "longest_loss_streak": summarize(longest_loss),
    }


@app.get("/api/stats/entry-funnel")
def get_entry_funnel(days: int = Query(7, ge=1, le=30), email: str = Depends(require_user)):
    """v4.330 — SUR DEMANDE EXPLICITE : entonnoir d entree du top-down, par jour
    UTC. Chaque compte = un actif sur une fenetre de 15 min ou l etape a ete
    atteinte au moins une fois (alimente par bot_engine._funnel_note, lecture
    seule). Etapes : eval, tendance, zone, signal, signal_flux (zone + signal
    M15 + flux favorable ou non mesure), h1, candidat ; et nt_* = memes
    alignements mesures quand la tendance H4 bloquait."""
    today = datetime.now(timezone.utc).date()
    out = {}
    for m in ("spot_accumulation", "accumulation"):
        rows = []
        for i in range(days):
            d = (today - timedelta(days=i)).isoformat()
            raw = db.get_meta(f"funnel:{d}:{m}")
            try:
                cnt = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                cnt = {}
            try:
                ass = json.loads(db.get_meta(f"funnel_assets:{d}:{m}") or "{}")
            except (TypeError, ValueError):
                ass = {}
            try:
                rrs = json.loads(db.get_meta(f"funnel_rr:{d}:{m}") or "[]")
            except (TypeError, ValueError):
                rrs = []
            rows.append({"day": d, "counts": cnt, "assets": ass, "rr": rrs})
        out[m] = rows
    return {"days": days, "modes": out}


@app.get("/api/stats/blocked-signals")
def get_blocked_signals(days: int = Query(7, ge=1, le=30), email: str = Depends(require_user)):
    """v4.338 — SUR DEMANDE EXPLICITE : que devient un signal BLOQUE par un filtre ?
    Pour chaque signal complet (zone + signal M15) arrete par un filtre, on regarde
    2 h plus tard (bougies M15) si le prix a touche +1R avant le SL, le SL d abord,
    l objectif, ou ni l un ni l autre — avec SL/objectif hypothetiques identiques
    aux vrais trades. La ligne "candidat" (trades reellement pris) sert de reference.
    Alimente par bot_engine._blocked_note / _blocked_followups_if_due (lecture seule)."""
    today = datetime.now(timezone.utc).date()
    out = {}
    for m in ("spot_accumulation", "accumulation", "funding_contrarian"):   # v4.346 : + Funding
        gates = {}
        for i in range(days):
            d = (today - timedelta(days=i)).isoformat()
            try:
                agg = json.loads(db.get_meta(f"blocked_agg:{d}:{m}") or "{}")
            except (TypeError, ValueError):
                agg = {}
            for g, v in agg.items():
                t = gates.setdefault(g, {"n": 0, "sl": 0, "r1": 0, "tp": 0, "none": 0, "amb": 0,
                                         "mfe": [], "mae": [], "fin": [], "assets": {}})
                for k in ("n", "sl", "r1", "tp", "none", "amb"):
                    t[k] += v.get(k, 0)
                for k in ("mfe", "mae", "fin"):
                    t[k] += v.get(k, [])
                for e in v.get("ev", []):
                    t["assets"].setdefault(e["t"], 0)
                    t["assets"][e["t"]] += 1

        def med(a):
            a = sorted(a)
            return round(a[len(a) // 2], 3) if a else None

        out[m] = {g: {"n": t["n"], "sl": t["sl"], "r1": t["r1"], "tp": t["tp"], "none": t["none"], "amb": t["amb"],
                      "mfe_med": med(t["mfe"]), "mae_med": med(t["mae"]), "fin_med": med(t["fin"]),
                      "assets": sorted(t["assets"], key=lambda a: -t["assets"][a])}
                  for g, t in gates.items()}
    try:
        pending = len(json.loads(db.get_meta("blocked_pending") or "[]"))
    except (TypeError, ValueError):
        pending = 0
    return {"days": days, "modes": out, "pending": pending}


# ───────────────── v4.345 — TABLEAU DE BORD D OBJECTIF (lecture seule) ─────────────────
# Sur demande : l objectif est d avoir plus de trades POSITIFS, au sens du resultat net. La part de
# trades positifs necessaire pour que la moyenne apres frais soit nulle depend de ce que gagnent les
# gagnants, de ce que perdent les perdants et des frais : necessaires = (perte + frais) / (gain + perte).
# Toutes les valeurs sont des mouvements de PRIX en % (sans levier), comme dans l export de suivi.
def _objective_group_key(t):
    strat = t.get("strategy") or ""
    label = _EXPORT_STRATEGY_LABEL.get(strat, strat or "?")
    if strat in ("spot_accumulation", "accumulation"):
        if (t.get("timeframe") or "") == "SWING_D1H4":          # v4.359 : trades du profil Swing, a part
            return f"{label} (swing)"
        r = (t.get("reason") or "").lower()
        er = (t.get("entry_reasons") or "").lower()
        td = ("top-down" in r) or ("zone opposee" in r) or ("top-down" in er)
        return f"{label} ({'top-down' if td else 'ancien moteur'})"
    return label


def _objective_stats(trades, fee_pct, takeoff_pct):
    import statistics as _st

    def med(a):
        return round(_st.median(a), 3) if a else None

    recs = []
    for t in trades:
        entry, ex = t.get("entry_price"), t.get("exit_price")
        if not entry or not ex or not t.get("closed_at"):
            continue
        sign = 1 if t.get("action") == "LONG" else -1
        notional = (t.get("size_usd") or 0) * (t.get("leverage") or 1)
        fees = _trade_fee_usd(t)
        def after(p):
            return sign * (p - ex) / ex * 100 if p else None
        recs.append({
            "g": _objective_group_key(t), "pct": sign * (ex - entry) / entry * 100,
            "peak": t.get("peak_pnl_pct") or 0.0, "usd": t.get("pnl") or 0.0, "fees": fees,
            "reason": (t.get("reason") or "?").strip(), "e30": after(t.get("price_after_30m")),
            "e60": after(t.get("price_after_60m")),
        })

    def stats(rs, with_reasons=True):
        n = len(rs)
        wins = [r for r in rs if r["pct"] > 0]
        losses = [r for r in rs if r["pct"] <= 0]
        out = {"n": n, "wins": len(wins), "win_rate": round(len(wins) / n * 100, 1),
               "mean_pct": round(sum(r["pct"] for r in rs) / n, 3), "small": n < 30}
        aw = sum(r["pct"] for r in wins) / len(wins) if wins else None
        al = -sum(r["pct"] for r in losses) / len(losses) if losses else None
        out["avg_win"] = round(aw, 3) if aw is not None else None
        out["avg_loss"] = round(-al, 3) if al is not None else None
        if aw is not None and al is not None and (aw + al) > 0:
            needed = (al + fee_pct) / (aw + al) * 100
            out["needed"] = round(needed, 1)
            out["unreachable"] = needed > 100     # les frais depassent le gain moyen : aucun taux de reussite ne suffit
            out["gap"] = round(out["win_rate"] - needed, 1)
            out["value_per_point"] = round((aw + al) / 100, 4)
        else:
            out["needed"] = out["gap"] = out["value_per_point"] = None
        out["net_pct"] = round(out["mean_pct"] - fee_pct, 3)
        out["takeoff"] = round(sum(1 for r in rs if r["peak"] >= takeoff_pct) / n * 100, 1)
        out["dead_losers"] = (round(sum(1 for r in losses if r["peak"] < takeoff_pct) / len(losses) * 100, 1) if losses else None)
        cap = [min(r["pct"] / r["peak"], 1.0) for r in wins if r["peak"] > 0.2]
        out["capture"] = round(_st.median(cap) * 100, 0) if cap else None
        e30 = [r["e30"] for r in wins if r["e30"] is not None]
        e60 = [r["e60"] for r in wins if r["e60"] is not None]
        out["after30"], out["after60"] = med(e30), med(e60)
        out["after60_up"] = round(sum(1 for e in e60 if e > 0) / len(e60) * 100, 0) if e60 else None
        out["after_n"] = len(e60)
        out["usd_gross"] = round(sum(r["usd"] for r in rs), 3)
        out["usd_net"] = round(sum(r["usd"] - r["fees"] for r in rs), 3)
        if with_reasons:
            by = {}
            for r in rs:
                by.setdefault(r["reason"], []).append(r)
            rows = [{"reason": k, "n": len(v), "mean_pct": round(sum(x["pct"] for x in v) / len(v), 3),
                     "usd": round(sum(x["usd"] for x in v), 3)} for k, v in by.items()]
            out["reasons"] = sorted(rows, key=lambda x: -abs(x["usd"]))[:8]
        return out

    groups = {}
    for r in recs:
        groups.setdefault(r["g"], []).append(r)
    res = [{"group": g, **stats(rs)} for g, rs in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    total = {"group": "Tous modes", **stats(recs, with_reasons=False)} if recs else None
    return res, total


@app.get("/api/stats/objective")
def get_objective(days: int = Query(7, ge=0, le=365), where: str = Query("all", pattern="^(all|paper|live)$"),
                  takeoff: float = Query(0.5, ge=0.05, le=5.0), email: str = Depends(require_user)):
    """v4.345 — tableau de bord d objectif : par mode, la part de trades positifs comparee a celle
    necessaire pour un resultat net nul, le taux de decollage (pic >= seuil), la part du pic conservee
    et l evolution du prix apres la sortie d un gagnant. Lecture seule, independant du point de
    reinitialisation des statistiques (la periode est choisie explicitement). days=0 : tout."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat() if days else None
    trades = db.get_all_closed_trades(since=since)
    if where != "all":
        trades = [t for t in trades if (t.get("trade_mode") or "paper") == where]
    fee_pct = float(cfg.get("FEE_ROUND_TRIP_PCT", _ROUND_TRIP_FEE_RATE * 100))      # v4.355 : un seul reglage de frais
    fee_src = f"reglage Frais aller-retour ({fee_pct} %) ; frais reels des trades live quand ils sont connus"
    groups, total = _objective_stats(trades, fee_pct, takeoff)
    return {"days": days, "where": where, "takeoff": takeoff, "fee_pct": fee_pct, "fee_source": fee_src,
            "groups": groups, "total": total}


# ───────────────── v4.347 — REJEU HISTORIQUE DES ENTREES (lecture seule) ─────────────────
_replay_job = rr.ReplayJob()


def _replay_fee_pct():
    """Frais aller-retour : mediane des frais reels des trades live si >= 20, sinon estimation."""
    fee = _ROUND_TRIP_FEE_RATE * 100
    try:
        real = [t["fees_real"] / ((t.get("size_usd") or 0) * (t.get("leverage") or 1)) * 100
                for t in db.get_all_closed_trades()
                if t.get("fees_real") is not None and (t.get("size_usd") or 0) > 0 and t.get("trade_mode") == "live"]
        if len(real) >= 20:
            real.sort()
            fee = round(real[len(real) // 2], 4)
    except Exception:
        pass
    return fee


@app.post("/api/research/replay/start")
def replay_start(days: int = Query(30, ge=7, le=40), email: str = Depends(require_user)):
    """Lance le rejeu historique en arriere-plan (un seul a la fois). Ne passe aucun ordre, ne modifie
    aucun reglage. Telecharge des bougies publiques a debit bride (~6 minutes pour 29 actifs)."""
    assets = sorted({be.ticker_from_slot_key(s) for s in bot.cfg.get("SYMBOLS", [])})
    assets = [a for a in assets if not a.startswith("xyz:")]

    def done(res):
        try:
            db.set_meta("replay_last", json.dumps({"saved_at": time.time(), "result": res}))
        except Exception as e:
            print(f"[REJEU] sauvegarde impossible : {e}")

    started = _replay_job.start(bot.info, assets, days, _replay_fee_pct(), on_done=done)
    return {"started": started, "assets": len(assets), "days": days}


@app.post("/api/research/replay/cancel")
def replay_cancel(email: str = Depends(require_user)):
    _replay_job.cancel()
    return {"ok": True}


@app.get("/api/research/replay")
def replay_status(email: str = Depends(require_user)):
    """Etat du rejeu en cours, ou dernier resultat sauvegarde (survit a un redemarrage)."""
    st = _replay_job.status(with_result=True)
    if st["state"] == "idle":
        try:
            saved = json.loads(db.get_meta("replay_last") or "null")
        except (TypeError, ValueError):
            saved = None
        if saved:
            return {"state": "saved", "saved_at": saved.get("saved_at"), "result": saved.get("result"), "progress": st["progress"]}
    return st


# ───────────────── v4.348 — PROFIL D ACTIVITE (Spot-Accum / Accumulation) ─────────────────
# Sur demande : une configuration en un clic qui fait trader ces deux modes davantage, avec une taille
# reduite, SANS passer par de nouvelles statistiques. Les reglages precedents sont sauvegardes pour un retour
# en un clic. Ne concerne que le top-down (Spot-Accum / Accumulation) ; Funding et Forex ne sont pas touches.
_PROFILES = {
    "actif": {
        "label": "Actif prudent",
        "values": {
            "MTF_REQUIRE_REAL_TARGET_ZONE": 0,   # entrer meme sans zone opposee distincte : objectif synthetique a MTF_MIN_RR x le risque, + breakeven et verrou
            "MTF_RISK_PCT": 0.3,                 # 0,5 -> 0,3 % du capital risque par trade (plus de trades, plus petits)
            "SPOT_ACCUM_TREND_MODE": 1,          # longs aussi en tendance neutre (refus si structure H4 opposee)
            "ACCUMULATION_TREND_MODE": 2,        # shorts sur resistance H4 meme en tendance haussiere
        },
    },
}


_PROFILES["scalp"] = {
    "label": "Scalp Forex (paper)",
    "free": ["FOREX_SCALP_FEE_PCT", "FOREX_SCALP_MIN_NET_RR", "FOREX_SCALP_NOTIONAL_USD", "FOREX_SCALP_MAX_TRADES"],
    "values": {
        "FOREX_SCALP_ENABLED": 1,
        "FOREX_SCALP_NOTIONAL_USD": 30.0,
        "FOREX_SCALP_MAX_TRADES": 2,
        "FOREX_SCALP_MAX_HOLD_MIN": 20,
        "FOREX_SCALP_FEE_PCT": 0.089,
        "FOREX_SCALP_SLIPPAGE_PCT": 0.005,
        "FOREX_SCALP_MIN_NET_RR": 0.3,
        "FOREX_SCALP_MIN_TARGET_PCT": 0.15,
        "FOREX_SCALP_DAILY_LOSS_USD": 1.0,
    },
}
_PROFILES["swing"] = {
    "label": "Swing (tendance Daily, figures H4)",
    "free": ["MTF_REQUIRE_FLOW_CONFIRM", "MTF_MIN_FLOW_PRESSURE", "MTF_ZONE_MAX_WIDTH_ATR"],   # reglables a la main sans que le profil passe a "non applique"
    "values": {
        "MTF_USE_DAILY": 1,                    # tendance de fond ET zones sur bougies JOURNALIERES
        "MTF_USE_H4_LOWER": 1,                 # signal de retournement sur bougies H4
        "MTF_DOUBLE_PATTERN_ENABLED": 1,       # + double creux / double sommet
        "MTF_SIGNAL_MAX_AGE_SEC": 1800,        # entree dans les 30 min qui suivent la cloture H4 (prise de position chirurgicale)
        "MTF_TREND_PATH_ENABLED": 0,           # pas de chemin "mesure de mouvement" 1h
        "MTF_REQUIRE_H1_STRUCTURE": 0,         # la structure H1 n a plus de sens a cette echelle
        "MTF_REQUIRE_FLOW_CONFIRM": 1,         # flux de 3 min : VETO doux seulement (voir MTF_MIN_FLOW_PRESSURE)
        "MTF_MIN_FLOW_PRESSURE": -0.4,         # refus seulement si le flux est nettement contraire ; donnee absente = on laisse passer
        "MTF_REQUIRE_REAL_TARGET_ZONE": 1,     # objectif = vraie zone Daily opposee, sinon pas de trade
        "MTF_MIN_RR": 2.0,                     # gain/risque d au moins 2
        "MTF_MAX_RISK_PCT": 10.0,              # stop jusqu a 10 % du prix (stops larges, positions petites)
        "MTF_RISK_PCT": 0.5,                   # 0,5 % du capital risque par trade
        "SPOT_ACCUM_MAX_TRADES": 3,
        "ACCUMULATION_MAX_TRADES": 2,
        "SPOT_ACCUM_TREND_MODE": 0,            # long : tendance Daily haussiere ou repli
        "ACCUMULATION_TREND_MODE": 0,          # short : tendance Daily baissiere ou rebond
    },
}


def _profile_current(name):
    return {k: cfg.get(k, ADVANCED_SETTINGS[k]["default"]) for k in _PROFILES[name]["values"]}


def _profile_active(name):
    cur = _profile_current(name)
    free = set(_PROFILES[name].get("free", []))
    return all(abs(float(cur[k]) - float(v)) < 1e-9 for k, v in _PROFILES[name]["values"].items() if k not in free)


@app.get("/api/config/profile")
def get_profile(name: str = Query("actif", pattern="^(actif|swing|scalp)$"), email: str = Depends(require_user)):
    prof = _PROFILES[name]
    try:
        prev = json.loads(db.get_meta(f"profile_prev:{name}") or "null")
    except (TypeError, ValueError):
        prev = None
    # v4.348 — passage au reel : etat des deux modes et capacite reelle du compte (marge au levier x1)
    live_equity = getattr(bot, "live_equity_real", None)
    cap = float(cfg.get("MTF_MAX_NOTIONAL_USD", 30.0))
    risk = float(cfg.get("MTF_RISK_PCT", 0.5))
    typical_stop = 2.0            # % du prix : ordre de grandeur des stops top-down observes (1,9 a 2,8 %)
    typical = min(cap, live_equity * risk / typical_stop) if live_equity else None
    live = {"equity": live_equity, "cap": cap, "risk_pct": risk, "typical_stop_pct": typical_stop,
            "typical_notional": round(typical, 1) if typical else None,
            "positions_by_margin": int(live_equity // typical) if (live_equity and typical) else None,
            "hl_configured": bool(cfg.get("WALLET_ADDRESS") and cfg.get("PRIVATE_KEY")),
            "funding_live": bool(bot._effective_mode("funding_contrarian") == "live" and cfg.get("FUNDING_MODE_LIVE_ALLOWED"))}
    modes = {sname: bot._effective_mode(sname) for sname in ("spot_accumulation", "accumulation")}
    return {"name": name, "label": prof["label"], "values": prof["values"], "current": _profile_current(name),
            "active": _profile_active(name), "previous": prev,
            "labels": {k: ADVANCED_SETTINGS[k]["label"] for k in prof["values"]},
            "modes": modes, "live": live}


@app.post("/api/config/profile/apply")
def apply_profile(name: str = Query("actif", pattern="^(actif|swing|scalp)$"), email: str = Depends(require_user)):
    prof = _PROFILES[name]
    if not _profile_active(name):
        db.set_meta(f"profile_prev:{name}", json.dumps({"saved_at": time.time(), "values": _profile_current(name)}))
    applied = {}
    for k, v in prof["values"].items():
        ok, clean = _coerce_advanced_value(k, v)
        if not ok:
            raise HTTPException(status_code=400, detail=f"{k} : {clean}")
        _apply_and_persist(k, clean)
        applied[k] = clean
    return {"ok": True, "applied": applied}


@app.post("/api/config/profile/restore")
def restore_profile(name: str = Query("actif", pattern="^(actif|swing|scalp)$"), email: str = Depends(require_user)):
    try:
        prev = json.loads(db.get_meta(f"profile_prev:{name}") or "null")
    except (TypeError, ValueError):
        prev = None
    vals = (prev or {}).get("values") or {k: ADVANCED_SETTINGS[k]["default"] for k in _PROFILES[name]["values"]}
    restored = {}
    for k, v in vals.items():
        if k not in ADVANCED_SETTINGS:
            continue
        ok, clean = _coerce_advanced_value(k, v)
        if ok:
            _apply_and_persist(k, clean)
            restored[k] = clean
    return {"ok": True, "restored": restored, "from_saved": bool(prev)}


# ───────────────── v4.349 — ENREGISTREUR DE FLUX + FICHE ACTIF (lecture seule) ─────────────────
@app.get("/api/research/flow/status")
def flow_status_ep(email: str = Depends(require_user)):
    """Etat de l enregistreur de flux acheteur/vendeur (tranches de 5 minutes par actif)."""
    now = time.time()
    st = db.flow_status(int(now * 1000))
    rec = getattr(bot, "flow_recorder", None)
    live = None
    if rec is not None:
        live = {"trades_seen": rec.stats["trades"], "dupes": rec.stats["dupes"], "bad": rec.stats["bad"],
                "open_buckets": len(rec.cur), "pending_rows": len(rec.closed)}
    return {"enabled": bool(bot.cfg.get("FLOW_RECORDER_ENABLED", 1)), "ws_alive": (now - getattr(bot, "_ws_trades_last_any", 0)) < 90,
            "keep_days": bot.cfg.get("FLOW_RECORDER_KEEP_DAYS", 120), "big_usd": bot.cfg.get("FLOW_RECORDER_BIG_TRADE_USD", 5000.0),
            "live": live, "db": st, "now_ms": int(now * 1000)}


@app.get("/api/research/flow/export.csv")
def flow_export_ep(days: int = Query(7, ge=1, le=120), what: str = Query("bars", pattern="^(bars|alive|fp|book)$"),
                   email: str = Depends(require_user)):
    """Export CSV des tranches de flux (what=bars) ou des tranches ou l enregistreur etait actif (what=alive)."""
    import csv
    import io
    since = int((time.time() - days * 86400) * 1000)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    fr = lambda v, d=2: "" if v is None else (str(round(v, d)).replace(".", ",") if isinstance(v, float) else v)
    iso = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
    if what == "book":      # v4.639 : carnet d ordres agrege par tranche de 5 min (BTC / ETH / PAXG)
        w.writerow(["actif", "debut tranche (UTC)", "t0 (ms)", "echantillons", "desequilibre 0,10 %", "desequilibre 0,25 %", "desequilibre toute profondeur",
                    "desequilibre 5 premiers niveaux", "profondeur couverte (%)", "liquidite acheteuse < 0,25 % ($)", "liquidite vendeuse < 0,25 % ($)",
                    "part du plus gros mur", "distance du mur (%)", "murs disparus (non touches)", "murs atteints", "prix milieu"])
        for r_ in db.book_rows(since):
            w.writerow([r_[0], iso(r_[1]), r_[1]] + [("" if v is None else fr(v, 6)) for v in r_[2:]])
    elif what == "fp":      # v4.635 : empreinte par niveau de prix (BTC / ETH / PAXG), une ligne par niveau et par tranche de 5 min
        import json as _json
        w.writerow(["actif", "debut tranche (UTC)", "t0 (ms)", "niveau", "prix du niveau", "achats ($)", "ventes ($)", "net (achats-ventes)"])
        for tk_, t0_, bp_, base_, lv_ in db.flow_fp_rows(since):
            try:
                for kk, (bb, ss) in sorted(_json.loads(lv_).items(), key=lambda x: int(x[0])):
                    w.writerow([tk_, iso(t0_), t0_, int(kk), fr(base_ * (1 + int(kk) * bp_ / 100.0), 6), bb, ss, bb - ss])
            except Exception:
                continue
    elif what == "alive":
        w.writerow(["debut tranche (UTC)", "t0 (ms)"])
        with db._lock, db._connect() as conn:
            for r in conn.execute("SELECT t0 FROM flow_5m_alive WHERE t0 >= ? ORDER BY t0", (since,)).fetchall():
                w.writerow([iso(r["t0"]), r["t0"]])
    else:
        w.writerow(["actif", "debut tranche (UTC)", "t0 (ms)", "nb achats", "nb ventes", "achats ($)", "ventes ($)", "gros achats ($)",
                    "gros ventes ($)", "plus grosse transaction ($)", "prix ouverture", "prix haut", "prix bas", "prix cloture",
                    "desequilibre (achats-ventes)/(achats+ventes)"])
        for r in db.flow_export_rows(since):
            tot = (r[4] or 0) + (r[5] or 0)
            w.writerow([r[0], iso(r[1]), r[1], r[2], r[3], fr(r[4]), fr(r[5]), fr(r[6]), fr(r[7]), fr(r[8]),
                        fr(r[9], 8), fr(r[10], 8), fr(r[11], 8), fr(r[12], 8), fr(((r[4] or 0) - (r[5] or 0)) / tot, 4) if tot else ""])
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%Hh%M")
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="flux_{what}_{stamp}.csv"'})


_cards_job = ac.CardsJob()


def _asset_bot_history():
    """Resultats reels du bot par actif (tous modes, toute la base) : taille de l echantillon incluse."""
    out = {}
    for t in db.get_all_closed_trades():
        coin, entry, ex = t.get("coin"), t.get("entry_price"), t.get("exit_price")
        if not coin or not entry or not ex:
            continue
        sign = 1 if t.get("action") == "LONG" else -1
        pct = sign * (ex - entry) / entry * 100
        e = out.setdefault(coin, {"n": 0, "wins": 0, "usd": 0.0, "sum_pct": 0.0, "take": 0, "groups": {}, "last": None})
        e["n"] += 1
        e["wins"] += 1 if pct > 0 else 0
        e["usd"] += t.get("pnl") or 0.0
        e["fees"] = e.get("fees", 0.0) + _trade_fee_usd(t)          # v4.355
        e["sum_pct"] += pct
        e["take"] += 1 if (t.get("peak_pnl_pct") or 0) >= 0.5 else 0
        g = e["groups"].setdefault(_objective_group_key(t), {"n": 0, "wins": 0, "usd": 0.0})
        g["n"] += 1
        g["wins"] += 1 if pct > 0 else 0
        g["usd"] += t.get("pnl") or 0.0
        ca = t.get("closed_at")
        if ca and (e["last"] is None or ca > e["last"]):
            e["last"] = ca
    res = {}
    for coin, e in out.items():
        n = e["n"]
        res[coin] = {"n": n, "win_rate": round(e["wins"] / n * 100, 0), "usd": round(e["usd"], 2),
                     "usd_net": round(e["usd"] - e["fees"], 2), "fees": round(e["fees"], 2), "fees_on": _fees_on(),
                     "mean_pct": round(e["sum_pct"] / n, 3), "takeoff": round(e["take"] / n * 100, 0), "small": n < 30,
                     "last": e["last"], "groups": sorted(({"group": g, "n": v["n"], "win_rate": round(v["wins"] / v["n"] * 100, 0),
                                                           "usd": round(v["usd"], 2)} for g, v in e["groups"].items()),
                                                         key=lambda x: -x["n"])[:3]}
    return res


@app.post("/api/research/cards/start")
def cards_start(days: int = Query(30, ge=14, le=40), email: str = Depends(require_user)):
    """Calcule les fiches actifs a partir des bougies (arriere-plan, ~6 minutes pour 29 actifs, debit bride)."""
    assets = sorted({be.ticker_from_slot_key(s) for s in bot.cfg.get("SYMBOLS", [])})
    assets = [a for a in assets if not a.startswith("xyz:")]

    def done(res):
        try:
            db.set_meta("cards_last", json.dumps({"saved_at": time.time(), "result": res}))
        except Exception as e:
            print(f"[FICHES] sauvegarde impossible : {e}")

    return {"started": _cards_job.start(bot.info, assets, days, on_done=done), "assets": len(assets), "days": days}


@app.post("/api/research/cards/cancel")
def cards_cancel(email: str = Depends(require_user)):
    _cards_job.cancel()
    return {"ok": True}


@app.get("/api/research/cards")
def cards_status(email: str = Depends(require_user)):
    """Etat du calcul, derniere fiche enregistree, et resultats du bot par actif (toujours a jour)."""
    st = _cards_job.status(with_result=True)
    out = {"state": st["state"], "progress": st["progress"], "error": st["error"], "history": _asset_bot_history()}
    if st["state"] == "done":
        out["result"] = st["result"]
    elif st["state"] == "idle":
        try:
            saved = json.loads(db.get_meta("cards_last") or "null")
        except (TypeError, ValueError):
            saved = None
        if saved:
            out.update({"state": "saved", "saved_at": saved.get("saved_at"), "result": saved.get("result")})
    return out


# ───────────────── v4.353 — SCALP FOREX : diagnostic, etat, statistiques du journal, export ─────────────────
def _scalp_diag_line(ticker, state):
    """Ligne du diagnostic par actif (None si le scalp n est pas concerne)."""
    try:
        if not cfg.get("FOREX_SCALP_ENABLED", 0) or ticker not in cfg.get("FOREX_SCALP_SYMBOLS", ["xyz:EUR", "xyz:JPY", "xyz:KRW", "PAXG"]):
            return None
        sn = getattr(state, "scalp_snapshot", None)
        if not sn:
            return "pas encore evalue"
        parts = [sn.get("blocker") or "setup valide ce cycle (voir le journal)"]
        if sn.get("bias"):
            parts.append(f"biais 15 min {sn['bias']}")
        if sn.get("levels"):
            parts.append("niveaux proches : " + " ; ".join(f"{p:g} {k} (w{w})" for p, k, w in sn["levels"]))
        return " · ".join(parts)
    except Exception as e:
        return f"indisponible ({e})"


def _supsw_diag_line(ticker, state):
    """Ligne du diagnostic par actif pour le Swing Support (None si non concerne)."""
    try:
        if not cfg.get("SUPSW_ENABLED", 0) or ticker not in cfg.get("SUPSW_SYMBOLS", ["BTC", "ETH", "HYPE", "TAO", "SUI"]):
            return None
        sn = getattr(state, "supsw_snapshot", None)
        if not sn:
            return "pas encore evalue"
        parts = [sn.get("blocker") or "setup valide ce cycle (voir le journal)"]
        if sn.get("trend"):
            parts.append(f"tendance Daily {sn['trend']}")
        if sn.get("support"):
            parts.append(f"support {sn['support']}")
        return " · ".join(parts)
    except Exception as e:
        return f"indisponible ({e})"


def _trendf_diag_line(ticker, state):
    """Ligne du diagnostic par actif pour le module Tendance (None si non concerne)."""
    try:
        if not cfg.get("TRENDF_ENABLED", 0) or ticker not in bot._trendf_symbols():
            return None
        sn = getattr(state, "trendf_snapshot", None)
        if not sn:
            return "pas encore evalue"
        parts = [sn.get("blocker") or "tendance confirmee, entree evaluee ce cycle (voir le journal)"]
        if sn.get("flow") is not None:
            parts.append(f"flux {sn['flow']:+.2f}")
        if sn.get("ext") is not None:
            parts.append(f"retard {sn['ext']:.1f} ATR Daily")
        return " · ".join(parts)
    except Exception as e:
        return f"indisponible ({e})"


def _fxswing_diag_line(ticker, state):
    """Ligne du diagnostic par actif pour le Swing Forex (None si non concerne)."""
    try:
        if not cfg.get("FXSWING_ENABLED", 0) or ticker not in cfg.get("FXSWING_SYMBOLS", ["xyz:EUR", "xyz:JPY", "xyz:KRW", "xyz:DXY", "PAXG"]):
            return None
        sn = getattr(state, "fxswing_snapshot", None)
        if not sn:
            return "pas encore evalue"
        parts = [sn.get("blocker") or "setup valide ce cycle (voir le journal)"]
        if sn.get("trend"):
            parts.append(f"tendance Daily {sn['trend']}")
        if sn.get("support") or sn.get("resistance"):
            parts.append(f"support {sn.get('support') or 'aucun'} / resistance {sn.get('resistance') or 'aucune'}")
        return " · ".join(parts)
    except Exception as e:
        return f"indisponible ({e})"


def _scalp_stats(events, fee_default=0.089):
    """Agregats du journal : par decision / setup / type de niveau / biais / heure, avec l issue mesuree 60 min plus tard
    et le gain net ESTIME (frais et spread deduits) si le setup avait ete pris."""
    import statistics as _st

    def est(e):
        """gain net estime (en % du prix) d un setup evalue : objectif -> +gain, stop -> -risque, sinon rendement a 15 min."""
        if not e.get("evaluated") or e.get("outcome") is None or e.get("risk_pct") is None:
            return None
        cost = e.get("cost_pct") if e.get("cost_pct") is not None else fee_default
        if e["outcome"] == "tp":
            g = e.get("tp_pct") or 0.0
        elif e["outcome"] == "sl":
            g = -(e.get("risk_pct") or 0.0)
        else:
            g = e.get("fin15") if e.get("fin15") is not None else 0.0
        return g - cost

    def agg(rows):
        ev = [r for r in rows if r.get("evaluated") and r.get("outcome")]
        n_ev = len(ev)
        ests = [x for x in (est(r) for r in ev) if x is not None]
        return {"n": len(rows), "evaluated": n_ev,
                "tp_pct": round(sum(1 for r in ev if r["outcome"] == "tp") / n_ev * 100, 1) if n_ev else None,
                "sl_pct": round(sum(1 for r in ev if r["outcome"] == "sl") / n_ev * 100, 1) if n_ev else None,
                "none_pct": round(sum(1 for r in ev if r["outcome"] == "none") / n_ev * 100, 1) if n_ev else None,
                "mfe15": round(_st.median([r["mfe15"] for r in ev if r.get("mfe15") is not None]), 3) if ev and any(r.get("mfe15") is not None for r in ev) else None,
                "mae15": round(_st.median([r["mae15"] for r in ev if r.get("mae15") is not None]), 3) if ev and any(r.get("mae15") is not None for r in ev) else None,
                "net_est": round(sum(ests) / len(ests), 4) if ests else None, "net_n": len(ests)}

    def group(keyfn):
        d = {}
        for r in events:
            d.setdefault(keyfn(r), []).append(r)
        return sorted(({"key": k, **agg(v)} for k, v in d.items()), key=lambda x: -x["n"])

    def dec(r):
        d = r.get("decision") or "?"
        return "pris" if d == "pris" else (d.replace("filtre : ", "")[:46])
    return {"total": agg(events),
            "by_decision": group(dec),
            "by_setup": group(lambda r: r.get("setup") or "?"),
            "by_level": group(lambda r: (r.get("level_kinds") or "?").split("+")[0].replace(" x", " x")[:18]),
            "by_bias": group(lambda r: r.get("bias") or "?"),
            "by_side": group(lambda r: r.get("side") or "?"),
            "by_hour": group(lambda r: f"{(r.get('hour_utc') or 0) // 6 * 6:02d}-{(r.get('hour_utc') or 0) // 6 * 6 + 6:02d} h UTC"),
            "by_asset": group(lambda r: r.get("asset") or "?")}


@app.get("/api/scalp/status")
def scalp_status(email: str = Depends(require_user)):
    """Etat du scalp : reglages, positions ouvertes, resultats du jour et du total, derniers setups."""
    open_pos = []
    for sk, st in list(bot.states.items()):
        pos = st.position
        if pos and pos.get("strategy") == "forex_scalp":
            tk = be.ticker_from_slot_key(sk)
            px = float((bot.all_mids or {}).get(tk) or 0)
            sc = pos.get("scalp") or {}
            gain = ((px - pos["entry"]) if pos["type"] == "long" else (pos["entry"] - px)) / pos["entry"] * 100 if px else None
            open_pos.append({"asset": tk, "side": pos["type"], "entry": pos["entry"], "sl": pos["sl"], "tp": pos["tp"], "price": px,
                             "gain_pct": round(gain, 3) if gain is not None else None, "setup": sc.get("setup"),
                             "age_min": round((time.time() - sc.get("opened_ts", time.time())) / 60, 1), "be_done": bool(sc.get("be_done"))})
    trades = [t for t in db.get_all_closed_trades() if t.get("strategy") == "forex_scalp"]
    day0 = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    def summ(ts):
        w = [t for t in ts if (t.get("pnl") or 0) > 0]
        return {"n": len(ts), "wins": len(w), "net": round(sum((t.get("pnl") or 0) for t in ts), 3)}
    fees = sum(_trade_fee_usd(t) for t in trades)          # v4.355 : memes frais que partout (scalp : FOREX_SCALP_FEE_PCT)
    since = int((time.time() - 3 * 86400) * 1000)
    recent = db.scalp_events_since(since, limit=60)
    keys = ("FOREX_SCALP_ENABLED", "FOREX_SCALP_NOTIONAL_USD", "FOREX_SCALP_MAX_TRADES", "FOREX_SCALP_MAX_HOLD_MIN", "FOREX_SCALP_FEE_PCT",
            "FOREX_SCALP_SLIPPAGE_PCT", "FOREX_SCALP_MIN_NET_RR", "FOREX_SCALP_MIN_TARGET_PCT", "FOREX_SCALP_DAILY_LOSS_USD")
    return {"enabled": bool(cfg.get("FOREX_SCALP_ENABLED", 0)), "forex_open": be.is_forex_open(),
            "symbols": cfg.get("FOREX_SCALP_SYMBOLS", ["xyz:EUR", "xyz:JPY", "xyz:KRW", "PAXG"]),
            "settings": {k: cfg.get(k, ADVANCED_SETTINGS[k]["default"]) for k in keys},
            "open": open_pos, "today": summ([t for t in trades if (t.get("closed_at") or "") >= day0]), "total": summ(trades),
            "fees_estimated": round(fees, 3), "net_after_fees_est": round(sum((t.get("pnl") or 0) for t in trades) - fees, 3),
            "recent": [{k: e.get(k) for k in ("ts", "asset", "side", "setup", "level_kinds", "bias", "decision", "risk_pct", "tp_pct", "net_rr", "outcome", "evaluated")} for e in recent]}


@app.get("/api/scalp/stats")
def scalp_stats_ep(days: int = Query(7, ge=1, le=60), email: str = Depends(require_user)):
    """Statistiques du journal : ce que valent les setups pris ET filtres, par decision, setup, niveau, biais, heure, actif."""
    ev = db.scalp_events_since(int((time.time() - days * 86400) * 1000), limit=20000)
    return {"days": days, **_scalp_stats(ev, cfg.get("FOREX_SCALP_FEE_PCT", 0.089))}


@app.get("/api/scalp/journal/export.csv")
def scalp_export(days: int = Query(7, ge=1, le=60), email: str = Depends(require_user)):
    import csv
    import io
    ev = list(reversed(db.scalp_events_since(int((time.time() - days * 86400) * 1000), limit=50000)))
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    cols = ["ts", "asset", "side", "setup", "level_kinds", "level_price", "level_w", "price", "spread_pct", "atr5_pct", "bias", "flow", "hour_utc",
            "decision", "sl", "tp", "risk_pct", "tp_pct", "rr", "net_rr", "cost_pct", "hypothetical", "trade_uid", "evaluated", "outcome",
            "hit_min", "mfe5", "mae5", "mfe15", "mae15", "mfe60", "mae60", "fin15", "fin60"]
    w.writerow(["heure (UTC)"] + cols[1:])
    for e in ev:
        row = [datetime.fromtimestamp(e["ts"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")]
        for c in cols[1:]:
            v = e.get(c)
            row.append("" if v is None else (str(round(v, 6)).replace(".", ",") if isinstance(v, float) else v))
        w.writerow(row)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%Hh%M")
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="scalp_journal_{stamp}.csv"'})


# ───────────────── v4.359 — SUIVI DU SWING : positions, trades fermes, journal des signaux ─────────────────
_SWING_TAG = "SWING_D1H4"


def _swing_is_active():
    return bool(cfg.get("MTF_USE_DAILY", 0) and cfg.get("MTF_USE_H4_LOWER", 0))


@app.get("/api/swing/status")
def swing_status(email: str = Depends(require_user)):
    """Etat du Swing : reglages, positions ouvertes (en R), trades fermes (net de frais, en R), signaux recents."""
    open_pos = []
    for pool in (bot.states, bot.accum_states):
        for sk, st in list(pool.items()):
            pos = st.position
            if not (pos and pos.get("mtf_swing")):
                continue
            tk = be.ticker_from_slot_key(sk)
            px = float((bot.all_mids or {}).get(tk) or 0) or pos["entry"]
            sgn = 1 if pos["type"] == "long" else -1
            r_units = pos.get("mtf_r") or 0
            gain = sgn * (px - pos["entry"])
            info = pos.get("swing_info") or {}
            opened_ts = None
            try:        # opened_at est ecrit en heure LOCALE du serveur au format jj/mm/aaaa hh:mm:ss
                opened_ts = datetime.strptime(pos.get("opened_at", ""), "%d/%m/%Y %H:%M:%S").timestamp()
            except Exception:
                pass
            open_pos.append({
                "asset": tk, "side": pos["type"], "fx": pos.get("strategy") == "forex_swing",
                "mode": "Swing Forex" if pos.get("strategy") == "forex_swing" else ("Spot-Accum" if pos["type"] == "long" else "Accumulation"),
                "entry": pos["entry"], "price": px, "sl": pos["sl"], "tp": pos.get("tp"),
                "gain_pct": round(gain / pos["entry"] * 100, 3), "r_now": round(gain / r_units, 2) if r_units else None,
                "risk_pct": info.get("risk_pct"), "rr": info.get("rr"), "pattern": info.get("pattern"),
                "zone": info.get("zone"), "touches": info.get("touches"), "trend": info.get("trend"),
                "be_done": bool(pos.get("mtf_be_done")), "sl_pushed": bool(pos.get("mtf_sl_pushed")), "effective_mode": pos.get("effective_mode"),
                "age_h": round((time.time() - opened_ts) / 3600, 1) if opened_ts else None})
    rows = [t for t in db.get_all_closed_trades() if (t.get("timeframe") or "") == _SWING_TAG]
    closed = []
    for t in rows:
        entry, ex = t.get("entry_price"), t.get("exit_price")
        sgn = 1 if t.get("action") == "LONG" else -1
        mv = sgn * (ex - entry) / entry * 100 if entry and ex else None
        risk = t.get("sl_pct_used")
        hours = None
        try:
            hours = round((datetime.fromisoformat(t["closed_at"]) - datetime.fromisoformat(t["created_at"])).total_seconds() / 3600, 1)
        except Exception:
            pass
        closed.append({"id": t["id"], "asset": t.get("coin"), "fx": (t.get("strategy") or "") == "forex_swing",
                       "side": (t.get("action") or "").lower(), "reason": t.get("reason"),
                       "opened": t.get("created_at"), "closed": t.get("closed_at"), "hours": hours, "pnl": t.get("pnl"),
                       "pnl_net": round(_row_pnl(t), 4), "fees": round(_trade_fee_usd(t), 4), "move_pct": round(mv, 3) if mv is not None else None,
                       "risk_pct": risk, "r": round(mv / risk, 2) if (mv is not None and risk) else None,
                       "peak_pct": t.get("peak_pnl_pct"), "mode": t.get("trade_mode")})
    closed.sort(key=lambda x: x["closed"] or "", reverse=True)

    def perf(ts):
        n = len(ts)
        wins = [x for x in ts if (x["pnl_net"] or 0) > 0]
        rs = [x["r"] for x in ts if x["r"] is not None]
        return {"n": n, "wins": len(wins), "win_rate": round(len(wins) / n * 100, 1) if n else None,
                "net": round(sum(x["pnl_net"] or 0 for x in ts), 3), "gross": round(sum(x["pnl"] or 0 for x in ts), 3),
                "fees": round(sum(x["fees"] or 0 for x in ts), 3), "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
                "gains": round(sum(x["pnl_net"] for x in wins), 3),
                "losses": round(sum((x["pnl_net"] or 0) for x in ts if (x["pnl_net"] or 0) <= 0), 3)}
    fx_assets = []
    for sk, st in list(bot.states.items()):
        tk = be.ticker_from_slot_key(sk)
        if tk in cfg.get("FXSWING_SYMBOLS", ["xyz:EUR", "xyz:JPY", "xyz:KRW", "xyz:DXY", "PAXG"]):
            sn = getattr(st, "fxswing_snapshot", None) or {}
            fx_assets.append({"asset": tk, "blocker": sn.get("blocker") if sn else None, "evaluated": bool(sn),
                              "age_s": round(time.time() - sn["ts"], 0) if sn.get("ts") else None, "trend": sn.get("trend"),
                              "support": sn.get("support"), "resistance": sn.get("resistance"),
                              "open": bool(st.position and st.position.get("strategy") == "forex_swing")})
    fx_keys = ("FXSWING_RISK_PCT", "FXSWING_MAX_NOTIONAL_USD", "FXSWING_MAX_TRADES", "FXSWING_MIN_RR", "FXSWING_MIN_NET_RR",
               "FXSWING_MIN_RISK_PCT", "FXSWING_MAX_RISK_PCT", "FXSWING_MAX_HOLD_DAYS", "FXSWING_SIGNAL_MAX_AGE_SEC")
    recent = db.swing_events_since(int((time.time() - 5 * 86400) * 1000), limit=80)
    keys = ("MTF_USE_DAILY", "MTF_USE_H4_LOWER", "MTF_SIGNAL_MAX_AGE_SEC", "MTF_MIN_RR", "MTF_MAX_RISK_PCT", "MTF_RISK_PCT",
            "MTF_REQUIRE_REAL_TARGET_ZONE", "MTF_REQUIRE_FLOW_CONFIRM", "MTF_MIN_FLOW_PRESSURE", "MTF_ZONE_MAX_WIDTH_ATR",
            "SPOT_ACCUM_MAX_TRADES", "ACCUMULATION_MAX_TRADES", "SPOT_ACCUM_TREND_MODE", "ACCUMULATION_TREND_MODE")
    return {"fx_enabled": bool(cfg.get("FXSWING_ENABLED", 0)), "fx_assets": fx_assets,
            "fx_settings": {k: cfg.get(k, ADVANCED_SETTINGS[k]["default"]) for k in fx_keys if k in ADVANCED_SETTINGS},
            "perf_fx": perf([x for x in closed if x.get("fx")]), "perf_crypto": perf([x for x in closed if not x.get("fx")]),
            "active": _swing_is_active(), "fees_on": _fees_on(), "fee_pct": float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)),
            "settings": {k: cfg.get(k, ADVANCED_SETTINGS[k]["default"]) for k in keys if k in ADVANCED_SETTINGS},
            "open": open_pos, "closed": closed[:100], "perf": perf(closed),
            "perf_long": perf([x for x in closed if x["side"] == "long"]), "perf_short": perf([x for x in closed if x["side"] == "short"]),
            "recent": [{k: e.get(k) for k in ("ts", "signal_t", "asset", "side", "pattern", "trend", "zone_low", "zone_high", "decision", "rr",
                                               "risk_pct", "reward_pct", "outcome", "evaluated", "r_est", "age_min", "hypothetical")} for e in recent]}


# ───────────────── v4.362 — SWING SUPPORT (crypto, paper) : suivi, statistiques, export ─────────────────
_SUPSW_KEYS = ("SUPSW_SL_PCT", "SUPSW_TP_PCT", "SUPSW_RISK_PCT", "SUPSW_MAX_NOTIONAL_USD", "SUPSW_MAX_TRADES", "SUPSW_WINDOW",
               "SUPSW_SIGNAL_MAX_AGE_SEC", "SUPSW_MAX_HOLD_DAYS", "SUPSW_EXIT_BUFFER_ATR", "SUPSW_EXIT_FLOW", "SUPSW_EXIT_REQUIRE_H4_END",
               "SUPSW_EXIT_LEVEL", "SUPSW_EXIT_MIN_PCT", "SUPSW_EXIT_MAX_PCT", "SUPSW_LEVERAGE", "SUPSW_LEVER_SCALE", "SUPSW_RESERVE_ASSETS", "SUPSW_MARGIN_RISK_PCT", "SUPSW_MIN_SL_PCT",
               "SUPSW_TP_LEV1", "SUPSW_TP_LEV2", "SUPSW_TP_LEV3")


def _supsw_est(e, fee):
    """Resultat estime (% du prix, net de frais) d un signal mesure : objectif -> +gain, stop -> -risque, sinon rendement final."""
    if not e.get("evaluated") or e.get("outcome") is None:
        return None
    if e["outcome"] == "tp":
        g = e.get("reward_pct") or 0.0
    elif e["outcome"] == "sl":
        g = -(e.get("risk_pct") or 0.0)
    else:
        g = e.get("fin72") if e.get("fin72") is not None else (e.get("fin24") if e.get("fin24") is not None else 0.0)
    return g - fee


def _supsw_stats(events, fee, sl_pct, tp_pct):
    def agg(rows):
        ev = [r for r in rows if r.get("evaluated") and r.get("outcome")]
        n_ev = len(ev)
        ests = [x for x in (_supsw_est(r, fee) for r in ev) if x is not None]
        return {"n": len(rows), "evaluated": n_ev,
                "tp_pct": round(sum(1 for r in ev if r["outcome"] == "tp") / n_ev * 100, 0) if n_ev else None,
                "sl_pct": round(sum(1 for r in ev if r["outcome"] == "sl") / n_ev * 100, 0) if n_ev else None,
                "none_pct": round(sum(1 for r in ev if r["outcome"] == "none") / n_ev * 100, 0) if n_ev else None,
                "net_est": round(sum(ests) / len(ests), 3) if ests else None, "net_n": len(ests)}

    def group(rows, keyfn):
        d = {}
        for r in rows:
            d.setdefault(keyfn(r), []).append(r)
        return sorted(({"key": k, **agg(v)} for k, v in d.items()), key=lambda x: -x["n"])

    def fbucket(r):
        f = r.get("funding_ann")
        return "?" if f is None else ("< 0 %" if f < 0 else ("0 a 15 %" if f < 15 else ("15 a 40 %" if f < 40 else "> 40 %")))

    def dec(r):
        d = r.get("decision") or "?"
        return d if d in ("pris", "candidat (non ouvert)") else d.replace("refus : ", "")[:46]
    # sorties anticipees : etaient-elles justifiees ?
    taken = [r for r in events if r.get("trade_uid") and r.get("exit_ts")]
    early = [r for r in taken if r.get("early_exit")]
    ev_early = [r for r in early if r.get("post_eval")]

    def mean(rows, k):
        v = [r[k] for r in rows if r.get(k) is not None]
        return round(sum(v) / len(v), 3) if v else None
    exits = {"taken": len(taken), "early_n": len(early), "early_evaluated": len(ev_early),
             "too_early_n": sum(1 for r in ev_early if r.get("too_early")),
             "after_tp": sum(1 for r in ev_early if r.get("after_outcome") == "tp"),
             "after_sl": sum(1 for r in ev_early if r.get("after_outcome") == "sl"),
             "after_none": sum(1 for r in ev_early if r.get("after_outcome") == "none"),
             "avg_pnl_pct_at_exit": mean(early, "pnl_pct"), "avg_fin1h": mean(ev_early, "fin1h"), "avg_fin4h": mean(ev_early, "fin4h"),
             "avg_fin24h": mean(ev_early, "fin24h"),
             "h4_intact_oui": sum(1 for r in early if r.get("h4_intact_exit") == "oui"),
             "h4_intact_non": sum(1 for r in early if r.get("h4_intact_exit") == "non"),
             "by_reason": group(taken, lambda r: r.get("exit_reason") or "?")}
    for x in exits["by_reason"]:
        rows = [r for r in taken if (r.get("exit_reason") or "?") == x["key"]]
        x["avg_pnl_pct"] = mean(rows, "pnl_pct")
        x["avg_pnl_net_pct"] = round(x["avg_pnl_pct"] - fee, 3) if x["avg_pnl_pct"] is not None else None
    held = [r for r in taken if r.get("pnl_pct") is not None]
    real = {"n": len(held), "wins": sum(1 for r in held if r["pnl_pct"] - fee > 0),
            "avg_net_pct": round(sum(r["pnl_pct"] - fee for r in held) / len(held), 3) if held else None}
    breakeven = round((sl_pct + fee) / (sl_pct + tp_pct) * 100, 1) if (sl_pct + tp_pct) else None
    return {"total": agg(events), "by_decision": group(events, dec),
            "by_setup": group(events, lambda r: r.get("setup_kind") or "?"), "by_asset": group(events, lambda r: r.get("asset") or "?"),
            "by_weekly": group(events, lambda r: r.get("weekly_trend") or "?"), "by_btc": group(events, lambda r: r.get("btc_trend") or "?"),
            "by_funding": group(events, fbucket), "by_trend": group(events, lambda r: r.get("trend") or "?"),
            "exits": exits, "real": real, "breakeven_tp_rate": breakeven}


class SupSymbolsBody(BaseModel):
    symbols: List[str]


def _supsw_available_symbols():
    fx = set(cfg.get("FOREX_SYMBOLS", []))
    return sorted({be.ticker_from_slot_key(s) for s in cfg.get("SYMBOLS", [])
                   if be.ticker_from_slot_key(s) not in fx and ":" not in be.ticker_from_slot_key(s)})


@app.get("/api/supsw/symbols")
def supsw_symbols_get(email: str = Depends(require_user)):
    """v4.452 — actifs evalues par Swing Support (liste modifiable) + actifs disponibles."""
    return {"symbols": list(cfg.get("SUPSW_SYMBOLS", ["BTC", "ETH", "HYPE", "TAO", "SUI"])), "available": _supsw_available_symbols()}


@app.put("/api/supsw/symbols")
def supsw_symbols_put(body: SupSymbolsBody, email: str = Depends(require_user)):
    avail = set(_supsw_available_symbols())
    syms = []
    for s in body.symbols:
        s = str(s).strip()
        if s in avail and s not in syms:
            syms.append(s)
    if not syms:
        raise HTTPException(400, "Choisissez au moins un actif.")
    _apply_and_persist("SUPSW_SYMBOLS", syms)
    return {"ok": True, "symbols": syms}


@app.get("/api/supsw/status")
def supsw_status(email: str = Depends(require_user)):
    open_pos, assets = [], []
    for pool in (bot.states, bot.accum_states):
        for sk, st in list(pool.items()):
            pos = st.position
            if not (pos and pos.get("strategy") == "swing_support"):
                continue
            tk = be.ticker_from_slot_key(sk)
            px = float((bot.all_mids or {}).get(tk) or 0) or pos["entry"]
            sp = pos.get("supsw") or {}
            open_pos.append({"asset": tk, "entry": pos["entry"], "price": px, "sl": pos["sl"], "tp": pos.get("tp"),
                             "gain_pct": round((px - pos["entry"]) / pos["entry"] * 100, 3), "lev": pos.get("leverage") or 1, "setup": sp.get("kind"),
                             "setup_name": sp.get("setup"), "zone": [sp.get("zone_low"), sp.get("zone_high")], "inval": sp.get("inval"), "ctx": sp.get("ctx"),
                             "flow_entry": sp.get("flow_entry"), "broken_noflow": bool(sp.get("broken_noflow_ts")),
                             "age_h": round((time.time() - sp.get("opened_ts", time.time())) / 3600, 1)})
    syms = cfg.get("SUPSW_SYMBOLS", ["BTC", "ETH", "HYPE", "TAO", "SUI"])
    for sk, st in list(bot.states.items()):
        tk = be.ticker_from_slot_key(sk)
        if tk in syms:
            sn = getattr(st, "supsw_snapshot", None) or {}
            assets.append({"asset": tk, "blocker": sn.get("blocker"), "evaluated": bool(sn), "trend": sn.get("trend"), "support": sn.get("support"),
                           "setup": sn.get("setup"), "age_s": round(time.time() - sn["ts"], 0) if sn.get("ts") else None,
                           "open": bool(st.position and st.position.get("strategy") == "swing_support")})
    rows = [t for t in db.get_all_closed_trades() if (t.get("strategy") or "") == "swing_support"]
    closed = []
    for t in rows:
        entry, ex = t.get("entry_price"), t.get("exit_price")
        mv = (ex - entry) / entry * 100 if entry and ex else None
        closed.append({"id": t["id"], "asset": t.get("coin"), "reason": t.get("reason"), "opened": t.get("created_at"),
                       "closed": t.get("closed_at"), "pnl": t.get("pnl"), "pnl_net": round(_row_pnl(t), 4), "fees": round(_trade_fee_usd(t), 4),
                       "move_pct": round(mv, 3) if mv is not None else None, "side": t.get("action"), "peak_usd": t.get("peak_pnl"), "peak_pct": t.get("peak_pnl_pct"), "lev": t.get("leverage") or 1})
    closed.sort(key=lambda x: x["closed"] or "", reverse=True)
    n = len(closed)
    wins = [x for x in closed if (x["pnl_net"] or 0) > 0]
    perf = {"n": n, "wins": len(wins), "win_rate": round(len(wins) / n * 100, 1) if n else None,
            "net": round(sum(x["pnl_net"] or 0 for x in closed), 3), "gross": round(sum(x["pnl"] or 0 for x in closed), 3),
            "fees": round(sum(x["fees"] or 0 for x in closed), 3)}
    recent = db.supsw_events_since(int((time.time() - 4 * 86400) * 1000), limit=60)
    return {"enabled": bool(cfg.get("SUPSW_ENABLED", 0)), "symbols": syms, "assets": assets, "open": open_pos, "closed": closed[:60], "perf": perf,
            "fees_on": _fees_on(), "fee_pct": float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)),
            "settings": {k: cfg.get(k, ADVANCED_SETTINGS[k]["default"]) for k in _SUPSW_KEYS if k in ADVANCED_SETTINGS},
            "recent": [{k: e.get(k) for k in ("ts", "signal_t", "asset", "setup_kind", "decision", "trend", "weekly_trend", "btc_trend", "funding_ann",
                                               "flow", "outcome", "evaluated", "exit_reason", "early_exit", "pnl_pct", "too_early", "after_outcome",
                                               "fin1h", "fin4h", "fin24h", "h4_intact_exit")} for e in recent]}


@app.get("/api/supsw/stats")
def supsw_stats_ep(days: int = Query(30, ge=1, le=120), email: str = Depends(require_user)):
    """Ce que valent les signaux (pris ET refuses) mesures a 24 h / 72 h, par declencheur et par contexte (BTC, Weekly, funding), et la
    qualite des sorties anticipees (le prix aurait-il atteint l objectif / le stop ensuite ?)."""
    fee = float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09))
    ev = db.supsw_events_since(int((time.time() - days * 86400) * 1000), limit=20000)
    last = next((e for e in ev if e.get("risk_pct") and e.get("reward_pct")), None)       # niveaux reellement utilises (peuvent dependre du levier)
    sl_u = float(last["risk_pct"]) if last else float(cfg.get("SUPSW_SL_PCT", 5.0))
    tp_u = float(last["reward_pct"]) if last else float(cfg.get("SUPSW_TP_PCT", 2.0))
    # v4.370 : alertes de degradation (mesure seule) — comparaison entre trades gagnants et perdants
    grp = {"gagnants": [], "perdants": []}
    for e in ev:
        if e.get("exit_ts") and e.get("alerts_max") is not None and e.get("pnl_pct") is not None:
            grp["gagnants" if (e.get("exit_reason") or "").endswith("OBJECTIF") else "perdants" if (e.get("pnl_pct") or 0) < 0 else "gagnants"].append(e)
    alerts = {}
    for k, rows in grp.items():
        if rows:
            alerts[k] = {"n": len(rows), "max_moyen": round(sum(r["alerts_max"] for r in rows) / len(rows), 2),
                         "a_la_sortie_moyen": round(sum((r.get("alerts_exit") or 0) for r in rows) / len(rows), 2),
                         "repartition_max": {str(i): sum(1 for r in rows if r["alerts_max"] == i) for i in range(0, 8)}}
    return {"days": days, "fee_pct": fee, **_supsw_stats(ev, fee, sl_u, tp_u), "alerts": alerts}


@app.get("/api/supsw/journal/export.csv")
def supsw_export(days: int = Query(60, ge=1, le=120), email: str = Depends(require_user)):
    import csv
    import io
    ev = list(reversed(db.supsw_events_since(int((time.time() - days * 86400) * 1000), limit=50000)))
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    cols = ["asset", "side", "setup", "setup_kind", "trend", "weekly_trend", "btc_trend", "funding_ann", "flow", "atr_pct", "hour_utc",
            "zone_low", "zone_high", "zone_touches", "held", "pierce_pct", "price", "entry_ref", "sl", "tp", "inval", "risk_pct", "reward_pct", "decision",
            "trade_uid", "evaluated", "outcome", "hit_h", "mfe24", "mae24", "mfe72", "mae72", "fin24", "fin72", "exit_ts", "exit_price",
            "exit_reason", "early_exit", "pnl_pct", "hold_h", "flow_exit", "h4_intact_exit", "d1_trend_exit", "post_eval", "fin1h", "fin4h", "fin24h",
            "after_outcome", "after_hit_h", "after_mfe", "after_mae", "too_early", "alerts_max", "alerts_exit", "alerts_json", "btc_chg24", "btc_h4", "h4_trend", "peak_pct", "trail_armed", "res_low", "res_dist_pct", "chg_recent", "btc_chg_recent", "pente_atr", "pente_pct", "pente_r2", "lig_sup_dist_pct", "lig_sup_pente_pct", "lig_res_dist_pct", "lig_res_pente_pct", "canal_pct"]
    w.writerow(["cloture du signal (UTC)"] + cols)
    for e in ev:
        row = [datetime.fromtimestamp(e["signal_t"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")]
        for c in cols:
            v = e.get(c)
            if c == "exit_ts" and v:
                v = datetime.fromtimestamp(v / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
            row.append("" if v is None else (str(round(v, 6)).replace(".", ",") if isinstance(v, float) else v))
        w.writerow(row)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%Hh%M")
    return Response(content="﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="swing_support_{stamp}.csv"'})


# ───────────────── v4.365 — TENDANCE CONFIRMEE (paper) : suivi, statistiques, export ─────────────────
_TRENDF_KEYS = ("TRENDF_REPLI_GARDE", "TRENDF_REPLI_FRAC", "TRENDF_ADVERSE_CAP_PCT", "TRENDF_STRUCT_EXIT_ON", "TRENDF_STRUCT_BARS", "TRENDF_ALLOW_SHORT", "TRENDF_RISK_PCT", "TRENDF_MAX_NOTIONAL_USD", "TRENDF_LEVERAGE", "TRENDF_MAX_TRADES", "TRENDF_STOP_ATR",
                "TRENDF_MIN_STOP_PCT", "TRENDF_MAX_STOP_PCT", "TRENDF_ENTRY_MODE", "TRENDF_BREAK_BARS", "TRENDF_MIN_FLOW", "TRENDF_MAX_EXT_ATR",
                "TRENDF_MAX_SPREAD_PCT", "TRENDF_MAX_HOLD_DAYS", "TRENDF_COOLDOWN_SEC", "TRENDF_EXIT_H4_REVERSE",
                "TRENDF_SCALP_UNIVERSE", "TRENDF_IGNORE_RESERVE", "TRENDF_REQUIRE_H1", "TRENDF_EXIT_H1", "TRENDF_LOCK_ARM_PCT", "TRENDF_LOCK_GIVEBACK_PCT", "TRENDF_BE_ARM_PCT", "TRENDF_TRAIL_ARM_PCT", "TRENDF_TRAIL_TOL_PCT", "TRENDF_LOCK2_ARM_PCT", "TRENDF_LOCK2_FRAC", "TRENDF_FIXED_NOTIONAL_USD")


def _trendf_est(e, fee):
    """Resultat estime (% du prix, net de frais) d un signal mesure, sans objectif : stop initial touche -> -risque, sinon rendement 72 h (ou 24 h)."""
    if not e.get("evaluated") or e.get("outcome") is None:
        return None
    if e["outcome"] == "sl":
        g = -(e.get("risk_pct") or 0.0)
    else:
        g = e.get("fin72") if e.get("fin72") is not None else (e.get("fin24") if e.get("fin24") is not None else 0.0)
    return g - fee


def _trendf_stats(events, fee):
    def agg(rows):
        ev = [r for r in rows if r.get("evaluated") and r.get("outcome")]
        n_ev = len(ev)
        ests = [x for x in (_trendf_est(r, fee) for r in ev) if x is not None]
        return {"n": len(rows), "evaluated": n_ev,
                "sl_pct": round(sum(1 for r in ev if r["outcome"] == "sl") / n_ev * 100, 0) if n_ev else None,
                "net_est": round(sum(ests) / len(ests), 3) if ests else None, "net_n": len(ests)}

    def group(rows, keyfn):
        d = {}
        for r in rows:
            d.setdefault(keyfn(r), []).append(r)
        return sorted(({"key": k, **agg(v)} for k, v in d.items()), key=lambda x: -x["n"])

    def fbucket(r):
        f = r.get("funding_ann")
        return "?" if f is None else ("< 0 %" if f < 0 else ("0 a 15 %" if f < 15 else ("15 a 40 %" if f < 40 else "> 40 %")))

    def late(r):
        x = r.get("ext_atr")
        return "?" if x is None else ("< 1 ATR (debut de mouvement)" if x < 1 else ("1 a 2 ATR" if x < 2 else ("2 a 3 ATR" if x < 3 else "> 3 ATR (mouvement avance)")))

    def dec(r):
        d = r.get("decision") or "?"
        return d if d in ("pris", "candidat (non ouvert)") else d.replace("refus : ", "")[:46]

    def mean(rows, k):
        v = [r[k] for r in rows if r.get(k) is not None]
        return round(sum(v) / len(v), 3) if v else None
    taken = [r for r in events if r.get("trade_uid") and r.get("exit_ts")]
    ev_exit = [r for r in taken if r.get("post_eval")]
    exits = {"taken": len(taken), "evaluated": len(ev_exit), "avg_pnl_pct": mean(taken, "pnl_pct"), "avg_hold_h": mean(taken, "hold_h"),
             "avg_peak_pct": mean(taken, "peak_pct"), "avg_fin1h": mean(ev_exit, "fin1h"), "avg_fin4h": mean(ev_exit, "fin4h"),
             "avg_fin24h": mean(ev_exit, "fin24h"), "by_reason": group(taken, lambda r: r.get("exit_reason") or "?")}
    for x in exits["by_reason"]:
        rows = [r for r in taken if (r.get("exit_reason") or "?") == x["key"]]
        x["avg_pnl_pct"] = mean(rows, "pnl_pct")
        x["avg_pnl_net_pct"] = round(x["avg_pnl_pct"] - fee, 3) if x["avg_pnl_pct"] is not None else None
        x["avg_hold_h"] = mean(rows, "hold_h")
    held = [r for r in taken if r.get("pnl_pct") is not None]
    real = {"n": len(held), "wins": sum(1 for r in held if r["pnl_pct"] - fee > 0),
            "avg_net_pct": round(sum(r["pnl_pct"] - fee for r in held) / len(held), 3) if held else None}
    return {"total": agg(events), "by_decision": group(events, dec), "by_side": group(events, lambda r: r.get("side") or "?"),
            "by_asset": group(events, lambda r: r.get("asset") or "?"), "by_weekly": group(events, lambda r: r.get("weekly_trend") or "?"),
            "by_btc": group(events, lambda r: r.get("btc_trend") or "?"), "by_funding": group(events, fbucket),
            "by_late": group(events, late), "exits": exits, "real": real}


@app.get("/api/trend/status")
def trend_status(email: str = Depends(require_user)):
    open_pos, assets = [], []
    for pool in (bot.states, bot.accum_states):
        for sk, st in list(pool.items()):
            pos = st.position
            if not (pos and pos.get("strategy") == "trend_follow"):
                continue
            tk = be.ticker_from_slot_key(sk)
            px = float((bot.all_mids or {}).get(tk) or 0) or pos["entry"]
            tf = pos.get("trendf") or {}
            sgn = 1 if pos.get("type") == "long" else -1
            open_pos.append({"asset": tk, "side": pos.get("type"), "entry": pos["entry"], "price": px, "sl": pos["sl"], "sl0": tf.get("sl0"),
                             "gain_pct": round(sgn * (px - pos["entry"]) / pos["entry"] * 100, 3), "peak_pct": round(tf.get("peak_pct", 0.0), 3),
                             "moved": bool(tf.get("moved")), "d1": tf.get("d1"), "h4": tf.get("h4"), "ctx": tf.get("ctx"),
                             "flow_entry": tf.get("flow_entry"), "ext_atr": tf.get("ext_atr"),
                             "age_h": round((time.time() - tf.get("opened_ts", time.time())) / 3600, 1),
                             "managed_ago_s": (round(time.time() - tf["last_manage_ts"]) if tf.get("last_manage_ts") else None),      # v4.621
                             "lock_stage": tf.get("lock_stage"), "best": tf.get("best"), "err": tf.get("err") or pos.get("manage_err"),
                             "parallel_with": tf.get("parallel_with"), "etat": tf.get("etat"), "catchup": bool(tf.get("catchup_done")), "catchup_note": tf.get("catchup_note")})
    syms = bot._trendf_symbols()
    for sk, st in list(bot.states.items()):
        tk = be.ticker_from_slot_key(sk)
        if tk in syms:
            sn = getattr(st, "trendf_snapshot", None) or {}
            assets.append({"asset": tk, "blocker": sn.get("blocker"), "evaluated": bool(sn), "d1": sn.get("d1"), "h4": sn.get("h4"),
                           "side": sn.get("side"), "age_s": round(time.time() - sn["ts"], 0) if sn.get("ts") else None,
                           "open": bool(st.position and st.position.get("strategy") == "trend_follow")})
    rows = [t for t in db.get_all_closed_trades() if (t.get("strategy") or "") == "trend_follow"]
    closed = []
    for t in rows:
        entry, ex = t.get("entry_price"), t.get("exit_price")
        mv = (ex - entry) / entry * 100 if entry and ex else None
        if mv is not None and str(t.get("action") or t.get("side") or "").upper().startswith("SHORT"):
            mv = -mv
        closed.append({"id": t["id"], "asset": t.get("coin"), "reason": t.get("reason"), "opened": t.get("created_at"),
                       "closed": t.get("closed_at"), "pnl": t.get("pnl"), "pnl_net": round(_row_pnl(t), 4), "fees": round(_trade_fee_usd(t), 4),
                       "move_pct": round(mv, 3) if mv is not None else None, "side": t.get("action"), "peak_usd": t.get("peak_pnl"), "peak_pct": t.get("peak_pnl_pct"), "lev": t.get("leverage") or 1})
    closed.sort(key=lambda x: x["closed"] or "", reverse=True)
    n = len(closed)
    wins = [x for x in closed if (x["pnl_net"] or 0) > 0]
    perf = {"n": n, "wins": len(wins), "win_rate": round(len(wins) / n * 100, 1) if n else None,
            "net": round(sum(x["pnl_net"] or 0 for x in closed), 3), "gross": round(sum(x["pnl"] or 0 for x in closed), 3),
            "fees": round(sum(x["fees"] or 0 for x in closed), 3)}
    return {"enabled": bool(cfg.get("TRENDF_ENABLED", 0)), "symbols": syms, "assets": assets, "open": open_pos, "closed": closed[:60], "perf": perf,
            "fees_on": _fees_on(), "fee_pct": float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)),
            "settings": {k: cfg.get(k, ADVANCED_SETTINGS[k]["default"]) for k in _TRENDF_KEYS if k in ADVANCED_SETTINGS}}


@app.get("/api/trend/stats")
def trend_stats_ep(days: int = Query(30, ge=1, le=120), email: str = Depends(require_user)):
    """Ce que valent les entrees (prises ET refusees) mesurees a 24 h / 72 h, selon le sens, le contexte et surtout leur RETARD ; qualite des sorties."""
    fee = float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09))
    ev = db.trendf_events_since(int((time.time() - days * 86400) * 1000), limit=20000)
    return {"days": days, "fee_pct": fee, **_trendf_stats(ev, fee)}


@app.get("/api/trend/journal/export.csv")
def trend_export(days: int = Query(60, ge=1, le=120), email: str = Depends(require_user)):
    import csv
    import io
    ev = list(reversed(db.trendf_events_since(int((time.time() - days * 86400) * 1000), limit=50000)))
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    cols = ["asset", "side", "d1_trend", "h4_trend", "weekly_trend", "btc_trend", "funding_ann", "flow", "atr_pct", "ext_atr", "hour_utc", "price",
            "entry_ref", "sl", "risk_pct", "entry_mode", "decision", "trade_uid", "evaluated", "outcome", "hit_h", "mfe24", "mae24", "mfe72",
            "mae72", "fin24", "fin72", "exit_ts", "exit_price", "exit_reason", "pnl_pct", "hold_h", "peak_pct", "d1_trend_exit", "h4_trend_exit",
            "post_eval", "fin1h", "fin4h", "fin24h", "after_mfe", "after_mae", "pente_atr", "pente_pct", "pente_r2", "lig_sup_dist_pct", "lig_sup_pente_pct", "lig_res_dist_pct", "lig_res_pente_pct", "canal_pct",
            "obs_n", "obs_h1_gain", "obs_h1_pic", "obs_m5_gain", "obs_m5_pic", "obs_flux_gain", "obs_flux_pic", "obs_h4_gain", "obs_h4_pic", "obs_etat_etendu_gain", "obs_etat_etendu_pic", "obs_etat_probable_gain", "obs_etat_probable_pic", "obs_etat_confirme_gain", "obs_etat_confirme_pic", "obs_etat_sortie", "mi_json", "obs_json"]
    w.writerow(["cloture du signal (UTC)"] + cols)
    for e in ev:
        row = [datetime.fromtimestamp(e["signal_t"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")]
        for c in cols:
            v = e.get(c)
            if c == "exit_ts" and v:
                v = datetime.fromtimestamp(v / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
            row.append("" if v is None else (str(round(v, 6)).replace(".", ",") if isinstance(v, float) else v))
        w.writerow(row)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%Hh%M")
    return Response(content="﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="tendance_{stamp}.csv"'})


def _swing_stats(events, fee_pct):
    import statistics as _st

    def agg(rows):
        ev = [r for r in rows if r.get("evaluated") and r.get("outcome")]
        n_ev = len(ev)
        rs = [r["r_est"] for r in ev if r.get("r_est") is not None]
        rn = [r["r_est"] - (fee_pct / r["risk_pct"]) for r in ev if r.get("r_est") is not None and r.get("risk_pct")]
        med = lambda k: round(_st.median([r[k] for r in ev if r.get(k) is not None]), 2) if any(r.get(k) is not None for r in ev) else None
        return {"n": len(rows), "evaluated": n_ev,
                "tp_pct": round(sum(1 for r in ev if r["outcome"] == "tp") / n_ev * 100, 0) if n_ev else None,
                "sl_pct": round(sum(1 for r in ev if r["outcome"] == "sl") / n_ev * 100, 0) if n_ev else None,
                "none_pct": round(sum(1 for r in ev if r["outcome"] == "none") / n_ev * 100, 0) if n_ev else None,
                "mfe72": med("mfe72"), "mae72": med("mae72"),
                "r_gross": round(sum(rs) / len(rs), 2) if rs else None, "r_net": round(sum(rn) / len(rn), 2) if rn else None, "r_n": len(rn)}

    def group(keyfn):
        d = {}
        for r in events:
            d.setdefault(keyfn(r), []).append(r)
        return sorted(({"key": k, **agg(v)} for k, v in d.items()), key=lambda x: -x["n"])

    def dec(r):
        d = r.get("decision") or "?"
        return d if d in ("pris", "candidat (non ouvert)") else d.replace("filtre : ", "")[:52]
    return {"total": agg(events), "by_decision": group(dec), "by_pattern": group(lambda r: (r.get("pattern") or "?").split(" (")[0][:30]),
            "by_side": group(lambda r: r.get("side") or "?"), "by_asset": group(lambda r: r.get("asset") or "?"),
            "by_trend": group(lambda r: r.get("trend") or "?"),
            "by_close": group(lambda r: f"cloture {((r.get('signal_t') or 0) // 3600000) % 24:02d}h UTC")}


@app.get("/api/swing/stats")
def swing_stats_ep(days: int = Query(14, ge=1, le=120), email: str = Depends(require_user)):
    """Ce que valent les signaux du Swing, pris ET filtres, mesures a 24 h / 72 h : issue, MFE/MAE et resultat en R net de frais."""
    ev = db.swing_events_since(int((time.time() - days * 86400) * 1000), limit=20000)
    return {"days": days, "fee_pct": float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)), **_swing_stats(ev, float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)))}


@app.get("/api/swing/journal/export.csv")
def swing_export(days: int = Query(30, ge=1, le=120), email: str = Depends(require_user)):
    import csv
    import io
    ev = list(reversed(db.swing_events_since(int((time.time() - days * 86400) * 1000), limit=50000)))
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    cols = ["asset", "side", "mode", "pattern", "trend", "zone_low", "zone_high", "zone_touches", "price", "entry_ref", "atr_pct", "flow",
            "hour_utc", "age_min", "decision", "sl", "tp", "risk_pct", "reward_pct", "rr", "hypothetical", "trade_uid", "evaluated",
            "outcome", "hit_h", "mfe24", "mae24", "mfe72", "mae72", "fin24", "fin72", "covered_h", "r_est"]
    w.writerow(["cloture du signal (UTC)"] + cols)
    for e in ev:
        row = [datetime.fromtimestamp(e["signal_t"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")]
        for c in cols:
            v = e.get(c)
            row.append("" if v is None else (str(round(v, 6)).replace(".", ",") if isinstance(v, float) else v))
        w.writerow(row)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%Hh%M")
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="swing_journal_{stamp}.csv"'})


@app.get("/api/stats/funding-streaks")
def get_funding_streaks(email: str = Depends(require_user)):
    """v4.316 — CONSERVE pour compatibilite (l URL existante continue de
    fonctionner) — redirige vers le nouvel endpoint generalise ci-dessus."""
    return get_streaks(strategy="funding_contrarian", email=email)


@app.get("/api/diagnostics/orphaned-trades")
def get_orphaned_trades(older_than_minutes: int = Query(20, ge=1, le=1440), email: str = Depends(require_user)):
    """v4.312 — SUR DEMANDE EXPLICITE : diagnostic pour des positions
    disparues du bot SANS AUCUNE trace (ni ouvertes, ni dans l historique).
    Croise les lignes marquees 'ouvertes' en base depuis plus de
    older_than_minutes avec les positions REELLEMENT ouvertes cote bot
    (bot.states + bot.accum_states) — ce qui ne correspond a aucune position
    reelle est une ligne ORPHELINE : la fermeture s est produite en memoire
    (voir _safe_close_position) mais son ecriture en base a echoue (pas de
    ligne 'open' correspondante a l instant de la fermeture, ou trade_uid
    desynchronise), la laissant coincee 'ouverte' en base pour toujours."""
    live_uids = set()
    live_coin_action_strategy = set()
    for pool in (bot.states, bot.accum_states):
        for st in pool.values():
            if st.position:
                uid = st.position.get("trade_uid")
                if uid:
                    live_uids.add(uid)
                ticker = be.ticker_from_slot_key(next((k for k, v in pool.items() if v is st), ""))
                action = "LONG" if st.position.get("type") == "long" else "SHORT"
                live_coin_action_strategy.add((ticker, action, st.position.get("strategy") or "forex"))
    stale = db.get_stale_open_trades(older_than_minutes=older_than_minutes)
    orphaned = []
    for t in stale:
        uid = t.get("trade_uid")
        key = (t.get("coin"), t.get("action"), t.get("strategy") or "forex")
        if uid and uid in live_uids:
            continue  # bien vivante cote bot, juste pas encore fermee — normal
        if not uid and key in live_coin_action_strategy:
            continue
        orphaned.append(t)
    return {
        "checked_older_than_minutes": older_than_minutes,
        "stale_open_in_db": len(stale),
        "orphaned_count": len(orphaned),
        "orphaned": orphaned,
    }



def get_entry_diagnostics_one(ticker: str, email: str = Depends(require_user)):
    """v4.40 — Detail COMPLET de l instantane des portes d entree pour UN
    actif precis (tous les champs bruts, pas juste le resume compact)."""
    ticker = _norm_ticker(ticker)
    best_state = None
    best_ts = -1
    for slot_key, state in bot.states.items():
        if be.ticker_from_slot_key(slot_key) == ticker:
            ts = (state.last_gate_snapshot or {}).get("ts", -1)
            if ts > best_ts:
                best_ts = ts
                best_state = state
    if best_state is None:
        raise HTTPException(404, f"Actif inconnu ou non suivi : {ticker}")
    return {
        "ticker": ticker,
        "has_position": best_state.position is not None,
        "position": best_state.position,
        "snapshot": best_state.last_gate_snapshot,
    }


# v4.358 — sens des trades manuels affiches dans chaque volet (Accumulation = shorts, Spot-Accum = longs)
_MANUAL_DIR_BY_MODE = {"accumulation": "SHORT", "spot_accumulation": "LONG"}


@app.get("/api/signals")
def get_signals(limit: int = Query(50), strategy: str = Query(None), include_manual: int = Query(0), email: str = Depends(require_user)):
    """v4.44 — SUR DEMANDE EXPLICITE : parametre 'strategy' optionnel pour
    filtrer l historique PAR MODE. Sans ce filtre, la limite de 50 est
    partagee entre TOUS les modes confondus — insuffisant pour un historique
    par mode complet (avec 4 modes actifs, chacun pourrait n avoir que
    quelques lignes visibles, voire aucune, meme avec beaucoup de trades
    reels). Avec le filtre, on interroge un bassin bien plus large AVANT de
    filtrer, pour que 'limit' s applique au nombre de trades de CE mode
    precis, pas au nombre de trades tous modes confondus.
    v4.114 — FIX BUG : order_by_close=True trie desormais par date de
    FERMETURE (plus recent en premier) — l ancien tri par ouverture (id)
    inversait l ordre reel des trades fermes (un trade ouvert tot mais
    ferme tard apparaissait avant un trade ouvert tard mais ferme vite)."""
    if strategy:
        raw = db.get_trades(limit=max(limit * 20, 2000), order_by_close=True)
        filtered = [r for r in raw if (r.get("strategy") or "forex") == strategy]
        # v4.358 — SUR DEMANDE EXPLICITE : les trades MANUELS apparaissent dans le volet du mode correspondant a
        # leur SENS : shorts -> Accumulation, longs -> Spot-Accum (strategie "manual", reconnaissables a leur badge).
        if include_manual and strategy in _MANUAL_DIR_BY_MODE:
            want = _MANUAL_DIR_BY_MODE[strategy]
            filtered = filtered + [r for r in raw if (r.get("strategy") or "") == "manual" and r.get("action") == want]
            filtered.sort(key=lambda r: (r.get("closed_at") or r.get("created_at") or ""), reverse=True)
        return {"signals": [_trade_row_to_signal(r) for r in filtered[:limit]]}
    return {"signals": [_trade_row_to_signal(r) for r in db.get_trades(limit=limit, order_by_close=True)]}


@app.get("/api/stats")
def get_stats(email: str = Depends(require_user)):
    reset_at = db.get_meta("stats_reset_at")  # v4.306 — point de reinitialisation des statistiques
    rows = db.get_trades(limit=100000, since=reset_at) if reset_at else db.get_trades(limit=100000)
    if not rows:
        return {"total": 0, "longs": 0, "shorts": 0, "avg_confidence": 0, "avg_rr": "--"}
    longs = sum(1 for r in rows if r["action"] == "LONG")
    shorts = sum(1 for r in rows if r["action"] == "SHORT")
    confs = [r["confidence"] for r in rows if r["confidence"] is not None]
    rrs = [r["risk_reward"] for r in rows if r["risk_reward"] is not None]
    return {
        "total": len(rows),
        "longs": longs,
        "shorts": shorts,
        "avg_confidence": round(sum(confs) / len(confs), 1) if confs else 0,
        "avg_rr": round(sum(rrs) / len(rrs), 2) if rrs else "--",
    }


def _manual_open_list():
    try:
        with bot.manual.lock:
            items = [bot.manual.public(i) for i in bot.manual.items.values() if i.get("status") in ("open", "opening", "closing")]
        keys = ("id", "ticker", "direction", "mode", "market", "leverage", "entry_price", "current_price", "move_pct", "pnl", "qty",
                "notional_usd", "sl_price", "tp_price", "opened_at", "strategy_label", "status", "ttp_arm_pct", "trade_uid", "peak_pct", "qty", "armed",
                "tp_run", "tp_run_armed", "tp_run_lock_pct", "tp_run_trail_pct", "tp1_price", "tp1_close_pct", "tp1_be", "tp1_done", "realized_pnl")
        return [{k: it.get(k) for k in keys} for it in sorted(items, key=lambda i: i.get("opened_at") or 0, reverse=True)]
    except Exception as e:
        print(f"[portfolio] trades manuels ignores : {type(e).__name__}: {e}")
        return []


@app.get("/api/paper/portfolio")
def paper_portfolio(email: str = Depends(require_user)):
    # v3.2 — FIX : l interface attend total_pnl/total_pnl_pct (le PnL NON
    # REALISE des positions actuellement ouvertes), alors que cette route ne
    # renvoyait que le PnL REALISE cumule (s.pnl, uniquement des trades deja
    # fermes) — d ou "PnL ouvert" et "Performance" bloques a 0.00 en
    # permanence, meme avec des positions ouvertes en profit/perte.
    open_positions = _open_positions()
    unrealized_pnl = round(sum(p["pnl"] for p in open_positions), 2)
    # v4.121 — SUR DEMANDE EXPLICITE : Accumulation a desormais son PROPRE
    # emplacement (bot.accum_states), jamais inclus ci-dessous auparavant.
    realized_pnl = sum(s.pnl for s in bot.states.values()) + sum(s.pnl for s in bot.accum_states.values())
    initial_balance = float(db.get_meta("initial_balance", cfg["CAPITAL_USD"])) or 1.0

    closed = db.get_all_closed_trades(since=db.get_meta("stats_reset_at"))  # v4.306 — point de reinitialisation
    wins = sum(1 for r in closed if _row_pnl(r) > 0)          # v4.355 : win rate APRES frais si FEES_IN_STATS
    win_rate = round(wins / len(closed) * 100, 1) if closed else 0
    fees_adj = _fees_all_closed() if _fees_on() else 0.0

    # v3.2 — FIX : "balance" (affiche "SOLDE VIRTUEL") ne deduisait pas les
    # montants deja engages dans les positions ouvertes — il affichait donc
    # le capital total, pas ce qu il reste reellement disponible pour de
    # nouveaux trades.
    engaged = sum(p["size"] for p in open_positions)
    return {
        "balance": round(bot.capital + realized_pnl - fees_adj - engaged, 2),
        "fees_on": _fees_on(), "fees_total": round(fees_adj, 2), "fee_pct": float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)),   # v4.355
        "open_trades": open_positions,
        "manual_open": _manual_open_list(),      # v4.383 : trades MANUELS ouverts (affiches dans « Tous » et dans le volet du mode, tag Manuel) ; hors des totaux ci-dessus
        "total_pnl": unrealized_pnl,
        "total_pnl_pct": round(unrealized_pnl / initial_balance * 100, 3),
        "win_rate": win_rate,
    }


# ─────────────────────────────────────────────────────────────────────────
#  v4.306 — SUR DEMANDE EXPLICITE : point de reinitialisation des
#  STATISTIQUES affichees dans l onglet Historique (win rate, PnL net,
#  Bilan, Performance par mode...), SANS RIEN SUPPRIMER en base — a la
#  difference de "REINITIALISATION COMPLETE" (/api/paper/reset) qui, elle,
#  efface reellement les signaux/trades/historique. Ici, tous les trades
#  restent en base et dans les exports CSV — seule la fenetre utilisee pour
#  calculer les statistiques affichees est deplacee a "a partir de
#  maintenant". Stocke dans meta['stats_reset_at'] (ISO UTC) ; None = pas de
#  reinitialisation active, comportement d origine (tout l historique).
# ─────────────────────────────────────────────────────────────────────────
@app.get("/api/stats/reset-point")
def get_stats_reset_point(email: str = Depends(require_user)):
    return {"stats_reset_at": db.get_meta("stats_reset_at")}


@app.post("/api/stats/reset-point")
def set_stats_reset_point(email: str = Depends(require_user)):
    now_iso = datetime.now(timezone.utc).isoformat()
    db.set_meta("stats_reset_at", now_iso)
    print(f"[AUDIT] /api/stats/reset-point (definir) appele par {email} a {now_iso}")
    return {"ok": True, "stats_reset_at": now_iso}


@app.delete("/api/stats/reset-point")
def clear_stats_reset_point(email: str = Depends(require_user)):
    db.set_meta("stats_reset_at", "")
    print(f"[AUDIT] /api/stats/reset-point (effacer) appele par {email} a {datetime.now(timezone.utc).isoformat()}")
    return {"ok": True, "stats_reset_at": None}


@app.post("/api/paper/reset")
def paper_reset(email: str = Depends(require_user)):
    print(f"[AUDIT] /api/paper/reset appele par {email} a {datetime.now(timezone.utc).isoformat()}")
    if bot.trading_enabled:
        raise HTTPException(400, "Arretez le bot avant de reinitialiser")
    db.clear_all_trades()
    # v4.14 — le moteur (cycle de gestion des positions) tourne desormais en
    # continu, y compris pendant un reset (seul trading_enabled est verifie
    # ci-dessus, pas l arret du moteur) : on protege cette mutation directe
    # de l etat avec le meme verrou que _manage_position, pour eviter toute
    # collision avec un cycle en cours au meme instant.
    with bot.lock:
        for state in bot.states.values():
            state.position = None
            state.pnl = 0.0
            state.trades = 0
            state.wins = 0
            state.closed_trades.clear()
        # v4.121 — SUR DEMANDE EXPLICITE : Accumulation a desormais son
        # PROPRE emplacement (bot.accum_states), jamais reinitialise
        # ci-dessus auparavant — les trades/PnL Accumulation auraient
        # survecu a une reinitialisation complete.
        for accum_state in bot.accum_states.values():
            accum_state.position = None
            accum_state.pnl = 0.0
            accum_state.trades = 0
            accum_state.wins = 0
            accum_state.closed_trades.clear()
    # v4.1 — FIX : repart du capital par defaut du CODE (be.CONFIG), pas de
    # cfg["CAPITAL_USD"] qui contient la derniere valeur PERSISTEE (chargee
    # au demarrage depuis hyperbot_capital_*.json) — sans ce fix, changer le
    # capital par defaut dans le code n avait plus aucun effet des qu un
    # fichier de capital existait deja sur le volume, et "reinitialiser"
    # ne faisait que re-sauvegarder cette meme valeur perimee.
    cfg["CAPITAL_USD"] = be.CONFIG["CAPITAL_USD"]
    bot.capital = cfg["CAPITAL_USD"]
    bot.sessions = 0
    bot.total_pnl_all = 0.0
    # v4.1 — un capital reinitialise demarre un lot neuf : l ancien E fige
    # (base sur l ancien capital) ne doit pas survivre a la reinitialisation.
    bot.batch_entry_sizes = {}  # v4.297 — un lot par pot
    bot.clear_all_persisted_files()
    be.save_capital(bot.capital, 0, 0.0)
    be.save_batch_entry_size(None)
    db.set_meta("reset_at", db.now_iso())
    db.set_meta("initial_balance", str(bot.capital))
    db.set_meta("total_running_seconds", "0")
    db.set_meta("running_since", "")
    return {"ok": True}


class PaperCloseBody(BaseModel):
    trade_id: str  # = slot_key (ex: "BTC_0")
    reason: str = "MANUEL"


@app.post("/api/paper/close")
def paper_close(body: PaperCloseBody, email: str = Depends(require_user)):
    # v4.121 — SUR DEMANDE EXPLICITE : Accumulation a desormais son PROPRE
    # emplacement (bot.accum_states) — repli si absent de bot.states.
    state = bot.states.get(body.trade_id)
    if not state or not state.position:
        state = bot.accum_states.get(body.trade_id)
    if not state or not state.position:
        raise HTTPException(404, "Aucune position ouverte pour cet identifiant")
    price = state.current_price or state.position["entry"]
    ticker = be.ticker_from_slot_key(body.trade_id)
    pos_snapshot = dict(state.position)  # avant fermeture — necessaire pour close_order (actifs spot)
    # v4.110 — FIX BUG CRITIQUE : utilisait cfg.get("MODE") (mode GLOBAL),
    # jamais le mode EFFECTIF par strategie — si le mode global est reste
    # "paper" alors qu UNE strategie precise (ex: Spot-Accum) a ete basculee
    # en live via le switch par mode, la fermeture reelle sur Hyperliquid
    # n etait JAMAIS tentee, alors que le suivi interne du bot marquait la
    # position comme fermee — position reelle abandonnee sans plus AUCUN
    # suivi (SL/TTP/retournement), un vrai risque de securite confirme.
    real_strategy = pos_snapshot.get("strategy", "forex")
    # v4.264 — mode REEL de la position (fige a son ouverture), et ordre
    # reel envoye AVANT de fermer le suivi interne : si Hyperliquid ne
    # confirme pas la fermeture, la position reste suivie par le bot au lieu
    # d etre abandonnee sans surveillance.
    effective_mode_close = bot._position_mode(pos_snapshot)
    close_order_ok = None
    if effective_mode_close == "live" and bot.exchange:
        close_order_ok = be.close_order(bot.exchange, body.trade_id, pos_snapshot, cfg)
        if not close_order_ok:
            _push_log("error", f"⚠️ [{ticker}] Fermeture manuelle : Hyperliquid n'a PAS confirme la fermeture — position conservee et toujours suivie par le bot. Reessayez ou verifiez sur Hyperliquid.")
            raise HTTPException(502, "Fermeture reelle non confirmee par Hyperliquid — position conservee et toujours suivie. Reessayez.")
    with _state_lock:
        if not state.position:
            raise HTTPException(409, "La position vient d'etre fermee par le bot entre-temps")
        exit_source = "simulation"
        if close_order_ok:
            real_exit = be.pop_last_close_fill(ticker)
            exit_source = "bot"
            if real_exit:
                price, exit_source = real_exit, "hyperliquid"
        pnl, win, trade = state.close_position(price, body.reason)
        trade["symbol"] = body.trade_id
        # v4.310 — meme diagnostic que pour une fermeture automatique (voir
        # bot_engine._safe_close_position) — coherence entre les deux voies
        # de fermeture pour un trade top-down ferme manuellement.
        if pos_snapshot.get("engine") == "mtf":
            try:
                mv = bot.mtf_view(ticker, price, cache_only=True)
                if mv and mv.get("ok"):
                    want = "haussiere" if trade["type"] == "long" else "baissiere"
                    trade["mtf_trend_at_close"] = mv["trend"]
                    trade["mtf_trend_intact_at_close"] = (mv["trend"] == want)
            except Exception:
                pass
        action = "LONG" if trade["type"] == "long" else "SHORT"
        trade_id = db.get_open_trade_id_by_uid(pos_snapshot.get("trade_uid")) or \
            db.get_open_trade_id_by_coin_action(ticker, action, real_strategy)
        if trade_id:
            db.close_trade(trade_id, trade["exit"], trade["pnl"], trade["reason"],
                           fees_paid=trade.get("fees_paid"), exit_price_source=exit_source,
                           mtf_trend_intact_at_close=trade.get("mtf_trend_intact_at_close"),
                           pnl_min_pct=trade.get("pnl_min_pct"), pnl_min_after_touch_pct=trade.get("pnl_min_after_touch_pct"),
                           peak_at_min_after_pct=trade.get("peak_at_min_after_pct"), touch_delay_sec=trade.get("touch_delay_sec"),
                           path_complete=trade.get("path_complete"))
        bot._save_open_positions()
    _push_log("warn", f"[{ticker}] Fermeture manuelle @ ${price:.2f} | PnL: {pnl:+.2f}$")
    return {"ok": True, "pnl": pnl, "real_close_confirmed": close_order_ok}


class SpotAccumTargetBody(BaseModel):
    trade_id: str  # = slot_key (ex: "BTC_0")
    target_price: Optional[float] = None  # None = retire l objectif (repli sur le trailing seul)


@app.put("/api/spot-accum/target")
def put_spot_accum_target(body: SpotAccumTargetBody, email: str = Depends(require_user)):
    """v4.47 — SUR DEMANDE EXPLICITE : permet de modifier l objectif (prix
    cible, 80% de la distance support-resistance par defaut) d une position
    Spot-Accumulation DEJA OUVERTE — utile si le marche a evolue depuis
    l entree et que l objectif initial ne semble plus pertinent. target_price
    a None retire l objectif fixe : la position ne sortira plus que via le
    trailing (3%/0.5%) ou le retournement confirme."""
    state = bot.states.get(body.trade_id)
    if not state or not state.position:
        raise HTTPException(404, "Aucune position ouverte pour cet identifiant")
    if state.position.get("strategy") != "spot_accumulation":
        raise HTTPException(400, "Cette position n'est pas en mode Spot-Accumulation")
    if body.target_price is not None and body.target_price <= (state.current_price or state.position["entry"]):
        raise HTTPException(400, "L'objectif doit être supérieur au prix actuel")
    state.position["target_price"] = body.target_price
    bot._save_open_positions()
    ticker = be.ticker_from_slot_key(body.trade_id)
    _push_log("info", f"[{ticker}] 🌱 Objectif Spot-Accum modifié manuellement : {'$'+str(body.target_price) if body.target_price else 'retiré (trailing seul)'}")
    return {"ok": True, "target_price": body.target_price}


class SpotAccumTrailingArmBody(BaseModel):
    trade_id: str
    trailing_arm_price: Optional[float] = None  # None = retire ce seuil, garde seulement le seuil de PnL


@app.put("/api/spot-accum/trailing-arm")
def put_spot_accum_trailing_arm(body: SpotAccumTrailingArmBody, email: str = Depends(require_user)):
    """v4.49 — SUR DEMANDE EXPLICITE : permet de modifier le seuil de PRIX
    (structurel, 70% de la distance support-resistance par defaut) qui arme
    le trailing pour une position Spot-Accumulation DEJA OUVERTE. S ADDITIONNE
    au seuil de PnL (SPOT_ACCUM_TTP_ARM_PCT) — arme des que l un des deux est
    atteint. None retire ce seuil : seul le PnL% arme alors le trailing."""
    state = bot.states.get(body.trade_id)
    if not state or not state.position:
        raise HTTPException(404, "Aucune position ouverte pour cet identifiant")
    if state.position.get("strategy") != "spot_accumulation":
        raise HTTPException(400, "Cette position n'est pas en mode Spot-Accumulation")
    if body.trailing_arm_price is not None and body.trailing_arm_price <= (state.current_price or state.position["entry"]):
        raise HTTPException(400, "Le seuil doit être supérieur au prix actuel")
    state.position["trailing_arm_price"] = body.trailing_arm_price
    bot._save_open_positions()
    ticker = be.ticker_from_slot_key(body.trade_id)
    _push_log("info", f"[{ticker}] 🌱 Seuil d'armement trailing Spot-Accum modifié : {'$'+str(body.trailing_arm_price) if body.trailing_arm_price else 'retiré (seuil PnL seul)'}")
    return {"ok": True, "trailing_arm_price": body.trailing_arm_price}


# ─────────────────────────────────────────────────────────────────────────
#  BILAN / STATISTIQUES / RAPPORT
# ─────────────────────────────────────────────────────────────────────────
def _day_key(iso_str: str) -> str:
    return datetime.fromisoformat(iso_str).astimezone(timezone.utc).strftime("%d/%m")


def _aggregate(rows: List[Dict[str, Any]], base: float = None) -> Dict[str, Any]:
    total = len(rows)
    pn = [(r, _row_pnl(r)) for r in rows]          # v4.355 : net de frais si FEES_IN_STATS
    wins = [r for r, p in pn if p > 0]
    losses = [r for r, p in pn if p <= 0]
    gains = round(sum(p for r, p in pn if p > 0), 2)
    pertes = round(sum(p for r, p in pn if p <= 0), 2)
    net = round(gains + pertes, 2)
    win_rate = round(len(wins) / total * 100, 1) if total else 0
    # v4.2 — % du net par rapport au capital initial (base), quand fourni.
    net_pct = round(net / base * 100, 2) if base else None
    fees = sum(_trade_fee_usd(r) for r in rows)
    gross = sum((r.get("pnl") or 0.0) for r in rows)
    return {
        "total": total, "wins": len(wins), "losses": len(losses),
        "gains": gains, "pertes": pertes, "net": net, "win_rate": win_rate,
        "net_pct": net_pct,
        "fees": round(fees, 2), "net_gross": round(gross, 2), "fees_on": _fees_on(),   # v4.355
    }


def _compute_daily(rows: List[Dict[str, Any]], days: int = 7, base: float = None) -> List[Dict[str, Any]]:
    """v3.2 — Jour calendaire UTC fixe (00h00-23h59:59) : chaque trade est
    attribue au jour ou il a ete OUVERT (created_at), pas ferme (closed_at).
    Un trade ouvert juste avant minuit et ferme apres compte donc pour la
    journee de son ouverture — coherent avec le decoupage en jours fixes
    demande, sans qu un trade a cheval sur minuit ne soit "perdu" ou compte
    deux fois."""
    today = datetime.now(timezone.utc).date()
    buckets = {}
    for i in range(days):
        d = today - timedelta(days=i)  # v3.2 — du plus recent (aujourd hui) au plus vieux
        buckets[d.strftime("%d/%m")] = []
    for r in rows:
        if not r["created_at"]:
            continue
        try:
            key = _day_key(r["created_at"])
        except Exception:
            continue
        if key in buckets:
            buckets[key].append(r)
    out = []
    for day, day_rows in buckets.items():
        agg = _aggregate(day_rows, base)
        out.append({"day": day, **agg})
    return out


def _compute_by_coin(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_coin: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_coin.setdefault(r["coin"], []).append(r)
    out = []
    for coin, coin_rows in by_coin.items():
        agg = _aggregate(coin_rows)
        wins = [r for r in coin_rows if _row_pnl(r) > 0]
        losses = [r for r in coin_rows if _row_pnl(r) <= 0]
        avg_gain = round(sum(_row_pnl(r) for r in wins) / len(wins), 2) if wins else 0
        avg_loss = round(sum(_row_pnl(r) for r in losses) / len(losses), 2) if losses else 0
        total_minutes = 0
        for r in coin_rows:
            try:
                opened = datetime.fromisoformat(r["created_at"])
                closed = datetime.fromisoformat(r["closed_at"]) if r["closed_at"] else opened
                total_minutes += int((closed - opened).total_seconds() / 60)
            except Exception:
                pass
        out.append({
            "coin": coin, **agg, "avg_gain": avg_gain, "avg_loss": avg_loss,
            "total_minutes": total_minutes,
        })
    out.sort(key=lambda c: c["net"], reverse=True)
    return out


@app.get("/api/report/daily-table")
def get_daily_table(email: str = Depends(require_user)):
    """Rapport journalier sur le jour calendaire UTC FIXE en cours
    (00h00:00 a 23h59:59) : gains, pertes, nombre de trades et performance
    par actif + une ligne total. v3.2 — attribution par date d OUVERTURE
    (created_at) : un trade ouvert aujourd hui mais ferme demain (ou plus
    tard) compte pour la journee de son ouverture, pas de sa fermeture —
    coherent avec le decoupage en jours fixes (plus de session glissante
    de 24h ni de blocage en fin de journee). Concu pour etre telecharge
    en tableau (CSV) depuis l interface."""
    closed = db.get_all_closed_trades(since=db.get_meta("stats_reset_at"))  # v4.306 — point de reinitialisation
    today_str = datetime.now(timezone.utc).strftime("%d/%m")
    day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    recent = [r for r in closed if r["created_at"] and _day_key(r["created_at"]) == today_str]

    initial_balance = float(db.get_meta("initial_balance", cfg["CAPITAL_USD"])) or 1.0
    by_coin = _compute_by_coin(recent)
    for row in by_coin:
        row["performance_pct"] = round(row["net"] / initial_balance * 100, 3)

    total = _aggregate(recent)
    total["performance_pct"] = round(total["net"] / initial_balance * 100, 3)

    return {
        "period_start": day_start.isoformat(),
        "period_end": (day_start + timedelta(hours=23, minutes=59, seconds=59)).isoformat(),
        "by_coin": by_coin,
        "total": total,
    }


@app.get("/api/bilan")
def get_bilan(email: str = Depends(require_user)):
    closed = db.get_all_closed_trades(since=db.get_meta("stats_reset_at"))  # v4.306 — point de reinitialisation
    total_pnl_realized = sum(s.pnl for s in bot.states.values())  # realise cette session
    initial_balance = float(db.get_meta("initial_balance", cfg["CAPITAL_USD"]))
    open_positions = _open_positions()
    open_pnl = round(sum(p["pnl"] for p in open_positions), 2)
    # v3.2 — FIX : total_capital n incluait que le PnL REALISE (trades deja
    # fermes) — tant qu aucun trade n avait encore ete cloture dans la
    # session, "Total" et "Performance" restaient figes a 1000$/+0%, meme
    # avec des positions ouvertes clairement en profit/perte. On inclut
    # desormais aussi le PnL LATENT (mark-to-market), comme pour Paper
    # Trading — Capital total = valeur reelle actuelle du portefeuille.
    fees_all = _fees_all_closed()                       # v4.355 : frais cumules (reels si connus, sinon estimes)
    fees_adj = fees_all if _fees_on() else 0.0
    total_capital = bot.capital + total_pnl_realized + open_pnl - fees_adj
    performance_pct = round((total_capital - initial_balance) / initial_balance * 100, 2) if initial_balance else 0

    today_str = datetime.now(timezone.utc).strftime("%d/%m")
    # v3.2 — jour calendaire UTC fixe : attribution par date d OUVERTURE
    # (created_at), pas de fermeture — un trade ouvert aujourd hui mais
    # ferme demain compte pour aujourd hui.
    today_rows = [r for r in closed if r["created_at"] and _day_key(r["created_at"]) == today_str]

    return {
        "balance": round(bot.capital + total_pnl_realized - fees_adj - sum(p["size"] for p in open_positions), 2),
        "fees_total": round(fees_all, 2), "fees_on": _fees_on(), "fee_pct": float(cfg.get("FEE_ROUND_TRIP_PCT", 0.09)),   # v4.355
        "total_capital": round(total_capital, 2),
        "initial_balance": round(initial_balance, 2),
        "performance_pct": performance_pct,
        "open_pnl": open_pnl,
        "open_count": len(open_positions),
        "reset_at": db.get_meta("reset_at"),
        "running_seconds": round(_get_running_seconds()),
        "today": _aggregate(today_rows, initial_balance),
        "total": _aggregate(closed, initial_balance),
        "daily": _compute_daily(closed, days=7, base=initial_balance),
        "by_coin": _compute_by_coin(closed),
    }


@app.get("/api/hyperliquid/precision-check")
def get_precision_check(email: str = Depends(require_user)):
    """v4.101 — SUR DEMANDE EXPLICITE : verifie PROACTIVEMENT la precision
    reelle (szDecimals) de TOUS les actifs actuellement actifs, en une
    seule requete — au lieu de decouvrir les problemes de precision un par
    un via des echecs d ordres reels en production. Pour chaque actif,
    montre : szDecimals reel, un exemple de prix/taille formates avec la
    fonction du bot, et un avertissement si l actif semble absent des
    metadonnees Hyperliquid (cas ou un ordre echouerait a coup sur)."""
    if bot.info is None:
        raise HTTPException(503, "Connexion Hyperliquid non etablie — le bot doit etre demarre.")

    try:
        perp_map, spot_map = be._get_sz_decimals_map(bot.info)
    except Exception as e:
        raise HTTPException(503, f"Echec recuperation metadonnees Hyperliquid : {e}")

    active_coins = cfg.get("ACTIVE_COINS", [])
    results = []
    for ticker in active_coins:
        sz_dec = perp_map.get(ticker)
        row = {
            "ticker": ticker,
            "found_in_metadata": sz_dec is not None,
            "sz_decimals": sz_dec if sz_dec is not None else 4,
        }
        if sz_dec is None:
            row["warning"] = "Actif absent des metadonnees perp Hyperliquid — un ordre reel echouerait probablement (repli sur 4 decimales par defaut, potentiellement incorrect)."
        else:
            # Exemple concret avec un prix fictif typique, pour verifier que
            # le formatage produit un resultat coherent (pas de test reel
            # contre l API, juste une verification de calcul).
            sample_price = 1.23456789
            row["example_formatted_price"] = be.format_price_hl(sample_price, sz_dec, False)
            row["example_formatted_size"] = be.format_size_hl(1.23456789, sz_dec)
        results.append(row)

    missing = [r["ticker"] for r in results if not r["found_in_metadata"]]
    return {
        "total_active_coins": len(active_coins),
        "perp_assets_in_metadata": len(perp_map),
        "spot_assets_in_metadata": len(spot_map),
        "missing_from_metadata": missing,
        "assets": results,
    }


@app.get("/api/bilan-live")
def get_bilan_live(email: str = Depends(require_user)):
    """v4.90 — SUR DEMANDE EXPLICITE : bilan DEDIE au capital LIVE (reel,
    synchronise depuis Hyperliquid), completement separe du bilan paper
    ci-dessus — capital, PnL ouvert, performance, trades ouverts et win
    rate, tous calcules UNIQUEMENT a partir des trades reellement executes
    en live (trade_mode='live'), jamais melanges avec le paper."""
    closed_all = db.get_all_closed_trades()
    closed_live = [r for r in closed_all if r.get("trade_mode") == "live"]

    # v4.91 — SUR DEMANDE EXPLICITE : tente de recuperer le VRAI solde
    # Hyperliquid a CHAQUE consultation de cet onglet (pas seulement au
    # moment de basculer un mode en live) — pour reference, meme si aucun
    # mode n est encore live. Repli sur la derniere valeur connue
    # (live_capital_base) si la recuperation echoue (pas d identifiants
    # configures, ou API Hyperliquid indisponible).
    live_capital_base = getattr(bot, "live_capital_base", cfg.get("CAPITAL_USD", 0))
    hyperliquid_reachable = False
    hyperliquid_error = None
    if bot.info is None:
        hyperliquid_error = "Connexion Hyperliquid non etablie (bot.info absent) — verifiez que le bot a bien demarre."
    elif not cfg.get("WALLET_ADDRESS"):
        hyperliquid_error = "Adresse de wallet non configuree (WALLET_ADDRESS)."
    else:
        # v4.94 — FIX BUG CRITIQUE : documentation Hyperliquid confirmee par
        # recherche — "For API users, unified account and portfolio margin
        # shows all balances and holds in the spot clearinghouse state.
        # Individual perp dex user states are not meaningful." En mode
        # compte UNIFIE (celui de l utilisateur), marginSummary.accountValue
        # (endpoint perps) renvoie systematiquement $0, MEME avec des fonds
        # reels — le vrai solde se trouve dans le solde SPOT en USDC.
        # Interroge desormais LES DEUX endpoints et utilise le plus eleve
        # des deux (couvre a la fois les comptes Standard/Manual, ou les
        # fonds perps sont reellement separes, et les comptes Unified/
        # Portfolio Margin, ou le solde perps est toujours a 0 par design).
        try:
            perps_balance = 0.0
            perps_error = None
            try:
                raw_state = bot.info.user_state(cfg["WALLET_ADDRESS"])
                margin_summary = raw_state.get("marginSummary") if isinstance(raw_state, dict) else None
                if margin_summary and "accountValue" in margin_summary:
                    perps_balance = float(margin_summary["accountValue"])
                else:
                    perps_error = f"Reponse perps inattendue : {str(raw_state)[:200]}"
            except Exception as e:
                perps_error = f"{type(e).__name__}: {e}"

            spot_balance = 0.0
            spot_error = None
            try:
                spot_state = bot.info.spot_user_state(cfg["WALLET_ADDRESS"])
                balances = spot_state.get("balances", []) if isinstance(spot_state, dict) else []
                usdc_entry = next((b for b in balances if b.get("coin") == "USDC"), None)
                if usdc_entry:
                    spot_balance = float(usdc_entry.get("total", 0))
                else:
                    spot_error = f"Pas d'entree USDC dans le solde spot : {str(balances)[:200]}"
            except Exception as e:
                spot_error = f"{type(e).__name__}: {e}"

            fresh_balance = max(perps_balance, spot_balance)
            balance_source = "perps" if perps_balance >= spot_balance else "spot (compte probablement en mode Unifié)"

            if perps_error and spot_error:
                hyperliquid_error = f"Echec des deux endpoints — perps: {perps_error} | spot: {spot_error}"
            elif fresh_balance >= 0:
                live_capital_base = fresh_balance
                bot.live_capital_base = fresh_balance
                hyperliquid_reachable = True
                if fresh_balance == 0:
                    wallet_display = cfg["WALLET_ADDRESS"]
                    wallet_masked = f"{wallet_display[:6]}...{wallet_display[-4:]}" if len(wallet_display) > 12 else wallet_display
                    hyperliquid_error = f"Solde $0 sur les DEUX comptes (perps ET spot) pour l'adresse {wallet_masked} — verifiez que c'est bien la bonne adresse."
                else:
                    hyperliquid_error = f"Source du solde utilise : {balance_source} (perps: ${perps_balance:.2f}, spot USDC: ${spot_balance:.2f})"
        except Exception as e:
            import traceback
            hyperliquid_error = f"{type(e).__name__}: {e}"
            print(f"[BILAN-LIVE] Erreur complete :\n{traceback.format_exc()}")

    total_pnl_realized_live = sum(s.live_pnl for s in bot.states.values())

    open_positions = _open_positions()
    open_positions_live = [p for p in open_positions if p.get("effective_mode") == "live"]
    open_pnl_live = round(sum(p["pnl"] for p in open_positions_live), 2)

    total_capital_live = live_capital_base + total_pnl_realized_live + open_pnl_live
    performance_pct_live = round((total_capital_live - live_capital_base) / live_capital_base * 100, 2) if live_capital_base else 0

    stats_live = _aggregate(closed_live, live_capital_base)

    return {
        "hyperliquid_capital": round(live_capital_base, 2),
        "hyperliquid_reachable": hyperliquid_reachable,
        "hyperliquid_error": hyperliquid_error,
        "total_capital_live": round(total_capital_live, 2),
        "open_pnl": open_pnl_live,
        "open_count": len(open_positions_live),
        "performance_pct": performance_pct_live,
        "win_rate": stats_live["win_rate"],
        "total_trades": stats_live["total"],
        "wins": stats_live["wins"],
        "losses": stats_live["losses"],
        "net_realized": stats_live["net"],
        "open_positions": open_positions_live,
    }


@app.get("/api/stats/daily")
def get_stats_daily(email: str = Depends(require_user)):
    # v3.2 — FIX : l onglet Performance attend un OBJET structure precis
    # (summary/daily/wins/losses avec des noms de champs specifiques comme
    # total_wins_usdc, net_pnl, close_reason...), completement different de
    # ce que renvoyait cette route auparavant (une simple liste avec les
    # noms de _aggregate) — d ou la page blanche sans aucune donnee.
    closed = db.get_all_closed_trades(since=db.get_meta("stats_reset_at"))  # v4.306 — point de reinitialisation
    wins_rows   = [r for r in closed if _row_pnl(r) > 0]          # v4.355 : net de frais si FEES_IN_STATS
    losses_rows = [r for r in closed if _row_pnl(r) <= 0]
    total_wins_usdc = round(sum(_row_pnl(r) for r in wins_rows), 2)
    total_losses_usdc = round(sum(_row_pnl(r) for r in losses_rows), 2)
    win_rate = round(len(wins_rows) / len(closed) * 100, 1) if closed else 0

    today = datetime.now(timezone.utc).date()
    buckets = {}
    for i in range(7):
        d = today - timedelta(days=6 - i)
        buckets[d.strftime("%d/%m")] = []
    for r in closed:
        if not r["closed_at"]:
            continue
        try:
            key = _day_key(r["closed_at"])
        except Exception:
            continue
        if key in buckets:
            buckets[key].append(r)

    daily = []
    for day, day_rows in buckets.items():
        dw = [r for r in day_rows if _row_pnl(r) > 0]
        dl = [r for r in day_rows if _row_pnl(r) <= 0]
        daily.append({
            "day": day,
            "wins": len(dw),
            "total_wins_usdc": round(sum(_row_pnl(r) for r in dw), 2),
            "losses": len(dl),
            "total_losses_usdc": round(sum(_row_pnl(r) for r in dl), 2),
            "net_pnl": round(sum(_row_pnl(r) for r in day_rows), 2),
            "fees": round(sum(_trade_fee_usd(r) for r in day_rows), 2),
        })

    def _fmt(r):
        return {
            "action": r["action"], "coin": r["coin"],
            "close_reason": r["reason"] or "?",
            "pnl": r["pnl"], "pnl_net": round(_row_pnl(r), 4), "closed_at": r["closed_at"],
        }

    return {
        "summary": {
            "total_wins": len(wins_rows),
            "total_wins_usdc": total_wins_usdc,
            "total_losses": len(losses_rows),
            "total_losses_usdc": total_losses_usdc,
            "win_rate": win_rate,
        },
        "daily": daily,
        "wins": [_fmt(r) for r in sorted(wins_rows, key=lambda r: r["closed_at"] or "", reverse=True)],
        "losses": [_fmt(r) for r in sorted(losses_rows, key=lambda r: r["closed_at"] or "", reverse=True)],
    }


@app.post("/api/cleanup")
def cleanup(email: str = Depends(require_user)):
    print(f"[AUDIT] /api/cleanup appele par {email} a {datetime.now(timezone.utc).isoformat()}")
    # v3.2 — FIX : le bouton de l interface attend un champ "message" (via
    # alert(r.message)), jamais renvoye jusqu ici (d ou l impression que le
    # bouton "ne faisait rien"). Utilise desormais cleanup_signals, qui
    # cible specifiquement les doublons/orphelins "ouverts" (voir db.py) —
    # les trades reellement fermes (historique du Bilan) ne sont jamais
    # touches par ce nettoyage.
    # Retrouve l ID exact (pas juste le coin) de chaque position reellement
    # ouverte en memoire, pour proteger UNIQUEMENT cette ligne precise —
    # les eventuels AUTRES doublons du meme coin restent nettoyables.
    protected_ids = _compute_protected_trade_ids()
    duplicates, stale = db.cleanup_signals(stale_hours=24, protected_ids=protected_ids)
    old_closed = db.delete_trades_older_than(30)
    total = duplicates + stale + old_closed
    if total == 0:
        message = "Rien a nettoyer — aucun signal en double ou orphelin trouve."
    else:
        parts = []
        if duplicates:
            parts.append(f"{duplicates} doublon(s) ouvert(s)")
        if stale:
            parts.append(f"{stale} signal(aux) orphelin(s) (>24h sans fermeture)")
        if old_closed:
            parts.append(f"{old_closed} trade(s) ferme(s) de plus de 30 jours")
        message = "Nettoyage termine : " + ", ".join(parts) + "."
    return {"ok": True, "message": message, "duplicates": duplicates, "stale": stale, "old_closed": old_closed}


@app.post("/api/reset-all")
def reset_all(email: str = Depends(require_user)):
    print(f"[AUDIT] /api/reset-all appele par {email} a {datetime.now(timezone.utc).isoformat()}")
    if bot.trading_enabled:
        raise HTTPException(400, "Arretez le bot avant une reinitialisation complete")
    # v3.2 — FIX : preserve les identifiants Hyperliquid/Finnhub (wallet, cle
    # privee, cle Finnhub) avant de tout effacer, puis les restaure apres —
    # ce ne sont pas des "donnees de trading" a effacer par une remise a
    # zero du portefeuille/historique, ce sont des identifiants de connexion.
    # Un utilisateur ayant clique par erreur sur ce bouton (juste en dessous
    # du nettoyage des doublons) se retrouvait auparavant a devoir tout
    # ressaisir sans comprendre pourquoi.
    preserved_keys = ("PRIVATE_KEY", "WALLET_ADDRESS", "FINNHUB_API_KEY")
    preserved = {k: cfg.get(k) for k in preserved_keys if cfg.get(k)}
    db.clear_all_trades()
    # v4.65 — SUR DEMANDE EXPLICITE : "on ne touche pas aux reglages" — ce
    # bouton effacait AUSSI tous les reglages personnalises
    # (db.clear_config_overrides() + remise a zero complete de cfg), ce qui
    # contredit frontalement l intention exprimee. Retire : seules les
    # DONNEES DE TRADING (trades, positions, portefeuille) sont effacees
    # desormais, la configuration (SL/TTP par mode, ADX, listes d actifs,
    # tous les reglages avances) reste intacte.
    for state in bot.states.values():
        state.position = None
        state.pnl = 0.0
        state.trades = 0
        state.wins = 0
        state.closed_trades.clear()
    # v4.121 — SUR DEMANDE EXPLICITE : Accumulation a desormais son PROPRE
    # emplacement (bot.accum_states), jamais reinitialise ci-dessus
    # auparavant.
    for accum_state in bot.accum_states.values():
        accum_state.position = None
        accum_state.pnl = 0.0
        accum_state.trades = 0
        accum_state.wins = 0
        accum_state.closed_trades.clear()
    for k, v in preserved.items():
        cfg[k] = v
    bot.cfg = cfg
    bot.capital = cfg["CAPITAL_USD"]
    bot.sessions = 0
    bot.total_pnl_all = 0.0
    bot.batch_entry_sizes = {}  # v4.297 — un lot par pot
    bot.clear_all_persisted_files()
    be.save_capital(bot.capital, 0, 0.0)
    be.save_batch_entry_size(None)
    db.set_meta("reset_at", db.now_iso())
    db.set_meta("initial_balance", str(bot.capital))
    db.set_meta("total_running_seconds", "0")
    db.set_meta("running_since", "")
    log_buffer.clear()
    return {"ok": True, "message": "Reinitialisation complete effectuee : signaux, trades, historique et portefeuille remis a zero."}


# ─────────────────────────────────────────────────────────────────────────
#  FICHIERS STATIQUES (index.html)
# ─────────────────────────────────────────────────────────────────────────
_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.get("/", response_class=HTMLResponse)
def index():
    with open(_HTML_PATH, "r", encoding="utf-8") as f:
        # v4.464 : jamais de copie en cache de la page (sinon une ancienne interface peut rester affichee apres un deploiement)
        return HTMLResponse(content=f.read(), headers={"Cache-Control": "no-store, max-age=0"})


# ── v4.372 — application installable sur smartphone (PWA) : icones generees en code, aucun fichier a deposer en plus ──
_ICON_CACHE = {}


def _png_icon(size):
    """Icone PNG sans dependance : fond sombre + lettre H bleue. Cache en memoire."""
    if size in _ICON_CACHE:
        return _ICON_CACHE[size]
    import struct
    import zlib
    bg, fg = (10, 14, 26), (59, 130, 246)
    lo, hi = int(size * 0.28), int(size * 0.72)          # zone de la lettre
    bar = max(int(size * 0.11), 2)
    mid0, mid1 = int(size * 0.47), int(size * 0.47) + bar
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            in_h = lo <= y < hi and (lo <= x < lo + bar or hi - bar <= x < hi or (mid0 <= y < mid1 and lo <= x < hi))
            row += bytes(fg if in_h else bg)
        rows.append(bytes(row))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b"")
    _ICON_CACHE[size] = png
    return png


@app.get("/icon-192.png")
def pwa_icon_192():
    return Response(content=_png_icon(192), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icon-512.png")
def pwa_icon_512():
    return Response(content=_png_icon(512), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/apple-touch-icon.png")
def pwa_icon_apple():
    return Response(content=_png_icon(180), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/manifest.webmanifest")
def pwa_manifest():
    return Response(content=json.dumps({
        "name": "HyperBot", "short_name": "HyperBot", "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#0a0e1a", "theme_color": "#0a0e1a", "lang": "fr",
        "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}]}),
        media_type="application/manifest+json")


@app.get("/sw.js")
def pwa_service_worker():
    # Aucun cache : le service worker ne sert qu'a rendre l'application installable (Android). Toujours la version en ligne.
    js = ("self.addEventListener('install',function(){self.skipWaiting();});"
          "self.addEventListener('activate',function(e){e.waitUntil(self.clients.claim());});"
          "self.addEventListener('fetch',function(e){e.respondWith(fetch(e.request));});"
          # v4.376 — alertes : affichage de la notification recue, puis ouverture de l'application au toucher
          "self.addEventListener('push',function(e){var d={};try{d=e.data?e.data.json():{};}catch(x){d={title:'HyperBot',body:e.data?e.data.text():''};}"
          "e.waitUntil(self.registration.showNotification(d.title||'HyperBot',{body:d.body||'',icon:'/icon-192.png',badge:'/icon-192.png',tag:d.tag||undefined,renotify:!!d.tag,data:{url:d.url||'/'}}));});"
          "self.addEventListener('notificationclick',function(e){e.notification.close();var u=(e.notification.data&&e.notification.data.url)||'/';"
          "e.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true}).then(function(cs){for(var i=0;i<cs.length;i++){if('focus' in cs[i]){try{cs[i].postMessage({tab:(u.indexOf('tab=')>=0?u.split('tab=')[1]:null)});}catch(x){}return cs[i].focus();}}"
          "return self.clients.openWindow(u);}));});")
    return Response(content=js, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


class PushSubBody(BaseModel):
    subscription: Dict[str, Any]


class PushUnsubBody(BaseModel):
    endpoint: str


class PushPrefsBody(BaseModel):
    prefs: Dict[str, Any]


@app.get("/api/push/status")
def push_status(email: str = Depends(require_user)):
    return push.status()


@app.post("/api/push/subscribe")
def push_subscribe(body: PushSubBody, email: str = Depends(require_user)):
    if not push.available():
        raise HTTPException(status_code=503, detail="Alertes indisponibles : la bibliotheque `cryptography` est absente (voir requirements.txt).")
    try:
        push.add_sub(body.subscription)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return push.status()


@app.post("/api/push/unsubscribe")
def push_unsubscribe(body: PushUnsubBody, email: str = Depends(require_user)):
    push.remove_sub(body.endpoint)
    return push.status()


@app.put("/api/push/prefs")
def push_prefs(body: PushPrefsBody, email: str = Depends(require_user)):
    try:
        push.set_prefs(body.prefs)
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    return push.status()


class PushHistDeleteBody(BaseModel):
    ids: List[int] = []
    everything: bool = False


@app.post("/api/push/history/delete")
def push_history_delete(body: PushHistDeleteBody, email: str = Depends(require_user)):
    n = push.delete_history(body.ids, body.everything)
    items = push.history(50)
    for it in items:
        o = it.get("opp")
        it["busy"] = bool(o and bot.manual.ticker_busy(o.get("ticker")))
        try:      # v4.386 : prix actuel, pour juger si l opportunite vaut encore la peine
            it["now_price"] = float((bot.all_mids or {}).get(o.get("ticker"))) if o and o.get("ticker") in (bot.all_mids or {}) else None
        except Exception:
            it["now_price"] = None
    return {"deleted": n, "items": items}


@app.get("/api/push/history")
def push_history(limit: int = Query(50, ge=1, le=100), email: str = Depends(require_user)):
    items = push.history(limit)
    for it in items:      # v4.382 : le bouton « Preparer le trade » disparait si une position est deja ouverte sur l actif
        o = it.get("opp")
        it["busy"] = bool(o and bot.manual.ticker_busy(o.get("ticker")))
        try:      # v4.386 : prix actuel, pour juger si l opportunite vaut encore la peine
            it["now_price"] = float((bot.all_mids or {}).get(o.get("ticker"))) if o and o.get("ticker") in (bot.all_mids or {}) else None
        except Exception:
            it["now_price"] = None
    return {"items": items}


@app.post("/api/push/test")
def push_test(email: str = Depends(require_user)):
    if not push.status()["devices"]:
        raise HTTPException(status_code=400, detail="Aucun appareil abonne : active d'abord les alertes sur cet appareil.")
    push.send_test()
    return {"ok": True}


@app.get("/health")
def health():
    return {
        "ok": True,
        "bot_running": bot.running,  # v4.14 — moteur (collecte/WS), toujours actif independamment du trading
        "trading_enabled": bot.trading_enabled,
        "version": be.BOT_VERSION,
        "build": be.BOT_BUILD,
        "data_dir": _DATA_DIR,
        "data_dir_configured": _DATA_DIR_CONFIGURED,
        "boot_count": BOOT_COUNT,
        "persistence_note": (
            "boot_count doit augmenter (1, 2, 3...) a chaque redeploiement. "
            "S il repart toujours a 1, le Volume Railway n est pas monte "
            "correctement (voir HYPERBOT_DATA_DIR)."
        ),
    }
