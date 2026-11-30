"""Couplage avec ArduPilot SITL (Rover, cadre bateau) pour rejouer une mission entière [H79].

Le vrai firmware ArduPilot (celui du Pixhawk de la doc, S12) tourne en SITL avec le backend « JSON » :
ArduPilot envoie à chaque boucle (50 Hz) les sorties servo, et ce module répond avec l'état du bateau
(position, vitesse, attitude, centrale inertielle). La synchronisation est en *lockstep* : le temps
d'ArduPilot n'avance que lorsque la physique répond, aussi vite que le processeur le permet.

Répartition des rôles
  ArduPilot  : EKF3 (GPS + compas + centrale simulés par SITL), mode GUIDED, navigation vers la cible
               (WPNav, compensation de la dérive par la trace fond), contrôle de cap et de vitesse,
               failsafes (EKF, etc.), journal STATUSTEXT.
  Ce module  : dynamique rapide du bateau à 50 Hz
                 - vitesses surface : équilibre quasi statique de sim/boat.py (vrai vent, vraies vagues,
                   vrai courant), recalculé chaque seconde puis filtré au 1er ordre (inertie, τ_u) ;
                 - lacet : ṙ = (r_barre − r)/T_r + perturbation des vagues (Ornstein-Uhlenbeck, ∝ Hs),
                   r_barre = δ · r_max · min(1, |u|/u_ref) ; sans poussée, le bateau se met en travers
                   au vent [H23] ;
                 - pannes injectées : GPS coupé (SIM_GPS1_ENABLE), compas biaisé ou figé (attitude
                   transmise à SITL, d'où SITL tire le champ magnétique), barre bloquée ou de secours,
                   hélice engagée.
  sim/run.py : tout le reste (énergie, Codac, risques P1–P28, règlement, journal). Un pas de 10 min de
               la boucle principale est délégué à SITL quand le calculateur pilote ; sinon (veille,
               black-out, gel, épave) l'ancien modèle s'applique et le Pixhawk est considéré éteint :
               SITL redémarre au réveil (coupure d'alimentation réelle).

Ce mode n'est PAS reproductible au bit près (ordonnancement des processus) et n'alimente pas le
Monte-Carlo : il sert à rejouer une mission avec le vrai autopilote et à mesurer ce que le modèle
rapide suppose (lacets H72, crabe, tenue de cap sans GPS, failsafes).
"""
from __future__ import annotations

import math
import os
import random
import shutil
import signal
import socket
import struct
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import boat as B
from .geo import cap_initial, deplacer, haversine

# Modes Rover (Rover/mode.h)
MODES = {0: "MANUAL", 1: "ACRO", 3: "STEERING", 4: "HOLD", 5: "LOITER", 6: "FOLLOW", 7: "SIMPLE", 8: "DOCK",
         9: "CIRCLE", 10: "AUTO", 11: "RTL", 12: "SMART_RTL", 15: "GUIDED", 16: "INITIALISING"}
GUIDED = 15
MAGIC_16, MAGIC_32 = 18458, 29569
G = 9.81

# Modes de la boucle principale où le calculateur (donc ArduPilot) pilote le bateau
MODES_PILOTES = ("normal", "degrade", "failsafe_retour", "bug_cap")

PARAMS_BATEAU = """# Epi'Tortue : ArduPilot Rover en cadre bateau, backend JSON (écrit par sim/ardupilot_sitl.py)
FRAME_CLASS 2
SERVO1_FUNCTION 26
SERVO3_FUNCTION 70
SERVO1_MIN 1000
SERVO1_MAX 2000
SERVO1_TRIM 1500
SERVO3_MIN 1000
SERVO3_MAX 2000
SERVO3_TRIM 1500
ARMING_REQUIRE 0
FS_GCS_ENABLE 0
FS_THR_ENABLE 0
BATT_MONITOR 0
LOG_BACKEND_TYPE 0
LOG_DISARMED 0
SIM_RATE_HZ {rate}
SCHED_LOOP_RATE {rate}
SIM_GPS1_ENABLE 1
CRUISE_SPEED {cruise_speed}
CRUISE_THROTTLE 100
WP_SPEED {wp_speed}
WP_RADIUS 20
MOT_THR_MAX 100
ATC_STR_RAT_FF {str_ff}
ATC_STR_RAT_MAX {str_max}
FS_EKF_ACTION {fs_ekf}
# télémétrie : seuls les messages demandés par SET_MESSAGE_INTERVAL (moins de travail pour SITL et Python)
MAV1_RAW_SENS 0
MAV1_EXT_STAT 0
MAV1_RC_CHAN 0
MAV1_RAW_CTRL 0
MAV1_POSITION 0
MAV1_EXTRA1 0
MAV1_EXTRA2 0
MAV1_EXTRA3 0
MAV1_PARAMS 0
MAV1_ADSB 0
"""


@dataclass
class EtatRapide:
    lat: float
    lon: float
    psi: float            # cap vrai (rad)
    r: float = 0.0        # vitesse de lacet (rad/s)
    u: float = 0.0        # vitesse surface longitudinale (m/s)
    v: float = 0.0        # vitesse surface transversale, tribord + (m/s)
    r_vagues: float = 0.0  # composante de lacet due aux vagues (OU)
    u_eq: float = 0.0
    v_eq: float = 0.0


@dataclass
class Bilan:
    """Mesures cumulées sur la mission (résumé dans Resultat.stats['ardupilot'])."""
    pas_pilotes: int = 0
    trames: int = 0
    secondes_mur: float = 0.0
    secondes_sim: float = 0.0
    demarrages: int = 0
    temps_mode: dict = field(default_factory=dict)        # secondes simulées par mode ArduPilot
    refus_guided: int = 0
    textes: list = field(default_factory=list)            # (t, sévérité, texte)
    series: list = field(default_factory=list)            # une ligne par pas de 10 min piloté


class PiloteSITL:
    def __init__(self, cfg: dict, coque: B.Coque, dossier: Path):
        self.cfg = cfg
        self.c = dict(cfg.get("ardupilot", {}) or {})
        self.coque = coque
        self.dossier = Path(dossier)
        self.dossier.mkdir(parents=True, exist_ok=True)
        self.rate = int(self.c.get("frequence_hz", 50))
        self.dt_f = 1.0 / self.rate
        ph = self.c.get("physique", {}) or {}
        self.r_max = math.radians(ph.get("lacet_max_dps", 25.0))
        self.u_ref = ph.get("u_ref_ms", 1.5)
        self.efficacite_min = ph.get("efficacite_barre_min", 0.15)
        self.t_r = ph.get("constante_lacet_s", 2.0)
        self.t_u = ph.get("constante_vitesse_s", 8.0)
        self.sig_vagues = math.radians(ph.get("lacet_vagues_dps_hs_ref", 6.0))
        self.hs_ref = ph.get("hs_ref_m", 4.0)
        self.tau_vagues = ph.get("correlation_vagues_s", 3.0)
        self.k_girouette = math.radians(ph.get("mise_en_travers_dps", 4.0))
        self.instance = int(self.c.get("instance", 0))
        self.port_json = 9002 + 10 * self.instance
        self.port_mav = 5760 + 10 * self.instance
        self.rng = random.Random(int(cfg["simulation"].get("graine", 0)) ^ 0x5171)
        self.proc = None
        self.sock = None
        self.mav = None
        self.x: EtatRapide | None = None
        self.t_ap = 0.0               # temps physique transmis à SITL (s depuis son démarrage)
        self.t_mission_fin = None     # instant (mission) de la fin du dernier pas piloté
        self.dernier_fc = -1
        self.derniere_reponse = b""
        self.pwm = (1500,) * 16
        self.mode_ap = None
        self.arme = False
        self.gps_actif = True
        self.attitude_envoyee = 0.0
        self.biais_compas = 0.0
        self.compas_fige = None
        self.barre = "ok"
        self.barre_bloquee_delta = 0.0
        self.ekf_pos = None           # (lat, lon) estimés par ArduPilot (GLOBAL_POSITION_INT)
        self.xtrack = None
        self.b = Bilan()
        self.journal_cb = None

    # ------------------------------------------------------------------ processus
    def binaire(self) -> Path:
        b = self.c.get("binaire") or "~/ardupilot/build/sitl/bin/ardurover"
        p = Path(os.path.expanduser(b))
        if not p.exists():
            raise SystemExit(f"Binaire ArduPilot introuvable : {p}\n"
                             "Compiler Rover SITL (voir README, section « ArduPilot SITL ») ou régler "
                             "ardupilot.binaire dans config.yaml.")
        return p

    def _ecrire_params(self) -> Path:
        f = self.dossier / "epitortue_bateau.parm"
        f.write_text(PARAMS_BATEAU.format(
            rate=self.rate, cruise_speed=self.c.get("cruise_speed_ms", 1.5), wp_speed=self.c.get("wp_speed_ms", 3.0),
            str_ff=round(1.0 / self.r_max, 3), str_max=round(math.degrees(self.r_max) * 0.8, 1),
            fs_ekf=int(self.c.get("fs_ekf_action", 1))))
        extra = self.c.get("parametres_supplementaires")
        if extra:
            f.write_text(f.read_text() + "".join(f"{k} {v}\n" for k, v in extra.items()))
        return f

    def _epingler(self):
        """ArduPilot et la physique alternent en lockstep : sur un même cœur, chaque échange évite le réveil
        d'un autre cœur (mesuré : ×3 environ). Chaque instance prend un cœur physique distinct."""
        c = self.c.get("coeur", "auto")
        if c in (None, "non", False) or not hasattr(os, "sched_setaffinity") or getattr(self, "_epingle", False):
            return
        if c == "auto":
            phys = coeurs_physiques()
            c = phys[self.instance % len(phys)]
        os.sched_setaffinity(0, {int(c)})          # le processus ArduPilot hérite de l'affinité
        self._epingle = True
        self._noter(None, f"Mission épinglée sur le processeur {c}", 0)

    def demarrer(self, lat, lon, psi, premier=False, gps=True):
        self.arreter()
        self._epingler()
        if self.sock is None:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", self.port_json))
            self.sock.settimeout(float(self.c.get("delai_reponse_s", 30.0)))
        defaults = [str(self._ecrire_params())]
        if "," in str(self.dossier):
            raise ValueError(f"Le dossier de travail ne doit pas contenir de virgule (--defaults) : {self.dossier}")
        if self.c.get("parametres_rover"):
            defaults.insert(0, os.path.expanduser(self.c["parametres_rover"]))
        cmd = [str(self.binaire()), "--model", "JSON:127.0.0.1", "--speedup", str(self.c.get("speedup", 100000)),
               "--defaults", ",".join(defaults), "--home", f"{lat:.7f},{lon:.7f},0,{math.degrees(psi) % 360:.1f}",
               "-I", str(self.instance), "--sim-address=127.0.0.1", "--serial0", "tcp:0"]
        if premier:
            cmd.append("--wipe")
        self._log = open(self.dossier / "ardurover.log", "a")
        self._log.write(f"\n===== démarrage {self.b.demarrages + 1} : {' '.join(cmd)}\n")
        self._log.flush()
        self.proc = subprocess.Popen(cmd, cwd=self.dossier, stdout=self._log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        self.b.demarrages += 1
        self.t_ap = 0.0
        self.dernier_fc = -1
        self.mode_ap, self.arme, self.gps_actif = None, False, True
        self.ekf_pos = self.xtrack = None
        if self.x is None:
            self.x = EtatRapide(lat, lon, psi)
        else:
            self.x.lat, self.x.lon, self.x.psi = lat, lon, psi
        # la connexion MAVLink (TCP) n'est acceptée qu'une fois SITL lancé : quelques trames d'abord
        self._trames_vides(int(2 * self.rate))
        from pymavlink import mavutil
        self.mav = None
        fin = time.time() + 30
        while self.mav is None:
            try:
                self.mav = mavutil.mavlink_connection(f"tcp:127.0.0.1:{self.port_mav}", source_system=255,
                                                      autoreconnect=False)
            except OSError:
                if time.time() > fin:
                    raise
                self._trames_vides(self.rate)
        self._attendre(lambda: self.mode_ap is not None, 60.0, "heartbeat")
        tm = self.mav.target_system or 1
        self._parametre("SIM_GPS1_ENABLE", 1 if gps else 0)   # l'EEPROM garde l'état d'avant la coupure
        self.gps_actif = gps
        for msg_id, periode in ((33, 10.0), (62, 10.0), (193, 10.0)):   # position EKF, navigation, état EKF
            self.mav.mav.command_long_send(tm, 1, 511, 0, msg_id, periode * 1e6, 0, 0, 0, 0, 0)
        # EKF prêt quand GUIDED est accepté (le mode exige une position)
        ok = self._attendre(lambda: self._demander_guided() and self.mode_ap == GUIDED and self.arme,
                            float(self.c.get("delai_init_s", 120.0)), "guided", relance_s=2.0)
        self._noter(None, "ArduPilot " + ("prêt (EKF initialisé, GUIDED, armé)" if ok else
                                          "démarré sans pouvoir passer en GUIDED"), 1 if not ok else 0)

    def arreter(self):
        if self.mav is not None:
            try:
                self.mav.close()
            except Exception:
                pass
            self.mav = None
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(5)
            except Exception:
                try:
                    # SITL, bloqué en attente de trame, ignore SIGTERM : attendre la fin réelle après SIGKILL,
                    # sinon le redémarrage trouve le port TCP encore occupé
                    os.killpg(self.proc.pid, signal.SIGKILL)
                    self.proc.wait(30)
                except Exception:
                    pass
        self.proc = None

    def fermer(self):
        self.arreter()
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    # ------------------------------------------------------------------ MAVLink
    def _demander_guided(self):
        if self.mav is None:
            return False
        tm = self.mav.target_system or 1
        if not self.arme:
            self.mav.mav.command_long_send(tm, 1, 400, 0, 1, 21196, 0, 0, 0, 0, 0)     # armement forcé
        if self.mode_ap != GUIDED:
            self.mav.mav.set_mode_send(tm, 1, GUIDED)
        return True

    def _lire_mavlink(self):
        if self.mav is None:
            return
        while True:
            try:
                m = self.mav.recv_match(blocking=False)
            except (OSError, ConnectionError):
                return
            if m is None:
                return
            typ = m.get_type()
            if typ == "HEARTBEAT":
                if m.get_srcComponent() != 1 or m.type == 6:       # 6 = GCS
                    continue
                mode = int(m.custom_mode)
                arme = bool(m.base_mode & 128)
                if mode != self.mode_ap and self.mode_ap is not None:
                    self._noter(None, f"ArduPilot : mode {MODES.get(self.mode_ap, self.mode_ap)} → "
                                      f"{MODES.get(mode, mode)}", 1 if mode != GUIDED else 0)
                self.mode_ap, self.arme = mode, arme
            elif typ == "STATUSTEXT":
                txt = m.text.strip() if isinstance(m.text, str) else str(m.text)
                self.b.textes.append((self._t_mission(), int(m.severity), txt))
                if txt.startswith("Flight mode change failed"):
                    continue                     # refus de GUIDED, compté dans refus_guided
                if int(m.severity) <= int(self.c.get("journal_severite_max", 4)):
                    self._noter(None, f"ArduPilot : « {txt} »", 1 if int(m.severity) <= 3 else 0)
            elif typ == "GLOBAL_POSITION_INT":
                self.ekf_pos = (m.lat * 1e-7, m.lon * 1e-7)
            elif typ == "NAV_CONTROLLER_OUTPUT":
                self.xtrack = float(m.xtrack_error)

    def _parametre(self, nom, valeur):
        if self.mav is not None:
            self.mav.mav.param_set_send(self.mav.target_system or 1, 1, nom.encode(), float(valeur), 9)

    def _noter(self, t, texte, gravite=0):
        if self.journal_cb is not None:
            self.journal_cb(texte, gravite, t)

    def _t_mission(self):
        return getattr(self, "_t0_pas", 0.0) + getattr(self, "_t_pas", 0.0)

    # ------------------------------------------------------------------ trames JSON
    def _recevoir(self):
        """Attend la sortie servo d'ArduPilot ; renvoie True pour une nouvelle trame."""
        try:
            data, addr = self.sock.recvfrom(512)
        except socket.timeout:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"ArduPilot s'est arrêté (code {self.proc.returncode}), voir "
                                   f"{self.dossier / 'ardurover.log'}")
            raise RuntimeError("ArduPilot ne répond plus (aucune trame JSON)")
        magic, _rate, fc = struct.unpack_from("<HHI", data)
        if magic == MAGIC_16:
            self.pwm = struct.unpack_from("<16H", data, 8)
        elif magic == MAGIC_32:
            self.pwm = struct.unpack_from("<32H", data, 8)
        else:
            return None, addr
        if fc == self.dernier_fc:                    # trame répétée : renvoyer la même réponse
            self.sock.sendto(self.derniere_reponse, addr)
            return False, addr
        if fc < self.dernier_fc:
            self.t_ap = 0.0                          # SITL a redémarré
        self.dernier_fc = fc
        return True, addr

    def _repondre(self, addr, accel_x=0.0, accel_y=0.0):
        x = self.x
        vn, ve = self._vitesse_fond()
        yaw = self.compas_fige if self.compas_fige is not None else (x.psi + self.biais_compas)
        yaw = (yaw + math.pi) % (2 * math.pi) - math.pi
        rep = ('\n{"timestamp":%.6f,"imu":{"gyro":[0,0,%.6f],"accel_body":[%.5f,%.5f,%.5f]},'
               '"latitude":%.9f,"longitude":%.9f,"altitude":0,"attitude":[0,0,%.6f],'
               '"velocity":[%.5f,%.5f,0]}\n' % (self.t_ap, x.r, accel_x, accel_y, -G, x.lat, x.lon, yaw, vn, ve))
        self.derniere_reponse = rep.encode()
        self.sock.sendto(self.derniere_reponse, addr)

    def _vitesse_fond(self):
        x = self.x
        s, c = math.sin(x.psi), math.cos(x.psi)
        e = self.env
        ve = x.u * s + x.v * c + e["courant_u"]
        vn = x.u * c - x.v * s + e["courant_v"]
        return vn, ve

    def _trames_vides(self, n):
        """Trames sans dynamique (démarrage) : le bateau dérive, moteur coupé."""
        for _ in range(n):
            nouv, addr = self._recevoir()
            if nouv is None:
                continue
            if nouv:
                self.t_ap += self.dt_f
            self._repondre(addr)

    def _attendre(self, predicat, duree_s, quoi, relance_s=None):
        n = int(duree_s * self.rate)
        k_relance = int((relance_s or 1e9) * self.rate)
        for i in range(n):
            self._pas_trame(p_budget=0.0)
            if i % 10 == 0:
                self._lire_mavlink()
                if (relance_s is None or i % k_relance == 0) and predicat():
                    return True
        return False

    # ------------------------------------------------------------------ dynamique rapide
    def _equilibre(self, p_poussee):
        e, x = self.env, self.x
        p = p_poussee if p_poussee > 0 else 1e-6      # cap imposé par la barre, pas par la mise en travers
        ux, uy, _, _ = B.equilibre(self.coque, p, x.psi, e["vent_u"], e["vent_v"], e["courant_u"], e["courant_v"],
                                   e["hs"], e["vague_dir_u"], e["vague_dir_v"], self.fouling, self.facteur_profil)
        x.u_eq, x.v_eq = ux, uy

    def _pas_trame(self, p_budget):
        """Une trame à 50 Hz : lit les servos, fait avancer la physique, répond. Renvoie (τ, δ)."""
        nouv, addr = self._recevoir()
        if nouv is None:
            return 0.0, 0.0
        if not nouv:
            return self._tau, self._delta
        x, dt = self.x, self.dt_f
        delta = max(-1.0, min(1.0, (self.pwm[0] - 1500) / 500.0))
        tau = max(-1.0, min(1.0, (self.pwm[2] - 1500) / 500.0)) if self.arme else 0.0
        if self.barre == "bloquee":
            delta = self.barre_bloquee_delta
        elif self.barre == "secours":
            delta *= 0.5
        p_poussee = p_budget * max(tau, 0.0)
        self._k += 1
        if self._k % self.rate == 0 or abs(p_poussee - self._p_eq) > 0.05 * max(self._p_eq, 1.0):
            self._equilibre(p_poussee)
            self._p_eq = p_poussee
        # lacet
        eff = max(self.efficacite_min, min(1.0, abs(x.u) / self.u_ref)) if p_poussee > 0 else \
            min(1.0, abs(x.u) / self.u_ref)
        r_barre = delta * self.r_max * eff
        r_ctrl = x.r - x.r_vagues
        r_ctrl += (r_barre - r_ctrl) * dt / self.t_r
        if tau <= 0.05:
            # sans poussée, le bateau se met en travers au vent [H23]
            e = self.env
            if e["vent_u"] or e["vent_v"]:
                travers = math.atan2(e["vent_u"], e["vent_v"]) + math.pi / 2
                vent = math.hypot(e["vent_u"], e["vent_v"])
                r_ctrl -= self.k_girouette * min(1.0, vent / 10.0) * math.sin(x.psi - travers) * dt
        sig = self.sig_vagues * min(1.5, self.env["hs"] / self.hs_ref)
        a = dt / self.tau_vagues
        x.r_vagues += -x.r_vagues * a + sig * math.sqrt(2 * a) * self.rng.gauss(0.0, 1.0)
        x.r = r_ctrl + x.r_vagues
        x.psi = (x.psi + x.r * dt) % (2 * math.pi)
        # vitesses surface (inertie)
        u0, v0 = x.u, x.v
        x.u += (x.u_eq - x.u) * dt / self.t_u
        x.v += (x.v_eq - x.v) * dt / self.t_u
        vn, ve = self._vitesse_fond()
        x.lat, x.lon = deplacer(x.lat, x.lon, ve * dt, vn * dt)
        self.t_ap += dt
        self._t_pas += dt
        self._repondre(addr, (x.u - u0) / dt - x.r * x.v, (x.v - v0) / dt + x.r * x.u)
        self._tau, self._delta = tau, delta
        return tau, delta

    # ------------------------------------------------------------------ pas de la boucle principale
    def pas_macro(self, sim, t, dt, mode, cap_cmd, cible, p_mot, s, capt, e, cap):
        """Délègue un pas de la boucle principale à ArduPilot. Renvoie None si le calculateur ne pilote
        pas (la boucle applique alors l'ancien modèle), sinon les grandeurs du pas."""
        if mode not in MODES_PILOTES or cap_cmd is None or p_mot <= 0 or s["chavire"] or s["moteur_hs"]:
            return None
        self.journal_cb = lambda texte, grav, tj: sim._ev("ardupilot", texte, None, grav,
                                                          t=tj if tj is not None else self._t_mission())
        self.env = e
        self.fouling = s["fouling"]
        self.facteur_profil = self.cfg["bateau"]["aero"]["facteur_profil_vent"]
        self._t0_pas, self._t_pas = t, 0.0
        self._k, self._p_eq, self._tau, self._delta = 0, -1.0, 0.0, 0.0
        mur0 = time.time()
        gps = capt.gps.disponible(t)
        if self.x is not None and self.t_mission_fin != t:
            self.x.u = self.x.v = self.x.r = self.x.r_vagues = 0.0
        if self.proc is None or self.proc.poll() is not None or self.t_mission_fin != t:
            # premier pas, ou le Pixhawk était éteint (veille, black-out…) : (re)démarrage
            if self.proc is not None:
                self._noter(t, "Pixhawk remis sous tension : ArduPilot redémarre", 0)
            self.demarrer(sim.lat, sim.lon, cap, premier=self.proc is None and self.b.demarrages == 0, gps=gps)
        x = self.x
        x.lat, x.lon = sim.lat, sim.lon
        if self.t_mission_fin != t:
            # après une coupure (ou au départ), le bateau dérivait moteur coupé : pas de vitesse propre
            x.psi = cap
            x.u = x.v = x.r = x.r_vagues = 0.0
        # pannes
        if gps != self.gps_actif:
            self._parametre("SIM_GPS1_ENABLE", 1 if gps else 0)
            self.gps_actif = gps
        self.biais_compas = math.radians(capt.compas.biais_deg)
        self.compas_fige = math.radians(capt.compas.valeur_gelee) if capt.compas.hs else None
        if s["barre"] == "bloquee" and self.barre != "bloquee":
            self.barre_bloquee_delta = self.delta_courant()
        self.barre = s["barre"]
        # consigne du calculateur de mission (compagnon) vers ArduPilot
        tm = self.mav.target_system or 1

        def consigne():
            if cible is not None:
                self.mav.mav.set_position_target_global_int_send(0, tm, 1, 5, 0x0FF8, int(cible[0] * 1e7),
                                                                 int(cible[1] * 1e7), 0, 0, 0, 0, 0, 0, 0, 0, 0)
            else:
                q = (math.cos(cap_cmd / 2), 0.0, 0.0, math.sin(cap_cmd / 2))
                self.mav.mav.set_attitude_target_send(0, tm, 1, 0b00000111, q, 0, 0, 0, 1.0)

        def insister():
            # le calculateur de mission constate qu'ArduPilot n'est plus en GUIDED (failsafe) et redemande
            if self.mode_ap != GUIDED and self.c.get("insister_guided", True):
                self._demander_guided()
                self.b.refus_guided += 1
        insister()
        consigne()
        lat0, lon0 = x.lat, x.lon
        k_relance = int(self.c.get("relance_guided_s", 30.0) * self.rate)
        p_budget = p_mot * (0.3 if s["helice"] else 1.0) * (0.85 if s["barre"] == "secours" else 1.0)
        # boucle à 50 Hz jusqu'à la fin du pas
        n = int(round((dt - self._t_pas) * self.rate))
        som_tau = som_delta = 0.0
        sc = ss = 0.0
        caps = []
        for i in range(n):
            tau, delta = self._pas_trame(p_budget)
            som_tau += abs(tau)
            som_delta += abs(delta)
            sc += math.cos(x.psi)
            ss += math.sin(x.psi)
            if i % 25 == 0:
                caps.append(x.psi)
                self._lire_mavlink()
                if i and i % k_relance == 0 and self.mode_ap != GUIDED:
                    insister()
                    consigne()
                if self.mode_ap is not None:
                    nm = MODES.get(self.mode_ap, str(self.mode_ap))
                    self.b.temps_mode[nm] = self.b.temps_mode.get(nm, 0.0) + 25 * self.dt_f
        self._lire_mavlink()
        n = max(n, 1)
        cap_moy = math.atan2(ss, sc) % (2 * math.pi)
        ecarts = [((c - cap_moy + math.pi) % (2 * math.pi) - math.pi) for c in caps]
        sig_lacet = math.degrees(math.sqrt(sum(d * d for d in ecarts) / max(len(ecarts), 1)))
        tau_moy = som_tau / n
        ekf_err = (float(haversine(float(self.ekf_pos[0]), float(self.ekf_pos[1]), float(x.lat), float(x.lon)))
                   if self.ekf_pos is not None else None)
        # écart de route : direction suivie sur le fond contre direction voulue (cible ou cap commandé)
        voulu = float(cap_initial(lat0, lon0, float(cible[0]), float(cible[1]))) if cible is not None else cap_cmd
        cog = float(cap_initial(lat0, lon0, float(x.lat), float(x.lon)))
        ecart_route = math.degrees((cog - voulu + math.pi) % (2 * math.pi) - math.pi)
        mur = time.time() - mur0
        self.b.pas_pilotes += 1
        self.b.trames += n
        self.b.secondes_mur += mur
        self.b.secondes_sim += dt
        self.b.series.append(dict(t=t, hs=e["hs"], lacet_deg=sig_lacet, tau=tau_moy, barre=som_delta / n,
                                  mode=MODES.get(self.mode_ap, self.mode_ap), ecart_route_deg=ecart_route,
                                  ekf_err_m=ekf_err, gps=gps, mode_mission=mode))
        self.t_mission_fin = t + dt
        if self.c.get("progression", True) and int((t + dt - sim.t0) // 86400) != int((t - sim.t0) // 86400):
            j = (t + dt - sim.t0) / 86400
            print(f"  jour {j:5.1f}  {x.lat:6.2f}°N {x.lon:7.2f}°  mode {MODES.get(self.mode_ap, self.mode_ap):8s} "
                  f"lacet {sig_lacet:4.1f}°  ×{self.b.secondes_sim / max(self.b.secondes_mur, 1e-9):5.0f} temps réel  "
                  f"({self.b.secondes_mur / 60:.0f} min écoulées)", flush=True)
        vn, ve = self._vitesse_fond()
        return dict(lat=x.lat, lon=x.lon, cap=x.psi, ux=x.u, uy=x.v, vu=ve, vv=vn, p_moteur=p_mot * tau_moy,
                    lacet_deg=sig_lacet)

    def delta_courant(self):
        return max(-1.0, min(1.0, (self.pwm[0] - 1500) / 500.0))

    # ------------------------------------------------------------------ résumé
    def resume(self) -> dict:
        b = self.b
        ser = b.series
        lacets = [(r["hs"], r["lacet_deg"]) for r in ser]

        def moy(xs):
            xs = [v for v in xs if v is not None]
            return sum(xs) / len(xs) if xs else None
        par_hs = {}
        for lo, hi in ((0, 1), (1, 2), (2, 3), (3, 4), (4, 99)):
            v = [l for h, l in lacets if lo <= h < hi]
            if v:
                par_hs[f"{lo}-{hi if hi < 99 else '+'} m"] = dict(n=len(v), lacet_deg=round(sum(v) / len(v), 1))
        return dict(
            version=self.c.get("version", "Rover-4.7.3"), pas_pilotes=b.pas_pilotes, trames=b.trames,
            secondes_mur=round(b.secondes_mur, 1), jours_pilotes=round(b.secondes_sim / 86400, 2),
            facteur_temps_reel=round(b.secondes_sim / b.secondes_mur, 1) if b.secondes_mur else None,
            trames_par_s=round(b.trames / b.secondes_mur) if b.secondes_mur else None,
            demarrages=b.demarrages, refus_guided=b.refus_guided,
            temps_mode_h={k: round(v / 3600, 1) for k, v in sorted(b.temps_mode.items(), key=lambda kv: -kv[1])},
            lacet_par_hs=par_hs, gaz_moyens=moy([r["tau"] for r in ser]),
            ecart_route_deg_moyen=moy([abs(r["ecart_route_deg"]) for r in ser if r["mode"] == "GUIDED"]),
            erreur_ekf_m_moyenne=moy([r["ekf_err_m"] for r in ser]),
            erreur_ekf_m_sans_gps=moy([r["ekf_err_m"] for r in ser if not r["gps"]]),
            n_statustext=len(b.textes), statustext_premiers=[f"{s}: {t}" for _, s, t in b.textes[:40]],
        )


def coeurs_physiques() -> list[int]:
    """Premier processeur logique de chaque cœur physique (Linux), dans l'ordre."""
    vus, res = set(), []
    for cpu in sorted(os.sched_getaffinity(0)):
        f = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
        try:
            cle = ((f / "physical_package_id").read_text().strip(), (f / "core_id").read_text().strip())
        except OSError:
            cle = (str(cpu), "")
        if cle not in vus:
            vus.add(cle)
            res.append(cpu)
    return res


def disponible(cfg) -> bool:
    b = (cfg.get("ardupilot", {}) or {}).get("binaire") or "~/ardupilot/build/sitl/bin/ardurover"
    return Path(os.path.expanduser(b)).exists() and shutil.which("true") is not None
