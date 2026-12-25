#!/usr/bin/env python3
"""Tuiles voxel bloc par bloc (LOD zoom) pour la carte 3D Minecraft.

Lecture seule : n'utilise que les fichiers region/*.mca de votre
monde (MC3D_WORLD). Aucun accès serveur.

Produit, par sous-tuile de 128x128 blocs (4x4 par région de 512) :
  voxel/r.{rx}.{rz}/{tx}_{tz}_color.png   RGBA 128x128, 1 px = 1 bloc,
                                          alpha 0 = colonne absente
  voxel/r.{rx}.{rz}/{tx}_{tz}_data.png    RGB 128x128 :
      R = bits 0-7 de la valeur heightmap brute v (y_surface = v - 65)
      G = bit 8 de v, fois 255 (0 ou 255)
      B = drapeaux/profondeur : 0 = normal, 1..127 = eau, profondeur
          en blocs (plafonnée à 127), 128 = bloc de surface = feuilles,
          129..255 = feuilles + eau impossible (réservé)
  Couche 2 (sous les feuilles), seulement si des colonnes diffèrent :
      {tx}_{tz}_color2.png / {tx}_{tz}_data2.png, mêmes encodages,
      ne contiennent que les colonnes où MOTION_BLOCKING_NO_LEAVES
      diffère de WORLD_SURFACE (ailleurs transparent / noir).

Plus voxel-manifest.json (liste des tuiles non vides, origines, tailles)
et voxel-state.json (incrémental par taille+mtime du .mca).

Usage :
  python3 build_voxel_tiles.py              # génère tout (incrémental)
  python3 build_voxel_tiles.py --force      # tout régénérer
  python3 build_voxel_tiles.py --compare r.0.0 r.-1.-1
      # mesure PNG vs binaire compressé sur ces régions, sans rien écrire
      # dans voxel/ (écrit dans /tmp)
"""
import gzip
import io
import json
import re
import struct
import sys
import time
import zlib
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image

from config import OUT as BASE, REGIONS, SCRIPT_DIR  # noqa: E402
VOXEL = BASE / "voxel"
MANIFEST = BASE / "voxel-manifest.json"
STATE = BASE / "voxel-state.json"
TILE = 128            # blocs par sous-tuile
SUB = 512 // TILE     # 4 sous-tuiles par axe et par région

sys.path.insert(0, str(SCRIPT_DIR))
from build_tiles import NBT, block_color, parse_palette_entry, unpack_heightmap  # noqa: E402

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

# ---------------------------------------------------------------- parsing
def parse_chunk_voxel(raw):
    """(status, ws, no_leaves, ocean_floor, sections) — comme build_tiles
    mais avec MOTION_BLOCKING_NO_LEAVES en plus."""
    from build_tiles import parse_section
    r = NBT(raw)
    if r.u1() != 10:
        return None
    r.string()
    status = None; ws = None; nl = None; of = None; sections = []
    while True:
        t = r.u1()
        if t == 0:
            break
        name = r.string()
        if name == "Status" and t == 8:
            status = r.string()
        elif name == "Heightmaps" and t == 10:
            while True:
                tt = r.u1()
                if tt == 0: break
                hn = r.string()
                if hn == "WORLD_SURFACE" and tt == 12:
                    ws = r.long_array()
                elif hn == "MOTION_BLOCKING_NO_LEAVES" and tt == 12:
                    nl = r.long_array()
                elif hn == "OCEAN_FLOOR" and tt == 12:
                    of = r.long_array()
                else:
                    r.skip(tt)
        elif name == "sections" and t == 9:
            et = r.u1(); n = r.i4()
            for _ in range(n):
                sections.append(parse_section(r) if et == 10 else (r.skip(et), None)[1])
        else:
            r.skip(t)
    return status, ws, nl, of, [s for s in sections if s]

def decode_section_indices(palette, sdata):
    """Indices de palette des 4096 blocs d'une section (ordre y,z,x)."""
    if len(palette) == 1 or sdata is None:
        return np.zeros(4096, dtype=np.int32)
    bits = max(4, (len(palette) - 1).bit_length())
    per = 64 // bits
    longs = np.array([x & ((1 << 64) - 1) for x in sdata], dtype=np.uint64)
    idx = np.arange(4096)
    li = idx // per
    shift = ((idx % per) * bits).astype(np.uint64)
    mask = np.uint64((1 << bits) - 1)
    vals = ((longs[np.minimum(li, len(longs) - 1)] >> shift) & mask).astype(np.int32)
    vals[li >= len(longs)] = 0
    return np.minimum(vals, len(palette) - 1)

def extract_region(path):
    """Retourne dict d'arrays 512x512 : color RGBA, data RGB, color2, data2,
    plus stats. Lignes = z, colonnes = x, origine = coin NW de la région."""
    data = Path(path).read_bytes()
    color = np.zeros((512, 512, 4), dtype=np.uint8)
    dat = np.zeros((512, 512, 3), dtype=np.uint8)
    color2 = np.zeros((512, 512, 4), dtype=np.uint8)
    dat2 = np.zeros((512, 512, 3), dtype=np.uint8)
    chunks_ok = 0
    for idx in range(1024):
        off = int.from_bytes(data[idx * 4:idx * 4 + 3], "big") * 4096
        if not off or not data[idx * 4 + 3]:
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
            parsed = parse_chunk_voxel(raw)
        except Exception:
            continue
        if not parsed:
            continue
        status, ws, nl, of, sections = parsed
        if status != "minecraft:full" or ws is None:
            continue
        cx, cz = idx % 32, idx // 32
        sec_by_y = {s[0]: s for s in sections}
        sec_cache = {}
        def section_arrays(sy):
            if sy not in sec_cache:
                sec = sec_by_y.get(sy)
                if sec is None:
                    sec_cache[sy] = None
                else:
                    _, palette, sdata = sec
                    cols = np.array([block_color(p) for p in palette], dtype=np.uint8)
                    leaves = np.array(["leaves" in p or p.endswith("_leaf")
                                       for p in palette], dtype=bool)
                    water = np.array([p.endswith(":water") for p in palette], dtype=bool)
                    sec_cache[sy] = (palette, decode_section_indices(palette, sdata),
                                     cols, leaves, water)
            return sec_cache[sy]

        hm = unpack_heightmap(ws)
        nlm = unpack_heightmap(nl) if nl else None
        ofm = unpack_heightmap(of) if of else None
        base_x, base_z = cx * 16, cz * 16
        # positions locales des 256 colonnes
        lx = np.tile(np.arange(16), 16)
        lz = np.repeat(np.arange(16), 16)

        def fill(values, out_color, out_data, only_diff_from=None):
            v = values.astype(np.int32)
            valid = v > 0
            if only_diff_from is not None:
                valid &= v != only_diff_from
            if not valid.any():
                return
            y = v - 65
            sy_all = np.floor_divide(y, 16)
            for sy in np.unique(sy_all[valid]):
                sel = valid & (sy_all == sy)
                arr = section_arrays(int(sy))
                if arr is None:
                    continue
                palette, indices, cols, leaves, water = arr
                bi = ((y[sel] % 16) * 16 + lz[sel]) * 16 + lx[sel]
                pi = indices[bi]
                rows = base_z + lz[sel]
                cols_x = base_x + lx[sel]
                rgb = cols[pi].astype(np.float32)
                is_water = water[pi]
                depth = np.zeros(sel.sum(), dtype=np.int32)
                if ofm is not None:
                    depth = np.maximum(0, v[sel] - ofm[sel].astype(np.int32))
                    wd = is_water & (depth > 1)
                    if wd.any():
                        f = np.maximum(0.35, 1.0 - depth[wd] * 0.045)
                        rgb[wd] = rgb[wd] * f[:, None] + \
                            np.array([10, 25, 80], dtype=np.float32) * (1 - f[:, None])
                out_color[rows, cols_x, 0:3] = np.clip(rgb, 0, 255).astype(np.uint8)
                out_color[rows, cols_x, 3] = 255
                vv = v[sel]
                out_data[rows, cols_x, 0] = (vv & 0xFF).astype(np.uint8)
                out_data[rows, cols_x, 1] = np.where(vv > 0xFF, 255, 0).astype(np.uint8)
                flags = np.where(is_water, np.minimum(np.maximum(depth, 1), 127), 0)
                flags = np.where(leaves[pi], 128, flags)
                out_data[rows, cols_x, 2] = flags.astype(np.uint8)

        fill(hm, color, dat)
        if nlm is not None:
            fill(nlm, color2, dat2, only_diff_from=hm)
        chunks_ok += 1
    return {"color": color, "data": dat, "color2": color2, "data2": dat2,
            "chunks": chunks_ok,
            "columns": int((color[:, :, 3] > 0).sum()),
            "columns2": int((color2[:, :, 3] > 0).sum())}

# ---------------------------------------------------------------- formats
def png_bytes(arr, mode):
    buf = io.BytesIO()
    Image.fromarray(arr, mode).save(buf, format="PNG", optimize=True)
    return buf.getvalue()

def binary_bytes(color, dat):
    """Format binaire de comparaison : palette de couleurs + indices +
    hauteurs, le tout gzip. Documenté dans VOXEL.md si retenu."""
    h, w = color.shape[:2]
    present = color[:, :, 3] > 0
    rgb = color[:, :, 0:3].reshape(-1, 3)
    keys = (rgb[:, 0].astype(np.int32) << 16) | (rgb[:, 1].astype(np.int32) << 8) | rgb[:, 2]
    uniq, inv = np.unique(keys[present.reshape(-1)], return_inverse=True)
    pal = np.stack([(uniq >> 16) & 255, (uniq >> 8) & 255, uniq & 255], axis=1).astype(np.uint8)
    idx = np.full(h * w, 255, dtype=np.uint8) if len(uniq) < 255 else \
        np.full(h * w, 65535, dtype=np.uint16)
    idx[present.reshape(-1)] = inv
    v = (dat[:, :, 0].astype(np.int32) |
         np.where(dat[:, :, 1] > 0, 256, 0)).reshape(-1)
    flags = dat[:, :, 2].reshape(-1)
    raw = struct.pack("<HHH", w, h, len(uniq)) + pal.tobytes() + \
        idx.tobytes() + v.astype(np.uint16).tobytes() + flags.tobytes()
    return gzip.compress(raw, 9)

def compare(names):
    for name in names:
        path = REGIONS / (name + ".mca")
        t0 = time.time()
        r = extract_region(path)
        dt = time.time() - t0
        print(f"\n== {name} : {r['chunks']} chunks, {r['columns']} colonnes, "
              f"couche2 {r['columns2']} colonnes, extraction {dt:.1f}s")
        for label, sl in [("région 512", (slice(None), slice(None))),
                          ("sous-tuile 128 (coin NW)", (slice(0, 128), slice(0, 128)))]:
            c, d = r["color"][sl], r["data"][sl]
            c2, d2 = r["color2"][sl], r["data2"][sl]
            pc, pd = len(png_bytes(c, "RGBA")), len(png_bytes(d, "RGB"))
            pc2, pd2 = len(png_bytes(c2, "RGBA")), len(png_bytes(d2, "RGB"))
            pb = len(binary_bytes(c, d))
            print(f"  {label}: PNG couleur {pc/1024:.0f} Kio + data {pd/1024:.0f} Kio "
                  f"= {(pc+pd)/1024:.0f} Kio ; couche2 PNG {(pc2+pd2)/1024:.0f} Kio ; "
                  f"binaire gzip couche1 {pb/1024:.0f} Kio")
        # somme des 16 sous-tuiles
        tot = tot2 = 0
        sizes = []
        for tz in range(SUB):
            for tx in range(SUB):
                sl = (slice(tz * TILE, (tz + 1) * TILE), slice(tx * TILE, (tx + 1) * TILE))
                if (r["color"][sl][:, :, 3] > 0).sum() == 0:
                    continue
                s = len(png_bytes(r["color"][sl], "RGBA")) + len(png_bytes(r["data"][sl], "RGB"))
                s2 = len(png_bytes(r["color2"][sl], "RGBA")) + len(png_bytes(r["data2"][sl], "RGB")) \
                    if (r["color2"][sl][:, :, 3] > 0).any() else 0
                tot += s; tot2 += s2; sizes.append(s)
        if sizes:
            print(f"  16 sous-tuiles PNG : total {(tot+tot2)/1024:.0f} Kio "
                  f"(couche1 {tot/1024:.0f} + couche2 {tot2/1024:.0f}), "
                  f"par tuile min {min(sizes)/1024:.0f} / moy {np.mean(sizes)/1024:.0f} / "
                  f"max {max(sizes)/1024:.0f} Kio, {len(sizes)} tuiles non vides")

# ---------------------------------------------------------------- génération
def render_region_file(name):
    m = re.match(r"r\.(-?\d+)\.(-?\d+)\.mca", name)
    rx, rz = int(m.group(1)), int(m.group(2))
    r = extract_region(REGIONS / name)
    out_dir = VOXEL / f"r.{rx}.{rz}"
    tiles = []
    for tz in range(SUB):
        for tx in range(SUB):
            sl = (slice(tz * TILE, (tz + 1) * TILE), slice(tx * TILE, (tx + 1) * TILE))
            cols = int((r["color"][sl][:, :, 3] > 0).sum())
            if cols == 0:
                continue
            out_dir.mkdir(parents=True, exist_ok=True)
            entry = {"region": [rx, rz], "tile": [tx, tz],
                     "block_origin": [rx * 512 + tx * TILE, rz * 512 + tz * TILE],
                     "columns": cols}
            for suffix, arr, mode in [("color", r["color"][sl], "RGBA"),
                                      ("data", r["data"][sl], "RGB")]:
                p = out_dir / f"{tx}_{tz}_{suffix}.png"
                p.write_bytes(png_bytes(arr, mode))
                entry[suffix] = f"voxel/r.{rx}.{rz}/{p.name}"
                entry[suffix + "_bytes"] = p.stat().st_size
            cols2 = int((r["color2"][sl][:, :, 3] > 0).sum())
            entry["columns2"] = cols2
            if cols2 > 0:
                for suffix, arr, mode in [("color2", r["color2"][sl], "RGBA"),
                                          ("data2", r["data2"][sl], "RGB")]:
                    p = out_dir / f"{tx}_{tz}_{suffix}.png"
                    p.write_bytes(png_bytes(arr, mode))
                    entry[suffix] = f"voxel/r.{rx}.{rz}/{p.name}"
                    entry[suffix + "_bytes"] = p.stat().st_size
            tiles.append(entry)
    return name, r["chunks"], r["columns"], r["columns2"], tiles

def main():
    args = sys.argv[1:]
    if args and args[0] == "--compare":
        compare(args[1:] or ["r.0.0"])
        return 0
    force = "--force" in args
    t0 = time.time()
    state = {}
    if STATE.exists() and not force:
        try:
            state = json.loads(STATE.read_text())
        except Exception:
            state = {}
    names = sorted(p.name for p in REGIONS.glob("r.*.*.mca"))
    todo, kept_tiles = [], {}
    for name in names:
        p = REGIONS / name
        meta = {"size": p.stat().st_size, "mtime": int(p.stat().st_mtime)}
        known = state.get(name)
        if known and known.get("size") == meta["size"] and known.get("mtime") == meta["mtime"]:
            kept_tiles[name] = known.get("tiles", [])
        else:
            todo.append((name, meta))
    log(f"{len(names)} régions en cache, {len(todo)} à (re)générer")
    all_tiles = []
    for tiles in kept_tiles.values():
        all_tiles.extend(tiles)
    if todo:
        with ProcessPoolExecutor(max_workers=4) as ex:
            for name, chunks, cols, cols2, tiles in ex.map(
                    render_region_file, [n for n, _ in todo]):
                meta = dict(todo)[name]
                state[name] = {**meta, "chunks": chunks, "columns": cols,
                               "columns2": cols2, "tiles": tiles,
                               "rendered_at": datetime.now(timezone.utc).isoformat()}
                all_tiles.extend(tiles)
                log(f"  {name} : {chunks} chunks, {cols} colonnes, "
                    f"couche2 {cols2}, {len(tiles)} tuiles")
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    all_tiles.sort(key=lambda t: (t["region"], t["tile"]))
    total_bytes = sum(t.get(k, 0) for t in all_tiles
                      for k in ("color_bytes", "data_bytes", "color2_bytes", "data2_bytes"))
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dimension": "overworld",
        "tile_blocks": TILE,
        "tiles_per_region_axis": SUB,
        "step_blocks": 1,
        "height_encoding": "data PNG RGB : v = R + (G>0 ? 256 : 0) ; "
                           "y du bloc de surface = v - 65 ; alpha couleur 0 = absent",
        "flags_encoding": "canal B du data PNG : 0 normal, 1..127 eau "
                          "(profondeur plafonnée), 128 feuilles",
        "layer2": "color2/data2 : colonnes où MOTION_BLOCKING_NO_LEAVES "
                  "diffère de WORLD_SURFACE (sol sous les feuilles)",
        "tile_count": len(all_tiles),
        "total_bytes": total_bytes,
        "tiles": all_tiles,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=1, ensure_ascii=False))
    log(f"Terminé en {time.time()-t0:.0f}s — {len(all_tiles)} tuiles, "
        f"{total_bytes/1048576:.1f} Mio au total")
    return 0

if __name__ == "__main__":
    sys.exit(main())
