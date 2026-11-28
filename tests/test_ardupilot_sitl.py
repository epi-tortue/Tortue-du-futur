"""Backend JSON d'ArduPilot SITL (sim/ardupilot_sitl.py), sans ArduPilot : un faux SITL envoie les
trames servo au format de libraries/SITL/SIM_JSON.cpp et lit les réponses."""
import json
import math
import socket
import struct
import threading

import pytest

from sim import boat as B
from sim import config as C
from sim.ardupilot_sitl import MAGIC_16, PiloteSITL

ENV = dict(vent_u=0.0, vent_v=0.0, courant_u=0.0, courant_v=0.0, hs=0.0, vague_dir_u=0.0, vague_dir_v=1.0)


def _pilote(tmp_path, port):
    cfg = C.charger()
    cfg["ardupilot"]["instance"] = 0
    p = PiloteSITL(cfg, B.Coque.depuis_config(cfg), tmp_path)
    p.port_json = port
    p.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    p.sock.bind(("127.0.0.1", port))
    p.sock.settimeout(5)
    p.env = dict(ENV)
    p.fouling, p.facteur_profil = 0.0, 0.72
    p._k, p._p_eq, p._tau, p._delta, p._t_pas, p._t0_pas = 0, -1.0, 0.0, 0.0, 0.0, 0.0
    p.arme = True
    from sim.ardupilot_sitl import EtatRapide
    p.x = EtatRapide(47.0, -48.0, math.radians(90))
    return p


def _faux_sitl(port, n, pwm_steer, pwm_thr, recu):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    for fc in range(n):
        pwm = [1500] * 16
        pwm[0], pwm[2] = pwm_steer, pwm_thr
        s.sendto(struct.pack("<HHI16H", MAGIC_16, 50, fc, *pwm), ("127.0.0.1", port))
        data, _ = s.recvfrom(4096)
        recu.append(data.decode())
    s.close()


@pytest.mark.parametrize("steer", [1500, 1800])
def test_trames_json(tmp_path, steer):
    port = 19302 + (steer % 7)
    p = _pilote(tmp_path, port)
    recu = []
    th = threading.Thread(target=_faux_sitl, args=(port, 1500, steer, 2000, recu))
    th.start()
    for _ in range(1500):
        p._pas_trame(p_budget=21.0)
    th.join()
    p.sock.close()
    assert len(recu) == 1500
    assert recu[0].startswith("\n{") and recu[0].endswith("}\n")      # format attendu par SIM_JSON.cpp
    d = json.loads(recu[-1])
    for k in ("timestamp", "imu", "latitude", "longitude", "attitude", "velocity"):
        assert k in d
    assert d["timestamp"] == pytest.approx(1500 / 50)
    # 21 W en eau calme ≈ 1,5 m/s (config) : le bateau accélère avec l'inertie τ_u
    v = math.hypot(*d["velocity"][:2])
    assert 1.0 < v < 1.7
    if steer == 1500:
        assert d["attitude"][2] == pytest.approx(math.radians(90), abs=1e-6)   # pas de barre, pas de vagues
        assert d["longitude"] > -48.0 and d["latitude"] == pytest.approx(47.0, abs=1e-6)
    else:
        assert abs(d["imu"]["gyro"][2]) > 0.05                             # la barre fait tourner


def test_trame_repetee(tmp_path):
    """Une trame répétée (même frame_count) ne fait pas avancer le temps physique."""
    port = 19311
    p = _pilote(tmp_path, port)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    pkt = struct.pack("<HHI16H", MAGIC_16, 50, 7, *([1500] * 16))
    rep = []
    for _ in range(2):
        s.sendto(pkt, ("127.0.0.1", port))
        p._pas_trame(0.0)
        rep.append(json.loads(s.recvfrom(4096)[0].decode())["timestamp"])
    s.close()
    p.sock.close()
    assert rep[0] == rep[1]


def test_compas_biaise(tmp_path):
    """Le cap transmis à SITL (dont il tire le champ magnétique) porte le biais du compas."""
    port = 19312
    p = _pilote(tmp_path, port)
    p.biais_compas = math.radians(20)
    recu = []
    th = threading.Thread(target=_faux_sitl, args=(port, 3, 1500, 1500, recu))
    th.start()
    for _ in range(3):
        p._pas_trame(0.0)
    th.join()
    p.sock.close()
    assert json.loads(recu[-1])["attitude"][2] == pytest.approx(math.radians(110), abs=0.05)
