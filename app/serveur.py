"""Mes Pistes : séparation de pistes audio, en local.

Le serveur n'écoute que sur 127.0.0.1 et n'envoie aucun fichier sur internet.
Il n'utilise que la bibliothèque standard, plus numpy, soundfile et librosa
(déjà présents dans venv-roformer).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

ICI = Path(__file__).resolve().parent
RACINE = Path(os.environ.get("PISTES_RACINE", ICI.parent))
PROJETS = ICI / "projets"
PORT = int(os.environ.get("PISTES_PORT", "8765"))
HOTES = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
TAILLE_MAX = 4 * 1024**3
SANS_FENETRE = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEMUCS = os.environ.get("PISTES_DEMUCS", str(RACINE / "venv" / "Scripts" / "python.exe"))
ROFORMER = os.environ.get("PISTES_ROFORMER", str(RACINE / "venv-roformer" / "Scripts" / "python.exe"))
OUVRIER = os.environ.get("PISTES_OUVRIER", str(ICI / "ouvrier.py"))
VERSION = 5          # la page la compare à la sienne : après une mise à jour, il faut relancer l'app
MARGE = 8.0          # secondes gardées autour d'un passage : le modèle sépare mieux avec du contexte
RESERVE = 0.5        # le son est donné au modèle à -6 dB, pour qu'aucune piste ne sature
REPOS = 300          # secondes avant de décharger un modèle qui ne sert plus
MODELES = RACINE / "modeles"

NOMS = {
    "vocals": "Voix",
    "drums": "Batterie",
    "bass": "Basse",
    "guitar": "Guitare",
    "piano": "Piano",
    "other": "Autre",
    # la voix nettoyée : ces pistes remplacent « vocals », et leur somme lui reste égale
    "lead": "Voix principale",
    "dry": "Voix nette",
    "backing": "Chœurs",
    "reverb": "Réverbe",
    "source": "Audio",  # le son d'origine, sans séparation
}
POLICES = {"bricolage.woff2"}
ID_VALIDE = re.compile(r"^[0-9a-f]{12}$")

verrou = threading.RLock()
moteur_libre = threading.Lock()
processus: dict[str, subprocess.Popen] = {}
annules: set[str] = set()


# ---------------------------------------------------------------- projets

def dossier(pid: str) -> Path:
    if not ID_VALIDE.match(pid):
        raise KeyError(pid)
    d = PROJETS / pid
    if not d.is_dir():
        raise KeyError(pid)
    return d


def lire(pid: str) -> dict:
    with verrou:
        return json.loads((dossier(pid) / "projet.json").read_text("utf-8"))


def ecrire(pid: str, **champs) -> dict:
    with verrou:
        f = PROJETS / pid / "projet.json"
        etat = json.loads(f.read_text("utf-8")) if f.exists() else {}
        etat.update(champs)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(etat, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, f)
        return etat


def lister() -> list[dict]:
    projets = []
    for d in PROJETS.iterdir() if PROJETS.exists() else []:
        try:
            projets.append(lire(d.name))
        except (KeyError, OSError, ValueError):
            continue
    return sorted(projets, key=lambda p: p.get("cree", 0), reverse=True)


# ---------------------------------------------------------------- traitement

class Annule(Exception):
    pass


def lancer(pid: str, commande: list[str], progression=None, **variables) -> None:
    """Lance un programme, suit ses pourcentages et garde la fin de sa sortie."""
    if pid in annules:
        raise Annule
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", **variables)
    env["PATH"] = str(Path(ROFORMER).parent) + os.pathsep + env.get("PATH", "")
    p = subprocess.Popen(
        commande,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=SANS_FENETRE,
    )
    processus[pid] = p
    fin, morceau = b"", b""
    try:
        while True:
            c = p.stdout.read(1)
            if not c:
                break
            fin = (fin + c)[-3000:]
            if c in b"\r\n":
                m = re.search(rb"(\d{1,3})%\|", morceau)
                if m and progression:
                    progression(min(100, int(m.group(1))))
                morceau = b""
            else:
                morceau += c
        code = p.wait()
    finally:
        processus.pop(pid, None)
    if pid in annules:
        raise Annule
    if code != 0:
        raise RuntimeError(fin.decode("utf-8", "replace").strip()[-900:] or f"code {code}")


class Ouvrier:
    """Un modèle qui reste chargé entre deux séparations."""

    def __init__(self, commande: list[str]):
        self.commande, self.p, self.minuteur = commande, None, None

    def attendre(self, progression=None) -> None:
        fin, morceau = b"", b""
        while True:
            c = self.p.stdout.read(1)
            if not c:
                self.p.wait()
                raise RuntimeError(fin.decode("utf-8", "replace").strip()[-900:] or "Le modèle s'est arrêté.")
            fin = (fin + c)[-3000:]
            if c not in b"\r\n":
                morceau += c
                continue
            if morceau in (b"##PRET", b"##FINI"):
                return
            if morceau.startswith(b"##ERREUR"):
                raise RuntimeError(morceau[9:].decode("utf-8", "replace"))
            m = re.search(rb"(\d{1,3})%\|", morceau)
            if m and progression:
                progression(min(100, int(m.group(1))))
            morceau = b""

    def separer(self, pid: str, entree: Path, sortie: Path, progression, **variables) -> None:
        if self.minuteur:
            self.minuteur.cancel()
        neuf = not self.p or self.p.poll() is not None
        if neuf:
            self.p = subprocess.Popen(
                self.commande, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", **variables),
                creationflags=SANS_FENETRE,
            )
        processus[pid] = self.p
        try:
            if pid in annules:
                raise Annule
            if neuf:
                self.attendre()
            self.p.stdin.write((json.dumps({"entree": str(entree), "sortie": str(sortie)}) + "\n").encode())
            self.p.stdin.flush()
            self.attendre(progression)
        except BaseException:
            self.fermer()
            if pid in annules:
                raise Annule from None
            raise
        finally:
            processus.pop(pid, None)
        self.minuteur = threading.Timer(REPOS, self.reposer)
        self.minuteur.daemon = True
        self.minuteur.start()

    def reposer(self) -> None:
        if moteur_libre.acquire(blocking=False):
            try:
                self.fermer()
            finally:
                moteur_libre.release()

    def fermer(self) -> None:
        if self.p and self.p.poll() is None:
            arreter(self.p)
            self.p.wait()
        self.p = None


ouvriers = {
    "demucs": Ouvrier([DEMUCS, "-u", OUVRIER, "demucs"]),
    "roformer": Ouvrier([ROFORMER, "-u", OUVRIER, "roformer", str(MODELES)]),
    "choeurs": Ouvrier([ROFORMER, "-u", OUVRIER, "roformer", str(MODELES), "bs_roformer_karaoke_anvuew", "Vocals"]),
    "reverbe": Ouvrier([ROFORMER, "-u", OUVRIER, "roformer", str(MODELES), "dereverb_bs_roformer_anvuew", "noreverb"]),
}


def lancer_modele(pid: str, nom: str, entree: Path, sortie: Path, progression) -> None:
    """Utilise la carte graphique si elle est là, et le processeur si sa mémoire ne suffit pas."""
    try:
        ouvriers[nom].separer(pid, entree, sortie, progression)
    except RuntimeError as e:
        if "out of memory" not in str(e).lower():
            raise
        for o in ouvriers.values():  # l'autre modèle occupe peut-être la mémoire
            o.fermer()
        try:
            ouvriers[nom].separer(pid, entree, sortie, progression)
        except RuntimeError as e2:
            if "out of memory" not in str(e2).lower():
                raise
            ouvriers[nom].separer(pid, entree, sortie, progression, CUDA_VISIBLE_DEVICES="-1")
            ouvriers[nom].fermer()  # la prochaine fois, on réessaie la carte graphique


def convertir(pid: str, d: Path) -> float:
    """Sort le son du fichier sans l'écrêter. Renvoie sa durée.

    Un MP3 ou une vidéo dépasse souvent 0 dB une fois décodé : en 16 bits, les
    crêtes seraient coupées. On décode en virgule flottante, puis on baisse le
    tout juste assez, et on garde 24 bits.
    """
    import numpy as np
    import soundfile as sf

    brut = d / "brut.wav"
    try:
        lancer(pid, [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe", "-i", str(d / "entree"),
            "-vn", "-map", "0:a:0", "-af", "aresample=44100:resampler=soxr:precision=28", "-ac", "2",
            "-c:a", "pcm_f32le", "-rf64", "auto", str(brut),
        ])
        crete = max((float(np.abs(b).max()) for b in sf.blocks(str(brut), 1 << 18, dtype="float32") if b.size), default=0.0)
        if not crete >= 0 or sf.info(str(brut)).frames == 0:
            raise RuntimeError("son vide")
        copier(brut, d / "source.wav", min(1.0, 0.999 / crete) if crete else 1.0)
    except RuntimeError as e:
        raise RuntimeError("Ce fichier ne contient pas de son lisible, ou il est abîmé.") from e
    finally:
        brut.unlink(missing_ok=True)
    return sf.info(str(d / "source.wav")).duration


def copier(de: Path, vers: Path, gain: float = 1.0, format_: str = "PCM_24", debut: int = 0, n: int = -1, conteneur: str = "WAV") -> None:
    import soundfile as sf

    with sf.SoundFile(str(de)) as f, sf.SoundFile(str(vers), "w", f.samplerate, f.channels, format_, format=conteneur) as g:
        f.seek(min(debut, f.frames))
        reste = f.frames - f.tell() if n < 0 else min(n, f.frames - f.tell())
        while reste > 0:
            bloc = f.read(min(1 << 18, reste), dtype="float32", always_2d=True)
            if not len(bloc):
                break
            g.write(bloc * gain)
            reste -= len(bloc)


def separer(pid: str) -> None:
    import soundfile as sf

    d = dossier(pid)
    p = lire(pid)
    try:
        # Sortir l'audio est rapide : pas besoin d'attendre la fin d'une séparation.
        with contextlib.nullcontext() if p["moteur"] == "audio" else moteur_libre:
            if pid in annules:
                raise Annule
            debut = time.time()
            ecrire(pid, etat="conversion", progres=0)
            duree = convertir(pid, d)
            if p["moteur"] == "audio":
                ecrire(pid, etat="analyse", duree=round(duree, 2))
                pistes = [{"cle": "source", "nom": NOMS["source"], "vide": False}]
                infos = analyser(d, pistes)
                ecrire(pid, etat="pret", pistes=pistes, temps=round(time.time() - debut), **infos)
                return
            ecrire(pid, etat="separation", progres=0, duree=round(duree, 2), debut=debut)

            dernier = [-1]

            def progression(debut_: int, fin_: int):
                def suivre(n: int) -> None:
                    # Un modèle peut afficher plusieurs barres : on ne recule jamais.
                    n = round(debut_ + (fin_ - debut_) * n / 100)
                    if n > dernier[0]:
                        dernier[0] = n
                        ecrire(pid, progres=n)
                return suivre

            sortie = d / "brut"
            shutil.rmtree(sortie, ignore_errors=True)
            sortie.mkdir()
            moteur, entree = p["moteur"], sortie / "source.wav"
            copier(d / "source.wav", entree, RESERVE, "FLOAT")
            infos = {}
            if moteur != "precis":
                lancer_modele(pid, "demucs", entree, sortie / "demucs", progression(0, 15 if moteur == "couple" else 100))
            if moteur != "rapide":
                lancer_modele(pid, "roformer", entree, sortie / "roformer", progression(15 if moteur == "couple" else 0, 100))
            if moteur == "couple":
                from coupler import coupler

                f_d, f_r = trouver(sortie / "demucs"), trouver(sortie / "roformer")
                sortie = sortie / "couple"
                sortie.mkdir()
                infos["repris"] = round(coupler(entree, f_d, f_r, sortie), 3)
            else:
                sortie = sortie / ("demucs" if moteur == "rapide" else "roformer")

            ecrire(pid, etat="analyse", progres=100)
            pistes = ranger(d, sortie, p.get("garder"))
            if not pistes:
                raise RuntimeError("Le modèle n'a produit aucune piste.")
            infos |= analyser(d, pistes)
            if p.get("garder"):
                infos["duree"] = round(sf.info(str(d / "source.wav")).duration, 2)
            ecrire(pid, etat="pret", pistes=pistes, temps=round(time.time() - debut), **infos)
    except Annule:
        ecrire(pid, etat="annule")
    except Exception as e:  # l'erreur est montrée dans l'app
        ecrire(pid, etat="erreur", erreur=str(e)[-900:])
    finally:
        annules.discard(pid)
        shutil.rmtree(d / "brut", ignore_errors=True)


def isoler(pid: str, modele: str, entree: Path, garde: Path, reste: Path, tmp: Path, progression) -> None:
    """Sort une partie de la voix dans `garde`, et ce qui reste dans `reste` : la somme redonne la voix."""
    import soundfile as sf

    sortie = tmp / modele
    demi = tmp / f"{modele}.wav"
    copier(entree, demi, RESERVE, "FLOAT")
    lancer_modele(pid, modele, demi, sortie, progression)
    f = next(sortie.glob("*.wav"), None)
    if not f:
        raise RuntimeError("Le modèle n'a rien produit.")
    with sf.SoundFile(str(entree)) as a, sf.SoundFile(str(f)) as b, \
            sf.SoundFile(str(garde), "w", a.samplerate, a.channels, "FLOAT") as g, \
            sf.SoundFile(str(reste), "w", a.samplerate, a.channels, "FLOAT") as h:
        while len(x := a.read(1 << 18, dtype="float32", always_2d=True)):
            y = b.read(len(x), dtype="float32", always_2d=True, fill_value=0.0) / RESERVE
            g.write(y)
            h.write(x - y)


def niveau(f: Path) -> float:
    import numpy as np
    import soundfile as sf

    carre = total = 0
    for b in sf.blocks(str(f), 1 << 18, dtype="float32"):
        carre, total = carre + float(np.sum(b.astype("float64") ** 2)), total + b.size
    return 10 * float(np.log10(carre / total)) if total and carre > 0 else -120.0


def demander_nettoyage(pid: str, demande: dict) -> dict:
    p = lire(pid)
    if not (dossier(pid) / "vocals.wav").exists():
        raise ValueError("Il n'y a pas de voix séparée dans ce son.")
    choix = {k: bool(demande.get(k)) for k in ("choeurs", "reverbe")}
    for k, voulu in choix.items():
        if voulu and not (MODELES / f"{ouvriers[k].commande[-2]}.ckpt").exists():
            raise ValueError("Le modèle de nettoyage n'est pas installé.")
    if choix == (p.get("nettoyage") or {"choeurs": False, "reverbe": False}):
        return p
    p = ecrire(pid, etat="attente", progres=0, nettoie=True, note_voix="")
    threading.Thread(target=nettoyer, args=(pid, choix), daemon=True).start()
    return p


def nettoyer(pid: str, choix: dict) -> None:
    """Remplace la piste voix par ses parties. On repart toujours de vocals.wav, qui n'est jamais modifié."""
    d, tmp, note = dossier(pid), dossier(pid) / "voix", ""
    try:
        with moteur_libre:
            if pid in annules:
                raise Annule
            ecrire(pid, etat="separation", debut=time.time())
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir()
            total, fait = max(1, sum(choix.values())), 0

            def progression(n: int) -> None:
                ecrire(pid, progres=round((fait * 100 + n) / total))

            voix, parties = d / "vocals.wav", []
            if choix["choeurs"]:
                isoler(pid, "choeurs", voix, tmp / "lead.wav", tmp / "backing.wav", tmp, progression)
                voix, parties, fait = tmp / "lead.wav", ["lead", "backing"], 1
                if niveau(tmp / "lead.wav") < niveau(tmp / "backing.wav"):
                    note = "Pas de voix principale nette dans ce morceau : écoute les chœurs, elle y est peut-être passée."
            if choix["reverbe"]:
                isoler(pid, "reverbe", voix, tmp / "dry.wav", tmp / "reverb.wav", tmp, progression)
                parties = ["dry", *parties[1:], "reverb"]
            neuves = [{"cle": k, "nom": NOMS[k], "vide": niveau(tmp / f"{k}.wav") < -60} for k in parties]
            for k in parties:
                copier(tmp / f"{k}.wav", tmp / f"{k}.24")
                os.replace(tmp / f"{k}.24", d / f"{k}.wav")
            if not neuves:
                neuves = [{"cle": "vocals", "nom": NOMS["vocals"], "vide": niveau(d / "vocals.wav") < -60}]
            autres = [x for x in lire(pid)["pistes"] if x["cle"] not in ("vocals", "lead", "dry", "backing", "reverb")]
            ecrire(pid, pistes=neuves + autres, nettoyage=choix)
            for k in ("lead", "dry", "backing", "reverb"):
                if k not in parties:
                    (d / f"{k}.wav").unlink(missing_ok=True)
    except Annule:
        pass
    except Exception as e:  # le son d'avant reste utilisable
        note = "Le nettoyage de la voix a échoué. " + str(e)[-300:]
    finally:
        annules.discard(pid)
        shutil.rmtree(tmp, ignore_errors=True)
        ecrire(pid, etat="pret", nettoie=False, note_voix=note)


def trouver(sortie: Path) -> dict[str, Path]:
    """Retrouve chaque piste, quel que soit le nom que le modèle lui a donné."""
    trouvees = {}
    for x in sortie.rglob("*.wav"):
        for cle in NOMS:
            if x.stem.lower() == cle or f"_({cle})_" in x.name.lower():
                trouvees[cle] = x
    return trouvees


def ranger(d: Path, sortie: Path, garder: list[float] | None = None) -> list[dict]:
    """Range les pistes en 24 bits, remises au niveau du son d'origine.

    Si une piste dépasse 0 dB, tout baisse ensemble : la somme des pistes reste
    égale au son d'origine. `garder` retire le contexte ajouté autour d'un passage.
    """
    import numpy as np
    import soundfile as sf

    fichiers = {cle: f for cle, f in trouver(sortie).items() if cle != "source"}
    if not fichiers:
        return []
    sr = sf.info(str(d / "source.wav")).samplerate
    debut, n = (round(garder[0] * sr), round(garder[1] * sr)) if garder else (0, -1)
    mesures = {}
    for cle, f in fichiers.items():
        carre, total, crete, reste = 0.0, 0, 0.0, n if n >= 0 else 1 << 62
        with sf.SoundFile(str(f)) as g:
            g.seek(min(debut, g.frames))
            while reste > 0 and len(bloc := g.read(min(1 << 18, reste), dtype="float32", always_2d=True)):
                carre += float(np.sum(bloc.astype("float64") ** 2))
                crete = max(crete, float(np.abs(bloc).max()))
                total += bloc.size
                reste -= len(bloc)
        mesures[cle] = (10 * np.log10(carre / total) if total and carre > 0 else -120.0, crete)
    crete = max(c for _, c in mesures.values()) / RESERVE
    baisse = min(1.0, 0.999 / crete) if crete else 1.0
    pistes = []
    for cle, nom in NOMS.items():
        if cle in fichiers:
            copier(fichiers[cle], d / f"{cle}.wav", baisse / RESERVE, debut=debut, n=n)
            pistes.append({"cle": cle, "nom": nom, "vide": bool(mesures[cle][0] - 20 * np.log10(RESERVE) < -60)})
    if garder or baisse < 1:
        copier(d / "source.wav", d / "source.tmp", baisse, debut=debut, n=n)
        os.replace(d / "source.tmp", d / "source.wav")
    return pistes


def analyser(d: Path, pistes: list[dict]) -> dict:
    """Tempo et tonalité estimés, plus les phrases chantées ou parlées."""
    infos: dict = {"bpm": None, "tonalite": None, "phrases": []}
    try:
        import librosa
        import numpy as np

        y, sr = librosa.load(str(d / "source.wav"), sr=22050, mono=True, duration=180)
        tempo = float(np.atleast_1d(librosa.beat.beat_track(y=y, sr=sr)[0])[0])
        infos["bpm"] = round(tempo) if tempo > 0 else None
        chroma = librosa.feature.chroma_cqt(y=y, sr=sr).mean(axis=1)
        maj = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
        mnr = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
        notes = ["Do", "Do♯", "Ré", "Mi♭", "Mi", "Fa", "Fa♯", "Sol", "La♭", "La", "Si♭", "Si"]
        scores = [
            (float(np.corrcoef(chroma, np.roll(profil, i))[0, 1]), f"{notes[i]} {mode}")
            for profil, mode in ((maj, "majeur"), (mnr, "mineur"))
            for i in range(12)
        ]
        infos["tonalite"] = max(scores)[1]

        voix = next((x for x in pistes if x["cle"] == "vocals" and not x["vide"]), None)
        if voix:
            v, sr = librosa.load(str(d / "vocals.wav"), sr=16000, mono=True)
            phrases: list[list[float]] = []
            for a, b in librosa.effects.split(v, top_db=22, frame_length=2048, hop_length=512):
                a, b = a / sr, b / sr
                if phrases and a - phrases[-1][1] < 0.15:
                    phrases[-1][1] = b
                else:
                    phrases.append([a, b])
            total = len(v) / sr
            infos["phrases"] = [
                [round(max(0, a - 0.05), 3), round(min(total, b + 0.08), 3)]
                for a, b in phrases
                if b - a >= 0.4
            ]
    except Exception as e:  # l'analyse est un plus : la séparation reste utilisable
        infos["note"] = f"Analyse incomplète : {e}"[:300]
    return infos


def propre(nom: str, defaut: str) -> str:
    """Un nom de fichier accepté par Windows."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", nom).strip(" .")[:60] or defaut


def choisir(p: dict, demande: dict) -> list[tuple[str, float]]:
    connues = {x["cle"] for x in p.get("pistes", [])} | {"source"}
    pistes = [
        (x["cle"], max(0.0, min(2.0, float(x.get("volume", 1)))))
        for x in demande.get("pistes", [])
        if x.get("cle") in connues
    ]
    if not pistes:
        raise ValueError("Aucune piste à exporter.")
    return pistes


def bornes(p: dict, demande: dict) -> tuple[float, float]:
    duree = float(p["duree"])
    debut = max(0.0, float(demande.get("debut") or 0))
    fin = min(duree, float(demande.get("fin") or duree))
    if not fin - debut >= 0.02:
        raise ValueError("Le passage est trop court.")
    return debut, fin


def rendre(d: Path, pistes: list[tuple[str, float]], debut: float, fin: float, duree: float, cible: Path,
           reglages: dict | None = None) -> None:
    """Mélange les pistes choisies entre deux instants, dans un WAV 24 bits."""
    import numpy as np
    import soundfile as sf

    r_ = reglages or {}
    demi_tons = max(-12.0, min(12.0, float(r_.get("hauteur") or 0)))
    vitesse = max(0.5, min(2.0, float(r_.get("vitesse") or 1)))
    longueur = fin - debut
    commande = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for cle, _ in pistes:
        commande += ["-ss", f"{debut:.4f}", "-t", f"{longueur:.4f}", "-i", str(d / f"{cle}.wav")]
    filtres = [f"[{i}:a]aformat=sample_fmts=fltp,volume={v:.4f}:precision=float[a{i}]" for i, (_, v) in enumerate(pistes)]
    entrees = "".join(f"[a{i}]" for i in range(len(pistes)))
    suite = f"{entrees}amix=inputs={len(pistes)}:normalize=0"
    if demi_tons or vitesse != 1:
        suite += f",rubberband=tempo={vitesse:.5f}:pitch={2 ** (demi_tons / 12):.6f}:pitchq=quality:channels=together"
        longueur /= vitesse
    if fin - debut < duree - 0.01:  # évite les clics aux bords d'un extrait
        f = min(0.005, longueur / 4)
        suite += f",afade=t=in:d={f:.4f},afade=t=out:st={longueur - f:.4f}:d={f:.4f}"
    filtres.append(suite + "[s]")
    tmp = cible.with_name(uuid.uuid4().hex + ".rendu")
    commande += ["-filter_complex", ";".join(filtres), "-map", "[s]", "-c:a", "pcm_f32le", "-f", "wav", str(tmp)]
    try:
        r = subprocess.run(commande, capture_output=True, creationflags=SANS_FENETRE)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[-500:])
        crete = max((float(np.abs(b).max()) for b in sf.blocks(str(tmp), 1 << 18, dtype="float32") if b.size), default=0.0)
        # Jamais d'écrêtage. Avec « niveau au maximum », le son monte à -0,3 dB.
        gain = 0.966 / crete if crete and (r_.get("maximum") or crete > 1) else 1.0
        copier(tmp, cible, min(gain, 100.0))
    finally:
        tmp.unlink(missing_ok=True)


def libre(dossier_: Path, nom: str, ext: str) -> Path:
    cible, n = dossier_ / f"{nom}{ext}", 2
    while cible.exists():
        cible, n = dossier_ / f"{nom} ({n}){ext}", n + 1
    return cible


def exporter(pid: str, demande: dict) -> Path:
    d, p = dossier(pid), lire(pid)
    pistes = choisir(p, demande)
    debut, fin = bornes(p, demande)
    quoi = NOMS[pistes[0][0]] if len(pistes) == 1 else "Mix"
    nom = f"{propre(Path(p['nom']).stem, 'son')} - {quoi}"
    if demande.get("nom"):
        nom += " - " + propre(str(demande["nom"]), "découpe")
    elif fin - debut < float(p["duree"]) - 0.01:
        nom += f" {int(debut // 60)}m{debut % 60:04.1f}s"
    r_ = demande.get("reglages") or {}
    if float(r_.get("hauteur") or 0):
        nom += f" {float(r_['hauteur']):+g} demi-tons"
    if float(r_.get("vitesse") or 1) != 1:
        nom += f" vitesse {round(float(r_['vitesse']) * 100)} %"
    exports = d / "exports"
    exports.mkdir(exist_ok=True)
    cible = exports / "apercu.wav" if demande.get("apercu") else libre(exports, nom, ".wav")
    rendre(d, pistes, debut, fin, float(p["duree"]), cible, r_)
    return cible


def exporter_decoupes(pid: str, demande: dict) -> Path:
    """Toutes les découpes, chacune dans son WAV, réunies dans un seul .zip."""
    d, p = dossier(pid), lire(pid)
    pistes, coupes = choisir(p, demande), p.get("coupes") or []
    if not coupes:
        raise ValueError("Aucune découpe à exporter.")
    exports = d / "exports"
    exports.mkdir(exist_ok=True)
    cible = libre(exports, f"{propre(Path(p['nom']).stem, 'son')} - découpes", ".zip")
    provisoire = exports / f"{uuid.uuid4().hex}.tmp.wav"
    try:
        with zipfile.ZipFile(cible, "w", zipfile.ZIP_STORED) as z:
            for i, c in enumerate(coupes, 1):
                rendre(d, pistes, c["a"], c["b"], float(p["duree"]), provisoire, demande.get("reglages"))
                z.write(provisoire, f"{i:02d} {propre(c['nom'], 'Découpe')}.wav")
    except BaseException:
        cible.unlink(missing_ok=True)
        raise
    finally:
        provisoire.unlink(missing_ok=True)
    return cible


def reperes(pid: str) -> dict:
    """Les temps et les attaques du son, pour le découper tout seul. Calculés une fois."""
    d, f = dossier(pid), dossier(pid) / "reperes.json"
    if not f.exists():
        import librosa
        import numpy as np

        y, sr = librosa.load(str(d / "source.wav"), sr=22050, mono=True)
        force = librosa.onset.onset_strength(y=y, sr=sr)
        temps = librosa.beat.beat_track(onset_envelope=force, sr=sr, units="time")[1]
        attaques = librosa.onset.onset_detect(onset_envelope=force, sr=sr, units="time", backtrack=True)
        arrondi = lambda x: [round(float(t), 4) for t in np.atleast_1d(x)]
        f.write_text(json.dumps({"temps": arrondi(temps), "attaques": arrondi(attaques)}), "utf-8")
    return json.loads(f.read_text("utf-8"))


def image(pid: str, seconde: float) -> Path | None:
    """Une image de la vidéo, ou la pochette du morceau. None s'il n'y en a pas."""
    try:
        origine, decalage = lire(pid).get("origine") or [pid, 0.0]
        d = dossier(origine)
    except KeyError:
        return None
    images = d / "images"
    images.mkdir(exist_ok=True)
    f = images / f"{round((decalage + seconde) * 10)}.jpg"
    if (images / "aucune").exists():
        return None
    if not f.exists():
        tmp = f.with_name(uuid.uuid4().hex + ".tmp.jpg")
        for depart in (["-ss", f"{decalage + seconde:.2f}"], []):  # une pochette n'a qu'une image, au début
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file,pipe", *depart,
                 "-i", str(d / "entree"), "-an", "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", str(tmp)],
                capture_output=True, creationflags=SANS_FENETRE,
            )
            if tmp.exists() and tmp.stat().st_size:
                os.replace(tmp, f)
                break
        else:
            tmp.unlink(missing_ok=True)
            (images / "aucune").touch()
            return None
    return f


def garder_coupes(pid: str, demande: dict) -> dict:
    duree, coupes = float(lire(pid)["duree"]), []
    for c in demande.get("coupes", [])[:99]:
        a, b = max(0.0, float(c["a"])), min(duree, float(c["b"]))
        if b - a >= 0.02:
            coupes.append({"a": round(a, 4), "b": round(b, 4), "nom": str(c.get("nom", ""))[:60]})
    return ecrire(pid, coupes=coupes)


def nouveau_projet() -> str:
    pid = uuid.uuid4().hex[:12]
    (PROJETS / pid).mkdir(parents=True)
    return pid


def demarrer(pid: str, nom: str, moteur: str, **champs) -> dict:
    p = ecrire(pid, id=pid, nom=nom, moteur=moteur, etat="attente", progres=0, cree=time.time(), **champs)
    threading.Thread(target=separer, args=(pid,), daemon=True).start()
    return p


def separer_passage(pid: str, demande: dict) -> dict:
    """Sépare tout l'audio, ou un seul passage, dans un nouveau projet."""
    d, p = dossier(pid), lire(pid)
    moteur = demande.get("moteur")
    if moteur not in ("rapide", "couple"):
        raise ValueError("Modèle inconnu.")
    debut, fin = bornes(p, demande)
    base = propre(Path(p["nom"]).stem, "son")
    if demande.get("nom"):
        base += " - " + propre(str(demande["nom"]), "découpe")
    # Le modèle entend aussi ce qui précède et ce qui suit, puis on retire ces marges.
    a, b = max(0.0, debut - MARGE), min(float(p["duree"]), fin + MARGE)
    nouveau = nouveau_projet()
    try:
        import soundfile as sf

        sr = sf.info(str(d / "source.wav")).samplerate
        copier(d / "source.wav", PROJETS / nouveau / "entree", debut=round(a * sr), n=round((b - a) * sr))
    except BaseException:
        shutil.rmtree(PROJETS / nouveau, ignore_errors=True)
        raise
    origine, decalage = p.get("origine") or [pid, 0.0]
    return demarrer(nouveau, base + ".wav", moteur, garder=[round(debut - a, 4), round(fin - debut, 4)],
                    origine=[origine, round(decalage + debut, 3)])


def supprimer(pid: str) -> None:
    d = dossier(pid)
    if lire(pid)["etat"] in ("attente", "conversion", "separation", "analyse"):
        raise ValueError("Annule d'abord le traitement en cours.")
    shutil.rmtree(d)


# ---------------------------------------------------------------- serveur web

class Page(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def json(self, code: int, objet) -> None:
        corps = json.dumps(objet, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corps)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corps)

    def fichier(self, f: Path, type_: str, telecharger: bool = False, cache: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(f.stat().st_size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        if telecharger:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(f.name)}")
        self.end_headers()
        with f.open("rb") as flux:
            shutil.copyfileobj(flux, self.wfile, 1024 * 1024)

    def autorise(self, ecriture: bool = False) -> bool:
        # Empêche un site web ouvert dans le navigateur de piloter l'app.
        ok = self.headers.get("Host", "") in HOTES
        if ecriture:
            ok = ok and self.headers.get("X-Mes-Pistes") == "1"
        if not ok:
            self.close_connection = True
            self.json(403, {"erreur": "Accès refusé."})
        return ok

    def do_GET(self):
        if not self.autorise():
            return
        chemin = [unquote(x) for x in urlsplit(self.path).path.split("/") if x]
        try:
            if not chemin:
                return self.fichier(ICI / "index.html", "text/html; charset=utf-8")
            if len(chemin) == 2 and chemin[0] == "polices" and chemin[1] in POLICES:
                return self.fichier(ICI / "polices" / chemin[1], "font/woff2")
            if chemin == ["api", "projets"]:
                return self.json(200, lister())
            if len(chemin) == 3 and chemin[:2] == ["api", "projets"]:
                return self.json(200, lire(chemin[2]))
            if chemin == ["api", "etat"]:
                return self.json(200, {"version": VERSION})
            if len(chemin) == 3 and chemin[0] == "image" and re.fullmatch(r"\d{1,6}(\.\d{1,3})?", chemin[2]):
                f = image(chemin[1], float(chemin[2]))
                return self.fichier(f, "image/jpeg", cache=True) if f else self.json(404, {"erreur": "Pas d'image."})
            if len(chemin) == 4 and chemin[:2] == ["api", "projets"] and chemin[3] == "reperes":
                if lire(chemin[2])["etat"] != "pret":
                    return self.json(400, {"erreur": "Ce son n'est pas prêt."})
                return self.json(200, reperes(chemin[2]))
            if len(chemin) == 3 and chemin[0] == "audio" and chemin[2] in NOMS:
                return self.fichier(dossier(chemin[1]) / f"{chemin[2]}.wav", "audio/wav")
            if len(chemin) == 3 and chemin[0] == "export":
                exports = dossier(chemin[1]) / "exports"
                f = next((x for x in exports.glob("*") if x.name == chemin[2]), None)
                if f:
                    return self.fichier(f, "application/zip" if f.suffix == ".zip" else "audio/wav", telecharger=True)
            self.json(404, {"erreur": "Introuvable."})
        except (KeyError, FileNotFoundError):
            self.json(404, {"erreur": "Introuvable."})
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def do_POST(self):
        if not self.autorise(ecriture=True):
            return
        url = urlsplit(self.path)
        chemin = [unquote(x) for x in url.path.split("/") if x]
        try:
            taille = int(self.headers.get("Content-Length") or 0)
            if chemin == ["api", "projets"]:
                return self.creer(parse_qs(url.query), taille)
            if taille > 100_000:
                self.close_connection = True
                return self.json(413, {"erreur": "Demande trop longue."})
            corps = json.loads(self.rfile.read(taille) or b"{}")
            if len(chemin) == 4 and chemin[:2] == ["api", "projets"]:
                pid, action = chemin[2], chemin[3]
                p = lire(pid)
                if action in ("export", "export-decoupes", "coupes", "separer", "nettoyer") and p["etat"] != "pret":
                    raise ValueError("Ce son n'est pas prêt.")
                if action == "coupes":
                    return self.json(200, garder_coupes(pid, corps))
                if action == "separer":
                    return self.json(201, separer_passage(pid, corps))
                if action == "nettoyer":
                    return self.json(201, demander_nettoyage(pid, corps))
                if action == "supprimer":
                    supprimer(pid)
                    return self.json(200, {"ok": True})
                if action in ("export", "export-decoupes"):
                    f = exporter(pid, corps) if action == "export" else exporter_decoupes(pid, corps)
                    return self.json(200, {"nom": f.name, "url": f"/export/{pid}/{quote(f.name)}"})
                if action == "annuler":
                    if p["etat"] in ("attente", "conversion", "separation"):
                        annules.add(pid)
                        en_cours = processus.get(pid)
                        if en_cours:
                            arreter(en_cours)
                        elif p["etat"] == "attente":
                            ecrire(pid, etat="pret" if p.get("nettoie") else "annule")
                    return self.json(200, {"ok": True})
            self.json(404, {"erreur": "Introuvable."})
        except KeyError:
            self.json(404, {"erreur": "Introuvable."})
        except (ValueError, TypeError, AttributeError) as e:
            self.json(400, {"erreur": str(e)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            self.json(500, {"erreur": str(e)[-500:]})

    def creer(self, q: dict, taille: int) -> None:
        nom = (q.get("nom") or ["Sans titre"])[0][:200]
        moteur = (q.get("moteur") or ["rapide"])[0]
        if moteur not in ("rapide", "precis", "couple", "audio") or not 0 < taille <= TAILLE_MAX:
            self.close_connection = True
            return self.json(400, {"erreur": "Fichier vide, trop gros, ou modèle inconnu."})
        pid = nouveau_projet()
        d = PROJETS / pid
        reste = taille
        try:
            with (d / "entree").open("wb") as f:
                while reste:
                    bloc = self.rfile.read(min(1024 * 1024, reste))
                    if not bloc:
                        raise ConnectionError("Envoi interrompu.")
                    f.write(bloc)
                    reste -= len(bloc)
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
        p = demarrer(pid, nom, moteur)
        self.json(201, p)


def arreter(p: subprocess.Popen) -> None:
    """Arrête un modèle que l'app a lancé, avec ses sous-programmes."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, creationflags=SANS_FENETRE
        )
    else:
        p.kill()


class Serveur(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # sous Windows, deux serveurs partageraient le port


def ouvrir(adresse: str) -> None:
    """Ouvre l'app dans sa propre fenêtre, sans onglets, si Edge est là."""
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        edge = Path(os.environ.get(base, "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if os.environ.get(base) and edge.exists():
            subprocess.Popen([str(edge), f"--app={adresse}", "--start-maximized"])
            return
    webbrowser.open(adresse)


def main() -> None:
    PROJETS.mkdir(exist_ok=True)
    adresse = f"http://127.0.0.1:{PORT}/"
    try:
        serveur = Serveur(("127.0.0.1", PORT), Page)
    except OSError:
        print(f"Mes Pistes tourne déjà : {adresse}")
        ouvrir(adresse)
        return
    for p in lister():
        if p.get("etat") in ("attente", "conversion", "separation", "analyse"):
            if p.get("nettoie"):  # la séparation d'avant est intacte
                ecrire(p["id"], etat="pret", nettoie=False)
                continue
            ecrire(p["id"], etat="erreur", erreur="L'app a été fermée pendant le traitement.")
    print(f"Mes Pistes : {adresse}\nLaisse cette fenêtre ouverte. Ferme-la pour arrêter l'app.")
    if "--sans-navigateur" not in sys.argv:
        threading.Timer(0.5, ouvrir, [adresse]).start()
    try:
        serveur.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for p in list(processus.values()):
            arreter(p)
        for o in ouvriers.values():
            o.fermer()


if __name__ == "__main__":
    main()
