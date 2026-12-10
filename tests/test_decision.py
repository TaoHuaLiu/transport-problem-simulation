"""Tests des tables de décision D-ACC et D-DEPART : un test par ligne de table.

Le référentiel est fictif et réduit (Amsterdam usine, Anvers port, Paris GMS,
Brest usine hors NORTH) pour que chaque cas soit calculable à la main.
Durées en heures projet ; 1 heure projet = 1 minute réelle.

Lancement, depuis ``1 - DEV/`` : ``python3 -m unittest tests.test_decision``.
"""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import decision  # noqa: E402
import hypotheses  # noqa: E402
import planification  # noqa: E402
import referentiels  # noqa: E402
import regles  # noqa: E402
import tracabilite  # noqa: E402

#: Heure réelle de référence des tests.
T0 = datetime.datetime(2026, 10, 19, 15, 0, 0)

#: Taux horaires fictifs : seul le classement des plans compte ici.
COUTS = {"taux_conducteur_h": 1.0, "taux_vehicule_h": 1.0, "seuil_rentabilite": 0.6, "source": "test"}


def referentiel_test() -> dict:
    """Construit le référentiel fictif des tests.

    :return: Référentiel au format de :mod:`referentiels`.
    """
    ref = {"lieux": {1: {"NAME": "Amsterdam", "COUNTRY": "Pays-Bas"}, 2: {"NAME": "Anvers", "COUNTRY": "Belgique"},
                     4: {"NAME": "Brest", "COUNTRY": "France"}, 13: {"NAME": "Paris", "COUNTRY": "France"},
                     6: {"NAME": "Dusseldorf", "COUNTRY": "Allemagne"}, 10: {"NAME": "Manchester", "COUNTRY": "Angleterre"}},
           "affectations": [(1, 100000, 199999)],
           "capacite": {"19t": {"EPAL": 20, "EPAL (half)": 37, "ISO": 15}},
           "consommation": {"19t": {"DIESEL (L)": 25.2, "GASOLINE (L)": 30.2, "LPG (kg)": 24.6, "ELECTRIC (kWh)": 130.2}},
           "trajets": {(1, 1): 1.1, (1, 2): 3.0, (1, 13): 6.0, (2, 2): 1.0, (2, 13): 4.0, (13, 13): 1.0,
                       (1, 4): 10.0, (4, 13): 8.0, (2, 4): 9.0, (4, 4): 1.0},
           "ports": {2: [30.0, 30.0, 30.0]}, "source": "test"}
    referentiels.construire_index(ref)
    return ref


def camion_test(immat: str, frigo: bool = True, couleur: str = "Blanc", position: int = 1) -> dict:
    """Construit un camion de 19 t diesel rattaché à Amsterdam.

    :param immat: Immatriculation.
    :param frigo: Remorque réfrigérée.
    :param couleur: Couleur.
    :param position: Lieu où le camion est libre.
    :return: Camion au format de :mod:`flotte`.
    """
    return {"IMMAT": immat, "REFERENCE": 150000, "PTAC": "19t", "ENERGIE": "Diesel", "COULEUR": couleur, "frigo": frigo,
            "usine": 1, "position": position, "libre_a": T0, "conduite_jour": 0.0, "tournee": None}


def demande_test(ref: dict, id_demande: str = "D1", loc_dep: str = "Amsterdam", loc_arr: str = "Paris",
                 type_mat: str = "PF Frais", qte: int = 4, h_dep_h: float = 10.0, spec: str = "",
                 type_mvt: str = "Export", type_dep: str = "USINE", type_arr: str = "GMS") -> dict:
    """Construit une demande préparée, reçue à :data:`T0`.

    :param ref: Référentiel.
    :param id_demande: Identifiant.
    :param loc_dep: Ville de départ.
    :param loc_arr: Ville d'arrivée.
    :param type_mat: Type de marchandise.
    :param qte: Nombre de palettes EPAL.
    :param h_dep_h: ``H_DEP`` en heures projet après :data:`T0`.
    :param spec: Champ ``SPEC``.
    :param type_mvt: ``Export`` ou ``Import``.
    :param type_dep: Type du lieu de départ.
    :param type_arr: Type du lieu d'arrivée.
    :return: Demande préparée par :func:`regles.preparer_demande`.
    """
    h_dep = T0 + datetime.timedelta(minutes=h_dep_h)
    champs = {"TYPE_MVT": type_mvt, "LOC_DEP": loc_dep, "LOC_ARR": loc_arr, "TYPE_DEP": type_dep, "TYPE_ARR": type_arr,
              "TYPE_MAT": type_mat, "QTE_PAL": qte, "TYPE_PAL": "EPAL", "H_DEP": h_dep.strftime("%d/%m/%y %H:%M:%S"), "SPEC": spec}
    return regles.preparer_demande(id_demande, champs, T0, ref)


class TestDACC(unittest.TestCase):
    """Table D-ACC : une méthode par ligne (première ligne qui correspond)."""

    def setUp(self) -> None:
        """Prépare un référentiel, une flotte d'un frigo et un journal temporaire."""
        self.ref = referentiel_test()
        self.etat = {"flotte": {"F1": camion_test("F1")}, "tournees": {}, "demandes": {}, "compteur": 0}
        self.parametres = {"couts": COUTS, "seuil": 0.6, "marge_h": 1.0}
        self.journal = tracabilite.ouvrir_journal(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_build", "tests"), T0, "_test")

    def decider(self, demande: dict) -> str:
        """Applique D-ACC à une demande, à l'heure :data:`T0`.

        :param demande: Demande préparée.
        :return: ``"ignorer"``, ``"refuser"`` ou ``"accepter"``.
        """
        return decision.traiter_demande(demande, self.etat, self.ref, T0, self.parametres, self.journal)

    def test_ligne_1_hors_perimetre(self) -> None:
        """D-ACC ligne 1 (R-PER-01) : un export de Brest n'est pas à NORTH."""
        demande = demande_test(self.ref, loc_dep="Brest")
        self.assertEqual(self.decider(demande), "ignorer")
        self.assertEqual(demande["etat"], "IGNOREE")

    def test_ligne_2_donnees_invalides(self) -> None:
        """D-ACC ligne 2 (R-VAL-01) : ville d'arrivée inconnue → REF-DONNEES."""
        demande = demande_test(self.ref, loc_arr="Atlantis")
        self.assertEqual(self.decider(demande), "refuser")
        self.assertEqual(demande["motif"], "REF-DONNEES")

    def test_ligne_2b_echeance_depassee(self) -> None:
        """D-ACC ligne 2b (R-VAL-02) : données valides, H_DEP déjà passée à la lecture → REF-EXPIREE, pas REF-DONNEES."""
        demande = demande_test(self.ref, h_dep_h=-1.0)
        self.assertEqual(self.decider(demande), "refuser")
        self.assertEqual(demande["motif"], "REF-EXPIREE")

    def test_ligne_2_prime_sur_2b(self) -> None:
        """D-ACC lignes 2 puis 2b : données invalides et H_DEP passée → REF-DONNEES (première ligne qui correspond)."""
        demande = demande_test(self.ref, loc_arr="Atlantis", h_dep_h=-1.0)
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-DONNEES")

    def test_ligne_3_spec_impossible(self) -> None:
        """D-ACC ligne 3 (R-SPEC-01), SPEC bloquante : aucune couleur Violet dans la flotte → REF-SPEC."""
        ancien, hypotheses.SPEC_BLOQUANTE = hypotheses.SPEC_BLOQUANTE, True
        try:
            demande = demande_test(self.ref, spec="COL=Violet")
            self.decider(demande)
            self.assertEqual(demande["motif"], "REF-SPEC")
        finally:
            hypotheses.SPEC_BLOQUANTE = ancien

    def test_import_lointain_depart_usine(self) -> None:
        """R-DEL-01 (import) : port à 10 h, H_DEP dans 5 h → accepté, car le camion quitte l'usine à vide avant H_DEP."""
        demande = demande_test(self.ref, loc_dep="Brest", loc_arr="Amsterdam", type_mat="MP Frais", h_dep_h=5.0,
                               type_mvt="Import", type_dep="PORT", type_arr="USINE")
        self.assertEqual(self.decider(demande), "accepter")
        suivi = self.etat["tournees"][demande["tournee"]]["plan"]["suivi"][demande["id"]]
        self.assertEqual(suivi["depart_controle"], T0)
        self.assertGreater(suivi["depart"], demande["h_dep"])

    def test_import_camion_libre_trop_tard(self) -> None:
        """R-DEL-01 (import) : le seul frigo n'est libre qu'après H_DEP → REF-DELAI."""
        self.etat["flotte"]["F1"]["libre_a"] = T0 + datetime.timedelta(minutes=6)
        demande = demande_test(self.ref, loc_dep="Brest", loc_arr="Amsterdam", type_mat="MP Frais", h_dep_h=5.0,
                               type_mvt="Import", type_dep="PORT", type_arr="USINE")
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-DELAI")

    def test_export_controle_au_chargement(self) -> None:
        """R-DEL-01 (export) : l'instant comparé à H_DEP reste le départ chargé de LOC_DEP."""
        demande = demande_test(self.ref)
        self.decider(demande)
        suivi = self.etat["tournees"][demande["tournee"]]["plan"]["suivi"][demande["id"]]
        self.assertEqual(suivi["depart_controle"], suivi["depart"])

    def test_export_apres_import_part_avec_le_camion(self) -> None:
        """R-DEL-01 (export) : un export chargé à l'usine où le camion livre aussi un import part
        quand le camion quitte l'usine, donc après la livraison de l'import (cas des runs VM du 2026-12-08)."""
        importation = demande_test(self.ref, "I1", loc_dep="Anvers", loc_arr="Amsterdam", type_mat="MP Frais",
                                   h_dep_h=30.0, type_mvt="Import", type_dep="PORT", type_arr="USINE")
        export = demande_test(self.ref, "E1", loc_dep="Amsterdam", loc_arr="Paris", h_dep_h=40.0)
        plan = planification.evaluer_plan(self.ref, camion_test("F1"), [importation, export], T0, T0, COUTS)
        self.assertTrue(plan["ok"], plan["motif"])
        sortie = [tr for tr in plan["troncons"] if tr["de"] == 1 and tr["a"] == 13][0]
        suivi = plan["suivi"]["E1"]
        self.assertEqual(suivi["depart_controle"], sortie["debut"])
        self.assertEqual(suivi["depart"], sortie["debut"])
        self.assertGreaterEqual(suivi["depart"], plan["suivi"]["I1"]["arrivee"])
        self.assertAlmostEqual(plan["marge_h"], planification.vers_heures(export["h_dep"] - sortie["debut"]))

    def test_spec_non_tenue_acceptee(self) -> None:
        """R-SPEC-02, SPEC non bloquante : aucune couleur Violet → la demande est acceptée quand même."""
        ancien, hypotheses.SPEC_BLOQUANTE = hypotheses.SPEC_BLOQUANTE, False
        try:
            self.assertEqual(self.decider(demande_test(self.ref, spec="COL=Violet")), "accepter")
        finally:
            hypotheses.SPEC_BLOQUANTE = ancien

    def test_ligne_3a_ptac_depasse_partout(self) -> None:
        """D-ACC ligne 3a (R-SPEC-03) : SPEC PTAC=12t, flotte de 19 t seulement → REF-SPEC, même SPEC souple."""
        demande = demande_test(self.ref, spec="PTAC=12t")
        self.assertEqual(self.decider(demande), "refuser")
        self.assertEqual(demande["motif"], "REF-SPEC")

    def test_ptac_plus_lourd_jamais_choisi(self) -> None:
        """R-SPEC-03 : un 26 t libre n'est pas pris pour PTAC=19t ; un 12 t (plus léger) reste possible, gamme abaissée."""
        self.etat["flotte"]["L26"] = dict(camion_test("L26"), PTAC="26t")
        demande = demande_test(self.ref, spec="PTAC=19t")
        self.decider(demande)
        self.assertEqual(self.etat["tournees"][demande["tournee"]]["camion"], "F1")
        self.etat["flotte"] = {"L26": dict(camion_test("L26"), PTAC="26t")}
        demande = demande_test(self.ref, id_demande="D2", spec="PTAC=19t")
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-SPEC")

    def test_ptac_depasse_pas_dans_la_tournee(self) -> None:
        """R-SPEC-03 : une demande PTAC=12t ne rejoint pas la tournée ouverte d'un 19 t."""
        premiere = demande_test(self.ref)
        self.decider(premiere)
        tournee = self.etat["tournees"][premiere["tournee"]]
        self.assertFalse(decision.compatible(tournee, demande_test(self.ref, id_demande="D2", spec="PTAC=12t"), self.etat, self.ref))
        self.assertTrue(decision.compatible(tournee, demande_test(self.ref, id_demande="D3", spec="PTAC=19t"), self.etat, self.ref))

    def test_spec_tenue_preferee(self) -> None:
        """R-SPEC-02 : entre deux camions libres, celui qui respecte la SPEC est choisi."""
        self.etat["flotte"]["R2"] = camion_test("R2", couleur="Rouge")
        demande = demande_test(self.ref, spec="COL=Rouge")
        self.decider(demande)
        self.assertEqual(self.etat["tournees"][demande["tournee"]]["camion"], "R2")

    def test_ligne_4_pas_de_frigo(self) -> None:
        """D-ACC ligne 4 (R-FRA-01) : produit frais, flotte sans frigo → REF-FRIGO."""
        self.etat["flotte"] = {"S1": camion_test("S1", frigo=False)}
        demande = demande_test(self.ref)
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-FRIGO")

    def test_ligne_4_sec_sans_camion_sec(self) -> None:
        """R-FRA-02 : produit sec, flotte d'un seul frigo libre → REF-CAMION (pas de sec en frigo)."""
        demande = demande_test(self.ref, type_mat="PF")
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-CAMION")

    def test_ligne_5_aucun_camion_libre(self) -> None:
        """D-ACC ligne 5 (R-FLO-01) : le seul camion est réservé par une tournée de frais → REF-CAMION."""
        self.assertEqual(self.decider(demande_test(self.ref, id_demande="D0")), "accepter")
        demande = demande_test(self.ref, id_demande="D1", type_mat="PF")
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-CAMION")

    def test_ligne_6_delai(self) -> None:
        """D-ACC ligne 6 (R-DEL-01) : H_DEP dans 1 h projet, chargement de 1 h 47 → REF-DELAI."""
        demande = demande_test(self.ref, h_dep_h=1.0)
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-DELAI")

    def test_ligne_7_conducteur(self) -> None:
        """D-ACC ligne 7 (R-CON-01) : 6 h de route vers l'usine ; la pause de 45 min fait manquer H_DEP → REF-CONDUCTEUR.

        Sans pause : 6 + 1 h 47 = 7,78 h ; avec pause : 8,53 h ; H_DEP à 8 h.
        """
        self.etat["flotte"] = {"F1": camion_test("F1", position=13)}
        demande = demande_test(self.ref, h_dep_h=8.0)
        self.decider(demande)
        self.assertEqual(demande["motif"], "REF-CONDUCTEUR")

    def test_ligne_8_insertion(self) -> None:
        """D-ACC ligne 8 (R-OPT-03) : une seconde demande compatible rejoint la tournée ouverte."""
        self.etat["flotte"]["F2"] = camion_test("F2")
        self.assertEqual(self.decider(demande_test(self.ref, id_demande="D1")), "accepter")
        self.assertEqual(self.decider(demande_test(self.ref, id_demande="D2")), "accepter")
        self.assertEqual(len(self.etat["tournees"]), 1)
        self.assertEqual(self.etat["tournees"]["T00001"]["demandes"], ["D1", "D2"])

    def test_ligne_9_nouvelle_tournee(self) -> None:
        """D-ACC ligne 9 : sans tournée ouverte, la demande ouvre une tournée avec le camion libre."""
        demande = demande_test(self.ref)
        self.assertEqual(self.decider(demande), "accepter")
        self.assertEqual(demande["tournee"], "T00001")
        self.assertEqual(self.etat["flotte"]["F1"]["tournee"], "T00001")


class TestDDEPART(unittest.TestCase):
    """Table D-DEPART : une méthode par ligne."""

    def setUp(self) -> None:
        """Ouvre une tournée d'une demande avec le camion F1."""
        self.ref = referentiel_test()
        self.etat = {"flotte": {"F1": camion_test("F1")}, "tournees": {}, "demandes": {}, "compteur": 0}
        self.parametres = {"couts": COUTS, "seuil": 0.6, "marge_h": 1.0}
        self.journal = tracabilite.ouvrir_journal(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_build", "tests"), T0, "_test")

    def ouvrir(self, qte: int, h_dep_h: float) -> dict:
        """Accepte une demande et renvoie la tournée ouverte.

        :param qte: Palettes EPAL (capacité du 19 t : 20).
        :param h_dep_h: ``H_DEP`` en heures projet après :data:`T0`.
        :return: Tournée ouverte.
        """
        decision.traiter_demande(demande_test(self.ref, qte=qte, h_dep_h=h_dep_h), self.etat, self.ref, T0, self.parametres, self.journal)
        return self.etat["tournees"]["T00001"]

    def test_ligne_1_seuil_atteint(self) -> None:
        """D-DEPART ligne 1 (R-RENT-01) : 14 EPAL sur 20 = 70 % ≥ 60 % → partir."""
        tournee = self.ouvrir(qte=14, h_dep_h=12.0)
        self.assertEqual(planification.decider_depart(tournee, self.etat, self.ref, T0, self.parametres), "partir")

    def test_ligne_2_attendre(self) -> None:
        """D-DEPART ligne 2 : 4 EPAL = 20 %, départ au plus tard dans plus de W → attendre."""
        tournee = self.ouvrir(qte=4, h_dep_h=12.0)
        self.assertEqual(planification.decider_depart(tournee, self.etat, self.ref, T0, self.parametres), "attendre")

    def test_ligne_3_heure_limite(self) -> None:
        """D-DEPART ligne 3 : sous le seuil, marge inférieure à W → partir (ou refuser selon SOUS_SEUIL)."""
        tournee = self.ouvrir(qte=4, h_dep_h=2.5)
        self.assertEqual(planification.decider_depart(tournee, self.etat, self.ref, T0, self.parametres), "partir")
        ancien, hypotheses.SOUS_SEUIL = hypotheses.SOUS_SEUIL, "refuser"
        try:
            self.assertEqual(planification.decider_depart(tournee, self.etat, self.ref, T0, self.parametres), "refuser")
        finally:
            hypotheses.SOUS_SEUIL = ancien

    def test_depart_ecrit_les_troncons(self) -> None:
        """Après le départ (R-DEL-01), la demande est partie avant H_DEP ; sans retour à l'usine (C10), le dernier tronçon est la livraison."""
        tournee = self.ouvrir(qte=14, h_dep_h=12.0)
        planification.faire_partir(tournee, self.etat, self.ref, T0, COUTS, self.journal)
        demande = self.etat["demandes"]["D1"]
        self.assertEqual(demande["etat"], "PARTIE")
        self.assertLessEqual(demande["h_depart"], demande["h_dep"])
        self.assertGreater(tournee["plan"]["troncons"][-1]["remplissage"], 0.0)
        self.assertEqual(self.etat["flotte"][tournee["camion"]]["position"], tournee["plan"]["lieu_fin"])
        self.assertEqual(demande["gamme"], "haute")


def tournee_a_reparer(ref: dict, etat: dict) -> dict:
    """Ouvre à la main la tournée T00001 (camion F1) : D1 Amsterdam → Paris (4 EPAL), D2 Amsterdam → Anvers (8 EPAL).

    Avec le référentiel de test, le plan est réalisable (Anvers livré d'abord,
    D1 en gamme médiane). Les tests allongent ensuite Anvers → Paris pour
    que D1 sorte de la gamme basse, comme après un rafraîchissement de
    ``TRAVEL_TIME_MATRIX`` (run VM du 2026-11-20).

    :param ref: Référentiel de test.
    :param etat: État du moteur, modifié sur place.
    :return: La tournée.
    """
    d1 = demande_test(ref, "D1", qte=4, h_dep_h=12.0)
    d2 = demande_test(ref, "D2", loc_arr="Anvers", type_arr="PORT", qte=8, h_dep_h=12.0)
    tournee = {"id": "T00001", "camion": "F1", "nature": "frais", "demandes": ["D1", "D2"], "statut": "ouverte", "plan": {}}
    for demande in (d1, d2):
        demande.update({"etat": "ACCEPTEE", "tournee": "T00001"})
        etat["demandes"][demande["id"]] = demande
    etat["tournees"]["T00001"] = tournee
    etat["flotte"]["F1"]["tournee"] = "T00001"
    etat["compteur"] = 1
    return tournee


class TestReparation(unittest.TestCase):
    """Règle R-DEL-02 et D-DEPART ligne 0 : un plan devenu impossible hors délai ne perd que la demande en cause."""

    def setUp(self) -> None:
        """Tournée D1 + D2 sur F1 (60 % < θ = 90 %, elle attend) ; F2 libre à Amsterdam ; Anvers → Paris passe de 4 à 20 h projet."""
        self.ref = referentiel_test()
        self.etat = {"flotte": {"F1": camion_test("F1"), "F2": camion_test("F2")}, "tournees": {}, "demandes": {},
                     "compteur": 0}
        self.parametres = {"couts": COUTS, "seuil": 0.9, "marge_h": 1.0}
        self.journal = tracabilite.ouvrir_journal(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_build", "tests"), T0, "_test")
        self.tournee = tournee_a_reparer(self.ref, self.etat)
        self.assertEqual(planification.decider_depart(self.tournee, self.etat, self.ref, T0, self.parametres), "attendre")
        self.ref["trajets"][(2, 13)] = 20.0

    def test_ligne_0_plan_impossible_hors_delai(self) -> None:
        """D-DEPART ligne 0 : D1 hors gamme basse, aucune demande en retard → réparer (et non partir)."""
        self.assertEqual(planification.decider_depart(self.tournee, self.etat, self.ref, T0, self.parametres), "reparer")
        self.assertEqual(self.tournee["plan"]["motif"], "GAMME")

    def test_retrait_minimal(self) -> None:
        """R-DEL-02 : retirer D1 ou D2 suffit ; on garde le plus de chargement, donc D1 (4 EPAL) part, D2 (8 EPAL) reste."""
        retirees = planification.retirer_bloquantes(self.tournee, self.etat, self.ref, T0, COUTS)
        self.assertEqual(retirees, ["D1"])
        self.assertEqual(self.tournee["demandes"], ["D2"])
        self.assertTrue(self.tournee["plan"]["ok"])

    def test_demande_retiree_reaffectee(self) -> None:
        """R-DEL-02 : D1 retirée est replacée sur F2 (REAFFECTATION), D2 attend dans T00001, rien n'expire."""
        moteur_decider_tournee(self.tournee, self.etat, self.ref, self.parametres, self.journal)
        d1 = self.etat["demandes"]["D1"]
        self.assertEqual(d1["etat"], "ACCEPTEE")
        self.assertNotEqual(d1["tournee"], "T00001")
        self.assertEqual(self.etat["tournees"][d1["tournee"]]["camion"], "F2")
        self.assertEqual((self.tournee["statut"], self.tournee["demandes"]), ("ouverte", ["D2"]))
        self.assertEqual(self.etat["demandes"]["D2"]["etat"], "ACCEPTEE")

    def test_sans_autre_camion_motif_reel(self) -> None:
        """R-DEL-02 : sans autre frigo libre, D1 expire REF-FRIGO (code Contrôle 8), pas REF-DELAI."""
        del self.etat["flotte"]["F2"]
        moteur_decider_tournee(self.tournee, self.etat, self.ref, self.parametres, self.journal)
        d1 = self.etat["demandes"]["D1"]
        self.assertEqual((d1["etat"], d1["motif"]), ("EXPIREE", "REF-FRIGO"))
        self.assertEqual(self.tournee["demandes"], ["D2"])


class TestRetardAuDepart(unittest.TestCase):
    """Règle R-DEL-03 : une demande en retard dans sa tournée est réaffectée avant le départ, pas expirée d'office.

    Cas du run VM du 2026-12-08 (26L08Q01UDUS2GVIE42E) : tournée chargeant à
    Amsterdam puis à Dusseldorf ; le rafraîchissement des temps de trajet rend
    Dusseldorf atteint trop tard, alors qu'un frigo libre à Dusseldorf peut
    encore prendre la demande avant ``H_DEP``.
    """

    def setUp(self) -> None:
        """T00001 sur F1 : D1 Amsterdam → Paris et D2 Dusseldorf → Paris (40 % < θ, elle attend) ; F2 libre à Dusseldorf."""
        self.ref = referentiel_test()
        self.ref["trajets"].update({(1, 6): 2.0, (6, 6): 1.0, (6, 13): 5.0})
        referentiels.construire_index(self.ref)
        self.etat = {"flotte": {"F1": camion_test("F1"), "F2": camion_test("F2", position=6)}, "tournees": {},
                     "demandes": {}, "compteur": 1}
        self.parametres = {"couts": COUTS, "seuil": 0.9, "marge_h": 1.0}
        self.journal = tracabilite.ouvrir_journal(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_build", "tests"), T0, "_test")
        d1 = demande_test(self.ref, "D1", qte=4, h_dep_h=40.0)
        d2 = demande_test(self.ref, "D2", loc_dep="Dusseldorf", qte=4, h_dep_h=8.0)
        self.tournee = {"id": "T00001", "camion": "F1", "nature": "frais", "demandes": ["D1", "D2"], "statut": "ouverte",
                        "plan": {}}
        for demande in (d1, d2):
            demande.update({"etat": "ACCEPTEE", "tournee": "T00001"})
            self.etat["demandes"][demande["id"]] = demande
        self.etat["tournees"]["T00001"] = self.tournee
        self.etat["flotte"]["F1"]["tournee"] = "T00001"
        self.assertEqual(planification.decider_depart(self.tournee, self.etat, self.ref, T0, self.parametres), "attendre")
        self.ref["trajets"][(1, 6)] = 8.0  # rafraîchissement : Amsterdam → Dusseldorf passe de 2 à 8 h projet

    def test_demande_en_retard_identifiee(self) -> None:
        """Après le rafraîchissement, le plan échoue sur le délai et seule D2 part après son H_DEP."""
        self.assertEqual(planification.decider_depart(self.tournee, self.etat, self.ref, T0, self.parametres), "partir")
        self.assertEqual(self.tournee["plan"]["motif"], "DELAI")
        self.assertEqual(planification.demandes_en_retard(self.tournee, self.etat), ["D2"])

    def test_reaffectee_au_lieu_d_expiree(self) -> None:
        """R-DEL-03 : D2 passe sur F2 (REAFFECTATION) ; T00001 garde D1 et, de nouveau sous θ avec du temps, attend."""
        moteur_decider_tournee(self.tournee, self.etat, self.ref, self.parametres, self.journal)
        d2 = self.etat["demandes"]["D2"]
        self.assertEqual(d2["etat"], "ACCEPTEE")
        self.assertEqual(self.etat["tournees"][d2["tournee"]]["camion"], "F2")
        self.assertEqual((self.tournee["statut"], self.tournee["demandes"]), ("ouverte", ["D1"]))

    def test_sans_autre_camion_expire(self) -> None:
        """R-DEL-03 : sans autre frigo, D2 expire avec le motif de D-ACC ; D1 reste acceptée dans T00001."""
        del self.etat["flotte"]["F2"]
        moteur_decider_tournee(self.tournee, self.etat, self.ref, self.parametres, self.journal)
        self.assertEqual(self.etat["demandes"]["D2"]["etat"], "EXPIREE")
        self.assertIn(self.etat["demandes"]["D2"]["motif"], ("REF-FRIGO", "REF-DELAI", "REF-CAMION"))
        self.assertEqual(self.etat["demandes"]["D1"]["etat"], "ACCEPTEE")
        self.assertEqual(self.tournee["demandes"], ["D1"])


def moteur_decider_tournee(tournee: dict, etat: dict, ref: dict, parametres: dict, journal: dict) -> None:
    """Appelle :func:`moteur.decider_tournee` à :data:`T0` (import tardif : le moteur charge plus de modules).

    :param tournee: Tournée ouverte.
    :param etat: État du moteur.
    :param ref: Référentiel.
    :param parametres: ``couts``, ``seuil``, ``marge_h``.
    :param journal: Journal de traçabilité.
    """
    import moteur
    moteur.decider_tournee(tournee, etat, ref, T0, parametres, journal)


class TestCabotage(unittest.TestCase):
    """Table D-CAB (R-CAB-01) : délai de carence du cabotage, une méthode par ligne.

    Rotterdam (Pays-Bas) est ajouté au référentiel : Amsterdam → Rotterdam est
    un transport national néerlandais, donc un cabotage pour un camion de
    Dusseldorf (Allemagne) et pas pour un camion d'Amsterdam.
    """

    def setUp(self) -> None:
        """Prépare le référentiel avec Rotterdam et un frigo de Dusseldorf libre à Amsterdam."""
        self.ref = referentiel_test()
        self.ref["lieux"][14] = {"NAME": "Rotterdam", "COUNTRY": "Pays-Bas"}
        self.ref["trajets"].update({(1, 14): 1.5, (14, 14): 1.0})
        referentiels.construire_index(self.ref)
        self.etat = {"flotte": {"D1": self.camion_allemand("D1")}, "tournees": {}, "demandes": {}, "compteur": 0}
        self.parametres = {"couts": COUTS, "seuil": 0.6, "marge_h": 1.0}
        self.journal = tracabilite.ouvrir_journal(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_build", "tests"), T0, "_test")

    @staticmethod
    def camion_allemand(immat: str, fin_cabotage_h: float = None) -> dict:
        """Frigo rattaché à Dusseldorf, libre à Amsterdam, avec ou sans cabotage récent aux Pays-Bas.

        :param immat: Immatriculation.
        :param fin_cabotage_h: Dernière livraison de cabotage aux Pays-Bas, en heures projet après :data:`T0`
            (négatif : dans le passé), ou ``None``.
        :return: Camion au format de :mod:`flotte`.
        """
        camion = dict(camion_test(immat), usine=6, cabotage={})
        if fin_cabotage_h is not None:
            camion["cabotage"]["Pays-Bas"] = T0 + datetime.timedelta(minutes=fin_cabotage_h)
        return camion

    def decider(self, demande: dict) -> str:
        """Applique D-ACC à une demande, à l'heure :data:`T0`.

        :param demande: Demande préparée.
        :return: ``"ignorer"``, ``"refuser"`` ou ``"accepter"``.
        """
        return decision.traiter_demande(demande, self.etat, self.ref, T0, self.parametres, self.journal)

    def nationale(self, id_demande: str = "C1") -> dict:
        """Export frais Amsterdam → Rotterdam (transport national néerlandais).

        :param id_demande: Identifiant.
        :return: Demande préparée.
        """
        return demande_test(self.ref, id_demande=id_demande, loc_arr="Rotterdam")

    def test_ligne_1_pas_un_cabotage_international(self) -> None:
        """D-CAB ligne 1 : Amsterdam → Paris est international, la carence aux Pays-Bas ne compte pas."""
        self.etat["flotte"]["D1"] = self.camion_allemand("D1", fin_cabotage_h=-10.0)
        demande = demande_test(self.ref)
        self.assertIsNone(regles.pays_cabotage(demande, self.etat["flotte"]["D1"], self.ref))
        self.assertEqual(self.decider(demande), "accepter")

    def test_ligne_1_pas_un_cabotage_camion_du_pays(self) -> None:
        """D-CAB ligne 1 : Amsterdam → Rotterdam par un camion d'Amsterdam n'est pas un cabotage."""
        self.etat["flotte"] = {"F1": dict(camion_test("F1"), cabotage={"Pays-Bas": T0})}
        demande = self.nationale()
        self.assertIsNone(regles.pays_cabotage(demande, self.etat["flotte"]["F1"], self.ref))
        self.assertEqual(self.decider(demande), "accepter")

    def test_ligne_2_premier_cabotage(self) -> None:
        """D-CAB ligne 2 : premier cabotage aux Pays-Bas → accepté ; au départ, la carence commence à la livraison."""
        demande = self.nationale()
        self.assertEqual(regles.pays_cabotage(demande, self.etat["flotte"]["D1"], self.ref), "Pays-Bas")
        self.assertEqual(self.decider(demande), "accepter")
        tournee = self.etat["tournees"][demande["tournee"]]
        planification.faire_partir(tournee, self.etat, self.ref, T0, COUTS, self.journal)
        arrivee = tournee["plan"]["suivi"]["C1"]["arrivee"]
        self.assertEqual(self.etat["flotte"]["D1"]["cabotage"], {"Pays-Bas": arrivee})

    def test_ligne_3_carence_en_cours(self) -> None:
        """D-CAB ligne 3 : cabotage livré il y a 10 h projet (< 96 h) → le camion n'est pas candidat, REF-FRIGO."""
        self.etat["flotte"]["D1"] = self.camion_allemand("D1", fin_cabotage_h=-10.0)
        demande = self.nationale()
        self.assertEqual(self.decider(demande), "refuser")
        self.assertEqual(demande["motif"], "REF-FRIGO")

    def test_ligne_3_autre_camion_de_meme_signature(self) -> None:
        """D-CAB ligne 3 : un camion identique sans carence est pris à la place de celui en carence."""
        self.etat["flotte"] = {"D1": self.camion_allemand("D1", fin_cabotage_h=-10.0), "D2": self.camion_allemand("D2")}
        demande = self.nationale()
        self.assertEqual(self.decider(demande), "accepter")
        self.assertEqual(self.etat["tournees"][demande["tournee"]]["camion"], "D2")

    def test_ligne_3_pas_dans_une_tournee_ouverte(self) -> None:
        """D-CAB ligne 3 : la demande nationale ne rejoint pas la tournée ouverte d'un camion en carence."""
        self.etat["flotte"]["D1"] = self.camion_allemand("D1", fin_cabotage_h=-10.0)
        self.assertEqual(self.decider(demande_test(self.ref)), "accepter")
        candidats, _ = decision.chercher_plans(self.nationale("C2"), self.etat, self.ref, T0, COUTS, list(self.etat["flotte"].values()))
        self.assertEqual(candidats, [])

    def test_ligne_4_carence_terminee(self) -> None:
        """D-CAB ligne 4 : cabotage livré il y a 96 h projet (96 minutes réelles) → accepté."""
        self.etat["flotte"]["D1"] = self.camion_allemand("D1", fin_cabotage_h=-hypotheses.CARENCE_CABOTAGE_H)
        self.assertEqual(self.decider(self.nationale()), "accepter")

    def test_ligne_4_carence_dans_un_autre_pays(self) -> None:
        """D-CAB ligne 4 : une carence en Belgique n'empêche pas un cabotage aux Pays-Bas."""
        camion = self.camion_allemand("D1")
        camion["cabotage"]["Belgique"] = T0
        self.etat["flotte"]["D1"] = camion
        self.assertEqual(self.decider(self.nationale()), "accepter")

    def test_controle_desactive(self) -> None:
        """``CABOTAGE_ACTIF = False`` : carence en cours, la demande est acceptée quand même."""
        self.etat["flotte"]["D1"] = self.camion_allemand("D1", fin_cabotage_h=-10.0)
        ancien, hypotheses.CABOTAGE_ACTIF = hypotheses.CABOTAGE_ACTIF, False
        try:
            self.assertEqual(self.decider(self.nationale()), "accepter")
        finally:
            hypotheses.CABOTAGE_ACTIF = ancien

    def test_pays_inconnu(self) -> None:
        """Un lieu sans pays ne permet pas de conclure : pas de cabotage."""
        self.ref["lieux"][14]["COUNTRY"] = ""
        self.assertIsNone(regles.pays_cabotage(self.nationale(), self.etat["flotte"]["D1"], self.ref))


class TestDeclassementSpec(unittest.TestCase):
    """Règle R-SPEC-02 : une SPEC non tenue abaisse la gamme."""

    def test_un_cran(self) -> None:
        """Mode « un_cran » : haute → médiane, médiane → basse, basse reste basse."""
        ancien, hypotheses.DECLASSEMENT_SPEC = hypotheses.DECLASSEMENT_SPEC, "un_cran"
        try:
            self.assertEqual(planification.declasser_gamme("haute", True), "mediane")
            self.assertEqual(planification.declasser_gamme("mediane", True), "basse")
            self.assertEqual(planification.declasser_gamme("basse", True), "basse")
            self.assertEqual(planification.declasser_gamme("haute", False), "haute")
        finally:
            hypotheses.DECLASSEMENT_SPEC = ancien

    def test_toujours_basse(self) -> None:
        """Mode « basse » : une SPEC non tenue donne toujours la gamme basse."""
        ancien, hypotheses.DECLASSEMENT_SPEC = hypotheses.DECLASSEMENT_SPEC, "basse"
        try:
            self.assertEqual(planification.declasser_gamme("haute", True), "basse")
        finally:
            hypotheses.DECLASSEMENT_SPEC = ancien


class TestConduite(unittest.TestCase):
    """Règle R-CON-01 : pauses et repos insérés dans un trajet."""

    def test_pause_apres_4h30(self) -> None:
        """6 h de conduite → une pause de 45 min."""
        self.assertAlmostEqual(planification.conduire(6.0, {"jour": 0.0, "continue": 0.0}), 6.75)

    def test_repos_apres_12h(self) -> None:
        """13 h de conduite → deux pauses, puis 11 h de repos avant la 13e heure."""
        self.assertAlmostEqual(planification.conduire(13.0, {"jour": 0.0, "continue": 0.0}), 13 + 2 * 0.75 + 11)


class TestRemplissage(unittest.TestCase):
    """R-KPI-TR : taux de remplissage par la surface au sol, référence EPAL."""

    #: Valeurs de ``TRUCKS_CAPACITY`` (base de la VM).
    REF = {"capacite": {"12t": {"EPAL": 18, "EPAL (half)": 33, "ISO": 14},
                        "32t": {"EPAL": 33, "EPAL (half)": 63, "ISO": 26}}}

    @staticmethod
    def chargement(*lots: tuple) -> list:
        """Demandes minimales ``(quantité, type de palette)`` pour le calcul du remplissage.

        :param lots: Couples ``(QTE_PAL, TYPE_PAL)``.
        :return: Demandes avec ``qte`` et ``TYPE_PAL``.
        """
        return [{"qte": qte, "TYPE_PAL": type_pal} for qte, type_pal in lots]

    def test_surface_camion_epal(self) -> None:
        """La surface d'un camion est celle d'un camion plein en EPAL (18 × 0,96 m²)."""
        self.assertAlmostEqual(regles.surface_camion("12t", self.REF), 17.28)
        self.assertAlmostEqual(regles.surface_camion("32t", self.REF), 31.68)

    def test_plein_par_type(self) -> None:
        """Plein en EPAL → 100 % ; ISO et EPALh restent sous 100 %."""
        self.assertAlmostEqual(regles.taux_remplissage(self.chargement((18, "EPAL")), "12t", self.REF), 1.0)
        self.assertAlmostEqual(regles.taux_remplissage(self.chargement((14, "ISO")), "12t", self.REF), 16.8 / 17.28)
        self.assertAlmostEqual(regles.taux_remplissage(self.chargement((33, "EPALh")), "12t", self.REF), 15.84 / 17.28)

    def test_chargement_mixte(self) -> None:
        """Les surfaces s'additionnent : 10 EPAL + 4 ISO dans un 32t."""
        attendu = (10 * 0.96 + 4 * 1.20) / 31.68
        self.assertAlmostEqual(regles.taux_remplissage(self.chargement((10, "EPAL"), (4, "ISO")), "32t", self.REF), attendu)

    def test_tournee_deux_lieux(self) -> None:
        """C13 vrai : le TR est celui du départ du premier lieu (8 EPAL), le maximum suit le second chargement (16 EPAL)."""
        ref = referentiel_test()
        demandes = [demande_test(ref, "D1", loc_dep="Amsterdam", qte=8, h_dep_h=10.0),
                    demande_test(ref, "D2", loc_dep="Anvers", qte=8, h_dep_h=20.0)]
        plan = planification.evaluer_plan(ref, camion_test("F1"), demandes, T0, T0, COUTS)
        self.assertTrue(plan["ok"], plan["motif"])
        # Surface du 19 t de test : max(20 × 0,96 ; 37 × 0,48 ; 15 × 1,20) = 19,2 m²
        self.assertAlmostEqual(plan["remplissage"], 8 * 0.96 / 19.2)
        self.assertAlmostEqual(plan["remplissage_max"], 16 * 0.96 / 19.2)

    def test_inconnu(self) -> None:
        """PTAC ou type de palette inconnu → ``None`` ; aucune demande → 0."""
        self.assertIsNone(regles.taux_remplissage(self.chargement((1, "EPAL")), "7t", self.REF))
        self.assertIsNone(regles.taux_remplissage(self.chargement((1, "CHEP")), "12t", self.REF))
        self.assertEqual(regles.taux_remplissage([], "12t", self.REF), 0.0)


if __name__ == "__main__":
    unittest.main()
