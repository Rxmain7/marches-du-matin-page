#!/usr/bin/env python3
"""Récupère les cours de tous les instruments de catalogue.json.

Écrit dans le dossier de sortie :
  cours.json     dernier cours, variation, performances et mini-courbes de chaque instrument
  h/<id>.json    historique détaillé (séance, 5 jours, 1 an, 5 ans), chargé à la demande

Règle importante : chaque cours porte sa propre heure (« t »). Si un instrument échoue,
son ancien cours est gardé avec son ancienne heure ; il n'est jamais présenté comme neuf.
Si moins de la moitié des cours sont récupérés, rien n'est écrit et le script échoue.

Usage : python3 cours.py <dossier_sortie> [dossier_precedent]
Sources : Yahoo Finance (cours), Bundesbank (taux allemand à 10 ans).
"""
import csv
import io
import json
import math
import statistics
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ICI = Path(__file__).resolve().parent
LOT = 20
FILS = 4
ENTETES = {"User-Agent": "Mozilla/5.0"}


def lire(url: str, essais: int = 3, entetes: dict = ENTETES) -> bytes:
    for n in range(essais):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=entetes), timeout=20) as r:
                return r.read()
        except Exception:
            if n == essais - 1:
                raise
            time.sleep(1.5 * (n + 1))


def spark(symboles: list, periode: str, pas: str) -> dict:
    """Séries de tous les symboles, par lots. Un lot en échec manque simplement au résultat."""
    lots = [symboles[i:i + LOT] for i in range(0, len(symboles), LOT)]

    def un(lot):
        q = ",".join(urllib.parse.quote(s) for s in lot)
        hote = "query1" if lots.index(lot) % 2 else "query2"
        try:
            return json.loads(lire(f"https://{hote}.finance.yahoo.com/v8/finance/spark?symbols={q}&range={periode}&interval={pas}"))
        except Exception as e:
            print(f"  lot {lot[0]}… ({periode}) : {e}", file=sys.stderr)
            return {}

    res = {}
    with ThreadPoolExecutor(FILS) as ex:
        for d in ex.map(un, lots):
            res.update({k: v for k, v in d.items() if isinstance(v, dict)})
    return res


def fiche(symbole: str) -> tuple:
    """Fuseau horaire et devise d'un instrument ajouté sans ces informations."""
    try:
        m = json.loads(lire(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbole)}?range=1d&interval=1d"))["chart"]["result"][0]["meta"]
        return m.get("exchangeTimezoneName") or "Europe/Paris", m.get("currency") or ""
    except Exception as e:
        print(f"  fiche {symbole} : {e}", file=sys.stderr)
        return "Europe/Paris", ""


def points(d: dict) -> list:
    return [(t, c) for t, c in zip((d or {}).get("timestamp") or [], (d or {}).get("close") or []) if c is not None]


def arr(x: float) -> float:
    """Arrondi à 6 chiffres significatifs au plus, 2 décimales au moins pour les grands nombres."""
    return round(x, 2) if abs(x) >= 1000 else float(f"{x:.6g}")


def par_jour(pts: list, tz: str) -> list:
    """Un point par jour de Bourse, à la date locale de la place."""
    z, res = ZoneInfo(tz), {}
    for t, c in pts:
        res[datetime.fromtimestamp(t, z).strftime("%Y-%m-%d")] = arr(c)
    return nettoyer([[j, res[j]] for j in sorted(res)])


def nettoyer(j: list) -> list:
    """Retire les points aberrants de la source (ex. division du titre mal ajustée quelques jours) :
    un cours divisé ou multiplié par 3 qui revient à son niveau en moins de 5 séances.
    Un vrai décrochage, qui dure, est conservé."""
    res, i = [], 0
    while i < len(j):
        if res and res[-1][1] > 0 and not 1 / 3 < j[i][1] / res[-1][1] < 3:
            retour = next((k for k in range(i + 1, min(i + 6, len(j))) if .65 < j[k][1] / res[-1][1] < 1.5), None)
            if retour:
                i = retour
                continue
        res.append(j[i])
        i += 1
    return res


def veille_de(jour: str) -> str:
    """Jour ouvré précédent (lundi → vendredi)."""
    d = date.fromisoformat(jour) - timedelta(days=1)
    while d.weekday() > 4:
        d -= timedelta(days=1)
    return d.isoformat()


def precedente(s: dict, c: float, jours: dict, jour: str, titre: bool, crypto: bool):
    """Clôture précédente, d'après la source la plus sûre selon le type d'instrument.

    - Actions et fonds cotés : la clôture de la veille dans la série quotidienne, car la variation
      « fullday » inclut les échanges après clôture aux États-Unis.
    - Cryptomonnaies : la veille à minuit, temps universel (elles cotent aussi le week-end) ; la
      variation « fullday » porte sur 24 heures glissantes et ne correspond pas à la courbe du jour.
    - Autres : cours moins variation du jour. « previousClose » est parfois en retard d'une séance
      (New York, Sydney, Hong Kong…), il ne sert qu'en dernier recours.
    """
    if crypto:
        hier = (date.fromisoformat(jour) - timedelta(days=1)).isoformat()
        return jours.get(hier) or s.get("previousClose") or s.get("chartPreviousClose")
    if titre and veille_de(jour) in jours:
        return jours[veille_de(jour)]
    if s.get("fulldayPrice") and s.get("fulldayChange") is not None:
        p = s["fulldayPrice"] - s["fulldayChange"]
        if not titre or abs(p / c - 1) > 2e-4:
            return p
    return s.get("previousClose") or s.get("chartPreviousClose")


def combler(jours: dict, prec) -> None:
    """Yahoo livre parfois la dernière séance avec un trou la veille : on y remet la clôture précédente."""
    if not prec or len(jours) < 3:
        return
    der, avant = sorted(jours)[-1], sorted(jours)[-2]
    if avant < veille_de(der) and abs(jours[avant] / prec - 1) > 1e-5:
        jours[veille_de(der)] = arr(prec)


def alleger(v: list, n: int) -> list:
    if len(v) <= n:
        return v
    return [v[round(i * (len(v) - 1) / (n - 1))] for i in range(n)]


def depuis(serie: list, debut: str):
    """Cours de référence : dernier point à la date demandée ou juste avant."""
    ref = None
    for j, c in serie:
        if j > debut:
            break
        ref = c
    return ref


def mesures(j: list, taux: bool, seances: int = 252) -> dict:
    """Performances (en %, ou en points pour un taux), moyennes mobiles et extrêmes sur un an."""
    if len(j) < 2:
        return {}
    dj, dc = date.fromisoformat(j[-1][0]), j[-1][1]

    def perf(jours=None, au=None):
        ref = depuis(j, au or (dj - timedelta(days=jours)).isoformat())
        if ref is None or ref == 0:
            return None
        return round(dc - ref, 3) if taux else round((dc / ref - 1) * 100, 2)

    val = [c for _, c in j]
    un_an = [c for d, c in j if d >= (dj - timedelta(days=366)).isoformat()]
    m = {"s1": perf(7), "m1": perf(30), "m3": perf(91), "m6": perf(182), "an": perf(au=f"{dj.year - 1}-12-31"), "a1": perf(365)}
    # l'historique d'un an commence parfois quelques jours trop tard : on prend alors le premier point
    if m["a1"] is None and len(j) > 235:
        m["a1"] = round(dc - val[0], 3) if taux else round((dc / val[0] - 1) * 100, 2)
    if len(val) >= 50:
        m["mm50"] = arr(sum(val[-50:]) / 50)
    if len(val) >= 200:
        m["mm200"] = arr(sum(val[-200:]) / 200)
    if not taux and len(val) > 31 and min(val[-31:]) > 0:
        # volatilité historique : écart type des rendements quotidiens sur 30 séances, annualisé
        r = [math.log(b / a) for a, b in zip(val[-31:], val[-30:])]
        m["vol"] = round(statistics.stdev(r) * math.sqrt(seances) * 100, 1)
    if len(un_an) > 100:
        m["haut"], m["bas"] = max(un_an), min(un_an)
    return {k: v for k, v in m.items() if v is not None}


# ---------- Sentiment de marché ----------
# Score de 0 (aversion au risque) à 100 (appétit pour le risque) : moyenne de 4 composantes,
# chacune exprimée en rang centile sur un an glissant.
NIVEAUX = [(25, "Forte aversion au risque"), (45, "Aversion au risque"), (55, "Neutre"), (75, "Appétit pour le risque"), (101, "Fort appétit pour le risque")]


def fr(x: float, d: int = 1) -> str:
    return f"{x:.{d}f}".replace(".", ",").replace("-", "−")


def sentiment(secteurs: list) -> dict:
    d = spark(["^GSPC", "^VIX", "HYG", "IEF"], "2y", "1d")
    dicos = [dict(par_jour(points(d.get(s)), "America/New_York")) for s in ("^GSPC", "^VIX", "HYG", "IEF")]
    jours = sorted(set.intersection(*(set(x) for x in dicos)))
    if len(jours) < 400:
        raise ValueError("historique trop court")
    spx, vix, hyg, ief = [[x[j] for j in jours] for x in dicos]

    def r20(v, i):
        return v[i] / v[i - 20] - 1

    debut = 145
    bruts = [{"vix": vix[i], "elan": spx[i] / (sum(spx[i - 124:i + 1]) / 125) - 1,
              "refuge": r20(spx, i) - r20(ief, i), "credit": r20(hyg, i) - r20(ief, i)} for i in range(debut, len(jours))]
    sc = {}
    for k in ("vix", "elan", "refuge", "credit"):
        sc[k] = []
        for n, b in enumerate(bruts):
            fen = [x[k] for x in bruts[max(0, n - 251):n + 1]]
            c = 100 * sum(v <= b[k] for v in fen) / len(fen)
            sc[k].append(100 - c if k == "vix" else c)
    der, b = {k: v[-1] for k, v in sc.items()}, bruts[-1]

    def relatif(x, quoi, ref):
        return f"{'Surperformance' if x >= 0 else 'Sous-performance'} {quoi} de {fr(abs(x) * 100)} point{'s' if abs(x) >= .02 else ''} {ref}, sur 20 séances."

    comp = [
        {"nom": "Volatilité implicite", "score": round(der["vix"]), "detail": f"VIX à {fr(vix[-1])}. Composante inversée : une volatilité élevée pèse sur l'indice."},
        {"nom": "Momentum", "score": round(der["elan"]), "detail": f"S&P 500 à {'+' if b['elan'] >= 0 else ''}{fr(b['elan'] * 100)} % de sa moyenne mobile 125 jours."},
        {"nom": "Actions contre emprunts d'État", "score": round(der["refuge"]), "detail": relatif(b["refuge"], "des actions", "face aux emprunts d'État")},
        {"nom": "Crédit à haut rendement", "score": round(der["credit"]), "detail": relatif(b["credit"], "du haut rendement", "face aux emprunts d'État")},
    ]
    score = sum(der.values()) / 4
    hist = [[j, round(sum(sc[k][n] for k in sc) / 4, 1)] for n, j in enumerate(jours[debut:])][-130:]
    larges = [s for s in secteurs if "mm50" in s]
    return {"score": round(score), "niveau": next(n for s, n in NIVEAUX if score < s), "composantes": comp, "historique": hist, "date": jours[-1],
            "largeur": [sum(s["c"] > s["mm50"] for s in larges), len(larges)]}


def taux_allemand() -> list:
    """Rendement des emprunts d'État allemands à 10 ans, publié chaque jour ouvré par la Bundesbank."""
    url = "https://api.statistiken.bundesbank.de/rest/data/BBSIS/D.I.ZST.ZI.EUR.S1311.B.A604.R10XX.R.A.A._Z._Z.A?lastNObservations=1900&detail=dataonly"
    txt = lire(url, entetes={"Accept": "application/vnd.sdmx.data+csv", **ENTETES}).decode("utf-8-sig")
    res = []
    for ligne in csv.reader(io.StringIO(txt), delimiter=";"):
        for i, cel in enumerate(ligne[:-1]):
            if len(cel) == 10 and cel[4:5] == "-" and cel[7:8] == "-":
                try:
                    res.append([cel, float(ligne[i + 1])])
                except ValueError:
                    pass  # jour férié ou week-end : « . »
                break
    return res


def main() -> int:
    sortie = Path(sys.argv[1])
    avant = Path(sys.argv[2]) if len(sys.argv) > 2 else sortie
    cat = json.loads((ICI / "catalogue.json").read_text(encoding="utf-8"))["instruments"]
    try:
        anciens = {x["id"]: x for x in json.loads((avant / "cours.json").read_text(encoding="utf-8"))["instruments"]}
    except (OSError, ValueError, KeyError):
        anciens = {}

    def ancien_h(i):
        try:
            return json.loads((avant / "h" / f"{i}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    for x in cat:
        if not x.get("source") and ("tz" not in x or "dev" not in x):
            x["tz"], x["dev"] = fiche(x["sym"])
    yahoo = [x["sym"] for x in cat if not x.get("source")]
    seance, cinq, an = spark(yahoo, "1d", "5m"), spark(yahoo, "5d", "30m"), spark(yahoo, "1y", "1d")
    if len(seance) < len(yahoo) / 2 or len(an) < len(yahoo) / 2:
        print(f"Trop peu de cours reçus ({len(seance)}/{len(yahoo)}) : rien n'est publié.", file=sys.stderr)
        return 1
    # la série longue change peu : une fois par jour suffit
    auj = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    vieux = {x["id"]: ancien_h(x["id"]) for x in cat}
    a_faire = [x["sym"] for x in cat if not x.get("source") and vieux[x["id"]].get("maj5") != auj]
    longue = spark(a_faire, "5y", "1wk") if a_faire else {}
    try:
        de10 = taux_allemand()
    except Exception as e:
        print(f"  Bundesbank : {e}", file=sys.stderr)
        de10 = []

    (sortie / "h").mkdir(parents=True, exist_ok=True)
    res, neufs = [], 0
    for x in cat:
        i, taux, h = x["id"], x["groupe"] == "taux", vieux[x["id"]]
        base = {k: x[k] for k in ("id", "nom", "sym", "groupe", "zone", "mots", "fonds", "dev", "pf", "source") if x.get(k)}
        if x.get("source") == "Bundesbank":
            if len(de10) > 300:
                j = de10[-262:]
                t = min(int(time.time()), int(datetime.fromisoformat(j[-1][0] + "T18:00:00+00:00").timestamp()))
                item = {**base, "c": j[-1][1], "p": j[-2][1], "t": t, **mesures(j, True), "m": alleger([c for _, c in j[-64:]], 32)}
                h = {"j": j, "l": de10[::5], "maj5": auj}
                neufs += 1
            elif i in anciens:
                item = {**anciens[i], **base}
            else:
                continue
        else:
            s, pts = seance.get(x["sym"]) or {}, points(seance.get(x["sym"]))
            if not pts:  # fonds valorisés une fois par jour : dernière valeur de la série quotidienne
                s, pts = {}, points(an.get(x["sym"]))[-1:]
            if not pts and i not in anciens:
                print(f"  aucun cours : {x['nom']}", file=sys.stderr)
                continue
            if not pts:
                item = {**anciens[i], **base}
            else:
                c, t = pts[-1][1], pts[-1][0]
                # historique quotidien, complété par ce qu'on avait déjà (certaines places n'en donnent pas)
                jours = {d: v for d, v in h.get("j") or []}
                neuf = par_jour(points(an.get(x["sym"])), x["tz"])
                jours = dict(map(tuple, neuf)) if len(neuf) > 20 else {**jours, **dict(map(tuple, neuf))}
                jour = datetime.fromtimestamp(t, ZoneInfo(x["tz"])).strftime("%Y-%m-%d")
                jours[jour] = arr(c)
                prec = precedente(s, c, jours, jour, x["groupe"] in ("action", "secteur", "fonds") or "pf" in x, x["groupe"] == "crypto")
                combler(jours, prec)
                j = [[d, jours[d]] for d in sorted(jours)][-262:]
                if not prec and len(j) > 1:
                    prec = j[-2][1]
                item = {**base, "c": arr(c), "t": t, **mesures(j, taux, 365 if x["groupe"] == "crypto" else 252)}
                if prec:
                    item["p"] = arr(prec)
                if s.get("start") and s.get("end"):
                    item["o"], item["f"] = s["start"], s["end"]
                if len(pts) > 5:
                    item["i"] = alleger([arr(v) for _, v in pts], 28)
                if len(j) > 40:
                    item["m"] = alleger([v for _, v in j[-64:]], 32)
                h = {**h, "i": [[a, arr(b)] for a, b in pts] if len(pts) > 5 else [], "w": [[a, arr(b)] for a, b in points(cinq.get(x["sym"]))] or h.get("w") or [], "j": j}
                l5 = points(longue.get(x["sym"]))
                if len(l5) > 60:
                    h["l"], h["maj5"] = par_jour(l5, x["tz"]), auj
                neufs += 1
        res.append(item)
        (sortie / "h" / f"{i}.json").write_text(json.dumps(h, separators=(",", ":")), encoding="utf-8")

    out = {"maj": int(time.time()), "instruments": res}
    try:
        out["sentiment"] = sentiment([x for x in res if x["groupe"] == "secteur"])
    except Exception as e:
        print(f"  sentiment : {e}", file=sys.stderr)
        try:
            out["sentiment"] = json.loads((avant / "cours.json").read_text(encoding="utf-8"))["sentiment"]
        except (OSError, ValueError, KeyError):
            pass
    (sortie / "cours.json").write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{neufs}/{len(cat)} cours à jour, sentiment {'ok' if 'sentiment' in out else 'absent'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
