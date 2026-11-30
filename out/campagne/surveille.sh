#!/bin/bash
# Rend la main dès qu'il se passe quelque chose : erreur, étape finie, calcul arrêté, ou au bout de 55 min.
cd /mnt/c/Users/tatat/python/moi/Tortue-du-futur/out/campagne
compte() { cat */journal.log 2>/dev/null | grep -cE "$1"; }
err() { compte "Traceback|Error|Checkpoint incompatible|Killed"; }
jal() { compte "Étapes rapides terminées|CAMPAGNE TERMINÉE|Limite de"; }
e0=$(err); j0=$(jal); vide=0
for i in $(seq 1 110); do
    sleep 30
    if [ $(err) -gt $e0 ]; then echo "EVENEMENT: nouvelle erreur"; break; fi
    if [ $(jal) -gt $j0 ]; then echo "EVENEMENT: étape terminée"; break; fi
    if pgrep -f "[s]uite.sh" >/dev/null || pgrep -f "[e]tude_campagne" >/dev/null; then vide=0; else vide=$((vide+1)); fi
    if [ $vide -ge 4 ]; then echo "EVENEMENT: plus aucun calcul"; break; fi
done
date; tail -6 suite.log; for f in $(ls -t */journal.log | head -2); do echo "== $f"; tail -8 $f | cut -c1-220; done
echo "processus: campagne=$(pgrep -fc '[e]tude_campagne') ardurover=$(pgrep -c ardurover)"; free -g | sed -n 2p; df -h /mnt/c | tail -1
