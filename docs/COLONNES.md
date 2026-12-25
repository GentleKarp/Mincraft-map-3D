# Colonnes complètes (vrais murs) — données et intégration

Généré par `build_columns.py` (lecture seule : fichiers `region/*.mca` de votre monde
+ atlas existant, aucun accès serveur). Complète les tuiles voxel/tex
(`VOXEL.md`, `TEXTURES.md`) : celles-ci donnent le bloc du **dessus** de
chaque colonne, les tuiles colonnes donnent les blocs **sous** la surface
qui peuvent être vus de l'extérieur — murs de maison, fenêtres, troncs,
falaises, dessous de surplombs, fond sous l'eau. C'est ce qui remplace
le mur « toit étiré » par le vrai bloc du mur.

## Fichiers

- `columns/r.{rx}.{rz}/{tx}_{tz}_col.bin.gz` — une tuile 128×128 blocs,
  alignée exactement sur la tuile voxel `voxel/r.{rx}.{rz}/{tx}_{tz}_*.png`
  de même nom (une par tuile voxel).
- `columns-manifest.json` — inventaire (région, tuile, origine en blocs,
  colonnes/segments, taille).
- `columns-state.json` — incrémental par taille+mtime du `.mca`
  (relance sans changement : ~0,4 s).
- `columns-preview.png` — aperçu isométrique de contrôle rendu depuis
  ces données (z-buffer logiciel, 6 faces).

Régénération (mise à jour manuelle, comme le reste) :
`build_tiles.py`, puis `build_voxel_tiles.py`, `build_textures.py`,
puis `build_columns.py`. Génération complète mesurée : ~273 s
(3 processus), incrémental ensuite.

## Format COL1 (exact)

Fichier = gzip (mtime 0) d'un binaire **petit-boutiste** :

| Champ | Type | Notes |
|---|---|---|
| magic | 4 octets | `COL1` |
| version | u8 | 1 |
| taille tuile | u8 | 128 |
| origine_x, origine_z | i32 ×2 | coin NW de la tuile, en blocs |
| colonnes | u32 | nombre de colonnes ayant des segments |
| segments | u32 | nombre total de segments |
| secours | u32 | nombre de segments de code 0 |
| bitmap | 2048 octets | bit `z_local*128 + x_local`, LSB d'abord ; 1 = colonne présente ci-dessous, dans l'ordre croissant de l'indice |
| comptes | u8 × colonnes | segments par colonne présente |
| profondeurs | u16 × segments | distance entre `y_surface` et le haut du segment (≥ 1) |
| longueurs | u8 × segments | blocs par segment (découpé en morceaux si > 255) |
| codes | u16 × segments | voir ci-dessous |
| secours RGB | 3 octets × secours | RGB des segments de code 0, dans l'ordre d'apparition |

Segments d'une colonne triés du haut vers le bas (profondeur croissante),
fusionnés en run-length (blocs consécutifs de même code = un segment).

Codes :

- `0` : couleur unie de secours, RGB dans la section secours
  (bloc sans texture dans l'atlas, ~0,6 % des segments).
- `1..N` : id de jeu de textures de l'atlas existant
  (`textures/atlas.png` + `atlas-client.json`, voir `TEXTURES.md` :
  dessus/côté/dessous + flags feuilles/alpha/translucide).
- `N+1` : remplissage opaque, **réservé, jamais stocké** (implicite).
- `N+2` : vide d'air explicite sous la surface (intérieur, sous un
  surplomb, grotte ouverte).

N = nombre de jeux de textures de l'atlas ; les valeurs exactes
sont dans `columns-manifest.json` (`code_filler`, `code_air`).

Reconstruction d'une colonne, avec `y_surface` et le bloc du dessus lus
dans les tuiles voxel/tex de la même tuile :

- bloc du dessus à `y_surface` (déjà connu, pas répété ici) ;
- chaque segment couvre `y_haut = y_surface - profondeur` jusqu'à
  `y_bas = y_haut - longueur + 1` ;
- **intervalles non couverts** entre segments, et tout ce qui est sous
  le segment le plus bas : remplissage opaque implicite (sous-sol plein
  jamais visible, non stocké) ;
- colonne absente du bitmap : rien sous le dessus, remplissage partout.

Sélection à la génération (pour comprendre les limites) : fenêtre
verticale par colonne = plus basse surface dans un voisinage de rayon 3
moins 1, bornée à 64 blocs sous la surface (16 près d'une zone non
générée). Dans la fenêtre, un bloc est gardé s'il est non opaque
(feuilles, verre, eau, plantes…) ou exposé à un voisin air/non opaque
différent ; les vides d'air sous la surface deviennent des segments d'air explicite.

## Décodage JS

Sans librairie : `DecompressionStream('gzip')` natif du navigateur,
puis `DataView` petit-boutiste. Squelette :

```js
async function decodeColumns(buf) { // buf = ArrayBuffer du .bin.gz
  const raw = new Uint8Array(await new Response(
    new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'))
  ).arrayBuffer());
  const dv = new DataView(raw.buffer);
  // vérifier 'COL1', version raw[4], tuile raw[5]
  const ox = dv.getInt32(6, true), oz = dv.getInt32(10, true);
  const ncols = dv.getUint32(14, true), nsegs = dv.getUint32(18, true),
        nfb = dv.getUint32(22, true);
  let off = 26;
  const bitmap = raw.subarray(off, off + 2048); off += 2048;
  const counts = raw.subarray(off, off + ncols); off += ncols;
  const depths = new Uint16Array(raw.buffer, off, nsegs); off += 2 * nsegs;
  const lengths = raw.subarray(off, off + nsegs); off += nsegs;
  const codes = new Uint16Array(raw.buffer, off, nsegs); off += 2 * nsegs;
  const rgb = raw.subarray(off, off + 3 * nfb);
  const columns = new Map(); // indice local -> [{depth,length,code,rgb?}]
  let ci = 0, si = 0, fi = 0;
  for (let idx = 0; idx < 128 * 128 && ci < ncols; idx++) {
    if (!(bitmap[idx >> 3] & (1 << (idx & 7)))) continue;
    const segs = [];
    for (let k = 0; k < counts[ci]; k++, si++) {
      const code = codes[si];
      segs.push({ depth: depths[si], length: lengths[si], code,
                  rgb: code === 0 ? [rgb[3*fi], rgb[3*fi+1], rgb[3*fi+2]] : null });
      if (code === 0) fi++;
    }
    columns.set(idx, segs); ci++;
  }
  return { ox, oz, columns };
}
```

Attention : `Uint16Array` sur `raw.buffer` suppose l'alignement pair —
`off` l'est toujours ici (26 + 2048 + ncols peut être impair !).
Si `ncols` est impair, copier la section ou lire via
`dv.getUint16(off + 2*i, true)`. Le plus simple et sûr : `DataView`
partout, le volume est faible (~20 000 segments par tuile au pire).

## Construction des faces dans le visualiseur

Par tuile visible (même budget/chargement que les tuiles voxel
actuelles : zone visible + marge, plafond de tuiles résidentes,
ne pas régresser le correctif chargé/déchargé) :

1. Construire l'occupation de la tuile + une bordure d'1 colonne des
   tuiles voisines si disponibles (sinon bord = air, mur d'exploration
   visible, comme à la génération) : pour chaque colonne, dessus
   (voxel/tex), segments explicites, segments AIR, et remplissage
   implicite pour le reste sous la surface.
2. Un voxel est **opaque** si : code 1..518 avec flags atlas = 0,
   code 0, ou remplissage. Non opaque : flags feuilles (1),
   translucide (2), AIR, absent.
3. Émettre une face pour chaque voxel explicite (dessus + segments)
   dont le voisin dans la direction est non opaque, avec la texture
   dessus/côté/dessous du jeu selon la direction (comme aujourd'hui
   pour le dessus, côté pour les 4 murs, dessous pour les surplombs).
   Fusionner verticalement les faces de même code/voisinage quand
   c'est simple (un segment = un quad par direction exposée, hauteur
   = longueur, texture répétée en V) — gros gain de géométrie.
4. **Remplissage exposé** : émettre aussi les faces du remplissage
   quand le voisin est AIR explicite ou absent, en matériau neutre
   (couleur unie sombre, ou couleur de surface assombrie). Sans ça,
   trous noirs dans les intérieurs et les falaises dont le bloc exact
   n'a pas été stocké. Le remplissage non exposé ne génère rien, il
   sert seulement à l'occlusion (étape 2).
5. Transparence : feuilles = alpha-test (flags 1), verre/eau =
   translucide (flags 2) rendu après l'opaque, trié de loin en près
   par tuile, sans écriture de profondeur. Ne pas émettre de face
   entre deux voxels translucides de même code (eau contre eau,
   verre contre verre) ; l'émettre sinon (verre contre air, eau
   contre verre).
6. LOD inchangé : relief de loin, voxel+colonnes seulement au zoom
   sur la zone visible. Charger la tuile colonnes en même temps que
   la tuile voxel/tex de même nom ; si elle n'est pas encore importée,
   retomber sur l'affichage actuel (dessus étiré) pour cette tuile.

Budget résident : garder le plafond actuel de tuiles voxel
(~40 tuiles proches). Une tuile colonnes décodée ≈ segments ×
(structure JS) ; à 20 000 segments moyens par tuile dense, libérer
les tuiles hors marge comme aujourd'hui, géométrie comprise.

## Tailles mesurées (même monde d'exemple)

- 1 019 tuiles, **18,0 Mio** au total ; par tuile médiane 16,2 Kio,
  p95 45,1 Kio, max 89,2 Kio, moyenne 18,1 Kio.
- 20 656 566 segments, dont 4 447 286 d'air explicite et 115 768 en
  couleur de secours.
- Vue zoomée 3×3 tuiles : ~146 Kio à la médiane, 333 Kio autour de
  l'origine (zone construite), 156 Kio sur la zone de l'aperçu.
  À comparer aux ~200 Kio actuels d'une vue voxel+tex : le surcoût
  colonnes est du même ordre, chargé seulement au zoom.
- Stockage total carte : voxel+tex 27,3 Mio + colonnes 18,0 Mio
  (+66 %), relief 8,8 Mio inchangé.
- Génération complète ~273 s, relance incrémentale ~0,4 s.

## Limites honnêtes

- **Intérieurs** : stockés seulement si dans la fenêtre de sélection
  (rayon 3 / 64 blocs). Une pièce fermée profonde ou loin de toute
  surface basse n'a pas de segments : remplissage neutre, pas
  d'intérieur visible. Pas de mode coupe dans ces données.
- **Grottes** : entrées et vides ouverts proches de la surface oui
  (segments AIR + parois exposées) ; réseau profond non.
- **Formes non cubiques** (escaliers, dalles, clôtures, portes…) :
  cubes pleins texturés, comme la couche textures actuelle.
- **Murs en retrait** : un mur à plus de 3 blocs d'une colonne basse
  (grand toit plat, cour intérieure profonde) peut tomber hors
  fenêtre : face de remplissage neutre au lieu du vrai bloc.
- **Teintes** : celles de l'atlas (biome plaine), animations figées,
  comme `TEXTURES.md`. ~0,6 % des segments en couleur unie.
- Overworld uniquement, mise à jour manuelle uniquement.
