"""Teste le serveur de bout en bout avec de faux modèles.

Il faut ffmpeg (avec soxr et rubberband), numpy, soundfile et librosa :
    venv-roformer\\Scripts\\python.exe -m unittest discover tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
import soundfile as sf

ICI = Path(__file__).resolve().parent
PORT = "8791"
SR = 44100


def api(chemin, corps=None, entetes=None, brut=False):
    donnees = corps if isinstance(corps, (bytes, type(None))) else json.dumps(corps).encode()
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}{chemin}", data=donnees,
                               headers={"X-Mes-Pistes": "1"} if entetes is None else entetes)
    with urllib.request.urlopen(r, timeout=60) as x:
        return x.read() if brut else json.loads(x.read())


class TestApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(ICI.parent / "app", cls.tmp / "app", ignore=shutil.ignore_patterns("projets", "__pycache__"))
        (cls.tmp / "modeles").mkdir()
        for nom in ("bs_roformer_karaoke_anvuew", "dereverb_bs_roformer_anvuew"):
            (cls.tmp / "modeles" / f"{nom}.ckpt").touch()
        env = dict(os.environ, PISTES_PORT=PORT, PISTES_RACINE=str(cls.tmp), PISTES_DEMUCS=sys.executable,
                   PISTES_ROFORMER=sys.executable, PISTES_OUVRIER=str(ICI / "faux_modele.py"), PYTHONUTF8="1")
        cls.serveur = subprocess.Popen([sys.executable, str(cls.tmp / "app" / "serveur.py"), "--sans-navigateur"],
                                       env=env, stdout=subprocess.DEVNULL)
        for _ in range(60):
            try:
                api("/api/etat")
                break
            except OSError:
                time.sleep(0.25)
        t = np.arange(12 * SR) / SR
        son = 0.4 * np.sin(2 * np.pi * 220 * t) * (np.sin(2 * np.pi * 2 * t) > 0)
        sf.write(cls.tmp / "son.wav", np.stack([son, son], 1), SR)

    @classmethod
    def tearDownClass(cls):
        cls.serveur.terminate()
        cls.serveur.wait(10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def attendre(self, pid):
        fin = time.time() + 60
        while time.time() < fin:
            p = api(f"/api/projets/{pid}")
            if p["etat"] in ("pret", "erreur", "annule"):
                self.assertEqual(p["etat"], "pret", p.get("erreur"))
                return p
            time.sleep(0.2)
        self.fail("Trop long.")

    def ajouter(self, moteur):
        q = urllib.parse.urlencode({"nom": "son.wav", "moteur": moteur})
        return self.attendre(api(f"/api/projets?{q}", (self.tmp / "son.wav").read_bytes())["id"])

    def lire(self, pid, cle):
        return sf.read(self.tmp / "app" / "projets" / pid / f"{cle}.wav")[0]

    def test_audio_puis_decoupe_puis_separation(self):
        p = self.ajouter("audio")
        self.assertEqual([x["cle"] for x in p["pistes"]], ["source"])
        n = self.attendre(api(f"/api/projets/{p['id']}/separer", {"moteur": "couple", "debut": 9, "fin": 11, "nom": "a"})["id"])
        self.assertAlmostEqual(n["duree"], 2, places=2)
        self.assertEqual(len(n["pistes"]), 6)
        self.assertEqual(len(self.lire(n["id"], "vocals")), 2 * SR)

    def test_la_somme_des_pistes_redonne_le_son(self):
        p = self.ajouter("rapide")
        somme = sum(self.lire(p["id"], x["cle"]) for x in p["pistes"])
        self.assertLess(np.abs(somme - self.lire(p["id"], "source")).max(), 1e-5)

    def test_nettoyer_la_voix_et_revenir(self):
        p = self.ajouter("couple")
        pid, voix = p["id"], self.lire(p["id"], "vocals")
        api(f"/api/projets/{pid}/nettoyer", {"choeurs": True, "reverbe": True})
        cles = [x["cle"] for x in self.attendre(pid)["pistes"]]
        self.assertEqual(cles[:3], ["dry", "backing", "reverb"])
        self.assertNotIn("vocals", cles)
        self.assertLess(np.abs(sum(self.lire(pid, k) for k in cles[:3]) - voix).max(), 1e-5)
        api(f"/api/projets/{pid}/nettoyer", {"choeurs": False, "reverbe": False})
        self.assertEqual(self.attendre(pid)["pistes"][0]["cle"], "vocals")

    def test_exporter_avec_reglages(self):
        p = self.ajouter("audio")
        r = api(f"/api/projets/{p['id']}/export", {
            "debut": 1, "fin": 3, "pistes": [{"cle": "source", "volume": 1}],
            "reglages": {"hauteur": 2, "vitesse": 2, "maximum": True}})
        (self.tmp / "export.wav").write_bytes(api(r["url"], brut=True))
        x = sf.read(self.tmp / "export.wav")[0]
        self.assertAlmostEqual(len(x) / SR, 1, delta=0.1)
        self.assertAlmostEqual(np.abs(x).max(), 0.966, places=2)

    def test_un_autre_site_ne_peut_rien_lancer(self):
        for chemin, corps, entetes in (("/api/projets?nom=x&moteur=audio", b"x", {}), ("/api/projets", None, {"Host": "exemple.fr"})):
            with self.assertRaises(urllib.error.HTTPError) as e:
                api(chemin, corps, entetes)
            self.assertEqual(e.exception.code, 403)
            e.exception.close()


if __name__ == "__main__":
    unittest.main()
