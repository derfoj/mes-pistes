"""Remplace ouvrier.py pendant les tests : même dialogue avec le serveur, sans vrai modèle."""
import json
import sys
from pathlib import Path

import soundfile as sf

quoi = sys.argv[1]
cible = sys.argv[4] if len(sys.argv) > 4 else ""
print("\n##PRET", flush=True)
for ligne in sys.stdin:
    d = json.loads(ligne)
    sortie = Path(d["sortie"])
    sortie.mkdir(parents=True, exist_ok=True)
    y, sr = sf.read(d["entree"])
    if cible:
        parts = {f"source_({cible})_modele": 0.7}
    else:
        parts = {"vocals": 0.4, "drums": 0.3, "bass": 0.2, "other": 0.1}
        if quoi != "demucs":
            parts |= {"other": 0.06, "guitar": 0.04, "piano": 0.0}
    for nom, part in parts.items():
        sf.write(sortie / f"{nom}.wav", y * part, sr, subtype="FLOAT")
    print("\n##FINI", flush=True)
