"""v4.639 — ENREGISTREUR DU CARNET D ORDRES (MESURE SEULE, BTC / ETH / PAXG par defaut).

Une seule souscription WebSocket l2Book par actif, avec nSigFigs = 4 : les 20 niveaux par cote couvrent environ 0,45 % (BTC) a 1,5 % (ETH) du prix
(en precision maximale ils ne couvriraient que 0,05 % : les profondeurs 0,25 % et 0,5 % seraient vides de sens). Un echantillon par seconde et par actif
au plus, agrege par tranche de 5 minutes. Aucune decision n en depend.

Colonnes d une tranche (tout en USD ou en rapport -1 .. +1, + = plus de liquidite posee cote acheteur) :
  n            echantillons
  imb10/imb25  desequilibre (bids - asks) / (bids + asks) dans 0,10 % / 0,25 % du prix
  imb_cov      desequilibre sur toute la profondeur couverte ; imb_top : sur les 5 premiers niveaux
  cov          profondeur couverte (% du prix, cote le moins profond)
  bid25/ask25  liquidite posee a moins de 0,25 % (USD, moyenne)
  wall_ratio   part du plus gros niveau dans la liquidite couverte (moyenne) ; wall_off : sa distance au prix (%, + = vendeur au-dessus, - = acheteur en dessous, dernier echantillon)
  wall_gone    murs qui ont disparu (taille divisee par plus de 3) alors que le prix en etait encore a plus de 0,03 % : liquidite retiree sans avoir ete touchee
  wall_hit     murs consommes ou retires quand le prix etait a moins de 0,03 % : le mur a ete atteint
  mid          dernier prix milieu
"""
import threading

BUCKET_MS = 300000
WALL_FACTOR = 3.0


def _levels(side):
    out = []
    for x in side or []:
        try:
            px, sz = float(x["px"]), float(x["sz"])
            if px > 0 and sz > 0:
                out.append((px, px * sz))
        except Exception:
            continue
    return out


class BookRecorder:
    def __init__(self, coins=(), bucket_ms=BUCKET_MS):
        self.coins = set(coins or ())
        self.bucket_ms = int(bucket_ms)
        self.lock = threading.Lock()
        self.cur = {}        # coin -> tranche en cours
        self.closed = []     # lignes terminees
        self.prev_wall = {}  # coin -> (px, cote, usd)
        self.last_ts = {}
        self.last_seen = {}

    def _new(self, coin, t0):
        return {"coin": coin, "t0": t0, "n": 0, "imb10": 0.0, "imb25": 0.0, "imb_cov": 0.0, "imb_top": 0.0, "cov": 0.0,
                "bid25": 0.0, "ask25": 0.0, "wall_ratio": 0.0, "wall_off": None, "wall_gone": 0, "wall_hit": 0, "mid": None}

    def _close(self, b):
        n = b["n"]
        if n <= 0:
            return
        self.closed.append((b["coin"], b["t0"], n, round(b["imb10"] / n, 4), round(b["imb25"] / n, 4), round(b["imb_cov"] / n, 4), round(b["imb_top"] / n, 4),
                            round(b["cov"] / n, 4), round(b["bid25"] / n), round(b["ask25"] / n), round(b["wall_ratio"] / n, 4),
                            (round(b["wall_off"], 4) if b["wall_off"] is not None else None), b["wall_gone"], b["wall_hit"], b["mid"]))

    def on_book(self, msg, now_ms):
        """msg : {"channel": "l2Book", "data": {"coin", "time", "levels": [bids, asks]}}. Ne leve jamais d exception."""
        try:
            d = msg.get("data") if isinstance(msg, dict) else None
            if not d:
                return
            coin = d.get("coin")
            if self.coins and coin not in self.coins:
                return
            lv = d.get("levels") or []
            if len(lv) != 2:
                return
            now_ms = int(now_ms)
            if now_ms - self.last_ts.get(coin, 0) < 1000:
                return
            bids, asks = _levels(lv[0]), _levels(lv[1])
            if len(bids) < 5 or len(asks) < 5:
                return
            mid = (bids[0][0] + asks[0][0]) / 2.0
            if mid <= 0 or asks[0][0] < bids[0][0]:
                return
            self.last_ts[coin] = now_ms
            cov = min(mid - bids[-1][0], asks[-1][0] - mid) / mid * 100.0
            if cov <= 0:
                return

            def within(side, pct, sg):
                lim = mid * (1 + sg * pct / 100.0)
                return sum(u for p, u in side if (p >= lim if sg < 0 else p <= lim))

            def imb(b, a):
                return (b - a) / (b + a) if (b + a) > 0 else 0.0
            b10, a10 = within(bids, 0.10, -1), within(asks, 0.10, 1)
            b25, a25 = within(bids, 0.25, -1), within(asks, 0.25, 1)
            bc, ac = within(bids, cov, -1), within(asks, cov, 1)
            bt, at = sum(u for _, u in bids[:5]), sum(u for _, u in asks[:5])
            tot = bc + ac
            allv = [(u, p, "bid") for p, u in bids if p >= mid * (1 - cov / 100.0)] + [(u, p, "ask") for p, u in asks if p <= mid * (1 + cov / 100.0)]
            wall = max(allv) if allv else None
            t0 = now_ms // self.bucket_ms * self.bucket_ms
            with self.lock:
                b = self.cur.get(coin)
                if b is not None and b["t0"] != t0:
                    self._close(b)
                    b = None
                if b is None:
                    b = self.cur[coin] = self._new(coin, t0)
                pw = self.prev_wall.get(coin)
                if pw:
                    ppx, pside, pusd = pw
                    side_now = bids if pside == "bid" else asks
                    usd_now = next((u for p, u in side_now if abs(p - ppx) < 1e-12 * max(ppx, 1)), 0.0)
                    inside = (ppx >= mid * (1 - cov / 100.0)) if pside == "bid" else (ppx <= mid * (1 + cov / 100.0))
                    if inside and usd_now < pusd / WALL_FACTOR:
                        if abs(mid - ppx) / mid * 100.0 > 0.03:
                            b["wall_gone"] += 1
                        else:
                            b["wall_hit"] += 1
                b["n"] += 1
                b["imb10"] += imb(b10, a10)
                b["imb25"] += imb(b25, a25)
                b["imb_cov"] += imb(bc, ac)
                b["imb_top"] += imb(bt, at)
                b["cov"] += cov
                b["bid25"] += b25
                b["ask25"] += a25
                if wall and tot > 0:
                    b["wall_ratio"] += wall[0] / tot
                    b["wall_off"] = (wall[1] - mid) / mid * 100.0
                    self.prev_wall[coin] = (wall[1], wall[2], wall[0])
                b["mid"] = mid
                self.last_seen[coin] = now_ms
        except Exception:
            return

    def drain(self, now_ms):
        """Lignes de tranches TERMINEES (la tranche en cours reste en memoire)."""
        t0 = int(now_ms) // self.bucket_ms * self.bucket_ms
        with self.lock:
            for coin, b in list(self.cur.items()):
                if b["t0"] < t0:
                    self._close(b)
                    del self.cur[coin]
            rows, self.closed = self.closed, []
        return rows

    def status(self, now_ms):
        with self.lock:
            return {c: round((int(now_ms) - t) / 1000.0, 1) for c, t in self.last_seen.items()}
