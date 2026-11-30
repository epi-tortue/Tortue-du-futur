#!/bin/bash
# Relancer ce script reprend la campagne là où elle en était.
. ~/venv-tortue/bin/activate
cd /mnt/c/Users/tatat/python/moi/Tortue-du-futur
exec python -u etudes/etude_campagne.py --etiquette nuit --runs 500 --top 8 --missions 40 --jours 30 --heures 4 >> out/campagne/nuit/journal.log 2>&1
