#!/usr/bin/env python3
"""Étude de dégradation : de « tout validé » à « tout partiel », que coûte chaque solution qu'on ne valide pas ?

Script autonome, sur le modèle d'etude_morris.py : il importe `sim/` mais ne modifie aucun fichier du projet.
Les sorties vont dans out/degradation/<etiquette>/ ; TOUT est enregistré :
  configs.json.gz       config de base, grille météo, commit git, options et config complète de chaque cas
  checkpoint.sqlite3    résultats enregistrés après chaque mission, reprise automatique après interruption
  runs_<moteur>.json.gz chaque run complet (fin, cause, trace, occurrences P1–P28…, + bilan ArduPilot en SITL)
  runs_<moteur>.csv     une ligne par run : état de chaque solution + résultats (tableur, pandas)
  resume.csv            une ligne par (date, config) : n dégradées, P(arrivée) et IC 90 %, distance restante…
  sauf_un_<date>.png, courbes_<date>.png, rapport.md

Plan (le nombre de combinaisons est astronomique : 2^20 ; on en explore les parties qui renseignent)
  Étape 1, exhaustive :
    V          tout validé
    V-Sx       tout validé sauf Sx (Sx au niveau bas, partielle par défaut) — 20 configs
    P          tout au niveau bas (partielle partout)
  Étape 2, chemins de V vers P : à chaque cran une solution de plus passe au niveau bas.
    doux       on dégrade d'abord celles dont la perte (étape 1) est la plus faible : borne optimiste
    dur        on dégrade d'abord celles dont la perte est la plus forte : borne pessimiste
    alea<i>    --aleatoires ordres tirés au hasard : ce qu'on obtient sans stratégie
  Le classement de l'étape 1 est la perte moyenne de P(arrivée) (puis de progression) sur toutes les dates : les
  chemins sont donc les mêmes pour toutes les dates (comparaison été / hiver à configs identiques).

Même météo et mêmes graines pour toutes les configs d'une date (nombres aléatoires communs) : la différence
entre deux configs ne vient que des solutions changées, pas du hasard.

Moteurs
  rapide     (défaut) le simulateur du Monte-Carlo, N runs par config (défaut 25), tous les cœurs
  ardupilot  chaque mission pilotée par ArduPilot SITL [H79] ; une mission par cœur physique (instances
             SITL distinctes), quelques graines par config (défaut 1). Le classement de l'étape 1 (qui choisit
             les chemins) est fait avec le moteur rapide, quelques minutes ; puis TOUTES les configs sont
             rejouées dans SITL. Compter 30 min (bateau qui casse vite) à 5–6 h (traversée de 45 jours) par
             mission : voir --plan.

Exemples
  python3 etudes/etude_degradation.py --plan                              # taille du plan, sans rien simuler
  python3 etudes/etude_degradation.py                                     # 1er janvier + été, moteur rapide, 25 runs
  python3 etudes/etude_degradation.py --runs 100 --aleatoires 5
  python3 etudes/etude_degradation.py --starts 2026-01-01                 # une seule date
  python3 etudes/etude_degradation.py --niveau-bas absente                # V-Sx avec Sx absente (et P = tout absent)
  python3 etudes/etude_degradation.py --moteur ardupilot --runs 1 --processus 8 --jours 60
  python3 etudes/etude_degradation.py --analyser out/degradation/<etiquette>
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

RACINE = Path(__file__).resolve().parent.parent      # racine du projet (ce script est dans etudes/)
sys.path.insert(0, str(RACINE))

from sim import config as C          # noqa: E402
from sim import montecarlo as MC     # noqa: E402
import etude_morris as EM            # noqa: E402  (enregistrement, checkpoint, indicateurs : mêmes formats)

# indicateurs du résumé : (clé, description, fonction sur un run)
INDICATEURS = [
    ("p_arrivee", "P(arrivée)", lambda r: r["fin"] == "arrivee"),
    ("p_retrouve", "P(bateau retrouvé)", lambda r: bool(r["retrouve"])),
    ("reste_nm", "distance restante à la fin de mission (nm)", lambda r: r["dist_restante_nm"]),
    ("jours_fin", "jour de fin de mission", lambda r: r["jours_fin"]),
]


# ---------------------------------------------------------------------------
# Configurations
# ---------------------------------------------------------------------------
def solutions_de(cfg):
    return list(cfg["solutions"])


def config_degradee(cfg_base, degradees, niveau_bas):
    c = copy.deepcopy(cfg_base)
    for s in c["solutions"]:
        c["solutions"][s] = niveau_bas if s in degradees else "validee"
    return c


def configs_etape1(cfg, niveau_bas):
    """{étiquette: (liste des solutions dégradées, None)} de l'étape 1."""
    sols = solutions_de(cfg)
    out = {"V": ([], "base")}
    for s in sols:
        out[f"V-{s}"] = ([s], "sauf_un")
    out["P"] = (list(sols), "base")
    return out


def classement_pertes(Y1, starts, sols):
    """Solutions classées de la moins à la plus coûteuse (perte de P(arrivée) quand on la dégrade seule, puis
    perte de progression pour départager), en moyenne sur les dates."""
    def perte(s, cle, signe):
        v = [signe * (Y1[d]["V"][cle] - Y1[d][f"V-{s}"][cle]) for d in starts
             if np.isfinite(Y1[d]["V"][cle]) and np.isfinite(Y1[d][f"V-{s}"][cle])]
        return float(np.mean(v)) if v else 0.0
    return sorted(sols, key=lambda s: (perte(s, "p_arrivee", +1), perte(s, "reste_nm", -1), s))


def configs_chemins(ordre_doux, n_alea, graine):
    """{étiquette: (dégradées, chemin)} pour les crans 2 .. n−1 de chaque chemin (V, V-Sx et P sont à l'étape 1)."""
    n = len(ordre_doux)
    ordres = {"doux": list(ordre_doux), "dur": list(reversed(ordre_doux))}
    rng = np.random.default_rng(graine)
    for i in range(n_alea):
        ordres[f"alea{i + 1}"] = [ordre_doux[j] for j in rng.permutation(n)]
    out, chemins = {}, {}
    for nom, ordre in ordres.items():
        etapes = ["V", f"V-{ordre[0]}"]
        for k in range(2, n):
            deg = sorted(ordre[:k])
            lab = "D" + str(k) + "-" + "+".join(deg) if len(deg) <= 3 else f"D{k}-{nom}"
            # deux chemins qui passent par le même ensemble partagent la config (même étiquette)
            cle = frozenset(deg)
            exist = next((l for l, (d, _) in out.items() if frozenset(d) == cle), None)
            lab = exist or lab
            out.setdefault(lab, (deg, nom))
            etapes.append(lab)
        etapes.append("P")
        chemins[nom] = {"ordre": ordre, "etapes": etapes}
    return out, chemins


# ---------------------------------------------------------------------------
# Moteur ArduPilot : une mission par processus, une instance SITL par processus
# ---------------------------------------------------------------------------
_W = {}


def _init_sitl(chemin_env, file_instances):
    import warnings
    warnings.filterwarnings("ignore")
    MC._init_worker(chemin_env)
    _W["instance"] = file_instances.get()


def _executer_sitl(args):
    lab, date, i, cfg, jeu_k, graine, dossier = args
    from sim import run as R
    from sim.ardupilot_sitl import PiloteSITL
    cfg = copy.deepcopy(cfg)
    cfg["ardupilot"]["instance"] = _W["instance"]
    cfg["ardupilot"]["progression"] = False
    travail = Path(dossier) / "sitl" / f"{date.replace('-', '')}_{lab}_{i}".replace(",", "_")
    pilote = PiloteSITL(cfg, None, travail)
    pilote.rng.seed(graine ^ 0x5171)
    t0 = time.time()
    try:
        sim = R.Simulation(cfg, MC._G["env"], MC._G["cote"], graine=graine, jeu=MC._jeu(cfg, jeu_k),
                           densites=MC._G["dens"], registre_yaml=MC._G["reg"], dt=cfg["simulation"]["dt_dynamique_s"],
                           enregistrer_tout=True, champs_traj=MC.CHAMPS_RESUME, pilote_sitl=pilote)
        pilote.coque = sim.coque
        r = sim.executer()
    finally:
        pilote.fermer()
    from dataclasses import asdict
    out = asdict(MC._resumer(lab, r, jeu_k, graine))
    out["ardupilot"] = pilote.resume()
    out["duree_calcul_s"] = time.time() - t0
    return (lab, date, i), out


def lancer_sitl(taches, chemin_env, processus, dossier, on_result):
    from multiprocessing import Manager
    from sim.ardupilot_sitl import coeurs_physiques
    processus = processus or max(1, len(coeurs_physiques()) - 1)
    from sim.environment import Environnement
    Environnement(chemin_env)
    with Manager() as m:
        q = m.Queue()
        for k in range(processus):
            q.put(k)
        t0 = time.time()
        with ProcessPoolExecutor(max_workers=processus, initializer=_init_sitl, initargs=(str(chemin_env), q)) as ex:
            futs = [ex.submit(_executer_sitl, t + (str(dossier),)) for t in taches]
            for n, f in enumerate(as_completed(futs), 1):
                cle, out = f.result()
                on_result(cle, out)
                print(f"  [{n}/{len(futs)}] {cle[1]} {cle[0]} run {cle[2]} : {out['fin']} au jour "
                      f"{out['jours_fin']:.1f} ({out['duree_calcul_s'] / 60:.0f} min ; "
                      f"{(time.time() - t0) / 3600:.1f} h écoulées)", flush=True)


# ---------------------------------------------------------------------------
# Indicateurs et sorties
# ---------------------------------------------------------------------------
def indicateurs(runs):
    out = {"n_runs": len(runs), "fins": {c: sum(r["fin"] == c for r in runs) for c in sorted({r["fin"] for r in runs})}}
    for cle, _, f in INDICATEURS:
        est, lo, hi = MC.bootstrap(runs, f) if runs else (float("nan"),) * 3
        out[cle], out[cle + "_bas"], out[cle + "_haut"] = est, lo, hi
    return out


def perte_appariee(runs_v, runs_x):
    """P(arrivée | V) − P(arrivée | config), apparié par (jeu, graine), avec IC 90 %."""
    est, lo, hi = MC.bootstrap_diff(runs_x, runs_v, lambda r: r["fin"] == "arrivee")
    return est, lo, hi


def sauver_runs(dossier, moteur, bruts, configs_info, sols):
    EM._json_gz(dossier / f"runs_{moteur}.json.gz", bruts)
    lignes = []
    for b in bruts:
        deg = configs_info[b["config"]]["degradees"]
        l = {"date": b["date"], "config": b["config"], "n_degradees": len(deg), "chemin": configs_info[b["config"]]["chemin"],
             **{f"s_{s}": ("bas" if s in deg else "validee") for s in sols}}
        for k in ("jeu", "graine", "fin", "cause_pid", "issue_physique", "retrouve", "jours_fin", "dist_restante_nm",
                  "premier_probleme", "blackouts", "e_solaire", "e_moteur", "duree_calcul_s"):
            l[k] = b.get(k)
        for p in EM.PIDS:
            l[f"occ_{p}"] = b.get("occurrences", {}).get(p, 0)
        ap = b.get("ardupilot")
        if ap:
            for k in ("facteur_temps_reel", "demarrages", "refus_guided", "gaz_moyens", "ecart_route_deg_moyen",
                      "erreur_ekf_m_moyenne", "erreur_ekf_m_sans_gps"):
                l[f"ap_{k}"] = ap.get(k)
        lignes.append(l)
    cols = list(dict.fromkeys(k for l in lignes for k in l))
    with open(dossier / f"runs_{moteur}.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(lignes)


def ecrire_resume(dossier, Y, configs_info, starts):
    with open(dossier / "resume.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "config", "n_degradees", "degradees", "chemin", "n_runs"]
                   + [x for cle, _, _ in INDICATEURS for x in (cle, cle + "_ic90_bas", cle + "_ic90_haut")])
        for d in starts:
            for lab, info in sorted(configs_info.items(), key=lambda kv: (len(kv[1]["degradees"]), kv[0])):
                y = Y[d].get(lab)
                if y is None:
                    continue
                w.writerow([d, lab, len(info["degradees"]), "+".join(info["degradees"]), info["chemin"], y["n_runs"]]
                           + [y[c + s] for c, _, _ in INDICATEURS for s in ("", "_bas", "_haut")])


def figures(dossier, Y, runs, chemins, sols, starts, titre):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return []
    out = []
    for d in starts:
        # 1) perte de P(arrivée) quand on dégrade UNE solution d'un bateau tout validé (appariée, IC 90 %)
        pertes = []
        for s in sols:
            est, lo, hi = perte_appariee(runs[d]["V"], runs[d][f"V-{s}"])
            pertes.append((s, est, lo, hi))
        pertes.sort(key=lambda p: (p[1] if np.isfinite(p[1]) else -1))
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(15, 6.5))
        noms = [p[0] for p in pertes]
        est = np.array([p[1] for p in pertes])
        lo = np.array([p[2] for p in pertes])
        hi = np.array([p[3] for p in pertes])
        a1.barh(noms, est, color="#c4793a", xerr=[np.maximum(est - lo, 0), np.maximum(hi - est, 0)],
                ecolor="#555", capsize=2)
        a1.axvline(0, color="#999", lw=0.8)
        a1.set_xlabel("perte de P(arrivée) si cette seule solution n'est pas validée (IC 90 %)")
        a1.set_title("Tout validé sauf une")
        a1.grid(axis="x", alpha=0.3)
        # 2) P(arrivée) le long des chemins
        couleurs = {"doux": "#3b8a3e", "dur": "#b03a2e"}
        for nom, ch in chemins.items():
            ys = [Y[d][lab]["p_arrivee"] for lab in ch["etapes"]]
            lo_ = [Y[d][lab]["p_arrivee_bas"] for lab in ch["etapes"]]
            hi_ = [Y[d][lab]["p_arrivee_haut"] for lab in ch["etapes"]]
            x = np.arange(len(ys))
            c = couleurs.get(nom, "#8899aa")
            lw = 2.2 if nom in couleurs else 1.0
            a2.plot(x, ys, color=c, lw=lw, marker="o" if nom in couleurs else None, ms=3,
                    label={"doux": "doux : la moins coûteuse d'abord", "dur": "dur : la plus coûteuse d'abord"}.get(
                        nom, "ordre aléatoire" if nom == "alea1" else None))
            if nom in couleurs:
                a2.fill_between(x, lo_, hi_, color=c, alpha=0.12)
        a2.set_xlabel("nombre de solutions au niveau bas (0 = tout validé, 20 = tout au niveau bas)")
        a2.set_ylabel("P(arrivée)")
        a2.set_ylim(-0.02, 1.02)
        a2.set_xticks(range(0, len(sols) + 1, 2))
        a2.set_title("De « tout validé » à « tout au niveau bas »")
        a2.grid(alpha=0.3)
        a2.legend(fontsize=8)
        fig.suptitle(f"{titre} — largage du {d}")
        fig.tight_layout()
        f = dossier / f"degradation_{d.replace('-', '')}.png"
        fig.savefig(f, dpi=130)
        plt.close(fig)
        out.append(f)
    return out


def _p(v):
    return "—" if v is None or not np.isfinite(v) else f"{100 * v:.0f} %"


def rapport_md(dossier, meta, Y, runs, chemins, sols, starts, figs):
    L = [f"# Étude de dégradation — {meta['etiquette']}", "",
         f"- Moteur : **{meta['moteur']}**, {meta['runs_par_config']} run(s) par config, mêmes graines pour toutes",
         f"- Dates de largage : {', '.join(starts)} (même météo pour toutes les configs d'une date)",
         f"- Niveau bas d'une solution non validée : **{meta['niveau_bas']}**",
         f"- {meta['n_configs']} configs : V, P, 20 « sauf un », chemins doux, dur et {meta['aleatoires']} aléatoire(s)",
         f"- Durée de calcul : {meta.get('duree_s', 0) / 3600:.1f} h", "",
         "**Lecture.** « Perte » = P(arrivée | tout validé) − P(arrivée | config), sur les mêmes graines (appariée) ; "
         "IC 90 % par bootstrap hiérarchique. Le chemin doux dégrade d'abord les solutions dont la perte seule est "
         "la plus faible (ce qu'on peut se permettre de ne pas valider en premier), le chemin dur l'inverse : la "
         "vraie courbe d'un projet est entre les deux.", ""]
    for d in starts:
        L += [f"## Largage du {d}", "", f"- Tout validé : P(arrivée) = **{_p(Y[d]['V']['p_arrivee'])}** "
              f"[{_p(Y[d]['V']['p_arrivee_bas'])} – {_p(Y[d]['V']['p_arrivee_haut'])}]",
              f"- Tout au niveau bas : P(arrivée) = **{_p(Y[d]['P']['p_arrivee'])}** "
              f"[{_p(Y[d]['P']['p_arrivee_bas'])} – {_p(Y[d]['P']['p_arrivee_haut'])}]", "",
              "### Tout validé sauf une", "", "| Solution non validée | P(arrivée) | Perte (IC 90 %) | Reste (nm) |",
              "|---|---|---|---|"]
        lignes = []
        for s in sols:
            est, lo, hi = perte_appariee(runs[d]["V"], runs[d][f"V-{s}"])
            lignes.append((est, s, lo, hi))
        for est, s, lo, hi in sorted(lignes, key=lambda x: -(x[0] if np.isfinite(x[0]) else -1)):
            y = Y[d][f"V-{s}"]
            L.append(f"| {s} | {_p(y['p_arrivee'])} | {_p(est)} [{_p(lo)} ; {_p(hi)}] | {y['reste_nm']:.0f} |")
        L += ["", "### Chemins vers « tout au niveau bas »", "",
              "| Cran | Chemin doux : solution ajoutée | P(arrivée) | Chemin dur : solution ajoutée | P(arrivée) |",
              "|---|---|---|---|---|"]
        cd, cr = chemins["doux"], chemins["dur"]
        for k in range(len(cd["etapes"])):
            sd = cd["ordre"][k - 1] if 0 < k <= len(sols) else ""
            sr = cr["ordre"][k - 1] if 0 < k <= len(sols) else ""
            L.append(f"| {k} | {sd} | {_p(Y[d][cd['etapes'][k]]['p_arrivee'])} | {sr} | "
                     f"{_p(Y[d][cr['etapes'][k]]['p_arrivee'])} |")
        L.append("")
    L += [f"![{f.name}]({f.name})" for f in figs]
    f = dossier / "rapport.md"
    f.write_text("\n".join(L) + "\n", encoding="utf-8")
    return f


# ---------------------------------------------------------------------------
# Lancement
# ---------------------------------------------------------------------------
def lancer_rapide(configs, plan_runs, starts, env, checkpoint, processus, mode="rapide"):
    """Moteur rapide : MC.lancer_lot, avec reprise sur le checkpoint."""
    demandes, etapes, plans_restant = {}, {}, {}
    for d in starts:
        restantes = {}
        for lab, c in configs[d].items():
            manquants = []
            sig = json.dumps(c, sort_keys=True, default=str)
            for i, (jeu, graine) in enumerate(plan_runs):
                if not checkpoint.contient(mode, d, lab, i):
                    manquants.append((jeu, graine))
                    demandes.setdefault((sig, jeu, graine), []).append((d, lab, i))
            if manquants:
                restantes[lab] = c
                plans_restant[(d, lab)] = manquants
        if restantes:
            etapes[d] = (restantes, len(plan_runs))

    def sauver(cle, res):
        for d, lab, i in demandes[cle]:
            r = dict(res)
            r["etiquette"] = lab
            checkpoint.enregistrer(mode, d, lab, i, r)
    if etapes:
        MC.lancer_lot(etapes, env, processus=processus, on_result=sauver, plans=plans_restant)


def lire_runs(checkpoint, mode, starts):
    runs = {d: {} for d in starts}
    bruts = []
    for d, lab, i, r in checkpoint.lire(mode):
        if d in runs:
            runs[d].setdefault(lab, []).append((i, r))
            bruts.append({"date": d, "config": lab, **r})
    return {d: {lab: [r for _, r in sorted(v, key=lambda x: x[0])] for lab, v in dd.items()} for d, dd in runs.items()}, bruts


def estimer_sitl(crans, n_dates, n_runs, processus):
    """Ordre de grandeur du temps SITL (h) : ~7 min de calcul par jour simulé et par mission, un cœur par
    mission. Durée de mission grossière selon le nombre de solutions au niveau bas (plus il en manque, plus
    le bateau casse tôt) : à affiner avec les résultats du moteur rapide."""
    def jours(k):
        return 45 if k <= 2 else (30 if k <= 8 else 12)
    tot = sum(jours(k) * 7 / 60 for k in crans) * n_runs * n_dates
    return tot, tot / max(1, processus)


def main(argv=None):
    p = argparse.ArgumentParser(description="Étude de dégradation : de tout validé à tout partiel")
    p.add_argument("--config", default=None, help="fichier de configuration (défaut config.yaml)")
    p.add_argument("--starts", default=None,
                   help="dates séparées par des virgules (défaut : mission.start et mission.comparaison_ete)")
    p.add_argument("--niveau-bas", choices=["partielle", "absente"], default="partielle",
                   help="niveau d'une solution non validée (défaut partielle)")
    p.add_argument("--moteur", choices=["rapide", "ardupilot"], default="rapide")
    p.add_argument("--runs", type=int, default=None,
                   help="runs par config (défaut : 25 en rapide, 1 en ardupilot ; mêmes graines pour toutes)")
    p.add_argument("--runs-classement", type=int, default=None,
                   help="moteur ardupilot : runs rapides par config pour classer l'étape 1 (défaut 25)")
    p.add_argument("--aleatoires", type=int, default=2, help="chemins dans un ordre aléatoire (défaut 2)")
    p.add_argument("--jours", type=float, default=None, help="limiter la durée simulée de chaque mission (jours)")
    p.add_argument("--graine", type=int, default=None, help="graine des runs (défaut : simulation.graine)")
    p.add_argument("--graine-chemins", type=int, default=1)
    p.add_argument("--processus", type=int, default=None)
    p.add_argument("--etiquette", default=None, help="nom du dossier de sortie dans out/degradation/")
    p.add_argument("--plan", action="store_true", help="affiche la taille du plan et s'arrête")
    p.add_argument("--analyser", default=None, help="dossier d'une étude déjà faite : ré-analyse seulement")
    a = p.parse_args(argv)

    if a.analyser:
        d = Path(a.analyser)
        info = json.loads((d / "plan.json").read_text(encoding="utf-8"))
        cp = EM.Checkpoint(d / "checkpoint.sqlite3", info["identifiant"])
        return analyser_et_ecrire(d, info, cp)

    cfg = C.charger(a.config)
    if a.graine is not None:
        cfg["simulation"]["graine"] = a.graine
    if a.jours:
        cfg["mission"]["max_days"] = a.jours
    starts = ([s.strip() for s in a.starts.split(",")] if a.starts else
              [cfg["mission"]["start"][:10], cfg["mission"]["comparaison_ete"][:10]])
    sols = solutions_de(cfg)
    n_runs = a.runs or (1 if a.moteur == "ardupilot" else 25)
    n_class = a.runs_classement or 25
    plan_runs = MC.plan(cfg, n_runs, n_jeux=min(n_runs, 25)) if a.moteur == "ardupilot" else MC.plan(cfg, n_runs)
    plan_class = MC.plan(cfg, n_class)
    e1 = configs_etape1(cfg, a.niveau_bas)
    n_chem = len(sols) - 2
    n_conf = len(e1) + n_chem * (2 + a.aleatoires)            # majorant : chemins sans config commune
    print(f"{len(sols)} solutions ; étape 1 : {len(e1)} configs ; étape 2 : ≤ {n_chem * (2 + a.aleatoires)} configs "
          f"({2 + a.aleatoires} chemins) ; {len(starts)} date(s) : {', '.join(starts)}")
    if a.moteur == "rapide":
        print(f"  moteur rapide : ≤ {n_conf * len(starts) * len(plan_runs)} runs ({len(plan_runs)} par config)")
    else:
        crans = [0, len(sols)] + [1] * len(sols) + [k for _ in range(2 + a.aleatoires) for k in range(2, len(sols))]
        tot, mur = estimer_sitl(crans, len(starts), len(plan_runs), a.processus or 7)
        print(f"  classement rapide : {len(e1) * len(starts) * len(plan_class)} runs (quelques minutes)")
        print(f"  ArduPilot SITL : ≤ {n_conf * len(starts) * len(plan_runs)} missions ({len(plan_runs)} par config), "
              f"ordre de grandeur {tot:.0f} h de calcul, soit ≈ {mur:.0f} h sur {a.processus or 7} cœurs")
    if a.plan:
        return 0

    env = EM.chemin_grille(cfg)
    if a.moteur == "ardupilot":
        from sim.ardupilot_sitl import disponible
        if not disponible(cfg):
            raise SystemExit("ArduPilot SITL introuvable : voir README, section « ArduPilot SITL ».")
    options = {"niveau_bas": a.niveau_bas, "moteur": a.moteur, "aleatoires": a.aleatoires,
               "graine_chemins": a.graine_chemins, "jours": a.jours, "starts": starts}
    identifiant = {
        "code_simulateur": EM._sha_fichiers(sorted((RACINE / "sim").rglob("*.py"))),
        "registre_risques": EM._sha_fichiers([RACINE / "risks.yaml"]),
        "configs": EM._sha({"base": cfg, "options": options}),
        "plan_runs": EM._sha({"runs": plan_runs, "classement": plan_class}),
        "meteo": EM._sha_fichiers([Path(env)]),
    }
    etq = a.etiquette or ("_".join(s.replace("-", "") for s in starts) + f"_{a.moteur}_{a.niveau_bas}_"
                          + EM.empreinte_courte(identifiant))
    dossier = C.OUT / "degradation" / etq
    dossier.mkdir(parents=True, exist_ok=True)
    cp = EM.Checkpoint(dossier / "checkpoint.sqlite3", identifiant)
    print(f"Auto-save actif : {dossier / 'checkpoint.sqlite3'} (reprise automatique)")
    t0 = time.time()

    # ---- étape 1 : classement (moteur rapide dans les deux cas)
    cfg1 = {d: {lab: EM.avec_start(config_degradee(cfg, deg, a.niveau_bas), d) for lab, (deg, _) in e1.items()}
            for d in starts}
    mode_class = "rapide" if a.moteur == "rapide" else "classement"
    pl1 = plan_runs if a.moteur == "rapide" else plan_class
    print(f"Étape 1 ({mode_class}) : {len(e1)} configs × {len(starts)} date(s) × {len(pl1)} runs…")
    lancer_rapide(cfg1, pl1, starts, env, cp, a.processus, mode=mode_class)
    runs1, _ = lire_runs(cp, mode_class, starts)
    Y1 = {d: {lab: indicateurs(runs1[d][lab]) for lab in e1} for d in starts}
    ordre = classement_pertes(Y1, starts, sols)
    print("  classement (de la moins à la plus coûteuse) : " + " ".join(ordre))

    # ---- étape 2 : chemins
    e2, chemins = configs_chemins(ordre, a.aleatoires, a.graine_chemins)
    configs_info = {lab: {"degradees": deg, "chemin": ch} for lab, (deg, ch) in {**e1, **e2}.items()}
    configs = {d: {lab: EM.avec_start(config_degradee(cfg, info["degradees"], a.niveau_bas), d)
                   for lab, info in configs_info.items()} for d in starts}
    EM._json_gz(dossier / "configs.json.gz", {"config_base": cfg, "grille_meteo": str(env),
                                              "version_code": EM.version_code(), "options": options,
                                              "classement": ordre, "chemins": chemins, "configs": configs})
    print(f"Étape 2 : {len(configs_info)} configs au total ({len(e2)} nouvelles sur les chemins)")
    if a.moteur == "rapide":
        lancer_rapide(configs, plan_runs, starts, env, cp, a.processus)
    else:
        taches = [(lab, d, i, configs[d][lab], jeu, graine) for d in starts for lab in configs_info
                  for i, (jeu, graine) in enumerate(plan_runs) if not cp.contient("ardupilot", d, lab, i)]
        # missions longues d'abord (bateau le plus validé), pour que les cœurs finissent ensemble
        taches.sort(key=lambda t: len(configs_info[t[0]]["degradees"]))
        print(f"  {len(taches)} missions SITL à faire")

        def sauver(cle, out):
            lab, d, i = cle
            cp.enregistrer("ardupilot", d, lab, i, out)
        if taches:
            lancer_sitl(taches, env, a.processus, dossier, sauver)
    info = {"identifiant": identifiant, "meta": {
        "etiquette": etq, "moteur": a.moteur, "niveau_bas": a.niveau_bas, "aleatoires": a.aleatoires,
        "runs_par_config": len(plan_runs), "n_configs": len(configs_info), "duree_s": time.time() - t0,
        "version_code": EM.version_code(), "grille_meteo": str(env), "commande": " ".join(sys.argv)},
        "starts": starts, "solutions": sols, "classement": ordre, "chemins": chemins, "configs": configs_info}
    (dossier / "plan.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
    return analyser_et_ecrire(dossier, info, cp)


def analyser_et_ecrire(dossier, info, cp):
    meta, starts, sols = info["meta"], info["starts"], info["solutions"]
    runs, bruts = lire_runs(cp, meta["moteur"], starts)
    cp.fermer()
    Y = {d: {lab: indicateurs(rs) for lab, rs in runs[d].items()} for d in starts}
    sauver_runs(dossier, meta["moteur"], bruts, info["configs"], sols)
    ecrire_resume(dossier, Y, info["configs"], starts)
    figs = figures(dossier, Y, runs, info["chemins"], sols, starts, f"Dégradation ({meta['moteur']})")
    f = rapport_md(dossier, meta, Y, runs, info["chemins"], sols, starts, figs)
    for d in starts:
        print(f"\n== {d} ==  tout validé {_p(Y[d]['V']['p_arrivee'])}   tout {meta['niveau_bas']} {_p(Y[d]['P']['p_arrivee'])}")
        for nom in ("doux", "dur"):
            ch = info["chemins"][nom]
            print(f"   {nom:5s} " + " ".join(_p(Y[d][lab]["p_arrivee"]).rjust(5) for lab in ch["etapes"]))
    print(f"\nRapport : {f}\nTout est dans {dossier}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
