#!/usr/bin/env python3
"""Graphiques 1920×1080 (pour la vidéo) à partir d'une campagne : python etudes/visuels_campagne.py [etiquette]

Lit out/campagne/<etiquette>/checkpoint.sqlite3 en lecture seule ; écrit out/visuels/<etiquette>/*.png.
"""
import collections
import gzip
import json
import sqlite3
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from shapely import wkb

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
from sim import config as C            # noqa: E402
from sim import montecarlo as MC       # noqa: E402

# style par défaut de matplotlib (couleurs tab10, axes encadrés)
BLEU, ORANGE, VERT, ROUGE, VIOLET, GRIS = "C0", "C1", "C2", "C3", "C4", "C7"
plt.rcParams.update({"font.size": 11, "figure.figsize": (9.6, 5.4), "savefig.dpi": 200})

etq = sys.argv[1] if len(sys.argv) > 1 else "nuit"
src = RACINE / "out" / "campagne" / etq / "checkpoint.sqlite3"
sortie = RACINE / "out" / "visuels" / etq
sortie.mkdir(parents=True, exist_ok=True)
base = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
rapide, sitl, date = collections.defaultdict(list), {}, None
for mode, d, lab, i, blob in base.execute("select mode,date,config,run,donnees from resultats order by run"):
    r = json.loads(gzip.decompress(blob))
    date = d
    if mode == "rapide":
        r.pop("trace", None)
        rapide[lab].append(r)
    elif "erreur" not in r:
        sitl[(lab, i)] = r
jour = "/".join(reversed(date.split("-")))
cfg = C.charger()


def figure(titre, note=""):
    fig, ax = plt.subplots(layout="constrained")
    ax.set_title(titre)
    fig.supxlabel(NOTE + (" " + note if note else ""), fontsize=7.5, color="0.35")
    return fig, ax


def sauver(fig, nom):
    fig.savefig(sortie / nom)
    plt.close(fig)
    print(sortie / nom)


NOTE = f"Simulation, météo réelle. Largage Irlande → Terre-Neuve le {jour}."

# 1. comment finissent les 500 traversées
groupes = [("Pris par la pêche", ("capture", "perdu_filet"), BLEU), ("Logiciel / calculateur", ("calculateur", "logiciel", "failsafe"), ORANGE),
           ("GPS, barre ou moteur", ("navigation", "sans_gouverne", "sans_propulsion"), VERT),
           ("Batterie vide", ("panne_energie",), ROUGE), ("Autre", None, GRIS), ("Arrivée", ("arrivee",), "k")]
refs = [("V", "Tout validé"), ("P", "Tout partiel"), ("C", "Coque auto-redressante partielle,\nautres solutions absentes"), ("A", "Rien de fait")]
n = len(rapide["V"])
fig, ax = figure(f"Causes de fin de mission ({n} runs par configuration)")
connus = {f for _, fs, _ in groupes if fs for f in fs}
for y, (lab, nom) in enumerate(reversed(refs)):
    c = collections.Counter(r["fin"] for r in rapide[lab])
    gauche = 0.0
    for nom_g, fins, coul in groupes:
        v = 100 * sum(k for f, k in c.items() if (f in fins if fins else f not in connus)) / n
        ax.barh(y, v, left=gauche, color=coul, height=0.6, label=nom_g if y == 0 else None)
        if v >= 7:
            ax.text(gauche + v / 2, y, f"{v:.0f} %", ha="center", va="center", fontsize=9, color="white")
        gauche += v
    ax.text(101.5, y, f"{c['arrivee']} arr.", va="center", fontsize=9)
ax.set_yticks(range(len(refs)), [nom for _, nom in reversed(refs)])
ax.set_xlim(0, 112)
ax.set_xticks(range(0, 101, 20))
ax.set_xlabel("part des runs (%)")
ax.legend(loc="upper center", bbox_to_anchor=(0.3, -0.13), ncols=6, fontsize=8)
sauver(fig, "1_comment_ca_finit.png")

# 2. ce qui fait perdre la traversée
NOMS = {"S1": "Coque", "S2": "Couplage magnétique", "S3": "Moteur brushless", "S4": "Protection hélice", "S5": "Barre robuste",
        "S6": "Double circuit énergie", "S7": "Bilan énergétique", "S8": "Gestion de l'énergie", "S9": "Étanchéité",
        "S10": "Logiciel", "S11": "Watchdog", "S12": "Navigation ArduPilot", "S13": "Tests avant départ", "S14": "Liaison satellite",
        "S15": "AIS et visibilité", "S16": "Anti-filets", "S17": "Anti-salissures", "S18": "Balise de survie",
        "S19": "Choix de la route", "S20": "Démarche progressive"}
ref = rapide["V"]
total = sum(r["fin"] == "arrivee" for r in ref)
lignes = []
for s, nom in NOMS.items():
    rs = rapide.get(f"V_{s}=P")
    if rs:
        ic = MC.bootstrap_diff(ref, rs, lambda r: r["fin"] == "arrivee")
        lignes.append((sum(r["fin"] == "arrivee" for r in rs), f"{nom} ({s})", ic[2] < 0))
lignes.sort(key=lambda l: (l[0], l[1]))
lignes = lignes[:9]
fig, ax = figure(f"Arrivées sur {n} quand une seule solution est partielle (les autres validées)",
                 "Gris : hasard non exclu (IC 90 %).")
y = np.arange(len(lignes))[::-1]
ax.barh(y, [l[0] for l in lignes], color=[ORANGE if l[2] else GRIS for l in lignes])
for yi, (v, _, _) in zip(y, lignes):
    ax.text(v + 0.01 * total, yi, str(v), va="center", fontsize=10)
ax.axvline(total, color="k", ls="--", lw=1, label=f"toutes validées : {total}")
ax.set_yticks(y, [l[1] for l in lignes])
ax.set_xlim(0, total * 1.22)
ax.set_xlabel("nombre d'arrivées")
ax.grid(axis="x", alpha=0.4)
ax.set_ylim(-0.6, len(lignes) + 0.4)
ax.legend(loc="upper right", fontsize=9)
sauver(fig, "2_solutions_critiques.png")

if sitl:
    # 3. SITL contre modèle rapide
    pts = [(r["rapide"]["jours_fin"], r["sitl"]["jours_fin"], r["rapide"]["fin"] == r["sitl"]["fin"]) for r in sitl.values()]
    meme = sum(p[2] for p in pts)
    fig, ax = figure(f"Durée de mission, {len(pts)} runs : même cause de fin dans {meme} cas", "SITL limité à 30 j.")
    m = max(max(a, b) for a, b, _ in pts) * 1.08
    ax.plot([0, m], [0, m], color="k", lw=1, ls="--", label="y = x")
    for ok, coul, forme, nom in ((True, BLEU, "o", "même cause de fin"), (False, ORANGE, "x", "cause différente")):
        sel = [(a, b) for a, b, k in pts if k == ok]
        if sel:
            ax.scatter(*zip(*sel), s=45, color=coul, marker=forme, label=nom, zorder=3)
    ax.set_xlim(0, m)
    ax.set_ylim(0, m)
    ax.set_xlabel("modèle rapide (jours)")
    ax.set_ylabel("ArduPilot SITL (jours)")
    ax.grid(alpha=0.4)
    ax.legend(loc="upper left")
    sauver(fig, "3_sitl_contre_modele.png")

    # 4. tenue de cap
    somme, poids = collections.defaultdict(float), collections.defaultdict(int)
    for r in sitl.values():
        for k, v in r["sitl"]["ardupilot"]["lacet_par_hs"].items():
            somme[k] += v["lacet_deg"] * v["n"]
            poids[k] += v["n"]
    classes = [(k, x) for k, x in (("1-2 m", 1.5), ("2-3 m", 2.5), ("3-4 m", 3.5), ("4-+ m", 4.5)) if poids[k]]
    fig, ax = figure("Écart-type de lacet selon la hauteur des vagues",
                     "SITL non réglé, effet des vagues estimé.")
    x = [c[1] for c in classes]
    mes = [somme[k] / poids[k] for k, _ in classes]
    ax.plot(x, mes, "o-", color=ORANGE, label="mesuré, ArduPilot SITL")
    for xi, v in zip(x, mes):
        ax.annotate(f"{v:.0f}°", (xi, v), textcoords="offset points", xytext=(-6, 6), ha="right", fontsize=9)
    xx = np.linspace(1.2, 4.8, 100)
    for sig, nom, coul in ((15, "hypothèse du modèle, solution partielle", BLEU), (8, "hypothèse du modèle, solution validée", VERT)):
        ax.plot(xx, sig * np.minimum(xx / 4.0, 1.0), "--", color=coul, label=nom)
    ax.set_xticks(x, [k.replace("4-+ m", "> 4 m") for k, _ in classes])
    ax.set_xlim(1.1, 5.0)
    ax.set_ylim(0, max(*mes, 15) * 1.15)     # les deux hypothèses restent visibles sans grosse mer
    ax.set_xlabel("hauteur significative des vagues")
    ax.set_ylabel("lacet (°)")
    ax.grid(alpha=0.4)
    ax.legend(loc="upper left")
    sauver(fig, "4_tenue_de_cap.png")

    # 5. carte : mêmes tirages, trois bateaux (trajectoires du modèle rapide)
    cote = wkb.loads((RACINE / "data" / "cote.wkb").read_bytes())
    deux = any((lab, 1) in sitl for lab in ("A", "P", "V"))
    fig, ax = figure("Trajectoires, mêmes tirages (trait plein : run 1, tirets : run 2, croix : fin)" if deux
                     else "Trajectoires, mêmes tirages (croix : fin)", "Modèle rapide.")
    for g in (getattr(cote, "geoms", None) or [cote]):
        for poly in (getattr(g, "geoms", None) or [g]):
            if hasattr(poly, "exterior"):
                ax.fill(*poly.exterior.xy, facecolor="0.85", edgecolor="0.5", lw=0.5)
    for lab, nom, coul in (("A", "Rien de fait", ORANGE), ("P", "Tout partiel", VERT), ("V", "Tout validé", BLEU)):
        for i, ls in ((0, "-"), (1, (0, (3, 2)))):
            if (lab, i) in sitl:
                tr = sitl[(lab, i)]["rapide"]["trace"]
                la, lo = zip(*tr)
                ax.plot(lo, la, color=coul, lw=1.5, ls="-" if i == 0 else "--", label=nom if i == 0 else None)
                ax.plot(lo[-1], la[-1], "x", color=coul, ms=9, mew=2, zorder=5)
    d = cfg["mission"]["depart"]
    ax.plot(d["lon"], d["lat"], "ko", ms=7, label="Départ", zorder=6)
    lons = [lo for (lab, i), r in sitl.items() if lab in ("A", "P", "V") and i < 2 for _, lo in r["rapide"]["trace"]]
    if min(lons) > -23:                       # tout se passe près du départ : zoom
        ax.annotate("vers Terre-Neuve (~2 350 km)", xy=(-23.6, 49.2), xytext=(-20.8, 49.2), va="center",
                    fontsize=9, arrowprops=dict(arrowstyle="->"))
        ax.set_xlim(-24, -6)
        ax.set_ylim(48.3, 55)
    else:
        a = cfg["mission"]["arrivee"]
        ax.plot(a["lon"], a["lat"], "k*", ms=12, label="Arrivée", zorder=6)
        ax.set_xlim(-57, -5)
        ax.set_ylim(41, 58)
    ax.set_aspect(1 / np.cos(np.radians(50)), adjustable="datalim")
    ax.set_xlabel("longitude (°)")
    ax.set_ylabel("latitude (°)")
    ax.grid(alpha=0.4)
    ax.legend(loc="upper left")
    sauver(fig, "5_carte_trois_bateaux.png")
