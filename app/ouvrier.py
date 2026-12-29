"""Garde un modèle chargé entre deux séparations.

Charger un modèle prend souvent plus de temps que séparer un court passage.
Le serveur lance ce programme une fois par modèle, lui envoie une demande par
ligne ({"entree": ..., "sortie": ...}) et lit « ##FINI » ou « ##ERREUR ... ».
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path


def dire(texte: str) -> None:
    sys.stderr.flush()
    print("\n" + texte, flush=True)


def demucs():
    # Cet environnement n'a pas soundfile : Demucs lit et écrit lui-même les fichiers.
    import torch
    from demucs.api import Separator
    from demucs.audio import save_audio

    modele = Separator(model="htdemucs", progress=True, device="cuda" if torch.cuda.is_available() else "cpu")

    def separer(entree: Path, sortie: Path) -> None:
        for nom, x in modele.separate_audio_file(entree)[1].items():
            save_audio(x.cpu(), sortie / f"{nom}.wav", modele.samplerate, clip="none", as_float=True)

    return separer


def roformer(modeles: str, fichier: str = "BS-Roformer-SW", cible: str = ""):
    """BS-RoFormer SW sort six pistes. Les modèles de nettoyage n'en donnent qu'une : « cible »."""
    from audio_separator.separator import Separator

    modele = Separator(
        log_level=logging.WARNING, model_file_dir=modeles, output_format="WAV",
        normalization_threshold=1.0, use_soundfile=True, output_single_stem=cible or None,
    )
    if cible:  # déjà sur le disque, et inconnus de la liste d'audio-separator : on lui donne les fichiers
        d = Path(modeles)
        modele.download_model_files = lambda _: (
            fichier + ".ckpt", "MDXC", fichier, str(d / f"{fichier}.ckpt"), str(d / f"{fichier}.yaml"))
    modele.load_model(fichier + ".ckpt")

    def separer(entree: Path, sortie: Path) -> None:
        import numpy as np
        import soundfile as sf

        # Sous 10 s, audio-separator découpe trop fin et le résultat est moins bon : on ajoute du silence.
        n, sr = sf.info(str(entree)).frames, sf.info(str(entree)).samplerate
        court = n < 11 * sr
        if court:
            son = sf.read(str(entree), dtype="float32", always_2d=True)[0]
            entree = entree.with_name("allonge.wav")
            sf.write(str(entree), np.pad(son, ((0, 11 * sr - n), (0, 0))), sr, subtype="FLOAT")
        modele.output_dir = modele.model_instance.output_dir = str(sortie)
        modele.separate(str(entree))
        if court:
            entree.unlink()
            for f in sortie.glob("*.wav"):
                sf.write(str(f), sf.read(str(f), dtype="float32", always_2d=True)[0][:n], sr, subtype="FLOAT")

    return separer


def main() -> None:
    try:
        separer = demucs() if sys.argv[1] == "demucs" else roformer(*sys.argv[2:])
    except Exception as e:
        return dire("##ERREUR " + " ".join(str(e).split())[-800:])
    dire("##PRET")
    for ligne in sys.stdin:
        try:
            d = json.loads(ligne)
            Path(d["sortie"]).mkdir(parents=True, exist_ok=True)
            separer(Path(d["entree"]), Path(d["sortie"]))
            dire("##FINI")
        except Exception as e:
            dire("##ERREUR " + (" ".join(str(e).split()) or type(e).__name__)[-800:])


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    main()
