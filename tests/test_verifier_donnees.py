"""Tests du contrôle du contenu des tables (:mod:`verifier_donnees`).

Un jeu de lignes cohérent (un camion, un trajet, une commande partie, une
refusée) ne donne aucun constat ; chaque test y introduit une seule faute
et vérifie qu'elle est signalée avec la bonne règle.

Lancement, depuis ``1 - DEV/`` : ``python3 -m unittest discover -s tests``.
"""

import copy
import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import verifier_donnees as vd  # noqa: E402
from test_decision import referentiel_test  # noqa: E402

T0 = datetime.datetime(2026, 11, 24, 14, 0, 0)
TRAJET = "T261124140000-1"


def donnees_coherentes() -> dict:
    """Lignes cohérentes des cinq tables : D1 partie dans le trajet de F1, D2 refusée pour SPEC.

    :return: Données au format de :func:`verifier_donnees.lire_tables`.
    """
    h_dep, h_dep_r = T0 + datetime.timedelta(minutes=10), T0 + datetime.timedelta(minutes=5)
    return {
        "camions": {"F1": {"IMMAT_CAMI": "F1", "REFERENCE": "150000", "REMORQUE_REFRIGEREE": True, "PTAC": "19t",
                           "SPEC_ENR": "Diesel", "SPEC_COL": "Blanc", "DISPO": False}},
        "trajets": {TRAJET: {"ID_TRAJET": TRAJET, "IMMAT_CAMI": "F1", "TAUX_REMPL": 20.0, "STATUT": "EN_LIVRAISON"}},
        "archives": {
            "D1": {"ID_COMMANDE": "D1", "TYPE_MV": "Export", "LOC_DEP": 1, "LOC_ARR": 13, "TYPE_DEP": "USINE",
                   "TYPE_ARR": "GMS", "TYPE_MAT": "PF Frais", "QTE_PAL": 4, "TYPE_PAL": "EPAL", "H_DEP": h_dep,
                   "H_DEP_R": h_dep_r, "SPEC_ENR": None, "SPEC_PTAC": True, "SPEC_COL": None, "COUT_PREST": 300.0,
                   "STATUT": "PARTIE", "JUSTI_REFUS": None, "ID_TRAJET": TRAJET},
            "D2": {"ID_COMMANDE": "D2", "TYPE_MV": "Export", "LOC_DEP": 1, "LOC_ARR": 13, "TYPE_DEP": "USINE",
                   "TYPE_ARR": "GMS", "TYPE_MAT": "PF", "QTE_PAL": 2, "TYPE_PAL": "EPAL", "H_DEP": h_dep,
                   "H_DEP_R": None, "SPEC_ENR": None, "SPEC_PTAC": None, "SPEC_COL": None, "COUT_PREST": None,
                   "STATUT": "REFUSEE", "JUSTI_REFUS": "REF-SPEC : aucun camion ne respecte la SPEC", "ID_TRAJET": None}},
        "commandes": {
            "D1": {"ID_COMMANDE": "D1", "TYPE_MVT": "Export", "LOC_DEP": "Amsterdam", "LOC_ARR": "Paris",
                   "TYPE_DEP": "USINE", "TYPE_ARR": "GMS", "TYPE_MAT": "PF Frais", "QTE_MAT": 4, "TYPE_PAL": "EPAL",
                   "H_DEP": h_dep, "SPEC": {"PTAC": "19t"}, "ID_ENTRE": "N1", "H_DEP_R": h_dep_r,
                   "STATUT": "ACCEPTEE", "JUSTIF_REFUS": None},
            "D2": {"ID_COMMANDE": "D2", "TYPE_MVT": "Export", "LOC_DEP": "Amsterdam", "LOC_ARR": "Paris",
                   "TYPE_DEP": "USINE", "TYPE_ARR": "GMS", "TYPE_MAT": "PF", "QTE_MAT": 2, "TYPE_PAL": "EPAL",
                   "H_DEP": h_dep, "SPEC": {"COL": "Rouge"}, "ID_ENTRE": "N2", "H_DEP_R": None,
                   "STATUT": "REFUSEE", "JUSTIF_REFUS": 2}},
        "trajets_controle": [{"IMMAT_CAMI": "F1", "ID_COMMANDE": "D1", "TYPE_CAMI": "FRAIS", "CAPA_CAMI": "19t",
                              "COUT_PRESTA": 300.0, "SPEC_PTAC": True, "SPEC_ENER": None, "SPEC_COL": None,
                              "TAUX_REMPLI": 20.0}],
        "north_autres": {},
    }


class TestVerifierDonnees(unittest.TestCase):
    """Une faute par test, sur le jeu cohérent."""

    def setUp(self) -> None:
        """Prépare le référentiel et le jeu cohérent."""
        self.ref = referentiel_test()
        self.d = donnees_coherentes()
        self.maintenant = T0 + datetime.timedelta(minutes=6)

    def regles(self, niveau: str = vd.ERREUR) -> set:
        """Lance les contrôles et renvoie les règles des constats du niveau donné.

        :param niveau: :data:`verifier_donnees.ERREUR` ou :data:`verifier_donnees.ALERTE`.
        :return: Ensemble de couples ``(table, règle)``.
        """
        return {(c["table"], c["regle"]) for c in vd.verifier(self.d, self.ref, self.maintenant) if c["niveau"] == niveau}

    def test_jeu_coherent_sans_constat(self) -> None:
        """Des lignes cohérentes ne donnent aucun constat."""
        self.assertEqual(vd.verifier(self.d, self.ref, self.maintenant), [])

    def test_depart_apres_echeance(self) -> None:
        """R-DEL-01 : un départ réel après H_DEP est une erreur."""
        self.d["archives"]["D1"]["H_DEP_R"] = T0 + datetime.timedelta(minutes=12)
        self.assertIn(("LOG_NORTH_ARCHIVAGE_COMMANDE", "R-DEL-01"), self.regles())

    def test_surcharge(self) -> None:
        """R-CAP-01 : plus de palettes que la surface au sol du camion."""
        self.d["archives"]["D1"]["QTE_PAL"] = 30
        self.assertIn(("LOG_NORTH_TRAJET", "R-CAP-01"), self.regles())

    def test_taux_superieur_au_chargement(self) -> None:
        """R-KPI-TR : un taux plus haut que ce que permettent les commandes à bord."""
        self.d["trajets"][TRAJET]["TAUX_REMPL"] = 80.0
        self.assertIn(("LOG_NORTH_TRAJET", "R-KPI-TR"), self.regles())

    def test_sec_dans_un_frigo(self) -> None:
        """R-FRA-02 : marchandise sèche dans un camion frigorifique."""
        self.d["archives"]["D1"]["TYPE_MAT"] = "PF"
        self.assertIn(("LOG_NORTH_TRAJET", "R-FRA-02"), self.regles())

    def test_hors_perimetre(self) -> None:
        """R-PER-01 : une commande partant de Brest n'est pas à nous."""
        self.d["archives"]["D2"]["LOC_DEP"] = 4
        self.assertIn(("LOG_NORTH_ARCHIVAGE_COMMANDE", "R-PER-01"), self.regles())

    def test_code_refus_incoherent(self) -> None:
        """D-JUSTIF : REF-SPEC doit donner le code 2."""
        self.d["commandes"]["D2"]["JUSTIF_REFUS"] = 4
        self.assertIn(("TRACABILITE_COMMANDE", "D-JUSTIF"), self.regles())

    def test_statut_different_entre_tables(self) -> None:
        """Une commande partie chez nous doit être ACCEPTEE chez le Contrôle."""
        self.d["commandes"]["D1"]["STATUT"] = "REFUSEE"
        self.d["commandes"]["D1"]["JUSTIF_REFUS"] = 4
        self.assertIn(("TRACABILITE_COMMANDE", "coherence"), self.regles())

    def test_commande_partie_sans_trajet_controle(self) -> None:
        """R-CTL-01 : une commande partie a une ligne TRACABILITE_TRAJET."""
        self.d["trajets_controle"] = []
        self.assertIn(("TRACABILITE_TRAJET", "R-CTL-01"), self.regles())

    def test_ligne_trajet_en_double(self) -> None:
        """R-CTL-01 : TRACABILITE_TRAJET n'a pas de clé, un doublon doit être vu."""
        self.d["trajets_controle"].append(copy.deepcopy(self.d["trajets_controle"][0]))
        self.assertIn(("TRACABILITE_TRAJET", "R-CTL-01"), self.regles())

    def test_id_entre_en_double(self) -> None:
        """R-CTL-01 : deux commandes ne partagent pas un ID_ENTRE."""
        self.d["commandes"]["D2"]["ID_ENTRE"] = "N1"
        self.assertIn(("TRACABILITE_COMMANDE", "R-CTL-01"), self.regles())

    def test_capacite_differente_du_camion(self) -> None:
        """CAPA_CAMI suit le PTAC du camion."""
        self.d["trajets_controle"][0]["CAPA_CAMI"] = "44t"
        self.assertIn(("TRACABILITE_TRAJET", "coherence"), self.regles())

    def test_spec_non_demandee_renseignee(self) -> None:
        """R-SPEC-02 : SPEC_COL renseignée alors que COL n'est pas demandée."""
        self.d["trajets_controle"][0]["SPEC_COL"] = True
        self.assertIn(("TRACABILITE_TRAJET", "R-SPEC-02"), self.regles())

    def test_camion_hors_nord(self) -> None:
        """R-FLO-01 : une référence hors des plages NORTH de ASSIGNED_TRUCKS."""
        self.d["camions"]["F1"]["REFERENCE"] = "900000"
        self.assertIn(("LOG_NORTH_CAMION", "R-FLO-01"), self.regles())

    def test_camion_sur_deux_trajets_en_route(self) -> None:
        """R-ROB-07 : une immatriculation sur deux trajets en route à la fois."""
        self.d["trajets"]["T2"] = dict(self.d["trajets"][TRAJET], ID_TRAJET="T2", STATUT="ATTENTE_PORT")
        self.assertIn(("LOG_NORTH_CAMION", "R-ROB-07"), self.regles())

    def test_chargement_en_cours_accepte_puis_signale(self) -> None:
        """Export parti encore au chargement : rien tout de suite, une alerte si l'état dure."""
        self.d["trajets"][TRAJET]["STATUT"] = "EN_CONSTITUTION"
        self.assertEqual(self.regles(), set())
        self.maintenant = T0 + datetime.timedelta(minutes=5 + vd.FIGE_MIN + 1)
        self.assertIn(("LOG_NORTH_TRAJET", "coherence"), self.regles(vd.ALERTE))

    def test_acceptee_apres_echeance_signalee(self) -> None:
        """Une commande encore acceptée bien après H_DEP : alerte (moteur arrêté ou synchro en retard)."""
        self.d["archives"]["D1"].update(STATUT="ACCEPTEE", H_DEP_R=None, COUT_PREST=None)
        self.d["trajets"][TRAJET]["STATUT"] = "EN_CONSTITUTION"
        self.d["commandes"]["D1"]["H_DEP_R"] = None
        self.d["trajets_controle"] = []
        self.maintenant = T0 + datetime.timedelta(minutes=20)
        self.assertEqual(self.regles(), set())
        self.assertIn(("LOG_NORTH_ARCHIVAGE_COMMANDE", "R-DEL-01"), self.regles(vd.ALERTE))

    def test_comparaison_au_flux_erp(self) -> None:
        """R-CTL-01 : une quantité différente de celle reçue de l'ERP ; une demande NORTH jamais écrite."""
        recue = T0 - datetime.timedelta(minutes=3)
        demandes = {"D1": {"TYPE_MVT": "Export", "LOC_DEP": "Amsterdam", "LOC_ARR": "Paris", "TYPE_DEP": "USINE",
                           "TYPE_ARR": "GMS", "TYPE_MAT": "PF Frais", "QTE_PAL": "5", "TYPE_PAL": "EPAL",
                           "H_DEP": "24/11/26 14:10:00", "SPEC": "PTAC=19t", vd.CLE_RECEPTION: recue},
                    "D2": {"TYPE_MVT": "Export", "LOC_DEP": "Amsterdam", "LOC_ARR": "Paris", "TYPE_DEP": "USINE",
                           "TYPE_ARR": "GMS", "TYPE_MAT": "PF", "QTE_PAL": "2", "TYPE_PAL": "EPAL",
                           "H_DEP": "24/11/26 14:10:00", "SPEC": "COL=Rouge", vd.CLE_RECEPTION: recue}}
        demandes["D3"] = dict(demandes["D2"])
        constats = vd.verifier(self.d, self.ref, self.maintenant, demandes)
        messages = {(c["cle"], c["niveau"]) for c in constats}
        self.assertEqual(messages, {("D1", vd.ERREUR), ("D3", vd.ALERTE)})

    def test_instantane_aller_retour(self) -> None:
        """Un instantané JSON relu donne les mêmes constats (aucun ici)."""
        with tempfile.TemporaryDirectory() as dossier:
            chemin = os.path.join(dossier, "instantane.json")
            vd.sauver_instantane(self.d, chemin)
            relu = vd.charger_instantane(chemin)
        self.assertEqual(relu["archives"]["D1"]["H_DEP_R"], self.d["archives"]["D1"]["H_DEP_R"])
        self.assertEqual(vd.verifier(relu, self.ref, self.maintenant), [])


if __name__ == "__main__":
    unittest.main()
