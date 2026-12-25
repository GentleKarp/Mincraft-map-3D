#!/usr/bin/env python3
"""Textures bloc par bloc pour le zoom voxel de la carte 3D Minecraft.

Lecture seule : fichiers region/*.mca de votre monde, client Minecraft et
jars de mods fournis localement (voir config.py). Aucun accès
serveur, aucune redistribution : les textures extraites restent
sur votre machine, pour votre usage personnel.

Produit :
  textures/atlas.png          atlas RGBA, cellules 16x16, grille 32 colonnes
  textures/atlas-index.json   cellules, jeux de textures par bloc, stats
  voxel/r.{rx}.{rz}/{tx}_{tz}_tex.png    RGB 128x128 : R/G = id du jeu
                              de textures (R + 256*G), B = drapeaux rendu
                              (1 = alpha-test, 2 = translucide/eau)
  voxel/r.{rx}.{rz}/{tx}_{tz}_tex2.png   idem couche 2 (si elle existe)
  textures-manifest.json      tuiles + tailles des fichiers tex
  textures-preview.png        aperçu texturé de contrôle

L'id 0 = pas de texture résolue : l'app garde la couleur unie existante.
Présence d'une colonne : alpha du *_color.png, comme avant.

Usage : python3 build_textures.py [--preview-only]
"""
import io
import json
import re
import struct
import sys
import time
import zipfile
import zlib
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image

from config import OUT as BASE, REGIONS, SCRIPT_DIR  # noqa: E402
from config import CLIENT_JAR as CLIENT, MODS_DIR as MODS  # noqa: E402
VOXEL = BASE / "voxel"
TEXDIR = BASE / "textures"
TILE = 128
SUB = 4
ATLAS_COLS = 32
CELL = 16

sys.path.insert(0, str(SCRIPT_DIR))
from build_tiles import NBT, unpack_heightmap  # noqa: E402
from build_voxel_tiles import decode_section_indices, png_bytes  # noqa: E402

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

# ------------------------------------------------- parsing chunk (propriétés)
def parse_palette_entry_props(r):
    name = "minecraft:air"
    props = {}
    while True:
        t = r.u1()
        if t == 0:
            break
        fn = r.string()
        if fn == "Name" and t == 8:
            name = r.string()
        elif fn == "Properties" and t == 10:
            while True:
                tt = r.u1()
                if tt == 0:
                    break
                k = r.string()
                if tt == 8:
                    props[k] = r.string()
                else:
                    r.skip(tt)
        else:
            r.skip(t)
    if props:
        name += "[" + ",".join(f"{k}={props[k]}" for k in sorted(props)) + "]"
    return name

def parse_section_props(r):
    y = None; palette = None; data = None
    while True:
        t = r.u1()
        if t == 0:
            break
        name = r.string()
        if name == "Y" and t == 1:
            y = struct.unpack_from(">b", r.b, r.p)[0]; r.p += 1
        elif name == "block_states" and t == 10:
            while True:
                tt = r.u1()
                if tt == 0: break
                bn = r.string()
                if bn == "palette" and tt == 9:
                    et = r.u1(); n = r.i4(); palette = []
                    for _ in range(n):
                        palette.append(parse_palette_entry_props(r)
                                       if et == 10 else (r.skip(et), "minecraft:air")[1])
                elif bn == "data" and tt == 12:
                    data = r.long_array()
                else:
                    r.skip(tt)
        else:
            r.skip(t)
    if y is None or not palette:
        return None
    return (y, palette, data)

def parse_chunk_tex(raw):
    r = NBT(raw)
    if r.u1() != 10:
        return None
    r.string()
    status = None; ws = None; nl = None; sections = []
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
                else:
                    r.skip(tt)
        elif name == "sections" and t == 9:
            et = r.u1(); n = r.i4()
            for _ in range(n):
                sections.append(parse_section_props(r) if et == 10
                                else (r.skip(et), None)[1])
        else:
            r.skip(t)
    return status, ws, nl, [s for s in sections if s]

def extract_region_blocks(path):
    """Arrays 512x512 d'indices locaux de blocs (surface + couche 2),
    liste locale des clés de blocs, compteurs de colonnes par clé."""
    data = Path(path).read_bytes()
    keys = []
    key_id = {}
    def kid(k):
        i = key_id.get(k)
        if i is None:
            i = len(keys); key_id[k] = i; keys.append(k)
        return i
    idx1 = np.full((512, 512), -1, dtype=np.int32)
    idx2 = np.full((512, 512), -1, dtype=np.int32)
    counts1 = Counter(); counts2 = Counter()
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
        status, ws, nl, sections = parsed
        if status != "minecraft:full" or ws is None:
            continue
        cx, cz = cidx % 32, cidx // 32
        sec_by_y = {s[0]: s for s in sections}
        sec_cache = {}
        def section_arrays(sy):
            if sy not in sec_cache:
                sec = sec_by_y.get(sy)
                if sec is None:
                    sec_cache[sy] = None
                else:
                    _, palette, sdata = sec
                    local = np.array([kid(p) for p in palette], dtype=np.int32)
                    sec_cache[sy] = (local, decode_section_indices(palette, sdata))
            return sec_cache[sy]
        hm = unpack_heightmap(ws)
        nlm = unpack_heightmap(nl) if nl else None
        base_x, base_z = cx * 16, cz * 16
        lx = np.tile(np.arange(16), 16)
        lz = np.repeat(np.arange(16), 16)
        def fill(values, out, counts, only_diff_from=None):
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
                local, indices = arr
                bi = ((y[sel] % 16) * 16 + lz[sel]) * 16 + lx[sel]
                vals = local[indices[bi]]
                out[base_z + lz[sel], base_x + lx[sel]] = vals
                for k, c in Counter(vals.tolist()).items():
                    counts[keys[k]] += c
        fill(hm, idx1, counts1)
        if nlm is not None:
            fill(nlm, idx2, counts2, only_diff_from=hm)
    return keys, idx1, idx2, counts1, counts2

# ------------------------------------------------------------ assets / modèles
class Assets:
    """Index chemin -> jar. Client d'abord, puis mods (un mod peut
    surcharger le vanilla, pas un autre mod)."""
    def __init__(self):
        self.index = {}
        self.zips = {}
        jars = [CLIENT] + sorted(MODS.glob("*.jar"))
        for jar in jars:
            try:
                z = zipfile.ZipFile(jar)
            except Exception:
                continue
            self.zips[str(jar)] = z
            is_client = jar == CLIENT
            for n in z.namelist():
                if not n.startswith("assets/"):
                    continue
                if n not in self.index or (not is_client and
                                           self.index[n] == str(CLIENT)):
                    self.index[n] = str(jar)
        self.json_cache = {}
    def read(self, path):
        jar = self.index.get(path)
        if jar is None:
            return None
        try:
            return self.zips[jar].read(path)
        except Exception:
            return None
    def json(self, path):
        if path not in self.json_cache:
            raw = self.read(path)
            try:
                self.json_cache[path] = json.loads(raw) if raw else None
            except Exception:
                self.json_cache[path] = None
        return self.json_cache[path]
    def exists(self, path):
        return path in self.index

def split_key(key):
    m = re.match(r"([^[]+)(?:\[(.*)\])?$", key)
    name = m.group(1)
    props = {}
    if m.group(2):
        for part in m.group(2).split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                props[k] = v
    if ":" in name:
        ns, short = name.split(":", 1)
    else:
        ns, short = "minecraft", name
    return ns, short, props

def ref_path(ref, default_ns, kind):
    """Référence modèle/texture -> chemin assets."""
    if ":" in ref:
        ns, path = ref.split(":", 1)
    else:
        ns, path = default_ns, ref
    if kind == "model":
        return f"assets/{ns}/models/{path}.json", ns
    return f"assets/{ns}/textures/{path}.png", ns

def conditions_match(cond, props):
    """cond : dict propriété -> 'a|b' ou {'OR':[...]}. Retourne
    (match, nombre de conditions satisfaites)."""
    if not isinstance(cond, dict):
        return True, 0
    if "OR" in cond:
        for sub in cond["OR"]:
            ok, n = conditions_match(sub, props)
            if ok:
                return True, n
        return False, 0
    if "AND" in cond:
        total = 0
        for sub in cond["AND"]:
            ok, n = conditions_match(sub, props)
            if not ok:
                return False, 0
            total += n
        return True, total
    n = 0
    for k, v in cond.items():
        vals = str(v).split("|")
        if props.get(k) not in vals:
            return False, 0
        n += 1
    return True, n

def pick_variant(bs, props):
    """Retourne (model_ref, rotation_x, rotation_y) ou None."""
    if not isinstance(bs, dict):
        return None
    if "variants" in bs and isinstance(bs["variants"], dict):
        best = None
        for cond_str, val in bs["variants"].items():
            cond = {}
            if cond_str:
                for part in cond_str.split(","):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        cond[k] = v
            ok, n = conditions_match(cond, props)
            if not ok:
                continue
            # variante la plus spécifique qui matche
            score = (n, len(cond))
            if best is None or score > best[0]:
                best = (score, val)
        if best is None:
            return None
        val = best[1]
        if isinstance(val, list):
            val = val[0] if val else None
        if isinstance(val, dict) and "model" in val:
            return val["model"], val.get("x", 0), val.get("y", 0)
        return None
    if "multipart" in bs and isinstance(bs["multipart"], list):
        for part in bs["multipart"]:
            if not isinstance(part, dict):
                continue
            ok, _ = conditions_match(part.get("when", {}), props)
            if not ok:
                continue
            apply = part.get("apply")
            if isinstance(apply, list):
                apply = apply[0] if apply else None
            if isinstance(apply, dict) and "model" in apply:
                return apply["model"], apply.get("x", 0), apply.get("y", 0)
    return None

def resolve_model(assets, ref, default_ns, depth=0):
    """Fusionne parent/enfant : textures + elements."""
    if depth > 12 or not ref:
        return None
    path, ns = ref_path(ref, default_ns, "model")
    model = assets.json(path)
    if not isinstance(model, dict):
        return None
    textures = {}
    elements = None
    parent = model.get("parent")
    if parent and not parent.startswith("builtin/"):
        pm = resolve_model(assets, parent, ns, depth + 1)
        if pm:
            textures.update(pm["textures"])
            elements = pm["elements"]
    if isinstance(model.get("textures"), dict):
        textures.update(model["textures"])
    if isinstance(model.get("elements"), list):
        elements = model["elements"]
    return {"textures": textures, "elements": elements, "ns": ns}

def resolve_texture_var(textures, value, depth=0):
    if not isinstance(value, str) or depth > 8:
        return None
    if value.startswith("#"):
        return resolve_texture_var(textures, textures.get(value[1:]), depth + 1)
    return value

# Teintes fixes (biome plaine) appliquées aux textures en niveaux de gris
TINTS = {
    "grass": (0x91, 0xBD, 0x59),
    "foliage": (0x77, 0xAB, 0x2F),
    "water": (0x3F, 0x76, 0xE4),
    "spruce": (0x61, 0x99, 0x61),
    "birch": (0x80, 0xA7, 0x55),
    "redstone": (0xFF, 0x00, 0x00),
}

def tint_for(block_short, tex_ref):
    base = tex_ref.split("/")[-1]
    if "water" in base:
        return "water"
    if base in ("grass_block_top", "grass", "fern", "tall_grass",
                "large_fern", "potted_fern") or base.endswith("_grass_top"):
        return "grass"
    if "spruce_leaves" in base:
        return "spruce"
    if "birch_leaves" in base:
        return "birch"
    if "leaves" in base or base in ("vine", "lily_pad", "sugar_cane") \
            or "stem" in base:
        return "foliage"
    if "redstone_dust" in base:
        return "redstone"
    if "leaves" in block_short or "grass" in block_short:
        return "foliage"
    return "grass"

def face_area(face):
    uv = face.get("uv") if isinstance(face, dict) else None
    if isinstance(uv, list) and len(uv) == 4:
        return abs(uv[2] - uv[0]) * abs(uv[3] - uv[1])
    return 256

def resolve_block_textures(assets, key):
    """-> dict {top, side, bottom} de (chemin_texture, teinte|None),
    ou None si rien de résolu."""
    ns, short, props = split_key(key)
    if short in ("air", "cave_air", "void_air"):
        return None
    special = {
        "water": "minecraft:block/water_still",
        "lava": "minecraft:block/lava_still",
        "fire": "minecraft:block/fire_0",
        "soul_fire": "minecraft:block/soul_fire_0",
        "nether_portal": "minecraft:block/nether_portal",
        "end_portal": "minecraft:block/end_portal",
        "end_gateway": "minecraft:block/end_portal",
    }
    faces = {}
    if short in special:
        ref = special[short]
        tint = "water" if short == "water" else None
        return {f: (f"assets/minecraft/textures/{ref.split(':',1)[1]}.png", tint)
                for f in ("top", "side", "bottom")}
    bs = assets.json(f"assets/{ns}/blockstates/{short}.json")
    picked = pick_variant(bs, props) if bs else None
    if picked:
        model_ref, rot_x, _rot_y = picked
        model = resolve_model(assets, model_ref, ns)
        if model:
            textures = model["textures"]
            elements = model["elements"] or []
            by_dir = {}
            for el in elements:
                if not isinstance(el, dict):
                    continue
                el_faces = el.get("faces")
                if not isinstance(el_faces, dict):
                    continue
                for direction, face in el_faces.items():
                    if not isinstance(face, dict):
                        continue
                    ref = resolve_texture_var(textures, face.get("texture"))
                    if not ref:
                        continue
                    area = face_area(face)
                    if direction not in by_dir or area > by_dir[direction][0]:
                        tint = tint_for(short, ref) if "tintindex" in face else None
                        by_dir[direction] = (area, ref, tint)
            def get(*dirs):
                for d in dirs:
                    if d in by_dir:
                        return by_dir[d][1], by_dir[d][2]
                return None
            faces["top"] = get("up")
            faces["bottom"] = get("down")
            faces["side"] = get("north", "east", "south", "west")
            # rotations de variante / axe : le dessus devient un côté
            if rot_x in (90, 270) or props.get("axis") in ("x", "z"):
                if faces["side"]:
                    faces["top"] = faces["side"]
            if not any(faces.values()):
                # modèle sans éléments (cross, crop…) : variables textures
                for var in ("all", "cross", "crop", "texture", "particle",
                            "top", "side", "end", "plant"):
                    ref = resolve_texture_var(textures, textures.get(var))
                    if ref:
                        tint = tint_for(short, ref) if var in (
                            "cross", "crop", "plant") else None
                        faces = {"top": (ref, tint), "side": (ref, tint),
                                 "bottom": (ref, tint)}
                        break
    if not any(faces.values()):
        if short in special:
            ref = special[short]
            tint = "water" if short == "water" else None
            faces = {"top": (ref, tint), "side": (ref, tint),
                     "bottom": (ref, tint)}
        else:
            for cand in (f"block/{short}", f"block/{short}_top",
                         f"block/{short}_side", f"item/{short}"):
                path, _ = ref_path(cand, ns, "texture")
                if assets.exists(path):
                    ref = f"{ns}:{cand}"
                    faces = {"top": (ref, None), "side": (ref, None),
                             "bottom": (ref, None)}
                    break
    out = {}
    for face_name in ("top", "side", "bottom"):
        item = faces.get(face_name) or faces.get("side") or faces.get("top")
        if not item:
            return None
        ref, tint = item
        path, _ = ref_path(ref, ns, "texture")
        if not assets.exists(path):
            # texture déclarée mais absente des jars : secours nom du bloc
            alt = f"assets/{ns}/textures/block/{short}.png"
            if assets.exists(alt):
                path, tint = alt, None
            else:
                return None
        out[face_name] = (path, tint)
    if props.get("snowy") == "true" and out["top"][0].endswith("grass_block_top.png"):
        snow = f"assets/{ns}/textures/block/snow.png"
        if assets.exists(snow):
            out["top"] = (snow, None)
    return out

# ------------------------------------------------------------------- atlas
def load_cell(assets, path, tint):
    raw = assets.read(path)
    if raw is None:
        return None
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGBA")
    except Exception:
        return None
    w, h = img.size
    if h > w and h % w == 0:
        img = img.crop((0, 0, w, w))       # animation : première image
    elif w != h:
        img = img.crop((0, 0, min(w, h), min(w, h)))
    if img.size != (CELL, CELL):
        img = img.resize((CELL, CELL), Image.NEAREST)
    if tint:
        tr, tg, tb = TINTS[tint]
        arr = np.asarray(img).astype(np.float32)
        arr[:, :, 0] *= tr / 255.0
        arr[:, :, 1] *= tg / 255.0
        arr[:, :, 2] *= tb / 255.0
        img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGBA")
    return img

# ------------------------------------------------------------------- aperçu
def make_preview(set_index, atlas_img, cells_meta):
    """Aperçu texturé : vue du dessus 256x256 blocs autour de l'origine
    (tuiles tex déjà écrites) + zoom x3 sur un quart."""
    # charge les tuiles tex/color autour de (0,0) : régions -1..0
    size = 256
    top = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    for rz in (-1, 0):
        for rx in (-1, 0):
            for tz in range(SUB):
                for tx in range(SUB):
                    ox, oz = rx * 512 + tx * TILE, rz * 512 + tz * TILE
                    if ox + TILE <= -128 or ox >= 128 or oz + TILE <= -128 or oz >= 128:
                        continue
                    base = VOXEL / f"r.{rx}.{rz}" / f"{tx}_{tz}"
                    tex_p = Path(str(base) + "_tex.png")
                    col_p = Path(str(base) + "_color.png")
                    if not tex_p.exists() or not col_p.exists():
                        continue
                    tex = np.asarray(Image.open(tex_p).convert("RGB")).astype(np.int32)
                    col = np.asarray(Image.open(col_p).convert("RGBA"))
                    ids = tex[:, :, 0] + 256 * tex[:, :, 1]
                    for py in range(TILE):
                        for px in range(TILE):
                            if col[py, px, 3] == 0:
                                continue
                            dx, dz = ox + px + 128, oz + py + 128
                            if not (0 <= dx < size and 0 <= dz < size):
                                continue
                            sid = ids[py, px]
                            if sid == 0 or sid not in set_index:
                                top.putpixel((dx, dz), tuple(col[py, px]))
                            else:
                                cell = set_index[sid]["top"]
                                cx, cy = (cell % ATLAS_COLS) * CELL, (cell // ATLAS_COLS) * CELL
                                # moyenne de la cellule : vue du dessus à 1px/bloc
                                top.putpixel((dx, dz), tuple(cells_meta[cell]["avg"]))
    zoom = top.crop((96, 96, 160, 160)).resize((512, 512), Image.NEAREST)
    # vrai zoom texturé : chaque bloc = sa cellule 16x16, zone 32x32
    real = Image.new("RGBA", (512, 512), (0, 0, 0, 255))
    for rz in (-1, 0):
        for rx in (-1, 0):
            for tz in range(SUB):
                for tx in range(SUB):
                    ox, oz = rx * 512 + tx * TILE, rz * 512 + tz * TILE
                    base = VOXEL / f"r.{rx}.{rz}" / f"{tx}_{tz}"
                    tex_p = Path(str(base) + "_tex.png")
                    col_p = Path(str(base) + "_color.png")
                    if not tex_p.exists():
                        continue
                    tex = np.asarray(Image.open(tex_p).convert("RGB")).astype(np.int32)
                    col = np.asarray(Image.open(col_p).convert("RGBA"))
                    ids = tex[:, :, 0] + 256 * tex[:, :, 1]
                    for py in range(TILE):
                        for px in range(TILE):
                            bx, bz = ox + px, oz + py
                            if not (8 <= bx < 40 and 96 <= bz < 128):
                                continue
                            if col[py, px, 3] == 0:
                                continue
                            sid = ids[py, px]
                            dx, dz = (bx - 8) * 16, (bz - 96) * 16
                            if sid and sid in set_index:
                                cell = set_index[sid]["top"]
                                cx, cy = (cell % ATLAS_COLS) * CELL, (cell // ATLAS_COLS) * CELL
                                real.paste(atlas_img.crop((cx, cy, cx + CELL, cy + CELL)),
                                           (dx, dz))
                            else:
                                real.paste(Image.new("RGBA", (16, 16),
                                                     tuple(col[py, px])), (dx, dz))
    out = Image.new("RGBA", (size + 512 + 16, 512), (24, 24, 28, 255))
    out.paste(top.resize((512, 512), Image.NEAREST), (0, 0))
    out.paste(real, (528, 0))
    path = BASE / "textures-preview.png"
    out.save(path)
    return path

# ---------------------------------------------------------------------- main
def main():
    t0 = time.time()
    names = sorted(p.name for p in REGIONS.glob("r.*.*.mca"))
    log(f"{len(names)} régions en cache, extraction des blocs de surface…")
    regions = {}
    counts1 = Counter(); counts2 = Counter()
    with ProcessPoolExecutor(max_workers=4) as ex:
        for name, result in zip(names, ex.map(
                extract_region_blocks, [str(REGIONS / n) for n in names])):
            regions[name] = result
            counts1.update(result[3]); counts2.update(result[4])
    t_extract = time.time() - t0
    all_keys = set(counts1) | set(counts2)
    total_cols = sum(counts1.values()); total_cols2 = sum(counts2.values())
    log(f"Extraction {t_extract:.0f}s — {len(all_keys)} clés de blocs "
        f"(avec propriétés), {total_cols} colonnes surface, "
        f"{total_cols2} couche 2")

    assets = Assets()
    log(f"Assets indexés : {len(assets.index)} fichiers")
    resolved = {}
    unresolved = []
    for key in sorted(all_keys):
        faces = resolve_block_textures(assets, key)
        if faces:
            resolved[key] = faces
        else:
            unresolved.append(key)
    t_resolve = time.time() - t0
    cols_resolved = sum(c for k, c in counts1.items() if k in resolved)
    cols2_resolved = sum(c for k, c in counts2.items() if k in resolved)
    log(f"Résolution {t_resolve - t_extract:.0f}s — {len(resolved)}/"
        f"{len(all_keys)} clés, couverture surface "
        f"{cols_resolved}/{total_cols} colonnes "
        f"({100 * cols_resolved / max(total_cols,1):.2f} %)")

    # cellules d'atlas (texture + teinte) et jeux par bloc
    cell_id = {}
    cells = []          # (path, tint)
    def get_cell(path, tint):
        k = (path, tint)
        if k not in cell_id:
            cell_id[k] = len(cells); cells.append(k)
        return cell_id[k]
    set_id = {}
    sets = []           # dict top/side/bottom/flags, id = index+1
    block_set = {}
    for key, faces in resolved.items():
        ns, short, _ = split_key(key)
        top = get_cell(*faces["top"])
        side = get_cell(*faces["side"])
        bottom = get_cell(*faces["bottom"])
        flags = 2 if short in ("water", "lava") else 0
        skey = (top, side, bottom, flags)
        if skey not in set_id:
            set_id[skey] = len(sets) + 1
            sets.append({"top": top, "side": side, "bottom": bottom,
                         "flags": flags})
        block_set[key] = set_id[skey]
    log(f"{len(cells)} cellules de texture, {len(sets)} jeux de textures")

    # atlas image (+ drapeau alpha-test si la cellule a de la transparence)
    rows = (len(cells) + ATLAS_COLS - 1) // ATLAS_COLS
    atlas = Image.new("RGBA", (ATLAS_COLS * CELL, rows * CELL), (0, 0, 0, 0))
    cells_meta = []
    failed_cells = []
    for i, (path, tint) in enumerate(cells):
        img = load_cell(assets, path, tint)
        if img is None:
            failed_cells.append(path)
            img = Image.new("RGBA", (CELL, CELL), (255, 0, 255, 255))
        x, y = (i % ATLAS_COLS) * CELL, (i // ATLAS_COLS) * CELL
        atlas.paste(img, (x, y))
        arr = np.asarray(img)
        alpha = arr[:, :, 3]
        opaque = alpha > 5
        avg = (arr[:, :, :3][opaque].mean(axis=0).astype(int).tolist()
               if opaque.any() else [0, 0, 0]) + [255]
        cells_meta.append({"texture": path, "tint": tint,
                           "alpha_test": bool((alpha < 250).any()
                                              and (alpha > 5).any()),
                           "avg": avg})
    for s in sets:
        if any(cells_meta[s[f]]["alpha_test"] for f in ("top", "side", "bottom")):
            s["flags"] |= 1
    TEXDIR.mkdir(exist_ok=True)
    atlas_path = TEXDIR / "atlas.png"
    atlas.save(atlas_path, optimize=True)
    log(f"Atlas {atlas.size[0]}x{atlas.size[1]}, "
        f"{atlas_path.stat().st_size/1024:.0f} Kio, "
        f"{len(failed_cells)} cellules illisibles")

    # tuiles tex / tex2
    tiles_meta = []
    tex_bytes = tex2_bytes = 0
    n_tex = n_tex2 = 0
    for name in names:
        m = re.match(r"r\.(-?\d+)\.(-?\d+)\.mca", name)
        rx, rz = int(m.group(1)), int(m.group(2))
        keys, idx1, idx2, _, _ = regions[name]
        lut = np.zeros(max(len(keys), 1), dtype=np.int32)
        flags_lut = np.zeros(max(len(keys), 1), dtype=np.uint8)
        for i, k in enumerate(keys):
            sid = block_set.get(k, 0)
            lut[i] = sid
            if sid:
                flags_lut[i] = sets[sid - 1]["flags"]
        def encode(idx):
            present = idx >= 0
            safe = np.where(present, idx, 0)
            ids = np.where(present, lut[safe], 0)
            out = np.zeros((512, 512, 3), dtype=np.uint8)
            out[:, :, 0] = (ids & 0xFF).astype(np.uint8)
            out[:, :, 1] = ((ids >> 8) & 0xFF).astype(np.uint8)
            out[:, :, 2] = np.where(present, flags_lut[safe], 0)
            return out, present
        enc1, pres1 = encode(idx1)
        enc2, pres2 = encode(idx2)
        out_dir = VOXEL / f"r.{rx}.{rz}"
        for tz in range(SUB):
            for tx in range(SUB):
                sl = (slice(tz * TILE, (tz + 1) * TILE),
                      slice(tx * TILE, (tx + 1) * TILE))
                if not pres1[sl].any():
                    continue
                out_dir.mkdir(parents=True, exist_ok=True)
                entry = {"region": [rx, rz], "tile": [tx, tz]}
                p = out_dir / f"{tx}_{tz}_tex.png"
                p.write_bytes(png_bytes(enc1[sl], "RGB"))
                entry["tex"] = f"voxel/r.{rx}.{rz}/{p.name}"
                entry["tex_bytes"] = p.stat().st_size
                tex_bytes += entry["tex_bytes"]; n_tex += 1
                if pres2[sl].any():
                    p2 = out_dir / f"{tx}_{tz}_tex2.png"
                    p2.write_bytes(png_bytes(enc2[sl], "RGB"))
                    entry["tex2"] = f"voxel/r.{rx}.{rz}/{p2.name}"
                    entry["tex2_bytes"] = p2.stat().st_size
                    tex2_bytes += entry["tex2_bytes"]; n_tex2 += 1
                tiles_meta.append(entry)
    t_tiles = time.time() - t0
    log(f"Tuiles tex : {n_tex} fichiers, {tex_bytes/1048576:.2f} Mio ; "
        f"tex2 : {n_tex2} fichiers, {tex2_bytes/1048576:.2f} Mio")

    # stats blocs sans texture, pondérées colonnes
    unres_stats = sorted(
        ((counts1.get(k, 0) + counts2.get(k, 0), k) for k in unresolved),
        reverse=True)
    top_blocks = counts1.most_common(30)
    index = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "atlas": "textures/atlas.png",
        "atlas_bytes": atlas_path.stat().st_size,
        "cell_px": CELL, "atlas_cols": ATLAS_COLS,
        "atlas_rows": rows,
        "cell_count": len(cells),
        "set_count": len(sets),
        "encoding": "tex PNG RGB : id jeu = R + 256*G (0 = couleur unie), "
                    "B : 1 = alpha-test, 2 = translucide",
        "cells": cells_meta,
        "sets": sets,
        "blocks": {k: block_set.get(k, 0) for k in sorted(all_keys)},
        "stats": {
            "block_keys": len(all_keys),
            "block_keys_resolved": len(resolved),
            "columns_surface": total_cols,
            "columns_surface_textured": cols_resolved,
            "columns_layer2": total_cols2,
            "columns_layer2_textured": cols2_resolved,
            "unresolved": [{"block": k, "columns": c}
                           for c, k in unres_stats],
            "top_surface_blocks": [{"block": k, "columns": c}
                                   for k, c in top_blocks],
            "columns_by_namespace": {
                ns: {"total": sum(c for k, c in counts1.items()
                                  if split_key(k)[0] == ns),
                     "textured": sum(c for k, c in counts1.items()
                                     if split_key(k)[0] == ns
                                     and k in resolved)}
                for ns in sorted({split_key(k)[0] for k in counts1})},
        },
    }
    (TEXDIR / "atlas-index.json").write_text(
        json.dumps(index, indent=1, ensure_ascii=False))
    client_index = {
        "generated_at": index["generated_at"],
        "atlas": "textures/atlas.png", "cell_px": CELL,
        "atlas_cols": ATLAS_COLS, "atlas_rows": rows,
        "encoding": index["encoding"],
        "sets": [[s["top"], s["side"], s["bottom"], s["flags"]]
                 for s in sets],
    }
    (TEXDIR / "atlas-client.json").write_text(
        json.dumps(client_index, separators=(",", ":"), ensure_ascii=False))
    manifest = {
        "generated_at": index["generated_at"],
        "tile_count": len(tiles_meta),
        "tex_files": n_tex, "tex_bytes": tex_bytes,
        "tex2_files": n_tex2, "tex2_bytes": tex2_bytes,
        "tiles": tiles_meta,
    }
    (BASE / "textures-manifest.json").write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False))

    set_index = {i + 1: s for i, s in enumerate(sets)}
    preview = make_preview(set_index, atlas, cells_meta)
    log(f"Aperçu : {preview.name}")
    log(f"Terminé en {time.time()-t0:.0f}s (extraction {t_extract:.0f}s, "
        f"résolution+atlas {t_resolve-t_extract:.0f}s, tuiles "
        f"{t_tiles-t_resolve:.0f}s)")
    print(json.dumps({
        "block_keys": len(all_keys), "resolved": len(resolved),
        "coverage_surface_pct": round(100 * cols_resolved / max(total_cols, 1), 3),
        "coverage_layer2_pct": round(100 * cols2_resolved / max(total_cols2, 1), 3),
        "cells": len(cells), "sets": len(sets),
        "atlas_bytes": atlas_path.stat().st_size,
        "tex_files": n_tex, "tex_bytes": tex_bytes,
        "tex2_files": n_tex2, "tex2_bytes": tex2_bytes,
        "unresolved_top": unres_stats[:20],
    }, ensure_ascii=False, indent=1))
    return 0

if __name__ == "__main__":
    sys.exit(main())
