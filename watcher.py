"""Robot Bourse : cours, historique, alertes ntfy et comité hebdo.

Lancé par GitHub Actions (.github/workflows/bourse.yml).
MODE=watch  -> met à jour data/prices.json, data/history.json, envoie les alertes
MODE=comite -> idem + comité d'investissement IA (data/comite.md)
"""
import datetime as dt
import json
import os
import re

import requests
import yfinance as yf

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
MACRO = {
    "^GSPC": "S&P 500", "^IXIC": "Nasdaq", "^FCHI": "CAC 40", "^STOXX50E": "Euro Stoxx 50",
    "^VIX": "VIX", "BZ=F": "Brent", "^TNX": "Taux US 10 ans", "GC=F": "Or", "EURUSD=X": "EUR/USD",
}
APP_URL = os.environ.get("APP_URL", "")


def load(name, default):
    try:
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(name, obj):
    path = os.path.join(ROOT, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def quote(ticker):
    try:
        h = yf.Ticker(ticker).history(period="1y", interval="1d", auto_adjust=False)
        h = h.dropna(subset=["Close"])
        if h.empty:
            return None
        close = h["Close"]
        last = float(close.iloc[-1])
        prev = float(close.iloc[-2]) if len(close) > 1 else last
        return {
            "price": round(last, 4),
            "prev": round(prev, 4),
            "chg": round((last / prev - 1) * 100, 2) if prev else 0.0,
            "high52": round(float(h["High"].max()), 4),
            "low52": round(float(h["Low"].min()), 4),
            "date": str(h.index[-1].date()),
        }
    except Exception as exc:  # Yahoo renvoie parfois des erreurs ponctuelles
        print(f"[cours] {ticker}: {exc}")
        return None


def ntfy(title, message, priority=3, tags=None):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    print(f"[alerte] {title} | {message}")
    if not topic:
        return
    body = {"topic": topic, "title": title, "message": message, "priority": priority, "tags": tags or []}
    if APP_URL:
        body["click"] = APP_URL
    try:
        requests.post("https://ntfy.sh/", json=body, timeout=15)
    except requests.RequestException as exc:
        print(f"[ntfy] {exc}")


def account_values(pf, quotes, fx):
    """Valeur de chaque compte dans sa propre devise (PEA en EUR, eToro en USD)."""
    out = {}
    for acct, info in pf["accounts"].items():
        cur = info.get("currency", "EUR")
        total = float(info.get("cash", 0))
        for p in pf["positions"]:
            if p["account"] != acct:
                continue
            q = quotes.get(p.get("ticker") or "")
            if p.get("qty", 0) > 0 and q:
                conv = 1.0
                if p.get("currency") != cur:
                    conv = fx if cur == "USD" else 1 / fx
                total += p["qty"] * q["price"] * conv
            else:
                total += float(p.get("fallbackValue", 0))
        out[acct] = round(total, 2)
    return out


def run_watch(pf):
    tickers = sorted({p["ticker"] for p in pf["positions"] if p.get("ticker")})
    quotes = {t: q for t in tickers if (q := quote(t))}
    macro = {}
    for t, label in MACRO.items():
        q = quote(t)
        if q:
            q["label"] = label
            macro[t] = q
    fx = macro.get("EURUSD=X", {}).get("price") or 1.16
    now = dt.datetime.now(dt.timezone.utc)
    prices = {"updated": now.isoformat(timespec="minutes"), "fx": {"EURUSD": fx}, "quotes": quotes, "macro": macro}
    save("data/prices.json", prices)

    # Historique : une ligne par jour (la dernière valeur du jour écrase la précédente)
    vals = account_values(pf, quotes, fx)
    hist = load("data/history.json", [])
    today = now.date().isoformat()
    hist = [h for h in hist if h.get("d") != today]
    hist.append({"d": today, **vals, "fx": fx})
    hist.sort(key=lambda h: h["d"])
    save("data/history.json", hist)

    check_alerts(pf, quotes, macro, now)
    return quotes, macro, fx


def check_alerts(pf, quotes, macro, now):
    state = load("data/state.json", {})
    cfg = pf.get("settings", {})
    active = set()
    today = now.date().isoformat()

    def fire(key, title, msg, prio=3, tags=None, daily=False):
        k = f"{key}:{today}" if daily else key
        active.add(k)
        if k not in state:
            state[k] = today
            ntfy(title, msg, prio, tags)

    for p in pf["positions"]:
        q = quotes.get(p.get("ticker") or "")
        if not q:
            continue
        t, name, px, cur = p["ticker"], p["name"], q["price"], p.get("currency", "")
        acct = pf["accounts"][p["account"]]["label"]
        for lvl in p.get("buy", []):
            if px <= lvl["price"]:
                fire(f"{t}:buy:{lvl['price']}", f"Zone d'achat — {name}",
                     f"{acct} : {t} à {px:.2f} {cur} ≤ {lvl['price']}. Ordre prévu : {lvl.get('amount', '?')}.",
                     4, ["green_circle"])
        for lvl in p.get("tp", []):
            if px >= lvl["price"]:
                fire(f"{t}:tp:{lvl['price']}", f"Prise de bénéfices — {name}",
                     f"{acct} : {t} à {px:.2f} {cur} ≥ {lvl['price']}. Alléger {lvl.get('pct', '?')} % de la ligne.",
                     4, ["moneybag"])
        if p.get("stop") and px <= p["stop"]:
            fire(f"{t}:stop", f"Thèse à revoir — {name}",
                 f"{acct} : {t} à {px:.2f} {cur} sous le seuil {p['stop']}. Vérifier si la thèse est cassée.",
                 5, ["warning"])
        if abs(q["chg"]) >= cfg.get("dailyMovePct", 4):
            fire(f"{t}:move", f"Mouvement fort — {name}",
                 f"{t} {q['chg']:+.2f} % aujourd'hui ({px:.2f} {cur}).", 3, ["chart_with_upwards_trend"], daily=True)

    vix = macro.get("^VIX", {}).get("price")
    if vix and vix >= cfg.get("vixAlert", 25):
        fire("macro:vix", "Volatilité élevée", f"VIX à {vix:.1f} : marché en mode aversion au risque.", 4, ["rotating_light"])
    brent = macro.get("BZ=F", {}).get("price")
    if brent and brent >= cfg.get("brentAlert", 110):
        fire("macro:brent", "Pétrole sous tension", f"Brent à {brent:.1f} $ : pression inflation / taux.", 4, ["oil_drum"])
    for idx in ("^GSPC", "^FCHI"):
        q = macro.get(idx)
        if q and q["chg"] <= -cfg.get("indexDropPct", 2.5):
            fire(f"macro:{idx}:drop", f"Forte baisse {q['label']}", f"{q['label']} {q['chg']:+.2f} % : vérifier les ordres d'achat.", 4, ["small_red_triangle_down"], daily=True)

    tomorrow = (now.date() + dt.timedelta(days=1)).isoformat()
    for ev in pf.get("events", []):
        if ev.get("date") == tomorrow:
            fire(f"event:{ev['date']}:{ev['label']}", "Demain sur les marchés", ev["label"], 3, ["calendar"], daily=True)

    # Réarmement : un niveau qui n'est plus atteint peut redéclencher plus tard.
    limit = (now.date() - dt.timedelta(days=10)).isoformat()
    state = {k: v for k, v in state.items() if k in active or (re.search(r":\d{4}-\d{2}-\d{2}$", k) and v >= limit)}
    save("data/state.json", state)


def run_comite(pf, quotes, macro, fx):
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        print("[comité] pas de clé ANTHROPIC_API_KEY, ignoré")
        return
    with open(os.path.join(ROOT, "prompt_comite.md"), encoding="utf-8") as f:
        system = f.read()
    lines = []
    for acct, info in pf["accounts"].items():
        lines.append(f"\n### Compte {info['label']} (devise {info['currency']}, liquidités {info['cash']})")
        for p in [x for x in pf["positions"] if x["account"] == acct]:
            q = quotes.get(p.get("ticker") or "", {})
            lines.append(json.dumps({"ticker": p.get("ticker"), "nom": p["name"], "devise": p.get("currency"),
                                     "quantite": p.get("qty"), "cours": q.get("price"), "var_jour": q.get("chg"),
                                     "plus_haut_1an": q.get("high52"), "plus_bas_1an": q.get("low52"),
                                     "valeur_si_quantite_inconnue": p.get("fallbackValue") if not p.get("qty") else None,
                                     "niveaux_achat": p.get("buy"), "allegements": p.get("tp"), "these": p.get("thesis")},
                                    ensure_ascii=False))
    mac = "; ".join(f"{v['label']} {v['price']} ({v['chg']:+.2f} %)" for v in macro.values())
    user = (f"Date : {dt.date.today().isoformat()}. EUR/USD {fx}.\nMarchés : {mac}\n"
            f"Portefeuille :{''.join(chr(10) + l for l in lines)}\nRends le comité hebdomadaire.")
    messages = [{"role": "user", "content": user}]
    text = ""
    for _ in range(4):
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=600, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"), "max_tokens": 8000,
                  "system": system, "messages": messages,
                  "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 8}]})
        if r.status_code != 200:
            print(f"[comité] erreur API {r.status_code}: {r.text[:300]}")
            return
        data = r.json()
        text += "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
        if data.get("stop_reason") != "pause_turn":
            break
        messages.append({"role": "assistant", "content": data["content"]})
    with open(os.path.join(DATA, "comite.md"), "w", encoding="utf-8") as f:
        f.write(text)
    plan = text.split("PLAN D'ACTION", 1)[-1] if "PLAN D'ACTION" in text else text
    plan = re.sub(r"```.*?```", "", plan, flags=re.S)
    plan = re.sub(r"[#*|]", "", plan).strip()
    ntfy("Comité hebdo disponible", plan[:700] or "Ouvre l'app, onglet Conseil.", 4, ["briefcase"])


if __name__ == "__main__":
    portfolio = load("portfolio.json", None)
    if not portfolio:
        raise SystemExit("portfolio.json introuvable")
    q, m, fx_rate = run_watch(portfolio)
    if os.environ.get("MODE", "watch") == "comite":
        run_comite(portfolio, q, m, fx_rate)
