# Mission du 2026-01-01 — ArduPilot SITL

*Largage le 01/01/2026 12:10 UTC par 52.00°N 16.01°W. Solutions en place : S1=partielle. Graine 7, jeu de paramètres 0.*

> Scénario plausible rejoué sur la météo réelle 2026, **pas une prédiction** : pannes et rencontres sont tirées au hasard selon des taux incertains (voir HYPOTHESES.md).

## Jour 0 — 01/01/2026
- **Position** (midi) : 51.82°N 16.90°W — reste 1212 nm (gagné 60 nm dans la journée)
- **Météo** : vent moyen 8 m/s (rafales 12), vagues jusqu'à 2.9 m, courant 0.19 m/s, eau 12.3 °C, air 10 à 11 °C
- **Énergie** : solaire 104 Wh, moteur 402 Wh ; batterie 16–100 % à 14.2 °C
- **Navigation** : GPS disponible 80 % du temps ; boîte Codac jusqu'à 43.4 km ; vitesse fond moyenne 1.38 m/s
- **Autopilote** : route vers l'arrivée → mode dégradé (cap fixe ENE, puissance réduite)
- 16:10 **[P18]** Perte du signal GPS pendant 1.1 h (51.94°N 16.34°W)
- 16:20 ArduPilot : mode GUIDED → HOLD (51.93°N 16.35°W)
- 16:20 ArduPilot : « EKF variance » (51.93°N 16.35°W)
- 16:20 ArduPilot : « EKF failsafe » (51.93°N 16.35°W)
- 17:20 ArduPilot : « EKF failsafe cleared » (51.92°N 16.37°W)
- 07:00 **[P18]** Perte du signal GPS pendant 3.5 h (51.71°N 17.43°W)
- 07:10 ArduPilot : mode GUIDED → HOLD (51.70°N 17.44°W)
- 07:10 ArduPilot : « EKF variance » (51.70°N 17.44°W)
- 07:10 ArduPilot : « EKF failsafe » (51.70°N 17.44°W)
- 10:40 ArduPilot : « EKF failsafe cleared » (51.66°N 17.51°W)

## Jour 1 — 02/01/2026
- **Position** (midi) : 51.52°N 18.29°W — reste 1179 nm (gagné 34 nm dans la journée)
- **Météo** : vent moyen 7 m/s (rafales 12), vagues jusqu'à 3.6 m, courant 0.20 m/s, eau 12.2 °C, air 9 à 11 °C
- **Énergie** : solaire 111 Wh, moteur 133 Wh ; batterie 0–16 % à 14.2 °C
- **Navigation** : GPS disponible 88 % du temps ; boîte Codac jusqu'à 325.3 km ; vitesse fond moyenne 0.75 m/s
- **Autopilote** : route vers l'arrivée → black-out (batterie vide)
- ⚠️ 18:20 **[P12]** Batterie vide : le BMS coupe tout (black-out n°1, SOC accessible 0 %, batterie 14.3 °C) (51.56°N 18.14°W)
- 03:20 **[P18]** Perte du signal GPS pendant 2.9 h (51.51°N 18.35°W)

## Jour 2 — 03/01/2026
- **Position** (midi) : 51.32°N 18.84°W — reste 1166 nm (gagné 13 nm dans la journée)
- **Météo** : vent moyen 4 m/s (rafales 7), vagues jusqu'à 3.5 m, courant 0.14 m/s, eau 12.1 °C, air 9 à 10 °C
- **Énergie** : solaire 100 Wh, moteur 103 Wh ; batterie 0–12 % à 14.1 °C
- **Navigation** : GPS disponible 100 % du temps ; boîte Codac jusqu'à 345.3 km ; vitesse fond moyenne 0.68 m/s
- **Autopilote** : black-out (batterie vide) → mode dégradé (cap fixe ENE, puissance réduite) → route vers l'arrivée → calculateur figé
- 12:50 **[P12]** Batterie rechargée : redémarrage du calculateur (n°1) (51.47°N 18.51°W)
- 13:00 ArduPilot : mode INITIALISING → MANUAL (51.47°N 18.51°W)
- 13:00 ArduPilot : « EKF failsafe cleared » (51.47°N 18.51°W)
- 13:00 ArduPilot : mode GUIDED → HOLD (51.47°N 18.51°W)
- 13:00 ArduPilot : « EKF variance » (51.47°N 18.51°W)
- 13:00 ArduPilot : « EKF failsafe » (51.47°N 18.51°W)
- 13:00 ArduPilot : « EKF failsafe cleared » (51.47°N 18.51°W)
- ⚠️ 13:30 **[P17]** Le calculateur se fige (bug temporel / saturation) et rien ne le redémarre : moteur et barre figés (51.46°N 18.54°W)
- ⚠️ 13:30 Fin de mission : calculateur figé (51.46°N 18.54°W)
- ⚠️ 18:00 **[P12]** Batterie vide : le BMS coupe tout (black-out n°2, SOC accessible 0 %, batterie 14.1 °C) (51.34°N 18.82°W)

## Fin de l'histoire

- **Fin de mission** : calculateur figé, jour 2.1 (03/01/2026 13:30) (cause : P17)
- **Devenir du bateau** : en mer, en état de marche ; dernière position 51.32°N 18.84°W le 04/01/2026 00:00 ; **perte silencieuse** : personne ne sait où il est
- **Bilan** : 115 nm parcourus ; solaire 0.3 kWh, moteur 0.6 kWh, électronique 0.1 kWh ; 2 black-out(s), 1 redémarrage(s) ; 0 fix GPS rejetés pour 5 sauts injectés
- **Problèmes rencontrés** : P12×1, P15×1, P17×1, P27×1