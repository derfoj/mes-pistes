"""Couple Demucs et BS-RoFormer SW.

BS-RoFormer est meilleur presque partout, mais il rate parfois la basse,
surtout les basses électroniques : il la laisse dans la batterie ou dans
« autre ». On le repère quand sa basse est bien plus faible que celle de
Demucs. Pour ces passages, la basse vient de Demucs, la batterie aussi si la
basse s'y trouvait, et « autre » devient ce qui reste du son d'origine.
Tout le reste vient de BS-RoFormer.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import soundfile as sf

FENETRE = 22.5   # secondes écoutées pour décider
PAS = 7.5        # une décision toutes les 7,5 s, avec un fondu entre deux
ECART = -6.0     # dB : basse BS-RoFormer par rapport à celle de Demucs
PRESENTE = -16.0 # dB : sous ce niveau par rapport au son complet, pas de vraie basse
SILENCE = -55.0  # dB


def _db(x) -> np.ndarray:
    return 10 * np.log10(np.asarray(x) + 1e-12)


def decisions(source: Path, demucs: dict[str, Path], roformer: dict[str, Path]) -> np.ndarray:
    """Toutes les PAS secondes : 1 si la basse, puis la batterie, viennent de Demucs, 0 sinon."""
    fichiers = [source, demucs["bass"]] + [roformer[k] for k in ("bass", "drums", "other", "guitar", "piano")]
    n = int(PAS * sf.info(str(source)).samplerate)
    flux = [sf.blocks(str(f), blocksize=n, dtype="float32", always_2d=True) for f in fichiers]
    sommes = []
    for mix, d, r, bat, *reste in zip(*flux):
        n = min(map(len, (mix, d, r, bat, *reste)))
        mix, d, r, bat = (x[:n].astype("float64") for x in (mix, d, r, bat))
        autre = sum(x[:n].astype("float64") for x in reste)
        perdu = d - r  # ce que BS-RoFormer n'a pas mis dans la basse
        sommes.append([mix.size, (mix**2).sum(), (d**2).sum(), (r**2).sum(),
                       (bat * perdu).sum(), (bat**2).sum(), (autre * perdu).sum(), (autre**2).sum()])
    s = np.array(sommes)
    voisins = int(FENETRE / PAS) // 2
    choix = np.zeros((len(s), 2))
    for i in range(len(s)):
        taille, mix, d, r, bat_p, bat, autre_p, autre = s[max(0, i - voisins): i + voisins + 1].sum(axis=0)
        mix, d, r = _db(mix / taille), _db(d / taille), _db(r / taille)
        if d > SILENCE and d - mix > PRESENTE and r - d < ECART:
            dans_batterie = bat_p / np.sqrt(bat + 1e-9) > autre_p / np.sqrt(autre + 1e-9)
            choix[i] = 1, dans_batterie
    return choix


def coupler(source: Path, demucs: dict[str, Path], roformer: dict[str, Path], sortie: Path) -> float:
    """Écrit les 6 pistes dans `sortie`. Renvoie la part du son reprise de Demucs."""
    choix = decisions(source, demucs, roformer)
    infos = sf.info(str(source))
    sr, total = infos.samplerate, infos.frames
    centres = (np.arange(len(choix)) + 0.5) * PAS * sr
    noms = ["vocals", "drums", "bass", "guitar", "piano", "other"]
    entrees = {"mix": sf.SoundFile(str(source))}
    entrees |= {("d", k): sf.SoundFile(str(demucs[k])) for k in ("drums", "bass")}
    entrees |= {("r", k): sf.SoundFile(str(roformer[k])) for k in noms}
    sorties = {k: sf.SoundFile(str(sortie / f"{k}.wav"), "w", sr, 2, "FLOAT") for k in noms}
    part = 0.0
    try:
        for a in range(0, total, 1 << 18):
            n = min(1 << 18, total - a)
            x = {k: f.read(n, dtype="float32", always_2d=True, fill_value=0.0) for k, f in entrees.items()}
            t = np.arange(a, a + n)
            p = {k: np.interp(t, centres, choix[:, i]).astype("float32")[:, None]
                 for i, k in enumerate(("bass", "drums"))}
            part += float(p["bass"].sum())
            y = {k: x["r", k] for k in ("vocals", "guitar", "piano")}
            for k in ("drums", "bass"):
                y[k] = p[k] * x["d", k] + (1 - p[k]) * x["r", k]
            # Le reste du son d'origine, moins ce que BS-RoFormer avait déjà laissé de côté.
            oublie = x["mix"] - sum(x["r", k] for k in noms)
            y["other"] = x["mix"] - sum(y.values()) - (1 - p["bass"]) * oublie
            for k in noms:
                sorties[k].write(y[k])
    finally:
        for f in (*entrees.values(), *sorties.values()):
            f.close()
    return part / total if total else 0.0
