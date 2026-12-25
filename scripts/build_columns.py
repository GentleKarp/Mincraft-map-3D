#!/usr/bin/env python3
"""Colonnes complètes bloc par bloc (vrais murs) pour la carte 3D Minecraft.

Lecture seule : fichiers region/*.mca de votre monde + atlas existant
(textures/atlas-index.json). Aucun accès serveur.

Principe : les tuiles voxel/tex existantes donnent déjà le bloc du dessus
de chaque colonne. Ce script ajoute, par tuile 128x128 alignée sur les
tuiles voxel, les segments verticaux *sous* la surface qui peuvent être
vus de l'extérieur : murs de maison (pierre, verre...), troncs, falaises,
dessous de ponts/toits en surplomb, fond sous l'eau, vides d'air sous un
surplomb. Le reste (sous-sol plein jamais visible) n'est pas stocké :
le client le traite comme un remplissage opaque qui occulte, et ne le
dessine en matériau neutre que là où il est exposé à un vide explicite
(voir COLONNES.md).

Sélection des segments, par colonne :
  - hauteur basse de travail = plus basse surface dans un voisinage
    (rayon --radius, défaut 3) moins 1 bloc, bornée à 64 blocs sous la
    surface ; près d'une zone non générée, 16 blocs sous la surface.
  - dans cette fenêtre, un bloc est gardé s'il est non opaque
    (feuilles, verre, eau, plantes...) ou exposé à un voisin air /
    non opaque différent (une face visible). Les vides d'air sous la
    surface sont gardés comme segments AIR explicites.
  - fusion run-length des blocs consécutifs de même code.

Codes de segment :
  0        couleur unie de secours (RGB stocké après les codes)
  1..N     id de jeu de textures de l'atlas existant (TEXTURES.md)
  N+1      remplissage opaque (réservé, jamais stocké : implicite)
  N+2      vide d'air explicite
  (N = nombre de jeux de l'atlas ; valeurs exactes dans
  columns-manifest.json : code_filler / code_air)

Format fichier : columns/r.{rx}.{rz}/{tx}_{tz}_col.bin.gz
gzip (mtime 0) d'un binaire petit-boutiste :
  en-tête  : "COL1", u8 version=1, u8 taille tuile=128,
             i32 origine_x, i32 origine_z (blocs),
             u32 colonnes avec segments, u32 segments, u32 segments code 0
  bitmap   : 2048 octets, bit (z_local*128 + x_local), LSB d'abord,
             1 = colonne présente dans la suite
  comptes  : u8 par colonne présente, nombre de segments
  profondeurs : u16 par segment, distance entre le bloc de surface
             (y_surface) et le haut du segment (>= 1)
  longueurs   : u8 par segment, nombre de blocs (segment découpé si > 255)
  codes       : u16 par segment
  secours     : 3 octets RGB par segment de code 0, dans l'ordre
Segments d'une colonne triés du haut vers le bas (profondeur croissante).
y_haut_segment = y_surface - profondeur ; y_bas = y_haut - longueur + 1.
Les intervalles non couverts entre segments = remplissage opaque implicite,
sauf segments AIR explicites. Sous le segment le plus bas : remplissage.

Plus columns-manifest.json et columns-state.json (incrémental par
taille+mtime du .mca, comme build_voxel_tiles.py).

Usage :
  python3 build_columns.py                 # tout générer (incrémental)
  python3 build_columns.py --force
  python3 build_columns.py --regions r.0.0 r.-1.-1 --dry-run
  python3 build_columns.py --preview X Z   # aperçu iso centré X Z -> columns-preview.png
"""
import gzip
import json
import re
import struct
import sys
import time
import zlib
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

from config import OUT as BASE, REGIONS, SCRIPT_DIR  # noqa: E402
COLUMNS = BASE / "columns"
MANIFEST = BASE / "columns-manifest.json"
STATE = BASE / "columns-state.json"
TILE = 128
SUB = 512 // TILE
AIR_NAMES = {"minecraft:air", "minecraft:cave_air", "minecraft:void_air"}

sys.path.insert(0, str(SCRIPT_DIR))
from build_tiles import block_color, unpack_heightmap  # noqa: E402
from build_textures import parse_chunk_tex  # noqa: E402
from build_voxel_tiles import decode_section_indices  # noqa: E402

_ATLAS = json.loads((BASE / "textures" / "atlas-index.json").read_text())
BLOCK_TEX = _ATLAS["blocks"]                      # clé bloc -> id de jeu
SET_FLAGS = [0] + [s["flags"] for s in _ATLAS["sets"]]  # indexé par id
CODE_FILLER = len(_ATLAS["sets"]) + 1   # réservé, jamais stocké
CODE_AIR = len(_ATLAS["sets"]) + 2      # vide d'air explicite

# blocs non opaques que les flags de l'atlas ne signalent pas forcément
NONOPAQUE_SUB = (
    "leaves", "_leaf", "glass", "_pane", "fence", "slab", "stairs", "door",
    "trapdoor", "_wall", "torch", "lantern", "chain", "bars", "grate",
    "sapling", "flower", "fern", "vine", "lily", "kelp", "seagrass",
    "carpet", "bed", "sign", "banner", "button", "lever", "pressure_plate",
    "rail", "ladder", "scaffolding", "bamboo", "sugar_cane", "cobweb",
    "candle", "cake", "dripstone", "amethyst_cluster", "amethyst_bud",
    "coral_fan", "coral_plant", "mushroom", "fungus", "roots", "sprouts",
    "grass", "crop", "wheat", "carrot", "potato", "beetroot", "melon_stem",
    "pumpkin_stem", "sweet_berry", "cocoa", "chorus", "hanging", "glow_lichen",
    "spore_blossom", "dripleaf", "azalea", "moss_carpet", "snow_layer",
)
NONOPAQUE_EXACT = {
    "snow", "powder_snow", "ice", "water", "lava", "fire", "soul_fire",
    "nether_portal", "end_portal", "end_gateway", "cactus", "farmland",
    "dirt_path", "path_block", "grass_block", "mycelium", "podzol",
}
# grass_block/mycelium/podzol/farmland/path : opaques en pratique, retirés ci-dessous
NONOPAQUE_EXACT -= {"grass_block", "mycelium", "podzol", "farmland",
                    "dirt_path", "path_block"}


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def is_opaque(key):
    if key in AIR_NAMES:
        return False
    tex = BLOCK_TEX.get(key, 0)
    if tex and SET_FLAGS[tex] != 0:
        return False
    short = key.split(":", 1)[-1].split("[", 1)[0]
    if short in NONOPAQUE_EXACT:
        return False
    if short.endswith("_block") and "mushroom" not in short:
        return True
    return not any(s in short for s in NONOPAQUE_SUB)


# ------------------------------------------------------------------ parsing
def iter_chunks(path):
    data = Path(path).read_bytes()
    for cidx in range(1024):
        off = int.from_bytes(data[cidx * 4:cidx * 4 + 3], "big") * 4096
        if not off or not data[cidx * 4 + 3]:
            continue
        try:
            length = int.from_bytes(data[off:off + 4], "big")
            comp = data[off + 4]
            payload = data[off + 5:off + 4 + length]
            if comp == 2:
                raw = zlib.decompress(payload)
            elif comp == 1:
                raw = zlib.decompress(payload, 31)
            elif comp == 3:
                raw = payload
            else:
                continue
            parsed = parse_chunk_tex(raw)
        except Exception:
            continue
        if not parsed:
            continue
        status, ws, _nl, sections = parsed
        if status != "minecraft:full" or ws is None:
            continue
        yield cidx % 32, cidx // 32, unpack_heightmap(ws).reshape(16, 16) - 65, sections


def extract_region(path, radius=3):
    """Segments sous-surface d'une région.

    Retourne (surf[512,512] int16, present bool, segments) où segments est
    un dict d'arrays parallèles : col (z*512+x), depth, length, code, rgb
    (rgb packé, seulement pour code 0), triés par colonne puis profondeur.
    """
    surf = np.full((512, 512), -999, dtype=np.int32)
    chunks = {}
    keys = ["minecraft:air"]
    key_id = {"minecraft:air": 0}

    def kid(k):
        i = key_id.get(k)
        if i is None:
            i = len(keys)
            key_id[k] = i
            keys.append(k)
        return i

    for cx, cz, hm, sections in iter_chunks(path):
        surf[cz * 16:(cz + 1) * 16, cx * 16:(cx + 1) * 16] = hm
        chunks[(cx, cz)] = sections
        for _sy, palette, _sd in sections:
            for p in palette:
                kid(p)
    present = surf > -900
    if not present.any():
        return surf.astype(np.int16), present, None, {}

    # fenêtre verticale de travail par colonne
    s_fill = np.where(present, surf, 999)
    local_min = ndimage.minimum_filter(s_fill, size=2 * radius + 1,
                                       mode="nearest")
    absent_near = ndimage.maximum_filter((~present).astype(np.uint8),
                                         size=2 * radius + 1,
                                         mode="nearest") > 0
    cutoff = local_min - 1
    cutoff = np.where(absent_near, np.minimum(cutoff, surf - 16), cutoff)
    cutoff = np.maximum(cutoff, surf - 64)
    cutoff = np.where(present, cutoff, 999)

    ymin = int(cutoff[present].min()) - 1
    ymax = int(surf[present].max()) + 1
    height = ymax - ymin + 1
    dtype = np.int16 if len(keys) < 30000 else np.int32
    ids = np.zeros((height, 512, 512), dtype=dtype)
    for (cx, cz), sections in chunks.items():
        for sy, palette, sdata in sections:
            y0 = sy * 16 - ymin
            if y0 + 16 <= 0 or y0 >= height:
                continue
            local = np.array([key_id[p] for p in palette], dtype=dtype)
            arr = local[decode_section_indices(palette, sdata).reshape(16, 16, 16)]
            lo, hi = max(0, y0), min(height, y0 + 16)
            ids[lo:hi, cz * 16:(cz + 1) * 16, cx * 16:(cx + 1) * 16] = \
                arr[lo - y0:hi - y0]
    del chunks

    opaque_lut = np.array([is_opaque(k) for k in keys], dtype=bool)
    tex_lut = np.array([BLOCK_TEX.get(k, 0) for k in keys], dtype=np.int32)
    rgb_lut = np.array([block_color(k.split("[", 1)[0]) for k in keys],
                       dtype=np.int32)
    rgb_packed = (rgb_lut[:, 0] << 16) | (rgb_lut[:, 1] << 8) | rgb_lut[:, 2]

    y_axis = np.arange(ymin, ymax + 1, dtype=np.int32)[:, None, None]
    keep = present[None] & (y_axis <= surf[None]) & (y_axis >= cutoff[None])
    nonair = ids != 0
    opaque = opaque_lut[ids]
    # exposé : un voisin air, ou non opaque et différent
    exposed = np.zeros_like(nonair)
    for axis, shift in ((0, 1), (0, -1), (1, 1), (1, -1), (2, 1), (2, -1)):
        n_ids = np.roll(ids, shift, axis=axis)
        n_opaque = np.roll(opaque, shift, axis=axis)
        # bords : voisin hors région = air (mur d'exploration visible)
        sl = [slice(None)] * 3
        sl[axis] = 0 if shift == 1 else -1
        n_ids[tuple(sl)] = 0
        n_opaque[tuple(sl)] = False
        exposed |= (~n_opaque) & (n_ids != ids)
    visible = nonair & keep & (exposed | ~opaque)
    del exposed, opaque
    # segments extra : sous la surface, blocs visibles + vides d'air
    extra = keep & (y_axis < surf[None]) & (visible | ~nonair)
    code = np.where(nonair, tex_lut[ids], CODE_AIR).astype(np.int32)
    rgb = np.where(code == 0, rgb_packed[ids], 0).astype(np.int32)
    del ids, visible, nonair, keep

    # RLE par colonne, vectorisé : colonnes en lignes, y croissant
    extra_c = np.ascontiguousarray(extra.transpose(1, 2, 0)).reshape(-1, height)
    code_c = np.ascontiguousarray(code.transpose(1, 2, 0)).reshape(-1, height)
    rgb_c = np.ascontiguousarray(rgb.transpose(1, 2, 0)).reshape(-1, height)
    del extra, code, rgb
    same_prev = np.zeros_like(extra_c)
    same_prev[:, 1:] = extra_c[:, :-1] & (code_c[:, 1:] == code_c[:, :-1]) \
        & (rgb_c[:, 1:] == rgb_c[:, :-1])
    start = extra_c & ~same_prev
    same_next = np.zeros_like(extra_c)
    same_next[:, :-1] = extra_c[:, 1:] & (code_c[:, :-1] == code_c[:, 1:]) \
        & (rgb_c[:, :-1] == rgb_c[:, 1:])
    end = extra_c & ~same_next
    starts = np.argwhere(start)   # (col, yi) triés col puis y croissant
    ends = np.argwhere(end)
    assert len(starts) == len(ends)
    col = starts[:, 0].astype(np.int32)
    y_bot = starts[:, 1] + ymin
    length = (ends[:, 1] - starts[:, 1] + 1).astype(np.int32)
    y_top = y_bot + length - 1
    depth = surf.reshape(-1)[col] - y_top
    seg_code = code_c[starts[:, 0], starts[:, 1]]
    seg_rgb = rgb_c[starts[:, 0], starts[:, 1]]
    # tri par colonne puis profondeur croissante (haut -> bas)
    order = np.lexsort((depth, col))
    segments = {"col": col[order], "depth": depth[order].astype(np.int32),
                "length": length[order], "code": seg_code[order],
                "rgb": seg_rgb[order]}
    stats = {
        "columns": int(present.sum()),
        "segments": int(len(col)),
        "air_segments": int((seg_code == CODE_AIR).sum()),
        "fallback_segments": int((seg_code == 0).sum()),
        "distinct_keys": len(keys),
    }
    return surf.astype(np.int16), present, segments, stats


# ------------------------------------------------------------------ encodage
def encode_tile(segments, tile_cols, origin_x, origin_z):
    """segments déjà filtrés/triés pour la tuile ; tile_cols = indices
    locaux (z*128+x) par segment. Retourne les octets gzip."""
    # découper les longueurs > 255
    reps = (segments["length"] + 254) // 255
    if (reps > 1).any():
        idx = np.repeat(np.arange(len(reps)), reps)
        seg = {k: v[idx] for k, v in segments.items()}
        tile_cols = tile_cols[idx]
        # profondeurs/lon­gueurs des morceaux, du haut vers le bas
        offs = np.concatenate([[0], np.cumsum(reps)[:-1]])
        pos = np.arange(len(idx)) - offs[idx]
        seg["depth"] = seg["depth"] + pos * 255
        seg["length"] = np.minimum(255, seg["length"] - pos * 255)
        segments = seg
    cols_with, counts = np.unique(tile_cols, return_counts=True)
    bitmap = np.zeros(2048, dtype=np.uint8)
    np.bitwise_or.at(bitmap, cols_with // 8,
                     (1 << (cols_with % 8)).astype(np.uint8))
    fallback_rgb = segments["rgb"][segments["code"] == 0]
    rgb_bytes = np.stack([(fallback_rgb >> 16) & 255, (fallback_rgb >> 8) & 255,
                          fallback_rgb & 255], axis=1).astype(np.uint8).tobytes() \
        if len(fallback_rgb) else b""
    raw = b"".join([
        b"COL1", struct.pack("<BBiiIII", 1, TILE, origin_x, origin_z,
                             len(cols_with), len(tile_cols),
                             int((segments["code"] == 0).sum())),
        bitmap.tobytes(),
        counts.astype(np.uint8).tobytes(),
        segments["depth"].astype("<u2").tobytes(),
        segments["length"].astype(np.uint8).tobytes(),
        segments["code"].astype("<u2").tobytes(),
        rgb_bytes,
    ])
    return gzip.compress(raw, 9, mtime=0)


def render_region_file(args):
    name, radius, dry_run = args
    m = re.match(r"r\.(-?\d+)\.(-?\d+)\.mca", name)
    rx, rz = int(m.group(1)), int(m.group(2))
    surf, present, segments, stats = extract_region(REGIONS / name, radius)
    tiles = []
    if segments is None or len(segments["col"]) == 0:
        return name, stats, tiles
    col = segments["col"]
    gz, gx = col // 512, col % 512
    tile_id = (gz // TILE) * SUB + (gx // TILE)
    order = np.lexsort((segments["depth"], (gz % TILE) * TILE + (gx % TILE),
                        tile_id))
    seg = {k: v[order] for k, v in segments.items()}
    tile_id = tile_id[order]
    local_col = ((gz % TILE) * TILE + (gx % TILE))[order]
    for tid in np.unique(tile_id):
        tz, tx = divmod(int(tid), SUB)
        sel = tile_id == tid
        sub = {k: v[sel] for k, v in seg.items()}
        blob = encode_tile(sub, local_col[sel],
                           rx * 512 + tx * TILE, rz * 512 + tz * TILE)
        entry = {"region": [rx, rz], "tile": [tx, tz],
                 "block_origin": [rx * 512 + tx * TILE, rz * 512 + tz * TILE],
                 "columns_with_segments": int(len(np.unique(local_col[sel]))),
                 "segments": int(sel.sum()), "bytes": len(blob)}
        if not dry_run:
            out_dir = COLUMNS / f"r.{rx}.{rz}"
            out_dir.mkdir(parents=True, exist_ok=True)
            p = out_dir / f"{tx}_{tz}_col.bin.gz"
            p.write_bytes(blob)
            entry["file"] = f"columns/r.{rx}.{rz}/{p.name}"
        tiles.append(entry)
    stats["tiles"] = len(tiles)
    stats["bytes"] = sum(t["bytes"] for t in tiles)
    return name, stats, tiles


def main():
    args = sys.argv[1:]
    if "--preview" in args:
        return make_preview()
    radius, dry_run, force, only = 3, False, False, None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--radius":
            radius = int(args[i + 1]); i += 2
        elif a == "--regions":
            only = []
            i += 1
            while i < len(args) and not args[i].startswith("--"):
                only.append(args[i] if args[i].endswith(".mca")
                            else args[i] + ".mca")
                i += 1
        elif a == "--dry-run":
            dry_run = True; i += 1
        elif a == "--force":
            force = True; i += 1
        else:
            i += 1
    t0 = time.time()
    state = {}
    if STATE.exists() and not force and not only:
        try:
            state = json.loads(STATE.read_text())
        except Exception:
            state = {}
    names = only or sorted(p.name for p in REGIONS.glob("r.*.*.mca"))
    todo, kept = [], {}
    for name in names:
        p = REGIONS / name
        meta = {"size": p.stat().st_size, "mtime": int(p.stat().st_mtime),
                "radius": radius}
        known = state.get(name)
        if known and all(known.get(k) == meta[k] for k in meta) and not dry_run:
            kept[name] = known.get("tiles", [])
        else:
            todo.append((name, meta))
    log(f"{len(names)} régions, {len(todo)} à (re)générer, rayon {radius}"
        + (" (dry-run)" if dry_run else ""))
    all_tiles, totals = [], Counter()
    for tiles in kept.values():
        all_tiles.extend(tiles)
    if todo:
        with ProcessPoolExecutor(max_workers=3) as ex:
            for name, stats, tiles in ex.map(
                    render_region_file,
                    [(n, radius, dry_run) for n, _ in todo]):
                meta = dict(todo)[name]
                if not dry_run and not only:
                    state[name] = {**meta, "stats": stats, "tiles": tiles,
                                   "rendered_at": datetime.now(timezone.utc).isoformat()}
                all_tiles.extend(tiles)
                totals.update({k: v for k, v in stats.items()
                               if isinstance(v, int)})
                log(f"  {name} : {stats.get('columns', 0)} colonnes, "
                    f"{stats.get('segments', 0)} segments, "
                    f"{stats.get('tiles', 0)} tuiles, "
                    f"{stats.get('bytes', 0) / 1024:.0f} Kio")
    if not dry_run and not only:
        STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    all_tiles.sort(key=lambda t: (t["region"], t["tile"]))
    total_bytes = sum(t["bytes"] for t in all_tiles)
    if not dry_run and not only:
        manifest = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dimension": "overworld",
            "tile_blocks": TILE,
            "format": "COL1 gzip, voir COLONNES.md ; segments sous-surface "
                      "visibles, dessus implicite via tuiles voxel/tex, "
                      "intervalles non couverts = remplissage opaque",
            "radius": radius,
            "code_filler": CODE_FILLER,
            "code_air": CODE_AIR,
            "tile_count": len(all_tiles),
            "total_bytes": total_bytes,
            "tiles": all_tiles,
        }
        MANIFEST.write_text(json.dumps(manifest, indent=1, ensure_ascii=False))
    sizes = np.array([t["bytes"] for t in all_tiles], dtype=np.float64)
    if len(sizes):
        log(f"Terminé en {time.time() - t0:.0f}s — {len(all_tiles)} tuiles, "
            f"{total_bytes / 1048576:.1f} Mio, par tuile médiane "
            f"{np.median(sizes) / 1024:.1f} Kio, p95 "
            f"{np.percentile(sizes, 95) / 1024:.1f} Kio, max "
            f"{sizes.max() / 1024:.1f} Kio ; segments {totals['segments']}, "
            f"dont air {totals['air_segments']}, secours couleur "
            f"{totals['fallback_segments']}")
    return 0


# ------------------------------------------------------------------ aperçu
def decode_tile(path):
    raw = gzip.decompress(Path(path).read_bytes())
    assert raw[:4] == b"COL1"
    _v, _t, ox, oz, ncols, nsegs, nfb = struct.unpack_from("<BBiiIII", raw, 4)
    off = 4 + struct.calcsize("<BBiiIII")
    bitmap = np.frombuffer(raw[off:off + 2048], dtype=np.uint8); off += 2048
    cols = np.where(np.unpackbits(bitmap, bitorder="little"))[0][:ncols]
    counts = np.frombuffer(raw[off:off + ncols], dtype=np.uint8); off += ncols
    depths = np.frombuffer(raw[off:off + 2 * nsegs], dtype="<u2"); off += 2 * nsegs
    lengths = np.frombuffer(raw[off:off + nsegs], dtype=np.uint8); off += nsegs
    codes = np.frombuffer(raw[off:off + 2 * nsegs], dtype="<u2"); off += 2 * nsegs
    rgbs = np.frombuffer(raw[off:off + 3 * nfb], dtype=np.uint8).reshape(-1, 3)
    out = {}
    i = j = 0
    for c, n in zip(cols, counts):
        segs = []
        for _ in range(n):
            code = int(codes[i])
            rgb = tuple(rgbs[j]) if code == 0 else None
            j += code == 0
            segs.append((int(depths[i]), int(lengths[i]), code, rgb))
            i += 1
        out[(ox + c % TILE, oz + c // TILE)] = segs
    return out


def make_preview():
    """Rendu isométrique texturé d'une zone 40x40 centrée sur
    --preview X Z (défaut 0 0), depuis les tuiles
    voxel/tex (dessus) + colonnes (murs). Zone x 0..47, z 88..135."""
    atlas = Image.open(BASE / "textures" / "atlas.png").convert("RGBA")
    sets = _ATLAS["sets"]
    cells = _ATLAS["cells"]

    def cell_img(cell, shade):
        cx, cy = (cell % 32) * 16, (cell // 32) * 16
        im = atlas.crop((cx, cy, cx + 16, cy + 16)).copy()
        if shade != 1.0:
            arr = np.asarray(im).astype(np.float32)
            arr[:, :, :3] *= shade
            im = Image.fromarray(arr.astype(np.uint8), "RGBA")
        return im

    cx, cz = (int(a) for a in (sys.argv[sys.argv.index('--preview')+1:
            sys.argv.index('--preview')+3] or [0, 0])) \
        if len(sys.argv) > sys.argv.index('--preview') + 2 else (0, 0)
    x0, x1, z0, z1 = cx - 20, cx + 20, cz - 20, cz + 20
    def load_surface():
        surf = {}
        for rz in range(z0 // 512, (z1 - 1) // 512 + 1):
            for rx in range(x0 // 512, (x1 - 1) // 512 + 1):
                for tz in range(SUB):
                    for tx in range(SUB):
                        base = BASE / "voxel" / f"r.{rx}.{rz}" / f"{tx}_{tz}"
                        if not Path(str(base) + "_color.png").exists():
                            continue
                        col = np.asarray(Image.open(str(base) + "_color.png").convert("RGBA"))
                        dat = np.asarray(Image.open(str(base) + "_data.png").convert("RGB")).astype(np.int32)
                        tex = np.asarray(Image.open(str(base) + "_tex.png").convert("RGB")).astype(np.int32)
                        ids = tex[:, :, 0] + 256 * tex[:, :, 1]
                        v = dat[:, :, 0] + np.where(dat[:, :, 1] > 0, 256, 0)
                        for py in range(TILE):
                            for px in range(TILE):
                                if col[py, px, 3]:
                                    surf[(rx * 512 + tx * TILE + px,
                                          rz * 512 + tz * TILE + py)] = (
                                        int(v[py, px]) - 65, int(ids[py, px]),
                                        tuple(col[py, px, :3]))
        return surf

    surf = load_surface()
    cols = {}
    for rz in range(z0 // 512, (z1 - 1) // 512 + 1):
        for rx in range(x0 // 512, (x1 - 1) // 512 + 1):
            for p in sorted(COLUMNS.glob(f"r.{rx}.{rz}/*_col.bin.gz")):
                cols.update(decode_tile(p))
    # cubes à dessiner : (x, y, z, code, rgb) dessus + segments, remplissage exclu
    cubes = []
    for (x, z), (y, code, rgb) in surf.items():
        if x0 <= x < x1 and z0 <= z < z1:
            cubes.append((x, y, z, code, rgb))
            for depth, length, scode, srgb in cols.get((x, z), []):
                if scode == CODE_AIR:
                    continue
                for k in range(length):
                    cubes.append((x, y - depth - k, z, scode, srgb))
    # occupation opaque : cubes explicites + remplissage implicite
    # (intervalles non couverts entre segments, sauf segments AIR, et
    # sous le segment le plus bas), comme le client devra le faire.
    explicit = {(x, y, z): code for x, y, z, code, _r in cubes}
    air_y = {}
    lowest_y = {}
    for (x, z), (y, _c, _r) in surf.items():
        segs = cols.get((x, z), [])
        air_y[(x, z)] = {y - d - k for d, l, c, _rgb in segs
                         if c == CODE_AIR for k in range(l)}
        lowest_y[(x, z)] = y - max((d + l - 1 for d, l, _c, _rgb in segs),
                                   default=0)
    def is_opaque(x, y, z):
        code = explicit.get((x, y, z))
        if code is not None:
            return code == 0 or SET_FLAGS[code] == 0
        s = surf.get((x, z))
        if s is None or y > s[0]:
            return False
        return y not in air_y.get((x, z), ())
    y_floor = int(np.median([s[0] for (x, z), s in surf.items()
                             if x0 <= x < x1 and z0 <= z < z1])) - 30
    # remplissage exposé : dessiné en matériau neutre (sinon trous dans
    # les intérieurs/falaises), comme le client devra le faire
    filler = []
    for (x, z), (y, _c, _r) in surf.items():
        if not (x0 <= x < x1 and z0 <= z < z1):
            continue
        for fy in range(y_floor, y):
            if (x, fy, z) in explicit or fy in air_y.get((x, z), ()):
                continue
            if not all(is_opaque(x + dx, fy + dy, z + dz)
                       for dx, dy, dz in ((1, 0, 0), (-1, 0, 0), (0, 1, 0),
                                          (0, -1, 0), (0, 0, 1), (0, 0, -1))):
                filler.append((x, fy, z, 0, (112, 102, 92)))
    cubes = [c for c in cubes if c[1] >= y_floor] + filler
    W, H = 1400, 1000
    S = 11  # demi-largeur de cube à l'écran
    y_ref = int(np.median([s[0] for (x, z), s in surf.items()
                           if x0 <= x < x1 and z0 <= z < z1]))
    def proj(x, y, z):
        return (W / 2 + ((x - x0) - (z - z0)) * S,
                90 + ((x - x0) + (z - z0)) * S / 2 - (y - y_ref) * S)
    cache = {}
    def face_tex(code, rgb, which, shade):
        key = (code, rgb, which, shade)
        if key not in cache:
            if code and code != CODE_AIR:
                cache[key] = np.asarray(
                    cell_img(sets[code - 1][which], shade)).astype(np.float32)
            else:
                c = [int(v * shade) for v in (rgb or (160, 160, 160))] + [255]
                cache[key] = np.tile(np.array(c, dtype=np.float32), (16, 16, 1))
        return cache[key]
    # faces : (sommets bloc, uv, which, shade, code, rgb, translucide)
    faces = []
    for x, y, z, code, rgb in cubes:
        trans = bool(code and SET_FLAGS[code] & 2)
        if not is_opaque(x, y + 1, z):
            faces.append(([(x, y + 1, z), (x + 1, y + 1, z),
                           (x + 1, y + 1, z + 1), (x, y + 1, z + 1)],
                          [(0, 0), (1, 0), (1, 1), (0, 1)], "top", 1.0,
                          code, rgb, trans))
        if not is_opaque(x, y, z + 1):
            faces.append(([(x, y, z + 1), (x + 1, y, z + 1),
                           (x + 1, y + 1, z + 1), (x, y + 1, z + 1)],
                          [(0, 1), (1, 1), (1, 0), (0, 0)], "side", 0.8,
                          code, rgb, trans))
        if not is_opaque(x + 1, y, z):
            faces.append(([(x + 1, y, z + 1), (x + 1, y, z),
                           (x + 1, y + 1, z), (x + 1, y + 1, z + 1)],
                          [(0, 1), (1, 1), (1, 0), (0, 0)], "side", 0.62,
                          code, rgb, trans))
        if not is_opaque(x, y - 1, z):
            faces.append(([(x, y, z + 1), (x + 1, y, z + 1),
                           (x + 1, y, z), (x, y, z)],
                          [(0, 1), (1, 1), (1, 0), (0, 0)], "bottom", 0.5,
                          code, rgb, trans))
        if not is_opaque(x, y, z - 1):
            faces.append(([(x + 1, y, z), (x, y, z),
                           (x, y + 1, z), (x + 1, y + 1, z)],
                          [(0, 1), (1, 1), (1, 0), (0, 0)], "side", 0.8,
                          code, rgb, trans))
        if not is_opaque(x - 1, y, z):
            faces.append(([(x, y, z), (x, y, z + 1),
                           (x, y + 1, z + 1), (x, y + 1, z)],
                          [(0, 1), (1, 1), (1, 0), (0, 0)], "side", 0.62,
                          code, rgb, trans))
    frame = np.zeros((H, W, 4), dtype=np.float32)
    frame[:, :] = (24, 24, 28, 255)
    zbuf = np.full((H, W), -1e9, dtype=np.float32)
    def raster(face, write_depth):
        verts, uvs, which, shade, code, rgb, _t = face
        tex = face_tex(code, rgb, which, shade)
        pts = [proj(*v) for v in verts]
        deps = [sum(v) for v in verts]
        for tri in ((0, 1, 2), (0, 2, 3)):
            (ax, ay), (bx, by), (cx, cy) = (pts[i] for i in tri)
            minx = max(0, int(np.floor(min(ax, bx, cx))))
            maxx = min(W - 1, int(np.ceil(max(ax, bx, cx))))
            miny = max(0, int(np.floor(min(ay, by, cy))))
            maxy = min(H - 1, int(np.ceil(max(ay, by, cy))))
            if minx > maxx or miny > maxy:
                continue
            yy, xx = np.mgrid[miny:maxy + 1, minx:maxx + 1]
            den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
            if abs(den) < 1e-9:
                continue
            w0 = ((by - cy) * (xx - cx) + (cx - bx) * (yy - cy)) / den
            w1 = ((cy - ay) * (xx - cx) + (ax - cx) * (yy - cy)) / den
            w2 = 1 - w0 - w1
            inside = (w0 >= -0.001) & (w1 >= -0.001) & (w2 >= -0.001)
            if not inside.any():
                continue
            dep = w0 * deps[tri[0]] + w1 * deps[tri[1]] + w2 * deps[tri[2]]
            u = w0 * uvs[tri[0]][0] + w1 * uvs[tri[1]][0] + w2 * uvs[tri[2]][0]
            v = w0 * uvs[tri[0]][1] + w1 * uvs[tri[1]][1] + w2 * uvs[tri[2]][1]
            tu = np.clip((u * 16).astype(int), 0, 15)
            tv = np.clip((v * 16).astype(int), 0, 15)
            sample = tex[tv, tu]
            sub_z = zbuf[miny:maxy + 1, minx:maxx + 1]
            hit = inside & (dep > sub_z) & (sample[:, :, 3] >= 128)
            if not hit.any():
                continue
            sub_f = frame[miny:maxy + 1, minx:maxx + 1]
            if write_depth:
                sub_f[hit] = sample[hit]
                sub_z[hit] = dep[hit]
            else:
                a = (sample[:, :, 3:4] / 255.0)
                blended = sample[:, :, :3] * a + sub_f[:, :, :3] * (1 - a)
                sub_f[:, :, :3] = np.where(hit[:, :, None], blended,
                                           sub_f[:, :, :3])
    for face in faces:
        if not face[6]:
            raster(face, True)
    for face in sorted((f for f in faces if f[6]),
                       key=lambda f: sum(sum(v) for v in f[0])):
        raster(face, False)
    img = Image.fromarray(np.clip(frame, 0, 255).astype(np.uint8), "RGBA")
    out = BASE / "columns-preview.png"
    img.save(out)
    log(f"Aperçu : {out} ({len(cubes)} cubes dessinés)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
