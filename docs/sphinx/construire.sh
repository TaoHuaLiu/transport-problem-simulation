#!/bin/sh
# Construit la documentation Sphinx du code NORTH en HTML (environnement uv de ce dossier).
# Usage, depuis ce dossier : sh construire.sh
#   dossier local (3 - Documentation/sphinx) -> ../../../_build/sphinx/html
#   miroir GitHub (docs/sphinx)              -> ../../_build/sphinx/html
cd "$(dirname "$0")" || exit 1
if [ -d "../../1 - DEV" ]; then RACINE="../../.."; else RACINE="../.."; fi
SORTIE="$RACINE/_build/sphinx"
uv run sphinx-build -q -b html -d "$SORTIE/doctrees" . "$SORTIE/html" && echo "Documentation : $(cd "$SORTIE/html" && pwd)/index.html"
