"""Configuration Sphinx de la documentation du code NORTH (``1 - DEV/``).

Construction, depuis ce dossier :

.. code-block:: bash

    sh construire.sh            # HTML dans _build/sphinx/html (racine du projet ou du dépôt)

Les modules sont importés depuis ``../../1 - DEV`` (dossier local) ou depuis
la racine du dépôt (miroir GitHub, documentation dans ``docs/``) ; ``psycopg2`` (présent sur
la VM seulement) est simulé. Les pages Markdown ``processus.md`` et
``tracabilite.md`` sont incluses telles quelles (MyST).
"""

import os
import sys

# Dossier local : 3 - Documentation/sphinx -> ../../1 - DEV ; miroir GitHub : docs/sphinx -> ../.. (code à la racine)
ICI = os.path.dirname(os.path.abspath(__file__))
DEV = os.path.join(ICI, "..", "..", "1 - DEV")
if not os.path.isdir(DEV):
    DEV = os.path.join(ICI, "..", "..")
sys.path.insert(0, os.path.abspath(DEV))

project = "Logistique NORTH : moteur d'acceptation"
author = "Équipe Logistique NORTH (EURO-TransFRET NORTH-EU)"
copyright = "2026, " + author
language = "fr"

extensions = ["sphinx.ext.autodoc", "sphinx.ext.viewcode", "sphinx.ext.doctest", "myst_parser",
              "sphinxcontrib.mermaid"]
source_suffix = {".rst": "restructuredtext", ".md": "markdown"}
exclude_patterns = [".venv", "_build"]

autodoc_mock_imports = ["psycopg2"]
autodoc_member_order = "bysource"
autodoc_default_options = {"members": True, "undoc-members": False, "private-members": True,
                           "show-inheritance": False}
add_module_names = False
myst_enable_extensions = ["colon_fence"]
myst_fence_as_directive = ["mermaid"]
myst_heading_anchors = 3
suppress_warnings = ["myst.header", "myst.xref_missing"]

html_theme = "furo"
html_title = "NORTH — moteur d'acceptation"
html_show_sourcelink = False
