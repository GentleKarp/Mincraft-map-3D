# Carte 3D Minecraft — générez la carte 3D de votre monde

> **EN summary** — A Python pipeline that turns a Minecraft world save
> (Java Edition, tested on 1.20.1, vanilla or modded) into compact
> web-ready map data: a shaded relief overview, then block-by-block
> detail loaded only where you zoom — real block textures, real walls
> under roofs, and real shapes for doors, glass panes, fences, stairs
> and other non-full blocks. No server mod, no redistribution of game
> assets: textures and models are extracted locally from your own
> client and mods. A minimal example viewer is included; the full
> viewer is yours to build on the documented formats.

Pipeline Python qui transforme la sauvegarde d'un monde Minecraft
(Java, testé en 1.20.1, vanilla ou moddé) en données de carte web
compactes, en niveaux de détail :

- **De loin** : relief ombré de tout le terrain exploré
  (1 échantillon tous les 2 blocs).
- **Au zoom** : cubes **bloc par bloc**, chargés tuile par tuile
  uniquement sur la zone visible (~200 Ko par vue zoomée sur un
  monde moddé d'exemple, au lieu de plusieurs Go pour un rendu
  complet type BlueMap).
- **Vraies textures** des blocs (dessus/côtés/dessous), extraites de
  votre client et de vos mods, atlas unique chargé une fois.
- **Vrais murs** : les colonnes complètes sous la surface sont
  stockées en segments compressés — une maison montre ses murs en
  pierre/bois et ses fenêtres en verre, pas le toit étiré vers le bas.
- **Vraies formes** des blocs non pleins : portes fines, panneaux de
  verre, barrières avec poteaux et traverses, escaliers, dalles,
  trappes, murets, torches, plantes… formes extraites des modèles
  réels du jeu et des mods.

Aucun mod côté serveur, aucune modification de votre monde :
lecture seule des fichiers `region/*.mca`.

## Prérequis

- Python 3.10+ et les dépendances : `pip install -r requirements.txt`
- Une sauvegarde de monde Java (dossier contenant `region/`).
  Seuls les chunks déjà explorés/générés apparaissent.
- Pour les textures et les formes : le jar client de votre version
  (dans votre installation du jeu, ex.
  `~/.minecraft/versions/1.20.1/1.20.1.jar`) et, si votre monde est
  moddé, le dossier des jars de mods utilisés. **Vous les fournissez
  localement ; ce dépôt ne contient aucun asset du jeu ou des mods.**

## Générer les données, pas à pas

```bash
git clone <ce dépôt> && cd <dépôt>
pip install -r requirements.txt

export MC3D_WORLD=/chemin/vers/votre/monde      # contient region/
export MC3D_OUT=./out                            # données générées
export MC3D_CLIENT_JAR=/chemin/vers/1.20.1.jar  # votre client
export MC3D_MODS_DIR=/chemin/vers/vos/mods       # optionnel (vanilla : vide)

python3 scripts/build_tiles.py        # 1. relief (tuiles couleur + hauteur)
python3 scripts/build_voxel_tiles.py  # 2. bloc par bloc au zoom
python3 scripts/build_textures.py     # 3. atlas de textures + index par tuile
python3 scripts/build_columns.py      # 4. vrais murs (colonnes sous surface)
python3 scripts/build_shapes.py       # 5. formes des blocs non pleins
```

Chaque étape est incrémentale : relancée après une session de jeu,
elle ne régénère que les régions modifiées. Les étapes 1–2 suffisent
pour une carte en couleurs unies ; 3 ajoute les textures, 4 les
murs, 5 les formes. Vérification visuelle possible :
`python3 scripts/build_columns.py --preview X Z` et
`python3 scripts/build_shapes.py --preview X Z` rendent un aperçu
isométrique 40×40 centré sur X Z.

Ordres de grandeur (monde moddé d'exemple, ~54 000 chunks explorés,
95 mods) : génération complète quelques minutes par étape, données
totales quelques dizaines de Mo, mais un visualiseur ne charge que
la zone regardée.

## Formats produits (dans `MC3D_OUT`)

| Étape | Sortie | Doc |
|---|---|---|
| Relief | `tiles/color/`, `tiles/height/`, `manifest.json`, `overview.png` | ci-dessous |
| Voxel | `voxel/r.{rx}.{rz}/{tx}_{tz}_color/data(+2).png`, `voxel-manifest.json` | [docs/VOXEL.md](docs/VOXEL.md) |
| Textures | `textures/atlas.png`, `atlas-client.json`, tuiles `_tex/_tex2.png` | [docs/TEXTURES.md](docs/TEXTURES.md) |
| Murs | `columns/…_col.bin.gz`, `columns-manifest.json` | [docs/COLONNES.md](docs/COLONNES.md) |
| Formes | `shapes/…_shp.bin.gz`, `shapes-client.json`, `shapes/atlas2.png` | [docs/FORMES.md](docs/FORMES.md) |

Relief : par région de 512×512 blocs, une tuile couleur RGBA
256×256 (alpha 0 = chunk non généré, ombrage déjà appliqué) et une
tuile hauteur PNG 16 bits (`y_surface = valeur − 65`, 0 = vide).

## Visualiseur

`viewer/index.html` est un **mini visualiseur d'exemple** (relief
isométrique, déplacement et zoom, sans dépendance) qui lit
`out/manifest.json` : servez le dépôt avec un serveur statique
(`python3 -m http.server`) après génération, puis ouvrez
`viewer/`.

Le visualiseur complet d'origine (relief + zoom bloc par bloc
texturé, murs, formes, marqueurs) n'est pas inclus : branchez le
vôtre (Three.js ou autre) sur les formats documentés dans `docs/`,
qui décrivent le décodage, les seuils de bascule de niveau de
détail, le chargement par tuiles visibles avec cache LRU, l'occlusion
et la transparence. C'est l'étape à faire pour obtenir l'expérience
complète ; les données, elles, sont prêtes.

## Limites honnêtes

- Overworld uniquement (pas de Nether/End pour l'instant).
- Seuls les chunks déjà générés existent sur la carte ; les zones
  non explorées sont vides.
- Surface et extérieur : pas d'intérieurs fermés ni de grottes
  profondes (les murs visibles de l'extérieur, oui).
- Teintes fixes (biome plaine), animations figées sur la première
  image, quelques blocs moddés rares sans texture ni forme résolue
  retombent en couleur unie / cube plein.
- Testé sur Minecraft 1.20.1 ; d'autres versions peuvent demander
  des ajustements (format des chunks, heightmaps).

## Droits

Minecraft est une marque de Mojang/Microsoft ; ce projet n'est ni
affilié ni approuvé par Mojang ou Microsoft. Les mods appartiennent
à leurs auteurs respectifs. Ce dépôt ne contient **aucune texture,
aucun modèle, aucun jar** : les scripts extraient les assets depuis
votre propre installation, localement, pour votre usage personnel.
Ne redistribuez pas les données générées contenant des textures ou
modèles extraits ; partagez le code et la méthode, chacun régénère
chez soi.

## Crédits

Projet de GentleKarp, réalisé avec l'aide de Georges, son assistant IA.
