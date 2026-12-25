"""Configuration commune du pipeline carte 3D Minecraft.

Tous les chemins sont configurables par variables d'environnement,
avec des valeurs par défaut relatives au dossier courant :

  MC3D_WORLD       dossier du monde Minecraft (contient region/)
                   défaut : ./world
  MC3D_OUT         dossier de sortie des données générées
                   défaut : ./out
  MC3D_CLIENT_JAR  jar client Minecraft (assets vanilla), pour les
                   textures et les formes. À fournir depuis votre
                   propre installation du jeu.
                   défaut : ./assets/minecraft-client.jar
  MC3D_MODS_DIR    dossier des jars de mods (optionnel, peut être
                   vide ou absent pour un monde vanilla)
                   défaut : ./assets/mods

Exemple :
  MC3D_WORLD=~/saves/MonMonde MC3D_OUT=./out \\
  MC3D_CLIENT_JAR=~/.minecraft/versions/1.20.1/1.20.1.jar \\
  python3 scripts/build_tiles.py
"""
import os
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
WORLD = Path(os.environ.get("MC3D_WORLD", "world")).expanduser()
OUT = Path(os.environ.get("MC3D_OUT", "out")).expanduser()
REGIONS = WORLD / "region"
CLIENT_JAR = Path(os.environ.get(
    "MC3D_CLIENT_JAR", "assets/minecraft-client.jar")).expanduser()
MODS_DIR = Path(os.environ.get("MC3D_MODS_DIR", "assets/mods")).expanduser()
