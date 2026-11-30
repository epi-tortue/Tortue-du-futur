#!/bin/bash
# File de campagnes : attend « nuit », puis enchaîne d'autres dates de largage. Relancer ce script reprend tout
# (les résultats déjà calculés sont relus dans les checkpoints).
cd /mnt/c/Users/tatat/python/moi/Tortue-du-futur
. ~/venv-tortue/bin/activate
exec 9>/tmp/suite_campagnes.lock; flock -n 9 || { echo "file déjà lancée"; exit 1; }
SUIVI=out/campagne/suite.log
note() { echo "$(date '+%d/%m %H:%M') $*" >> $SUIVI; }

campagne() {   # nom date
    d=out/campagne/$1; mkdir -p $d
    while pgrep -f "etude_campagne.py --etiquette $1 " > /dev/null; do sleep 60; done
    for essai in 1 2 3; do
        if grep -q "CAMPAGNE TERMINÉE" $d/journal.log 2>/dev/null && [ -f $d/sitl.csv ] && ! grep -q "Error" $d/sitl.csv; then
            note "$1 : complète"; return 0
        fi
        note "$1 : lancement, essai $essai"
        python -u etudes/etude_campagne.py --etiquette $1 --start $2 --runs 500 --top 8 --missions $3 --jours 30 \
            --heures 12 >> $d/journal.log 2>&1
        code=$?; note "$1 : fin de l'essai $essai (code $code)"
    done
    note "$1 : incomplète après 3 essais, on passe à la suite"
}

note "file démarrée"
campagne nuit      2026-01-01 40
campagne ete       2026-06-15 40
campagne printemps 2026-04-15 20
campagne aout      2026-08-01 20
note "FILE TERMINÉE"
