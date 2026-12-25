# Carte voxel bloc par bloc (LOD zoom) — format et intégration

Données pour le niveau de détail « zoom » de la visualiseur 3D : de loin, le relief actuel (tuiles pas de 2 blocs) ;
en zoomant, des cubes bloc par bloc uniquement sur la zone visible,
chargés tuile par tuile. Générées par `build_voxel_tiles.py` depuis le
fichiers `region/*.mca` de votre monde uniquement (lecture
seule, aucun accès serveur).

## Chiffres mesurés (exemple : monde moddé, ~54 000 chunks explorés)

- **1 019 tuiles** de 128×128 blocs, **19,8 Mio au total**
  (couche 1 : 12,2 Mio ; couche 2 : 7,6 Mio), 3 904 fichiers PNG.
- Par tuile : médiane **22 Kio**, moyenne 19,9 Kio, p95 33,6 Kio,
  max 41,5 Kio (les 4 PNG compris). Une zone zoomée typique de
  3×3 tuiles ≈ 200 Kio à charger.
- 13 970 688 colonnes (54 573 chunks complets × 256), dont
  4 987 886 colonnes de couche 2 ; 925 tuiles sur 1 019 ont une couche 2.
- Génération complète : **181 s** (4 processus). Relance incrémentale
  sans changement : **0,3 s** (état par taille+mtime dans
  `voxel-state.json`).
- Cohérence vérifiée : hauteurs voxel vs tuiles relief existantes,
  51 136 points comparés sur r.0.0, **0 écart**. Contrôle visuel :
  `voxel-preview.png` (rendu isométrique naïf d'une tuile, structure et
  forêt reconnaissables) et vue du dessus de r.0.0.

### Pourquoi PNG plutôt qu'un binaire compressé

Mesuré sur 3 régions denses (r.0.0, r.-1.-2, r.-10.-10) : un format
binaire maison (palette de couleurs + indices + hauteurs, gzip) n'est
que ~28 % plus petit que les PNG (ex. r.0.0 couche 1 : 184 Kio contre
256 Kio en tuile 512). Le PNG gagne : décodage natif navigateur, aucun
décodeur custom, et l'encodage hauteur ci-dessous est lisible au canvas
(8 bits par canal), contrairement au PNG 16 bits des tuiles relief.
Les sous-tuiles de 128 blocs ne coûtent pas plus cher au total que des
tuiles de 512 sur les régions mesurées (couche 1 : 249/141/285 Kio en
sous-tuiles contre 256/141/290 Kio en tuile région, les sous-tuiles
vides étant omises), et elles permettent de ne charger que la zone
zoomée : c'est tout l'intérêt du LOD.

## Format exact

Arborescence : `voxel/r.{rx}.{rz}/{tx}_{tz}_{suffixe}.png`
avec `tx, tz ∈ 0..3`. Origine en blocs de la tuile :
`(rx*512 + tx*128, rz*512 + tz*128)`. Dans chaque image, le pixel
`(px, py)` = colonne de blocs `(origine_x + px, origine_z + py)`
(ligne = z croissant vers le sud, colonne = x croissant vers l'est).
Seules les tuiles contenant au moins une colonne générée existent ;
`voxel-manifest.json` liste les 1 019 tuiles avec origine, nombre de
colonnes et taille de chaque fichier.

Par tuile, jusqu'à 4 PNG de 128×128 :

| Fichier | Format | Contenu |
|---|---|---|
| `{tx}_{tz}_color.png` | RGBA | Couleur du bloc de surface (WORLD_SURFACE), 1 px = 1 bloc. Alpha 0 = colonne absente/non générée, 255 = présente. Eau assombrie selon la profondeur (déjà appliqué). Aucun ombrage de relief : le visualiseur ombre elle-même. |
| `{tx}_{tz}_data.png` | RGB | Hauteur + drapeaux, voir ci-dessous. Noir là où la colonne est absente. |
| `{tx}_{tz}_color2.png` | RGBA | Couche 2 : couleur du bloc MOTION_BLOCKING_NO_LEAVES, **uniquement** là où il diffère de la surface. Absent si aucune colonne ne diffère. |
| `{tx}_{tz}_data2.png` | RGB | Hauteur + drapeaux de la couche 2, même encodage. |

### Encodage hauteur (canaux R et G du data PNG)

`v = R + (G > 0 ? 256 : 0)` est la valeur brute du heightmap Minecraft.
**`y` du bloc de surface = `v − 65`** (y ∈ −64..319, v ∈ 1..384).
Présence d'une colonne : se fier à l'alpha du color PNG, pas à v.

### Drapeaux (canal B du data PNG)

- `0` : bloc normal.
- `1..127` : eau, valeur = profondeur en blocs jusqu'au fond
  (OCEAN_FLOOR), plafonnée à 127. Permet de rendre l'eau
  semi-transparente ou d'afficher le fond via la couche 2… non : le
  fond n'est pas dans la couche 2 (voir limites), la profondeur sert
  surtout à teinter/assombrir davantage si le visualiseur le souhaite.
- `128` : le bloc de surface est des feuilles. Permet un mode
  « cacher les feuilles » : remplacer ces colonnes par la couche 2.

### Couche 2 (sous les feuilles et la végétation)

MOTION_BLOCKING_NO_LEAVES donne le premier bloc « solide » sous les
feuilles, mais aussi sous l'herbe haute, les fleurs et autres blocs
non bloquants : la couche 2 couvre donc 36 % des colonnes, pas
seulement les forêts. C'est le sol réel sous la végétation — utile
pour voir les chemins et constructions sous les arbres. Elle ne
contient **pas** l'intérieur des bâtiments (les toits sont bloquants,
ils restent la surface) ni le fond des lacs.

## Intégration conseillée dans un visualiseur

### Seuils de bascule (largeur visible en blocs)

- **> ~1 200 blocs visibles** : relief actuel seul (pas de 2).
- **~500 à 1 200** : relief affiché, précharger en arrière-plan les
  tuiles voxel visibles + 1 tuile de marge.
- **< ~500 blocs visibles** : voxel bloc par bloc (à 500 blocs de
  large sur un téléphone, un bloc ≈ 1 px écran ; en dessous, les cubes
  deviennent lisibles). Fondu ou bascule franche au seuil, avec
  hystérésis (±15 %) pour éviter les allers-retours.

### Chargement / déchargement

- Ne charger que les tuiles intersectant la vue + marge d'une tuile,
  plafonner à ~25 tuiles résidentes (5×5 = 640×640 blocs), éviction
  LRU au-delà. À ~22 Kio médian par tuile, 25 tuiles ≈ 550 Kio de
  transfert, et seulement les nouvelles lors d'un déplacement.
- Décodage : `createImageBitmap` + canvas 128×128, `getImageData`
  donne directement couleur, hauteur (R/G) et drapeaux (B).
- Géométrie par tuile : un `BufferGeometry` fusionné, couleurs par
  sommet. Face supérieure par colonne présente ; faces latérales
  **uniquement sur la différence de hauteur avec le voisin**
  (jamais extruder la colonne jusqu'au sol : une tour deviendrait un
  pilier plein, cf. l'aperçu naïf). Ombrer les faces : dessus 1,0,
  nord/sud ~0,8, est/ouest ~0,62. Pour les bords de tuile, utiliser
  la hauteur du voisin dans la tuile adjacente si chargée, sinon
  descendre d'1 bloc seulement (évite les murs artificiels).
- Mémoire navigateur par tuile : images décodées ~112 Kio
  (128×128×(4+3)), géométrie typique 16 384 faces supérieures +
  latérales ≈ 20-40k quads ≈ 1-2 Mio en buffers GPU. 25 tuiles
  résidentes ≈ 25-50 Mio GPU : raisonnable sur mobile, ne pas
  dépasser ~36 tuiles.

### Chargement côté visualiseur

Servez le dossier de sortie tel quel en statique (ou importez les
fichiers dans votre propre stockage) : le visualiseur ne demande que
les tuiles listées dans `voxel-manifest.json`, par clé
`voxel/r.{rx}.{rz}/{tx}_{tz}_*`. Le manifest complet peut être
allégé en ne gardant que `[rx, rz, tx, tz]` par tuile.

### Mise à jour

Relancez le pipeline après avoir joué : `build_tiles.py` puis
`build_voxel_tiles.py` (incrémental, ne régénère que les régions
modifiées), puis `build_textures.py`, `build_columns.py`,
`build_shapes.py` selon les couches utilisées. Les manifests donnent
`generated_at` pour afficher la date de la carte.

## Limites honnêtes

- **Surface uniquement** : pas de grottes, pas d'intérieurs, pas de
  dessous de ponts/toits. La couche 2 ne perce que feuilles et
  végétation non bloquante.
- **Couleurs approximatives, pas de textures** : même table que le
  relief (vanilla courants exacts en teinte moyenne, blocs moddés par
  mots-clés du nom, hash déterministe en dernier recours). Un bloc
  moddé inconnu aura une couleur stable mais inventée.
- Formes non cubiques (escaliers, dalles, clôtures, torches) rendues
  comme des cubes pleins de la couleur du bloc.
- Overworld uniquement ; chunks non `minecraft:full` absents
  (alpha 0), comme le relief.
- L'eau est à son niveau de surface ; le fond n'est pas dessiné
  (seule la profondeur est encodée dans le canal B).
- Les données vieillissent : sans relance du pipeline, la carte
  reflète le monde à la dernière génération.
