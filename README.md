# Mes Pistes

Une app locale pour Windows : tu déposes une vidéo ou un morceau, elle en sort la voix et les instruments, et tu en fais des samples. Rien n'est envoyé sur internet, les fichiers restent sur ton PC.

![L'écran principal : six pistes, des découpes et la lecture](docs/apercu.png)

## Ce qu'elle fait

- **Sortir l'audio** d'une vidéo.
- **Séparer** un morceau en 6 pistes (voix, batterie, basse, guitare, piano, autre), ou en 4 pistes, plus vite.
- **Découper** à la main, au tempo, à chaque attaque, à chaque phrase chantée ou en parts égales. Chaque découpe se joue avec les touches 1 à 9, et peut être séparée seule.
- **Nettoyer la voix** : enlever la réverbe, ou mettre les chœurs à part. C'est réversible.
- **Exporter** en WAV 24 bits ou en .zip, avec hauteur, vitesse et niveau au maximum.

## Installation

Il faut Windows, [uv](https://docs.astral.sh/uv/getting-started/installation/) et [ffmpeg](https://www.gyan.dev/ffmpeg/builds/) (version « full »). Une carte NVIDIA est conseillée : sans elle, tout marche, mais lentement. Compte plusieurs Go de téléchargement.

```powershell
git clone https://github.com/derfoj/mes-pistes.git
cd mes-pistes
powershell -ExecutionPolicy Bypass -File installer.ps1
```

Ensuite, double-clique sur `app\Lancer Mes Pistes.bat`. La fenêtre noire doit rester ouverte : la fermer arrête l'app.

## Raccourcis

| Touche | Action |
|---|---|
| Espace | Lire, arrêter |
| 1 à 9 | Jouer une découpe |
| C | Couper ici, même pendant la lecture |
| B | Boucle |
| Ctrl+Z | Annuler la dernière découpe |

## Comment c'est fait

| Fichier | Rôle |
|---|---|
| `app/index.html` | Toute l'interface, sans dépendance |
| `app/serveur.py` | Serveur local (`127.0.0.1:8765`), projets, découpe, export |
| `app/ouvrier.py` | Garde un modèle chargé entre deux séparations |
| `app/coupler.py` | Combine les deux modèles |

**Deux modèles couplés.** BS-RoFormer SW est le meilleur presque partout, mais il perd parfois la basse. L'app repère ces passages et y prend la basse de Demucs. Score moyen en dB sur 41 extraits de 15 s de MUSDB18-HQ, plus haut est mieux :

| | Demucs | BS-RoFormer SW | Couplés |
|---|---|---|---|
| Voix | 8,4 | 11,8 | 11,8 |
| Batterie | 9,9 | 12,8 | 13,2 |
| Basse | 9,4 | 11,2 | 11,8 |
| Autres | 5,7 | 8,5 | 8,8 |

La règle a été réglée sur 15 de ces extraits et ne s'est pas déclenchée sur les 26 autres. Les données d'entraînement de BS-RoFormer SW ne sont pas connues : ses scores sont peut-être flattés.

**Du contexte autour des découpes.** Une découpe est séparée avec 8 s de son de chaque côté, retirées ensuite. Sur 25 morceaux, la voix y gagne 0,7 dB et la batterie 1,3 dB.

**Limites connues.** La séparation des chœurs est irrégulière : une partie de la voix principale peut partir avec eux. Les basses de type TB-303 sont mal séparées.

## Tests

```powershell
venv-roformer\Scripts\python.exe -m unittest discover tests
```

Les tests utilisent de faux modèles : ils vérifient l'app, pas la qualité du son.

## Modèles et licences

Le code de Mes Pistes est sous [licence MIT](LICENSE). Les modèles et la police gardent la leur.

Les modèles ne sont pas dans ce dépôt, `installer.ps1` et Demucs les téléchargent chez leurs auteurs.

- [Demucs](https://github.com/adefossez/demucs), code MIT.
- BS-RoFormer SW, par [audio-separator](https://github.com/nomadkaraoke/python-audio-separator) (code MIT). La licence du modèle n'est pas indiquée : à vérifier avant tout usage commercial.
- [Réverbe](https://huggingface.co/anvuew/dereverb_bs_roformer) et [chœurs](https://huggingface.co/anvuew/karaoke_bs_roformer) par anvuew, GPL-3.0.
- Police [Bricolage Grotesque](https://github.com/ateliertriay/bricolage), SIL OFL 1.1 (`app/polices/LICENCES.txt`).

Utilise des sons que tu as le droit d'utiliser. Publier un sample reconnaissable demande en principe l'accord des ayants droit.
