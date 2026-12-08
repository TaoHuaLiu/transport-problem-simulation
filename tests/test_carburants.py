"""Tests du prix des carburants (règle R-PRIX-01) : API, fichier, coût de l'énergie.

Aucun accès réseau : l'API est simulée. Lancement, depuis ``1 - DEV/`` :
``python3 -m unittest tests.test_carburants``.
"""

import datetime
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import carburants  # noqa: E402
import hypotheses  # noqa: E402
import journalisation  # noqa: E402
import planification  # noqa: E402
from test_decision import camion_test, referentiel_test  # noqa: E402

#: Enregistrement de l'API au format réel (station de référence, 8 décembre 2026), SP95 absent.
ENREGISTREMENT = {"id": 91170007, "gazole_prix": 2.049, "sp95_prix": None, "e10_prix": 1.919, "sp98_prix": 2.099,
                  "gplc_prix": 1.369, "e85_prix": 0.839}


class TestApi(unittest.TestCase):
    """Lecture de l'API et correspondance fiche camion ↔ API."""

    def test_correspondance(self) -> None:
        """Diesel ↔ gazole, Essence ↔ SP95 sinon SP98, GPL ↔ GPLc ; pas d'électricité."""
        self.assertEqual(carburants.extraire_prix(ENREGISTREMENT), {"Diesel": 2.049, "Essence": 2.099, "GPL": 1.369})

    def test_prix_aberrant_ignore(self) -> None:
        """Un prix nul, négatif, énorme ou non numérique est ignoré ; le champ suivant est essayé."""
        prix = carburants.extraire_prix({"gazole_prix": 0, "sp95_prix": "1.9", "sp98_prix": 55.0, "e10_prix": 1.8,
                                         "gplc_prix": True})
        self.assertEqual(prix, {"Essence": 1.8})

    def test_station_de_secours(self) -> None:
        """La station de référence ne répond pas : la station de secours est utilisée."""
        reponses = {"91170007": OSError("délai dépassé"), "78550005": {"Diesel": 2.0}}

        def interroger(station: str, delai_s: float = 15.0) -> dict:
            """API simulée.

            :param station: Station demandée.
            :param delai_s: Délai (ignoré).
            :return: Prix de la station.
            """
            if isinstance(reponses[station], Exception):
                raise reponses[station]
            return reponses[station]

        with mock.patch.object(carburants, "interroger_api", interroger):
            self.assertEqual(carburants.lire_api(), ({"Diesel": 2.0}, "78550005"))

    def test_api_injoignable_fichier_garde(self) -> None:
        """Aucune station ne répond : l'ancien fichier reste tel quel."""
        with tempfile.TemporaryDirectory() as dossier:
            chemin = os.path.join(dossier, "prix.json")
            carburants.ecrire_prix({"Diesel": 1.5}, "1", chemin, datetime.datetime(2026, 12, 8, 10, 0))
            with mock.patch.object(carburants, "interroger_api", side_effect=OSError("réseau")):
                self.assertFalse(carburants.mettre_a_jour(chemin))
            self.assertEqual(carburants.charger_prix(chemin)["prix"]["Diesel"], 1.5)


class TestFichier(unittest.TestCase):
    """Fichier des prix lu par le moteur : jamais d'erreur, valeurs par défaut pour ce qui manque."""

    def setUp(self) -> None:
        """Dossier temporaire."""
        self.dossier = tempfile.TemporaryDirectory()
        self.chemin = os.path.join(self.dossier.name, "prix_carburants.json")

    def tearDown(self) -> None:
        """Supprime le dossier temporaire."""
        self.dossier.cleanup()

    def test_fichier_absent(self) -> None:
        """Pas de fichier : valeurs de hypotheses.PRIX_ENERGIE, raison dans la source."""
        prix = carburants.charger_prix(self.chemin)
        self.assertEqual(prix["prix"], hypotheses.PRIX_ENERGIE)
        self.assertIn("absent", prix["source"])
        self.assertEqual(prix["depuis_fichier"], [])

    def test_fichier_illisible(self) -> None:
        """Fichier tronqué : valeurs par défaut, pas d'exception."""
        with open(self.chemin, "w", encoding="utf-8") as fichier:
            fichier.write('{"prix": {"Diesel": 2.')
        prix = carburants.charger_prix(self.chemin)
        self.assertEqual(prix["prix"], hypotheses.PRIX_ENERGIE)
        self.assertIn("illisible", prix["source"])

    def test_ecrit_puis_relu(self) -> None:
        """Les prix écrits sont relus ; l'électricité garde la valeur par défaut ; une valeur aberrante est ignorée."""
        carburants.ecrire_prix({"Diesel": 2.049, "Essence": 2.099, "GPL": -1}, "91170007", self.chemin,
                               datetime.datetime(2026, 12, 8, 10, 0))
        prix = carburants.charger_prix(self.chemin)
        self.assertEqual(prix["prix"]["Diesel"], 2.049)
        self.assertEqual(prix["prix"]["GPL"], hypotheses.PRIX_ENERGIE["GPL"])
        self.assertEqual(prix["prix"]["Electrique"], hypotheses.PRIX_ENERGIE["Electrique"])
        self.assertEqual(sorted(prix["depuis_fichier"]), ["Diesel", "Essence"])
        self.assertIn("91170007", prix["source"])


class TestCoutEnergie(unittest.TestCase):
    """Le coût de l'énergie suit le prix donné (R-PRIX-01, R-OPT-01)."""

    def test_proportionnel_au_prix(self) -> None:
        """Gazole deux fois plus cher → énergie deux fois plus chère ; sans prix, valeurs par défaut."""
        ref, camion = referentiel_test(), camion_test("F1")
        base = planification.cout_energie(ref, camion, 3.0)
        double = planification.cout_energie(ref, camion, 3.0, {"Diesel": 2 * hypotheses.PRIX_ENERGIE["Diesel"]})
        self.assertGreater(base, 0)
        self.assertAlmostEqual(double, 2 * base)

    def test_energie_absente_du_fichier(self) -> None:
        """Un prix absent du dictionnaire donné retombe sur la valeur par défaut de cette énergie."""
        ref, camion = referentiel_test(), camion_test("F1")
        self.assertAlmostEqual(planification.cout_energie(ref, camion, 3.0, {"GPL": 9.0}),
                               planification.cout_energie(ref, camion, 3.0))


if __name__ == "__main__":
    journalisation.configurer("tests", False)
    unittest.main()
