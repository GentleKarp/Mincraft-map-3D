# Textures bloc par bloc (zoom voxel) — format et intégration

Vraies textures Minecraft (vanilla + mods) pour le niveau de détail
« zoom » de la visualiseur 3D. Générées par
`build_textures.py` depuis le fichiers `region/*.mca` de votre monde, votre client Minecraft
et vos jars de mods fournis localement (voir `scripts/config.py`)
(lecture seule, aucun accès serveur). Les textures extraites
restent sur votre machine, pour votre usage personnel — pas de
redistribution (voir la note droits du README).

## Chiffres mesurés (exemple : monde moddé, ~54 000 chunks explorés)

- **643 blocs distincts** de surface/couche 2 (2 232 clés avec
  propriétés d'état : orientation, snowy, axis, layers…), **632 noms
  résolus**, 2 196/2 232 clés.
- Couverture pondérée colonnes : **99,992 %** en surface
  (13 969 553 / 13 970 688), **99,979 %** en couche 2.
  Vanilla : 100 % (12 284 082 colonnes). Moddés : 99,933 %
  (1 685 471 / 1 686 606), dominés par Biomes O' Plenty.
- **561 cellules** de texture uniques (texture + teinte), **518 jeux**
  (dessus/côté/dessous) distincts.
- Atlas **512×288 px, 192 Kio** ; index client compact **8,2 Kio**
  (`atlas-client.json`), index complet de debug 301 Kio
  (`atlas-index.json` : cellules, jeux, mapping bloc → jeu, stats).
- Tuiles d'index : **1 019 fichiers tex, 4,61 Mio** (médiane
  4,7 Kio/tuile) + **925 fichiers tex2, 2,87 Mio** (médiane
  3,5 Kio). Surcoût par tuile zoomée ≈ 8 Kio médian en plus des
  ~22 Kio voxel existants ; une vue 3×3 tuiles ≈ +75 Kio.
  Total données zoom : 19,8 Mio voxel + 7,5 Mio tex + 0,2 Mio atlas.
- Génération complète : **123 s** (extraction 80 s, résolution des
  modèles ~1 s, écriture des tuiles 41 s). Pas d'incrémental pour
  l'instant : relancer régénère tout, ce qui reste court.
- Contrôle visuel : `textures-preview.png` — vue du dessus 256×256
  autour de l'origine (moyenne des cellules) + zoom réel 32×32 blocs
  sur une construction (toit planches/terre cuite, eau, herbe,
  feuilles, champignon) : textures correctes et alignées au bloc.
  Ce contrôle a attrapé et corrigé deux bugs : eau noire (texture
  vanilla en niveaux de gris + teinte perdue) et dessus d'herbe
  neigeuse gris.

### Blocs sans texture résolue (36 clés, 2 175 colonnes, 0,016 %)

Surtout Domum Ornamentum (bardeaux/trapdoors « compat », modèles
générés dynamiquement sans assets statiques) et
`graveyard:tg_grass_block` (1 439 colonnes). Liste complète pondérée
dans `atlas-index.json` → `stats.unresolved`. Pour eux, id 0 :
le visualiseur garde la couleur unie des tuiles `color` existantes.

## Format exact

### Atlas — `textures/atlas.png`

RGBA, cellules **16×16 px**, grille **32 colonnes** × 18 lignes.
Cellule `i` : coin supérieur gauche `((i % 32) * 16, (i / 32) * 16)`.
Textures animées : première image seulement. Textures non-16
redimensionnées en nearest. Teintes **pré-appliquées** dans l'atlas
(herbe/feuilles/eau en niveaux de gris teintés biome plaine :
herbe #91BD59, feuillage #77AB2F, eau #3F76E4, sapin #619961,
bouleau #80A755) : l'app n'a aucune teinte à appliquer.

### Index client — `textures/atlas-client.json`

```json
{ "atlas": "textures/atlas.png", "cell_px": 16, "atlas_cols": 32,
  "atlas_rows": 18,
  "sets": [[top, side, bottom, flags], ...] }
```

`sets[id - 1]` = cellules dessus/côté/dessous du jeu `id`.
`flags` : bit 0 (1) = alpha-test (feuilles, plantes : transparence
dans la cellule), bit 1 (2) = translucide (eau, lave).

### Tuiles d'index — à côté des tuiles voxel existantes

Même arborescence et mêmes coordonnées que `VOXEL.md` :

| Fichier | Format | Contenu |
|---|---|---|
| `voxel/r.{rx}.{rz}/{tx}_{tz}_tex.png` | RGB 128×128 | Id du jeu de textures du bloc de surface : `id = R + 256*G`, `B` = flags du jeu. Id 0 = couleur unie. |
| `voxel/r.{rx}.{rz}/{tx}_{tz}_tex2.png` | RGB 128×128 | Idem couche 2, présent seulement si la tuile a une couche 2. |

Présence d'une colonne : toujours l'alpha du `*_color.png` existant.
`textures-manifest.json` liste les 1 944 fichiers et leurs tailles.
Compatibilité : aucun fichier existant modifié, les tuiles tex
s'ajoutent ; un visualiseur qui les ignore continue de marcher en couleurs
unies.

### Résolution bloc → textures (comment c'est calculé)

Pour chaque clé `namespace:nom[propriétés]` : blockstate JSON
(variante la plus spécifique qui matche les propriétés, multipart =
premier apply qui matche), puis modèle et chaîne de parents fusionnés
(textures + éléments), face `up`/`down`/latérale de plus grande
surface UV, `tintindex` → teinte fixe. Cas spéciaux : eau/lave/feu/
portails (textures directes), `axis=x/z` et rotations de variante
(le dessus prend la texture de côté), `snowy=true` (dessus neige).
Secours : `block/<nom>`, `block/<nom>_top`, `item/<nom>`, sinon id 0.
Un mod peut surcharger un asset vanilla, pas celui d'un autre mod
(premier jar alphabétique gagne entre mods).

## Intégration conseillée dans un visualiseur

- **Chargement** : atlas (192 Kio) + `atlas-client.json` (8 Kio) une
  seule fois, au premier zoom voxel, puis en cache. Les tuiles tex
  suivent exactement le chargement LOD existant : uniquement les
  tuiles de la zone visible + marge, même plafond ~25 tuiles
  résidentes, éviction LRU commune avec color/data.
- **Échantillonnage** : UV par face depuis la cellule du jeu
  (dessus pour la face supérieure, côté pour les faces latérales,
  dessous jamais visible sauf caméra sous le terrain).
  `NearestFilter` en magnification **et** minification sans mipmaps
  pour le look Minecraft net ; si scintillement au dézoom voxel,
  mipmaps avec `NearestMipmapLinearFilter` mais attention au
  bleeding entre cellules : rentrer les UV d'un demi-texel
  (`+0.5/512`, `-0.5/512` en U, idem V sur 288) dans chaque cellule.
- **Alpha** : flags bit 0 → matériau `alphaTest: 0.5` (feuilles et
  plantes nettes, pas de tri de transparence) ; bit 1 → transparent
  classique, eau rendue après l'opaque. Deux matériaux suffisent
  (opaque/alpha-test fusionnés si alphaTest global acceptable,
  translucide séparé). Id 0 → couleur unie du color PNG, comme
  aujourd'hui : garder les couleurs par sommet en secours et comme
  ombrage de face (dessus 1,0, nord/sud ~0,8, est/ouest ~0,62)
  multiplié à la texture.
- **Chargement** : servez atlas et index en statique, et les tuiles
  `tex`/`tex2` avec les tuiles voxel de même nom. Régénérez après
  une mise à jour de la carte (`build_tiles.py` →
  `build_voxel_tiles.py` → `build_textures.py`).

## Limites honnêtes

- **Formes non cubiques en cubes pleins** : escaliers, dalles,
  clôtures, torches, plantes en croix portent leur texture sur un
  cube plein. Le dessus d'un escalier peut donc montrer la texture
  de côté selon le modèle résolu.
- **Modèles complexes simplifiés** : une seule texture par direction
  (plus grande face), pas d'éléments multiples, pas d'overlays
  (l'overlay latéral de l'herbe est ignoré), rotations de variante
  approximées, multipart = premier élément seulement.
- **Teintes fixes biome plaine** : pas de variation par biome
  (l'herbe d'un marais ou d'une savane aura la même teinte), pas de
  teintes dynamiques (redstone, tiges de melon selon croissance).
- **Animations ignorées** : eau, lave, feu figés sur la première
  image.
- Textures 32×32+ de certains mods réduites à 16×16 en nearest :
  perte de détail assumée pour un atlas compact.
- Surface + couche 2 uniquement, comme le voxel : pas d'intérieurs,
  pas de grottes, overworld seul.
