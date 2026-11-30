#!/usr/bin/env python3
"""Grande campagne : solutions (S1–S20) et problèmes (P1–P28) à différents niveaux, puis vérification SITL.

Le script importe `sim/` sans le modifier. Sorties dans out/campagne/<etiquette>/ :
  checkpoint.sqlite3  chaque résultat, enregistré dès qu'il est calculé (relancer la même commande reprend)
  rapport.md          réécrit après chaque étape et après chaque mission SITL
  effets.csv          une ligne par config (moteur rapide)
  sitl.csv            une ligne par mission SITL, avec le modèle rapide sur la même graine

Étapes
  1. moteur rapide : références (tout absent / partiel / validé, config actuelle), puis UN élément changé à la
     fois (chaque solution et chaque problème) autour de « tout partiel » et de « tout validé » ; les 9
     combinaisons de P1 et P2.
  2. moteur rapide : combinaisons des éléments les plus influents.
  3. ArduPilot SITL : les configs les plus intéressantes, une mission par cœur physique, jusqu'à la limite
     --heures (aucune nouvelle mission après ; celles en cours se terminent).

Exemple
  python etudes/etude_campagne.py --etiquette nuit --runs 500 --missions 40 --jours 60 --heures 11
"""
from __future__ import annotations

import argparse
import copy
import csv
import itertools
import json
import sys
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import asdict
from pathlib import Path

import numpy as np

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
sys.path.insert(0, str(RACINE / "etudes"))

from sim import config as C          # noqa: E402
from sim import montecarlo as MC     # noqa: E402
import etude_morris as EM            # noqa: E402  (checkpoint, empreintes)

NIV = {"A": "absente", "P": "partielle", "V": "validee"}


# ---------------------------------------------------------------------------
# Configurations : étiquette = base (A, P, V ou C = config actuelle) + changements « S5=V », « P1=P »
# ---------------------------------------------------------------------------
def etiquette(base, ch):
    return base + "".join(f"_{k}={v}" for k, v in sorted(ch.items(), key=lambda kv: (kv[0][0], int(kv[0][1:]))))


def construire(cfg, start, base, ch):
    c = EM.avec_start(cfg, start)
    if base != "C":
        for s in c["solutions"]:
            c["solutions"][s] = NIV[base]
    c["niveaux_problemes"] = {}
    for k, v in ch.items():
        if k[0] == "S":
            c["solutions"][k] = NIV[v]
        else:
            c["niveaux_problemes"][k] = NIV[v]
    return c


def plan_etape1(cfg, pids):
    plan = {etiquette(b, {}): (b, {}) for b in ("A", "P", "V", "C")}
    for base, autres in (("P", ("A", "V")), ("V", ("A", "P"))):
        for elem in list(cfg["solutions"]) + pids:
            for n in autres:
                plan[etiquette(base, {elem: n})] = (base, {elem: n})
    for base in ("P", "V"):
        for n1, n2 in itertools.product("APV", repeat=2):
            ch = {k: v for k, v in (("P1", n1), ("P2", n2)) if v != base}
            plan[etiquette(base, ch)] = (base, ch)
    return plan


# ---------------------------------------------------------------------------
# Statistiques
# ---------------------------------------------------------------------------
def indic(runs):
    p = MC.bootstrap(runs, lambda r: r["fin"] == "arrivee")
    d = MC.bootstrap(runs, lambda r: r["dist_restante_nm"])
    return {"n": len(runs), "p": p, "reste": d, "jours": float(np.mean([r["jours_fin"] for r in runs])),
            "retrouve": float(np.mean([r["retrouve"] for r in runs]))}


def ecart(runs, base, lab):
    """Écart apparié (mêmes graines) entre la config `lab` et sa base : arrivée et distance gagnée."""
    a, b = runs[base], runs[lab]
    return {"dp": MC.bootstrap_diff(a, b, lambda r: r["fin"] == "arrivee"),
            "gain": MC.bootstrap_diff(b, a, lambda r: r["dist_restante_nm"])}     # > 0 : on va plus loin


def classement(runs, plan, base, niveau, genre, stats):
    """Éléments (genre 'S' ou 'P') passés au `niveau` depuis `base`, du plus grand effet au plus petit."""
    out = []
    for lab, (b, ch) in plan.items():
        if b != base or len(ch) != 1 or lab not in runs:
            continue
        (k, v), = ch.items()
        if k[0] != genre or v != niveau:
            continue
        if lab not in stats:
            stats[lab] = ecart(runs, base, lab)
        out.append((k, stats[lab]))
    signe = 1 if niveau == "V" else -1
    return sorted(out, key=lambda x: (-signe * x[1]["dp"][0], -signe * x[1]["gain"][0], x[0]))


def plan_etape2(runs, plan1, n_top):
    stats, plan = {}, {}

    def ajouter(base, ch):
        lab = etiquette(base, ch)
        if lab not in plan1:
            plan[lab] = (base, ch)
    tops = {}
    for genre in "SP":
        gains = [k for k, _ in classement(runs, plan1, "P", "V", genre, stats)][:n_top]
        pertes = [k for k, _ in classement(runs, plan1, "V", "P", genre, stats)][:n_top]
        tops[genre] = (gains, pertes)
        for base, niveau, liste in (("P", "V", gains), ("V", "P", pertes), ("V", "A", pertes)):
            for a, b in itertools.combinations(liste[:5], 2):            # paires
                ajouter(base, {a: niveau, b: niveau})
            for k in range(3, len(liste) + 1):                           # cumul des k plus influents
                ajouter(base, {x: niveau for x in liste[:k]})
    # solutions et problèmes ensemble
    for a, b in itertools.product(tops["S"][0][:3], tops["P"][0][:3]):
        ajouter("P", {a: "V", b: "V"})
    for a, b in itertools.product(tops["S"][1][:3], tops["P"][1][:3]):
        ajouter("V", {a: "P", b: "P"})
    return plan, tops


def plan_sitl(plan, tops):
    sg, sp = tops["S"]
    pg, pp = tops["P"]
    choix = [("V", {}), ("P", {}), ("C", {}), ("A", {}),
             ("V", {"P2": "P"}), ("V", {"P1": "P"}),
             ("P", {x: "V" for x in sg[:3]}), ("P", {x: "V" for x in sg[:6]}),
             ("V", {sp[0]: "P"}), ("V", {sp[1]: "P"}), ("V", {sp[2]: "P"}), ("V", {sp[0]: "A"}),
             ("P", {sg[0]: "V"}), ("P", {sg[1]: "V"}),
             ("V", {pp[0]: "P"}), ("V", {pp[0]: "A"}), ("P", {pg[0]: "V"}),
             ("V", {x: "P" for x in sp[:3]}), ("P", {x: "V" for x in pg[:3]}), ("V", {x: "A" for x in sp[:3]})]
    return list({etiquette(b, ch): (b, ch) for b, ch in choix}.items())


# ---------------------------------------------------------------------------
# Rapport
# ---------------------------------------------------------------------------
def pc(v):
    return f"{100 * v:.1f} %"


def rapport(dossier, meta, runs, plan, sitl, stats):
    inds = meta.setdefault("_inds", {})
    for lab in runs:
        if lab not in inds:
            inds[lab] = indic(runs[lab])
    L = [f"# Campagne « {meta['etiquette']} »", "", f"- Largage : {meta['start']} ; {meta['runs']} runs par config "
         "(moteur rapide), mêmes graines pour toutes les configs",
         "- Bases : **A** tout absent, **P** tout partiel, **V** tout validé, **C** config.yaml actuelle. "
         "« V_S5=P » = tout validé sauf S5 partielle",
         "- « P_i » forcé (niveaux_problemes) isole un problème : c'est une étude de sensibilité, pas un bateau "
         "réalisable [H80]", "- Intervalles à 90 %. Gain = distance supplémentaire parcourue vers l'arrivée (milles)", ""]
    L += ["## Références", "", "| Config | Runs | P(arrivée) | Reste (nm) | Jour de fin | Retrouvé |", "|---|---|---|---|---|---|"]
    for lab in ("A", "P", "V", "C"):
        if lab in inds:
            i = inds[lab]
            L.append(f"| {lab} | {i['n']} | {pc(i['p'][0])} [{pc(i['p'][1])} ; {pc(i['p'][2])}] | {i['reste'][0]:.0f} | "
                     f"{i['jours']:.1f} | {pc(i['retrouve'])} |")
    for genre, nom in (("S", "solutions"), ("P", "problèmes")):
        for base, niveau, titre in (("P", "V", "ce qu'on gagne à valider un élément (base tout partiel)"),
                                    ("V", "P", "ce qu'on perd à laisser un élément partiel (base tout validé)"),
                                    ("V", "A", "ce qu'on perd si un élément est absent (base tout validé)"),
                                    ("P", "A", "ce qu'on perd si un élément est absent (base tout partiel)")):
            cl = classement(runs, plan, base, niveau, genre, stats) if base in runs else []
            if not cl:
                continue
            actifs = [(k, e) for k, e in cl if abs(e["gain"][0]) > 1e-9 or abs(e["dp"][0]) > 1e-12]
            L += ["", f"## {nom.capitalize()} : {titre}", "",
                  "| Élément | Écart de P(arrivée), points [IC 90 %] | Gain en milles [IC 90 %] |", "|---|---|---|"]
            for k, e in actifs:
                d, g = e["dp"], e["gain"]
                L.append(f"| {k} | {100 * d[0]:+.1f} [{100 * d[1]:+.1f} ; {100 * d[2]:+.1f}] | "
                         f"{g[0]:+.0f} [{g[1]:+.0f} ; {g[2]:+.0f}] |")
            inertes = [k for k, _ in cl if k not in {x for x, _ in actifs}]
            if inertes:
                L += ["", "Aucun effet mesuré : " + ", ".join(inertes) + "."]
    combos = [(lab, b, ch) for lab, (b, ch) in plan.items() if len(ch) >= 2 and lab in runs]
    if combos:
        L += ["", "## Combinaisons (triées par P(arrivée))", "",
              "| Config | P(arrivée) | Reste (nm) |", "|---|---|---|"]
        for lab, _, _ in sorted(combos, key=lambda c: (-inds[c[0]]["p"][0], inds[c[0]]["reste"][0])):
            L.append(f"| {lab} | {pc(inds[lab]['p'][0])} | {inds[lab]['reste'][0]:.0f} |")
    if sitl:
        L += ["", "## ArduPilot SITL (même jeu et même graine que le modèle rapide, pas de 10 min)", "",
              f"Missions limitées à {meta['jours']:.0f} jours. Quelques graines seulement : à lire mission par mission, "
              "pas comme une probabilité.", "",
              "| Config | Graine n° | SITL : fin (jour), reste | Rapide : fin (jour), reste | Écart de route | HOLD (h) |",
              "|---|---|---|---|---|---|"]
        for (lab, i), r in sorted(sitl.items()):
            if "erreur" in r:
                L.append(f"| {lab} | {i} | échec : {r['erreur']} | | | |")
                continue
            a, f, ap = r["sitl"], r["rapide"], r["sitl"]["ardupilot"]
            er = ap.get("ecart_route_deg_moyen")
            L.append(f"| {lab} | {i} | {a['fin']} ({a['jours_fin']:.1f}), {a['dist_restante_nm']:.0f} nm | "
                     f"{f['fin']} ({f['jours_fin']:.1f}), {f['dist_restante_nm']:.0f} nm | "
                     f"{'—' if er is None else f'{er:.0f}°'} | {ap['temps_mode_h'].get('HOLD', 0)} |")
    (dossier / "rapport.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    with open(dossier / "effets.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["config", "base", "changements", "runs", "p_arrivee", "p_bas", "p_haut", "reste_nm", "jours", "retrouve"])
        for lab, i in inds.items():
            b, ch = plan[lab]
            w.writerow([lab, b, " ".join(f"{k}={v}" for k, v in ch.items()), i["n"], *i["p"], i["reste"][0],
                        i["jours"], i["retrouve"]])
    with open(dossier / "sitl.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["config", "graine_n", "sitl_fin", "sitl_jours", "sitl_reste_nm", "rapide_fin", "rapide_jours",
                    "rapide_reste_nm", "ecart_route_deg", "hold_h", "calcul_min", "erreur"])
        for (lab, i), r in sorted(sitl.items()):
            if "erreur" in r:
                w.writerow([lab, i] + [""] * 9 + [r["erreur"]])
                continue
            a, f, ap = r["sitl"], r["rapide"], r["sitl"]["ardupilot"]
            w.writerow([lab, i, a["fin"], a["jours_fin"], a["dist_restante_nm"], f["fin"], f["jours_fin"],
                        f["dist_restante_nm"], ap.get("ecart_route_deg_moyen"), ap["temps_mode_h"].get("HOLD", 0),
                        r["duree_calcul_s"] / 60, ""])


# ---------------------------------------------------------------------------
# SITL : une mission par processus, une instance par processus
# ---------------------------------------------------------------------------
_W = {}


def _init_sitl(env, file_instances):
    import warnings
    warnings.filterwarnings("ignore")
    MC._init_worker(env)
    _W["instance"] = file_instances.get()


def _mission(args):
    lab, i, cfg, jeu_k, graine, travail = args
    from sim import run as R
    from sim.ardupilot_sitl import PiloteSITL
    t0 = time.time()
    try:
        def simuler(pilote):
            return R.Simulation(cfg, MC._G["env"], MC._G["cote"], graine=graine, jeu=MC._jeu(cfg, jeu_k),
                                densites=MC._G["dens"], registre_yaml=MC._G["reg"],
                                dt=cfg["simulation"]["dt_dynamique_s"], enregistrer_tout=True,
                                champs_traj=MC.CHAMPS_RESUME, pilote_sitl=pilote)
        rapide = asdict(MC._resumer(lab, simuler(None).executer(), jeu_k, graine))
        cfg = copy.deepcopy(cfg)
        cfg["ardupilot"]["instance"] = _W["instance"]
        cfg["ardupilot"]["progression"] = False
        pilote = PiloteSITL(cfg, None, Path(travail) / f"{lab}_{i}".replace("=", "-"))
        pilote.rng.seed(graine ^ 0x5171)
        try:
            sim = simuler(pilote)
            pilote.coque = sim.coque
            r = sim.executer()
        finally:
            pilote.fermer()
        out = asdict(MC._resumer(lab, r, jeu_k, graine))
        out["ardupilot"] = pilote.resume()
        return (lab, i), {"sitl": out, "rapide": rapide, "duree_calcul_s": time.time() - t0}
    except (Exception, SystemExit) as e:
        traceback.print_exc()
        return (lab, i), {"erreur": f"{type(e).__name__}: {e}"[:200], "duree_calcul_s": time.time() - t0}


def main(argv=None):
    p = argparse.ArgumentParser(description="Grande campagne solutions × problèmes, puis SITL")
    p.add_argument("--etiquette", default="campagne")
    p.add_argument("--start", default=None)
    p.add_argument("--runs", type=int, default=500)
    p.add_argument("--processus", type=int, default=14, help="processus du moteur rapide")
    p.add_argument("--top", type=int, default=8, help="éléments influents combinés à l'étape 2")
    p.add_argument("--missions", type=int, default=40, help="missions SITL au plus (0 = pas de SITL)")
    p.add_argument("--sitl-processus", type=int, default=8)
    p.add_argument("--jours", type=float, default=60, help="durée simulée maximale d'une mission SITL")
    p.add_argument("--heures", type=float, default=11, help="plus de nouvelle mission SITL après cette durée totale")
    p.add_argument("--travail", default="~/sitl_travail", help="dossiers de travail de SITL (disque Linux)")
    a = p.parse_args(argv)
    t0 = time.time()

    cfg = C.charger()
    start = a.start or cfg["mission"]["start"][:10]
    pids = list(__import__("sim.risks", fromlist=["x"]).charger_registre()["problemes"])
    env = EM.chemin_grille(cfg)
    plan_runs = MC.plan(cfg, a.runs)
    identifiant = {"code_simulateur": EM._sha_fichiers(sorted((RACINE / "sim").rglob("*.py"))),
                   "registre_risques": EM._sha_fichiers([RACINE / "risks.yaml"]),
                   "configs": EM._sha({"base": cfg, "start": start}), "plan_runs": EM._sha(plan_runs),
                   "meteo": EM._sha_fichiers([Path(env)])}
    dossier = C.OUT / "campagne" / a.etiquette
    dossier.mkdir(parents=True, exist_ok=True)
    cp = EM.Checkpoint(dossier / "checkpoint.sqlite3", identifiant)
    meta = {"etiquette": a.etiquette, "start": start, "runs": len(plan_runs), "jours": a.jours}
    runs, stats, plan = {}, {}, {}

    def etape(nom, nouveau):
        plan.update(nouveau)
        deja = {}
        for _, lab, i, r in cp.lire("rapide"):
            if lab in nouveau:
                deja.setdefault(lab, {})[i] = r
        labs = [lab for lab in nouveau if len(deja.get(lab, {})) < len(plan_runs)]
        print(f"{nom} : {len(nouveau)} configs, {len(labs)} à calculer × {len(plan_runs)} runs", flush=True)
        # par paquets : les résultats sont lus et enregistrés au fil de l'eau, la mémoire reste bornée
        for k in range(0, len(labs), 20):
            paquet = {lab: construire(cfg, start, *nouveau[lab]) for lab in labs[k:k + 20]}
            res = MC.lancer_lot({start: (paquet, len(plan_runs))}, env, processus=a.processus,
                                journal=lambda *_: None, plans={(start, lab): plan_runs for lab in paquet})[start]
            for lab, rs in res.items():
                for i, r in enumerate(rs):
                    r.pop("trace", None)
                    cp.enregistrer("rapide", start, lab, i, r)
                deja[lab] = dict(enumerate(rs))
            print(f"  {min(k + 20, len(labs))}/{len(labs)} configs ({(time.time() - t0) / 60:.0f} min)", flush=True)
        for lab in nouveau:
            runs[lab] = [deja[lab][i] for i in sorted(deja[lab])]

    plan1 = plan_etape1(cfg, pids)
    etape("Étape 1", plan1)
    rapport(dossier, meta, runs, plan, {}, stats)
    plan2, tops = plan_etape2(runs, plan1, a.top)
    print("Éléments les plus influents :", tops, flush=True)
    etape("Étape 2", plan2)
    sitl = {(lab, i): r for _, lab, i, r in cp.lire("sitl") if "erreur" not in r}
    rapport(dossier, meta, runs, plan, sitl, stats)
    print(f"Étapes rapides terminées en {(time.time() - t0) / 60:.0f} min : {dossier / 'rapport.md'}", flush=True)

    if a.missions:
        from multiprocessing import Manager
        from sim.ardupilot_sitl import disponible
        if not disponible(cfg):
            raise SystemExit("ArduPilot SITL introuvable : voir README, section « ArduPilot SITL ».")
        choix = [(lab, bc) for lab, bc in plan_sitl(plan, tops)]
        travail = Path(a.travail).expanduser() / a.etiquette
        plan.update(dict(choix))
        # graine 0 pour toutes les configs, puis graine 1, etc. : comparable même si la limite d'heures coupe
        taches = []
        for i in itertools.count():
            for lab, (b, ch) in choix:
                if len(taches) >= a.missions:
                    break
                c = construire(cfg, start, b, ch)
                c["mission"]["max_days"] = a.jours
                k, g = MC.plan(cfg, 25)[i]
                taches.append((lab, i, c, k, g, str(travail)))
            if len(taches) >= a.missions:
                break
        taches = [t for t in taches if (t[0], t[1]) not in sitl]
        print(f"Étape 3 : {len(taches)} missions SITL, {a.sitl_processus} en parallèle", flush=True)
        with Manager() as m:
            q = m.Queue()
            for k in range(a.sitl_processus):
                q.put(k)
            with ProcessPoolExecutor(max_workers=a.sitl_processus, initializer=_init_sitl, initargs=(str(env), q)) as ex:
                attente, en_cours = list(taches), set()
                while attente or en_cours:
                    while attente and len(en_cours) < a.sitl_processus and time.time() - t0 < a.heures * 3600:
                        en_cours.add(ex.submit(_mission, attente.pop(0)))
                    if not en_cours:
                        print(f"Limite de {a.heures} h atteinte : {len(attente)} missions non lancées", flush=True)
                        break
                    finis, en_cours = wait(en_cours, timeout=600, return_when=FIRST_COMPLETED)
                    for f in finis:
                        (lab, i), r = f.result()
                        cp.enregistrer("sitl", start, lab, i, r)
                        sitl[(lab, i)] = r
                        res = r.get("erreur") or f"{r['sitl']['fin']} au jour {r['sitl']['jours_fin']:.1f}"
                        print(f"  [{len(sitl)}] {lab} graine {i} : {res} ({r['duree_calcul_s'] / 60:.0f} min ; "
                              f"{(time.time() - t0) / 3600:.1f} h écoulées)", flush=True)
                    if finis:
                        rapport(dossier, meta, runs, plan, sitl, stats)
    cp.fermer()
    print(f"CAMPAGNE TERMINÉE en {(time.time() - t0) / 3600:.1f} h : {dossier / 'rapport.md'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
