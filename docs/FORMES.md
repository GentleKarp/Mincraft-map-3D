# Formes des blocs non pleins — données et intégration

Généré par `build_shapes.py` (lecture seule : fichiers
`region/*.mca` de votre monde, client et jars de mods fournis
localement (`scripts/config.py`), atlas existant). Complète voxel/tex (`VOXEL.md`, `TEXTURES.md`) et
colonnes (`COLONNES.md`) : jusqu'ici chaque bloc était rendu comme un
cube plein texturé, donc portes, panneaux de verre, barrières,
dalles, escaliers, trappes, torches, plantes… bugguaient visuellement.
Ces données donnent la **forme réelle** de ces blocs au zoom.

Principe : les formes sont extraites des modèles/blockstates réels du
client et des mods — éléments (boîtes en seizièmes de bloc) avec
faces texturées et UV d'origine, rotations de variante
(`facing`/`half`/`axis`…), multipart complet (connexions
nord/sud/est/ouest des barrières, panneaux de verre, murets,
barreaux). Les blocs rendus en entité en jeu (lit, coffre, panneau,
bannière, tête, cloche, conduit, feu de camp, bardeaux Domum
Ornamentum à modèles dynamiques) reçoivent une forme générique par
famille, documentée dans `build_shapes.py:generic_shape`.

## Chiffres mesurés (exemple : monde moddé, ~54 000 chunks explorés)

Recensement des blocs **visibles** (surface + segments colonnes,
même fenêtre que `COLONNES.md`) : 37 787 056 blocs.

| Catégorie | Blocs visibles | Part |
|---|---:|---:|
| Cube plein (inchangé) | 25 550 547 | 67,6 % |
| Exclus (eau, lave, colonne de bulles) | 8 612 806 | 22,8 % |
| **Forme réelle extraite du modèle** | **3 621 276** | **9,6 %** |
| Forme générique par famille | 2 290 | < 0,01 % |
| Inconnus (cube plein conservé) | 137 | < 0,001 % |

Donc **99,996 % des blocs non pleins hors eau/lave** (3 623 566 /
3 623 703) ont une forme ; il reste 137 blocs inconnus (surtout
racks MineColonies et variantes Domum Ornamentum rares).

Familles non pleines les plus fréquentes (blocs visibles) : plantes
2 311 061 (herbes, fleurs, fougères en croix), autres plantes de
mods 752 858, neige en couches 415 517, escaliers 34 260, tapis
25 653, dalles 22 974, terre labourée/chemins 22 159, barrières
8 004, trappes 7 248, murets 6 510, feu 2 953, nénuphars 1 927,
chaînes/lanternes 1 867, **panneaux de vitre 1 790**, toiles
d'araignée 1 328, torches 1 148, barreaux 1 114, échelles 781,
**portes 729** (moitiés basse/haute comptées séparément),
portillons 407, lits 311, coffres 437, panneaux 223, bannières 243,
bougies 222, rails 130, têtes 112. Recensement complet par clé :
`shapes-census.json`.

Données produites :

- **3 189 formes distinctes** dédupliquées (5 958 clés de blocs dans
  le monde : 4 765 avec forme de modèle, 269 génériques, 849 cubes
  pleins, 18 exclus, 57 inconnues).
- Catalogue `shapes/shapes-client.json` : **1,83 Mio** brut,
  **112 Kio gzip** — chargé une seule fois au premier zoom, comme
  l'atlas.
- Atlas étendu `shapes/atlas2.png` : **361 Kio**, 512×560 px
  (32 colonnes × 35 lignes). Les 561 cellules existantes gardent
  exactement leurs indices ; **550 nouvelles cellules** ajoutées
  (textures de faces que les jeux dessus/côté/dessous ne couvraient
  pas : tranches de porte, dessus de panneau de verre, etc.).
  Le visualiseur peut remplacer `textures/atlas.png` par `atlas2.png` sans
  rien casser : mêmes cellules aux mêmes endroits, lignes en plus.
- Tuiles d'entrées : **1 005 tuiles** (14 tuiles voxel sans aucun
  bloc non plein n'ont pas de fichier), **3 623 566 entrées**,
  **8,88 Mio** au total, médiane **7,7 Kio/tuile**, p95 23,6 Kio,
  max 46,0 Kio. Une vue zoomée 3×3 tuiles ajoute ≈ 70 Kio médian
  aux ~200 Kio voxel+tex+colonnes actuels, chargé seulement au zoom.
- Génération complète : **242 s** (3 processus), incrémentale par
  taille+mtime du `.mca` ensuite (état `shapes-state.json`, invalidé
  si le catalogue change ; relance sans changement mesurée : 80 s,
  l'essentiel en relecture des palettes pour reconstruire le
  catalogue à l'identique). Régénération manuelle, dans l'ordre :
  `build_tiles.py` → `build_voxel_tiles.py` → `build_textures.py` →
  `build_columns.py` → `build_shapes.py`.

## Fichiers

- `shapes/r.{rx}.{rz}/{tx}_{tz}_shp.bin.gz` — entrées de la tuile
  128×128 alignée sur la tuile voxel de même nom.
- `shapes/shapes-client.json` — catalogue des formes + alpha-test
  par cellule.
- `shapes/atlas2.png` — atlas étendu (remplace l'ancien).
- `shapes-manifest.json` — inventaire des tuiles, entrées, tailles.
- `shapes/sample/` — tuiles touchant l'origine + manifest.
- `shapes-preview.png` — aperçu isométrique de contrôle (base).

## Format SHP1 (exact)

Fichier = gzip (mtime 0) d'un binaire petit-boutiste :

| Champ | Type | Notes |
|---|---|---|
| magic | 4 octets | `SHP1` |
| version | u8 | 1 |
| taille tuile | u8 | 128 |
| origine_x, origine_z | i32 ×2 | coin NW de la tuile, en blocs |
| entrées | u32 | nombre d'entrées |
| colonnes | u16 × entrées | `z_local*128 + x_local` |
| profondeurs | u16 × entrées | 0 = bloc de surface ; sinon distance sous `y_surface` (même convention que COLONNES.md) |
| formes | u16 × entrées | index dans `shapes-client.json:shapes` |
| jeux | u16 × entrées | id de jeu de textures existant (0 = aucun) |

Entrées triées par colonne puis profondeur croissante. Une entrée
**remplace le cube plein** du bloc à `(colonne, y_surface -
profondeur)` : surface (profondeur 0, cube voxel/tex), couche 2 et
segments colonnes concernés doivent être découpés à ce bloc. Tout le
reste du rendu est inchangé. Tuile absente = aucun bloc non plein.

## Catalogue des formes

```json
{ "atlas": "shapes/atlas2.png", "cell_px": 16, "atlas_cols": 32,
  "atlas_rows": 35, "dirs": ["down","up","north","south","west","east"],
  "shapes": [ [ boîte, … ], … ],
  "cells_alpha_test": [0/1 par cellule] }
```

Boîte compacte : `[x0,y0,z0, x1,y1,z1, faces, rotation?]`,
coordonnées en **seizièmes de bloc** (peuvent dépasser [0,16] pour
certains modèles de mods).

Face : `[dirIdx, cell, u0, v0, u1, v1, uvRot]` — `dirIdx` dans
`dirs`, `cell` = indice de cellule dans `atlas2.png` (grille 32
colonnes, cellule 16×16), `uv` en seizièmes de texture (peut être
inversé, ex. `u0 > u1` = miroir, comme dans les modèles Minecraft),
`uvRot` = rotation UV 0/90/180/270.

Cellules négatives (formes génériques seulement) : `-1` dessus,
`-2` côté, `-3` dessous du jeu de textures de l'entrée (`jeux`).

Rotation d'élément optionnelle :
`[ox,oy,oz, axisIdx, angle, rescale]` — origine en seizièmes,
`axisIdx` 0=x, 1=y, 2=z, angle en degrés (plantes en croix :
±45° autour de y via deux boîtes planes ; torches, rails inclinés,
etc.). `rescale=1` : étirer le plan perpendiculaire à l'axe de
`1/cos(angle)` comme Minecraft, sinon les plantes paraissent
rétrécies.

## Décodage JS

Même principe que COLONNES.md : `DecompressionStream('gzip')` natif
puis `DataView` petit-boutiste. En-tête 18 octets, puis quatre
tableaux u16 parallèles de `entrées` éléments.

## Construction géométrique côté visualiseur

- **Chargement** : catalogue + atlas2 une seule fois au premier zoom
  (112 Kio gzip + 361 Kio), puis en cache. Les tuiles `_shp`
  suivent exactement le LOD existant : tuiles visibles + marge,
  même plafond de tuiles résidentes et même délai de grâce que le
  correctif chargé/déchargé — ne pas créer un second système
  d'éviction.
- **Géométrie** : pour chaque entrée, émettre les boîtes de la forme
  translatées à `(x, y, z)` du bloc, coordonnées divisées par 16.
  Coins d'une face selon sa direction (ordre horaire vu de
  l'extérieur), UV depuis la cellule : `u` horizontal, `v` vertical
  descendant dans la cellule ; appliquer `uvRot` en permutant les
  coins UV. Filtrage nearest, rentrer les UV d'un demi-texel dans la
  cellule (voir TEXTURES.md) — attention aux UV partiels/inversés.
- **Occlusion** : ne pas émettre la face d'un cube plein voisin
  contre une forme non pleine comme si elle était pleine (les faces
  des murs derrière une porte/vitre doivent rester visibles), et
  inversement une forme ne doit pas occulter le bloc derrière elle
  sauf ses propres boîtes. Le plus simple et correct : les entrées
  formes sont dessinées en plus, le cube plein remplacé est retiré,
  et l'occlusion entre cubes pleins voisins ne tient compte que des
  cubes pleins (une colonne dont le bloc de surface a une forme ne
  cache plus les faces latérales des voisins à cette hauteur).
- **Transparence** : `cells_alpha_test[cell]=1` → matériau
  alpha-test (plantes, feuilles, barreaux, toiles) ; verre et
  panneaux de verre : cellules majoritairement transparentes avec
  cadre opaque, alpha-test convient et évite le tri. Eau/lave ne
  sont pas dans ces données (inchangées). Dessiner les formes
  alpha-test avec le matériau existant des feuilles/plantes.
- **Segments colonnes** : un segment RLE peut contenir un bloc à
  forme au milieu (ex. fenêtre dans un mur) : découper le segment
  autour des profondeurs ayant une entrée, comme pour la surface.
- **Performance** : une tuile médiane contient ~3 600 entrées, mais
  la plupart sont des plantes/neige de surface ; géométrie par tuile
  visible seulement, fusionnée par matériau comme les cubes
  actuels. Ne pas construire les formes hors du seuil de zoom voxel.

## Limites honnêtes

- 137 blocs visibles inconnus restent en cube plein (racks
  MineColonies, variantes Domum Ornamentum rares) : modèles
  dynamiques sans assets statiques.
- Formes génériques approchées : lit (une boîte 16×9×16 par moitié,
  texture du jeu), coffre 14×14×14, panneau/bannière/tête/cloche/
  conduit/bardeaux simplifiés. La forme est juste en volume, pas le
  détail du modèle d'entité.
- Rotations d'élément composées avec une rotation de variante :
  remappage d'axe approximatif (rare, surtout mods).
- `uvlock` des variantes ignoré : certaines textures tournées
  peuvent être pivotées par rapport au jeu (géométrie juste).
- Teintes fixes biome plaine, animations figées première image,
  overworld seul — comme TEXTURES.md.
- Eau/lave/colonne de bulles exclues : surface translucide inchangée
  (pas de hauteur d'eau variable au zoom).
- Données aussi fraîches que le dernier `build_tiles.py` ; mise à
  jour manuelle uniquement, aucune automatique.
