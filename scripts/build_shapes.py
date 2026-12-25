#!/usr/bin/env python3
"""Formes des blocs non pleins (portes, vitres, barrières, dalles,
escaliers, trappes, plantes…) pour la carte 3D Minecraft.

Lecture seule : fichiers region/*.mca de votre monde, client et
jars de mods fournis localement (config.py), atlas existant.
Aucun accès serveur.

Principe : les tuiles voxel/tex/colonnes existantes rendent chaque bloc
comme un cube plein texturé. Ce script ajoute, par tuile 128x128
alignée sur les tuiles voxel, la liste des blocs visibles dont la
forme réelle n'est pas un cube plein, avec l'identifiant d'une forme
du catalogue `shapes-client.json`. Les formes sont extraites des
modèles/blockstates réels du client et des mods (éléments = boîtes en
seizièmes, faces avec texture + UV), rotations de variante et
multipart (connexions barrières/vitres/murets) comprises. Les blocs
sans modèle à éléments (lit, coffre, panneau, bannière, tête :
rendus « builtin/entity » en jeu) reçoivent une forme générique
documentée par famille.

Fichiers produits :
  shapes/r.{rx}.{rz}/{tx}_{tz}_shp.bin.gz  entrées par tuile (SHP1)
  shapes/shapes-client.json                catalogue des formes
  shapes/atlas2.png                        atlas étendu (cellules
                                           existantes + nouvelles)
  shapes-manifest.json, shapes-state.json
  shapes-preview.png                       aperçu iso de contrôle

Format SHP1 : gzip (mtime 0) d'un binaire petit-boutiste :
  en-tête : "SHP1", u8 version=1, u8 taille tuile=128,
            i32 origine_x, i32 origine_z, u32 entrées
  colonnes : u16 par entrée (z_local*128 + x_local)
  profondeurs : u16 par entrée (0 = bloc de surface, sinon distance
            sous y_surface, même convention que COLONNES.md)
  formes : u16 par entrée (index dans shapes-client.json)
  jeux : u16 par entrée (id de jeu de textures de l'atlas, 0 = aucun ;
            sert aux faces génériques -1/-2/-3 et au secours couleur)
Entrées triées par colonne puis profondeur croissante. Une entrée
remplace le cube plein du bloc à cette position ; tout le reste du
rendu (relief, voxel, colonnes) est inchangé.

Usage :
  python3 build_shapes.py            # tout générer (incrémental)
  python3 build_shapes.py --force
  python3 build_shapes.py --preview X Z  # aperçu iso centré X Z
"""
import gzip
import hashlib
import io
import json
import re
import struct
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

from config import OUT as BASE, REGIONS, SCRIPT_DIR  # noqa: E402
SHAPES = BASE / "shapes"
MANIFEST = BASE / "shapes-manifest.json"
STATE = BASE / "shapes-state.json"
TILE = 128
SUB = 512 // TILE
DIRS = ["down", "up", "north", "south", "west", "east"]
DIR_IDX = {d: i for i, d in enumerate(DIRS)}
# vecteurs des directions (x est, y haut, z sud)
DIR_VEC = {"down": (0, -1, 0), "up": (0, 1, 0), "north": (0, 0, -1),
           "south": (0, 0, 1), "west": (-1, 0, 0), "east": (1, 0, 0)}
EXCLUDE = {"water", "lava", "bubble_column"}  # translucide géré par le voxel

sys.path.insert(0, str(SCRIPT_DIR))
from build_columns import iter_chunks, is_opaque  # noqa: E402
from build_textures import (Assets, split_key, conditions_match,  # noqa: E402
                            resolve_texture_var, tint_for, load_cell,
                            ref_path)
from build_voxel_tiles import decode_section_indices  # noqa: E402

_ATLAS = json.loads((BASE / "textures" / "atlas-index.json").read_text())
BLOCK_TEX = _ATLAS["blocks"]


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ------------------------------------------------------------ modèles
def pick_parts(bs, props):
    """Toutes les parties du blockstate qui matchent : variante la plus
    spécifique, ou tous les apply multipart qui matchent (connexions)."""
    if not isinstance(bs, dict):
        return []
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
            if ok and (best is None or (n, len(cond)) > best[0]):
                best = ((n, len(cond)), val)
        if best is None:
            return []
        val = best[1]
        if isinstance(val, list):
            val = val[0] if val else None
        if isinstance(val, dict) and "model" in val:
            return [(val["model"], val.get("x", 0), val.get("y", 0))]
        return []
    if "multipart" in bs and isinstance(bs["multipart"], list):
        out = []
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
                out.append((apply["model"], apply.get("x", 0),
                            apply.get("y", 0)))
        return out
    return []


def resolve_model2(assets, ref, default_ns, depth=0):
    """Comme build_textures.resolve_model, mais un parent sans
    namespace retombe sur minecraft (les mods héritent de
    block/cube_all, block/leaves, block/cross…)."""
    if depth > 12 or not ref:
        return None
    path, ns = ref_path(ref, default_ns, "model")
    model = assets.json(path)
    if not isinstance(model, dict) and ":" not in ref and default_ns != "minecraft":
        path, ns = ref_path(ref, "minecraft", "model")
        model = assets.json(path)
    if not isinstance(model, dict):
        return None
    textures, elements = {}, None
    parent = model.get("parent")
    if parent and not parent.startswith("builtin/"):
        pm = resolve_model2(assets, parent, ns, depth + 1)
        if pm:
            textures.update(pm["textures"])
            elements = pm["elements"]
    if isinstance(model.get("textures"), dict):
        textures.update(model["textures"])
    if isinstance(model.get("elements"), list):
        elements = model["elements"]
    return {"textures": textures, "elements": elements, "ns": ns}


def rot_y_point(x, z, deg):
    """Rotation blockstate y (horaire vu du dessus) autour de (8,8)."""
    deg %= 360
    if deg == 90:
        return 16 - z, x
    if deg == 180:
        return 16 - x, 16 - z
    if deg == 270:
        return z, 16 - x
    return x, z


def rot_x_point(y, z, deg):
    deg %= 360
    if deg == 90:
        return 16 - z, y
    if deg == 180:
        return 16 - y, 16 - z
    if deg == 270:
        return z, 16 - y
    return y, z


def rot_dir(direction, rot_x, rot_y):
    vx, vy, vz = DIR_VEC[direction]
    if rot_x:
        # vecteur : même rotation que les points, sans translation
        vy, vz = rot_x_point(vy + 8, vz + 8, rot_x)
        vy, vz = vy - 8, vz - 8
    if rot_y:
        vx, vz = rot_y_point(vx + 8, vz + 8, rot_y)
        vx, vz = vx - 8, vz - 8
    for name, vec in DIR_VEC.items():
        if vec == (vx, vy, vz):
            return name
    return direction


def transform_element(el, rot_x, rot_y):
    frm = list(el.get("from", [0, 0, 0]))
    to = list(el.get("to", [16, 16, 16]))
    pts = []
    for p in (frm, to):
        x, y, z = p
        if rot_x:
            y, z = rot_x_point(y, z, rot_x)
        if rot_y:
            x, z = rot_y_point(x, z, rot_y)
        pts.append((x, y, z))
    lo = [min(pts[0][i], pts[1][i]) for i in range(3)]
    hi = [max(pts[0][i], pts[1][i]) for i in range(3)]
    out = {"from": lo, "to": hi, "faces": {}}
    for direction, face in (el.get("faces") or {}).items():
        if isinstance(face, dict):
            out["faces"][rot_dir(direction, rot_x, rot_y)] = face
    rot = el.get("rotation")
    if isinstance(rot, dict) and rot.get("angle"):
        origin = list(rot.get("origin", [8, 8, 8]))
        ox, oy, oz = origin
        if rot_x:
            oy, oz = rot_x_point(oy, oz, rot_x)
        if rot_y:
            ox, oz = rot_y_point(ox, oz, rot_y)
        axis = rot.get("axis", "y")
        # remappage d'axe approximatif sous rotation de variante
        if rot_y in (90, 270) and axis in ("x", "z"):
            axis = "z" if axis == "x" else "x"
        if rot_x in (90, 270) and axis in ("y", "z"):
            axis = "z" if axis == "y" else "y"
        out["rotation"] = {"origin": [ox, oy, oz], "axis": axis,
                           "angle": rot["angle"],
                           "rescale": bool(rot.get("rescale"))}
    return out


def default_uv(direction, frm, to):
    x0, y0, z0 = frm
    x1, y1, z1 = to
    return {
        "up": [x0, z0, x1, z1],
        "down": [x0, 16 - z1, x1, 16 - z0],
        "north": [16 - x1, 16 - y1, 16 - x0, 16 - y0],
        "south": [x0, 16 - y1, x1, 16 - y0],
        "west": [z0, 16 - y1, z1, 16 - y0],
        "east": [16 - z1, 16 - y1, 16 - z0, 16 - y0],
    }[direction]


# ------------------------------------------------- formes génériques
def generic_shape(ns, short, props):
    """Boîtes génériques pour les blocs rendus en entité en jeu
    (pas d'éléments dans le modèle). Faces : cellule -1 dessus,
    -2 côté, -3 dessous, résolues par le client via le jeu de
    textures de l'entrée. Retourne une liste de boîtes ou None."""
    def box(frm, to, faces=("down", "up", "north", "south", "west", "east")):
        return {"from": frm, "to": to,
                "faces": {d: {"cell": -1 if d == "up" else
                              -3 if d == "down" else -2,
                              "uv": default_uv(d, frm, to), "rot": 0}
                          for d in faces}}
    if short.endswith("_bed") or short == "bed":
        return [box([0, 0, 0], [16, 9, 16])]
    if "chest" in short or short.endswith("shulker_box"):
        return [box([1, 0, 1], [15, 14, 15])]
    if short.endswith("_sign") and "wall" not in short and "hanging" not in short:
        return [box([7, 0, 7], [9, 10, 9]), box([0, 10, 7], [16, 16, 9])]
    if "wall_sign" in short or "hanging_sign" in short:
        facing = props.get("facing", "north")
        thin = {"north": ([0, 4, 14], [16, 12, 16]),
                "south": ([0, 4, 0], [16, 12, 2]),
                "west": ([14, 4, 0], [16, 12, 16]),
                "east": ([0, 4, 0], [2, 12, 16])}.get(facing)
        return [box(*thin)] if thin else None
    if "banner" in short:
        if "wall" in short:
            facing = props.get("facing", "north")
            thin = {"north": ([1, 0, 14], [15, 14, 16]),
                    "south": ([1, 0, 0], [15, 14, 2]),
                    "west": ([14, 0, 1], [16, 14, 15]),
                    "east": ([0, 0, 1], [2, 14, 15])}.get(facing)
            return [box(*thin)] if thin else None
        return [box([7, 0, 7], [9, 16, 9]), box([1, 2, 7], [15, 16, 9])]
    if short.endswith("_head") or short.endswith("_skull"):
        return [box([4, 0, 4], [12, 8, 12])]
    if short == "bell":
        return [box([5, 6, 5], [11, 13, 11]), box([7, 13, 7], [9, 16, 9])]
    if short == "conduit":
        return [box([3, 3, 3], [13, 13, 13])]
    if short.endswith("campfire"):
        return [box([0, 0, 0], [16, 7, 16])]
    if "shingle" in short and "slab" not in short:
        # Domum Ornamentum : modèles dynamiques, forme escalier approchée
        facing = props.get("facing", "north")
        top_half = {"east": ([8, 8, 0], [16, 16, 16]),
                    "west": ([0, 8, 0], [8, 16, 16]),
                    "south": ([0, 8, 8], [16, 16, 16]),
                    "north": ([0, 8, 0], [16, 16, 8])}.get(facing)
        if top_half:
            if props.get("half") == "top":
                frm, to = top_half
                return [box([0, 8, 0], [16, 16, 16]),
                        box([frm[0], 0, frm[2]], [to[0], 8, to[2]])]
            return [box([0, 0, 0], [16, 8, 16]), box(*top_half)]
    if short in ("plain", "one_crossed_rl", "one_crossed_lr",
                 "double_crossed"):
        facing = props.get("facing", "north")
        thin = {"north": ([0, 0, 14], [16, 16, 16]),
                "south": ([0, 0, 0], [16, 16, 2]),
                "west": ([14, 0, 0], [16, 16, 16]),
                "east": ([0, 0, 0], [2, 16, 16]),
                "up": ([0, 14, 0], [16, 16, 16]),
                "down": ([0, 0, 0], [16, 2, 16])}.get(facing)
        return [box(*thin)] if thin else None
    return None


FAMILIES = [
    ("porte", r"(^|_)door$"), ("trappe", r"trapdoor$"),
    ("panneau de vitre", r"(_pane|pane)$"),
    ("barrière", r"(_fence|fence)$"), ("portillon", r"fence_gate$"),
    ("muret", r"(_wall|wall)$"), ("dalle", r"(_slab|slab)$"),
    ("escalier", r"(_stairs|stairs)$"), ("torche", r"torch"),
    ("lit", r"(^|_)bed$"), ("coffre", r"chest"),
    ("panneau", r"sign"), ("bannière", r"banner"),
    ("barreaux", r"(iron_bars|_bars)$"), ("échelle", r"ladder"),
    ("tapis", r"carpet"), ("bouton", r"button$"), ("levier", r"lever$"),
    ("plaque de pression", r"pressure_plate$"), ("rail", r"rail$"),
    ("bougie", r"candle"), ("pot de fleurs", r"(^|_)pot(ted)?(_|$)"),
    ("neige en couches", r"^snow$"), ("gâteau", r"cake$"),
    ("enclume", r"anvil"), ("chaîne/lanterne", r"(chain|lantern)$"),
    ("échafaudage", r"scaffolding"), ("corail", r"coral"),
    ("améthyste", r"amethyst_(cluster|bud)"), ("dripstone", r"dripstone"),
    ("tête", r"(head|skull)$"), ("cloche", r"bell$"),
    ("feu", r"(^|_)fire$"), ("toile d'araignée", r"cobweb$"),
    ("nénuphar", r"lily_pad$"), ("cactus", r"cactus$"),
    ("terre labourée/chemin", r"(farmland|dirt_path)$"),
    ("plante", r"(sapling|flower|fern|tulip|daisy|orchid|allium|poppy|"
               r"dandelion|bush|sprout|roots|vine|lichen|kelp|seagrass|"
               r"crop|wheat|carrot|potato|beetroot|cocoa|sugar_cane|"
               r"bamboo|fungus|azalea|dripleaf|spore_blossom|"
               r"short_grass|tall_grass|^grass$|leaf_pile|moss_carpet|"
               r"hanging|chorus|sweet_berry|melon_stem|pumpkin_stem)"),
]


def family_of(short):
    for name, pat in FAMILIES:
        if re.search(pat, short):
            return name
    return "autre non plein"


# ------------------------------------------------------------ catalogue
class Catalog:
    def __init__(self, assets):
        self.assets = assets
        self.cells = list(_ATLAS["cells"])  # existantes, même ordre
        self.cell_id = {(c["texture"], c["tint"]): i
                        for i, c in enumerate(self.cells)}
        self.new_cells = []  # (path, tint, image)
        self.shapes = []     # liste de boîtes sérialisables
        self.shape_id = {}   # json canonique -> id
        self.key_shape = {}  # clé bloc -> id ou None (cube plein/inconnu)
        self.key_kind = {}   # clé -> full|shaped|generic|unknown|excluded

    def cell_for(self, path, tint):
        key = (path, tint)
        if key in self.cell_id:
            return self.cell_id[key]
        img = load_cell(self.assets, path, tint)
        if img is None:
            return None
        arr = np.asarray(img)
        alpha_test = bool((arr[:, :, 3] < 250).any())
        cid = len(self.cells)
        self.cells.append({"texture": path, "tint": tint,
                           "alpha_test": alpha_test,
                           "avg": [int(arr[:, :, i].mean()) for i in range(4)]})
        self.cell_id[key] = cid
        self.new_cells.append((cid, img))
        return cid

    def geometry(self, key):
        """Boîtes sérialisables du bloc, ou None si cube plein /
        inconnu / exclu. Met à jour key_kind."""
        if key in self.key_shape:
            return self.key_shape[key]
        ns, short, props = split_key(key)
        result, kind = None, "unknown"
        if short in EXCLUDE or short in ("air", "cave_air", "void_air"):
            kind = "excluded"
        else:
            bs = self.assets.json(f"assets/{ns}/blockstates/{short}.json")
            parts = pick_parts(bs, props) if bs else []
            boxes = []
            for ref, rot_x, rot_y in parts:
                model = resolve_model2(self.assets, ref, ns)
                if not model or not model["elements"]:
                    continue
                for el in model["elements"]:
                    if not isinstance(el, dict):
                        continue
                    tel = transform_element(el, rot_x, rot_y)
                    faces = {}
                    for direction, face in tel["faces"].items():
                        ref_tex = resolve_texture_var(
                            model["textures"], face.get("texture"))
                        if not ref_tex:
                            continue
                        path, _ = ref_path(ref_tex, model["ns"], "texture")
                        if not self.assets.exists(path):
                            continue
                        tint = (tint_for(short, ref_tex)
                                if "tintindex" in face else None)
                        cid = self.cell_for(path, tint)
                        if cid is None:
                            continue
                        uv = face.get("uv") or default_uv(
                            direction, tel["from"], tel["to"])
                        faces[direction] = {
                            "cell": cid,
                            "uv": [round(float(v), 2) for v in uv],
                            "rot": int(face.get("rotation", 0))}
                    if faces:
                        box = {"from": [round(float(v), 2) for v in tel["from"]],
                               "to": [round(float(v), 2) for v in tel["to"]],
                               "faces": faces}
                        if "rotation" in tel:
                            box["rotation"] = tel["rotation"]
                        boxes.append(box)
            if boxes:
                full = any(b["from"] == [0, 0, 0] and b["to"] == [16, 16, 16]
                           and "rotation" not in b for b in boxes)
                inside = all(all(0 <= v <= 16 for v in b["from"] + b["to"])
                             for b in boxes)
                if full and inside:
                    kind = "full"
                else:
                    result, kind = boxes, "shaped"
            else:
                gen = generic_shape(ns, short, props)
                if gen:
                    result, kind = gen, "generic"
        self.key_kind[key] = kind
        if result is None:
            self.key_shape[key] = None
            return None
        canon = json.dumps(result, sort_keys=True, separators=(",", ":"))
        sid = self.shape_id.get(canon)
        if sid is None:
            sid = len(self.shapes)
            self.shape_id[canon] = sid
            self.shapes.append(result)
        self.key_shape[key] = sid
        return sid


def compact_shape(boxes):
    """Forme sérialisée compacte pour le client :
    [ [x0,y0,z0,x1,y1,z1, faces, rotation?], ... ]
    faces = [[dirIdx, cell, u0,v0,u1,v1, uvRot], ...]
    rotation = [ox,oy,oz, axisIdx(0=x,1=y,2=z), angle, rescale 0/1]"""
    out = []
    for b in boxes:
        faces = [[DIR_IDX[d], f["cell"], *f["uv"], f["rot"]]
                 for d, f in b["faces"].items()]
        box = [*b["from"], *b["to"], faces]
        if "rotation" in b:
            r = b["rotation"]
            box.append([*r["origin"], "xyz".index(r["axis"]), r["angle"],
                        1 if r["rescale"] else 0])
        out.append(box)
    return out


# ------------------------------------------------------------ scan tuiles
def scan_region(path, key_shape):
    """Entrées formes d'une région : dict d'arrays col (z*512+x dans la
    région), depth, shape, set. Même fenêtre/visibilité que
    build_columns.py."""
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
        return None, {}
    s_fill = np.where(present, surf, 999)
    local_min = ndimage.minimum_filter(s_fill, size=7, mode="nearest")
    absent = ndimage.maximum_filter((~present).astype(np.uint8), size=7,
                                    mode="nearest") > 0
    cutoff = np.maximum(
        np.where(absent, np.minimum(local_min - 1, surf - 16),
                 local_min - 1), surf - 64)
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
            local = np.array([kid(p) for p in palette], dtype=dtype)
            arr = local[decode_section_indices(palette, sdata)
                        .reshape(16, 16, 16)]
            lo, hi = max(0, y0), min(height, y0 + 16)
            ids[lo:hi, cz * 16:(cz + 1) * 16, cx * 16:(cx + 1) * 16] = \
                arr[lo - y0:hi - y0]
    del chunks
    opaque_lut = np.array([is_opaque(k) for k in keys], dtype=bool)
    shape_lut = np.array([key_shape.get(k, -1) if key_shape.get(k) is not None
                          else -1 for k in keys], dtype=np.int32)
    set_lut = np.array([BLOCK_TEX.get(k, 0) for k in keys], dtype=np.int32)
    y_axis = np.arange(ymin, ymax + 1, dtype=np.int32)[:, None, None]
    keep = present[None] & (y_axis <= surf[None]) & (y_axis >= cutoff[None])
    nonair = ids != 0
    opaque = opaque_lut[ids]
    exposed = np.zeros_like(nonair)
    for axis, shift in ((0, 1), (0, -1), (1, 1), (1, -1), (2, 1), (2, -1)):
        n_ids = np.roll(ids, shift, axis=axis)
        n_op = np.roll(opaque, shift, axis=axis)
        sl = [slice(None)] * 3
        sl[axis] = 0 if shift == 1 else -1
        n_ids[tuple(sl)] = 0
        n_op[tuple(sl)] = False
        exposed |= (~n_op) & (n_ids != ids)
    visible = nonair & keep & (exposed | ~opaque)
    shaped = visible & (shape_lut[ids] >= 0)
    yi, zz, xx = np.nonzero(shaped)
    col = (zz * 512 + xx).astype(np.int32)
    depth = (surf[zz, xx] - (yi + ymin)).astype(np.int32)
    ent = {"col": col, "depth": depth,
           "shape": shape_lut[ids[yi, zz, xx]],
           "set": set_lut[ids[yi, zz, xx]]}
    order = np.lexsort((depth, col))
    ent = {k: v[order] for k, v in ent.items()}
    # recensement pondéré par clé (visible) pour le rapport
    vals, counts = np.unique(ids[visible], return_counts=True)
    census = {keys[int(v)]: int(c) for v, c in zip(vals, counts)}
    stats = {"columns": int(present.sum()),
             "visible": int(visible.sum()),
             "entries": int(len(col))}
    return ent, {"stats": stats, "census": census}


def encode_tile(ent, local_col, origin_x, origin_z):
    raw = b"".join([
        b"SHP1",
        struct.pack("<BBiiI", 1, TILE, origin_x, origin_z, len(local_col)),
        local_col.astype("<u2").tobytes(),
        ent["depth"].astype("<u2").tobytes(),
        ent["shape"].astype("<u2").tobytes(),
        ent["set"].astype("<u2").tobytes(),
    ])
    return gzip.compress(raw, 9, mtime=0)


def render_region_file(args):
    name, key_shape, dry_run = args
    m = re.match(r"r\.(-?\d+)\.(-?\d+)\.mca", name)
    rx, rz = int(m.group(1)), int(m.group(2))
    ent, info = scan_region(REGIONS / name, key_shape)
    tiles = []
    if ent is None or len(ent["col"]) == 0:
        return name, info, tiles
    gz, gx = ent["col"] // 512, ent["col"] % 512
    tile_id = (gz // TILE) * SUB + (gx // TILE)
    local_col = (gz % TILE) * TILE + (gx % TILE)
    order = np.lexsort((ent["depth"], local_col, tile_id))
    ent = {k: v[order] for k, v in ent.items()}
    tile_id, local_col = tile_id[order], local_col[order]
    for tid in np.unique(tile_id):
        tz, tx = divmod(int(tid), SUB)
        sel = tile_id == tid
        sub = {k: v[sel] for k, v in ent.items()}
        blob = encode_tile(sub, local_col[sel],
                           rx * 512 + tx * TILE, rz * 512 + tz * TILE)
        entry = {"region": [rx, rz], "tile": [tx, tz],
                 "block_origin": [rx * 512 + tx * TILE,
                                  rz * 512 + tz * TILE],
                 "entries": int(sel.sum()), "bytes": len(blob)}
        if not dry_run:
            out_dir = SHAPES / f"r.{rx}.{rz}"
            out_dir.mkdir(parents=True, exist_ok=True)
            p = out_dir / f"{tx}_{tz}_shp.bin.gz"
            p.write_bytes(blob)
            entry["file"] = f"shapes/r.{rx}.{rz}/{p.name}"
        tiles.append(entry)
    info["stats"]["tiles"] = len(tiles)
    info["stats"]["bytes"] = sum(t["bytes"] for t in tiles)
    return name, info, tiles


# ------------------------------------------------------------ atlas étendu
def write_atlas2(catalog):
    old = Image.open(BASE / "textures" / "atlas.png").convert("RGBA")
    cols = 32
    rows = (len(catalog.cells) + cols - 1) // cols
    img = Image.new("RGBA", (cols * 16, rows * 16), (0, 0, 0, 0))
    img.paste(old, (0, 0))
    for cid, cell_img in catalog.new_cells:
        img.paste(cell_img, ((cid % cols) * 16, (cid // cols) * 16))
    SHAPES.mkdir(parents=True, exist_ok=True)
    img.save(SHAPES / "atlas2.png")
    return rows


def main():
    args = sys.argv[1:]
    if "--preview" in args:
        return make_preview()
    force = "--force" in args
    dry_run = "--dry-run" in args
    t0 = time.time()
    assets = Assets()
    catalog = Catalog(assets)
    # clés du monde : palettes de toutes les régions (rapide, sans
    # décoder les sections) via les tuiles tex/colonnes existantes ?
    # Plus simple et exhaustif : clés connues de l'atlas + recensement
    # pendant le scan ; mais le catalogue doit exister avant le scan.
    # On collecte donc les palettes d'abord.
    region_files = sorted(REGIONS.glob("r.*.*.mca"))
    all_keys = set(BLOCK_TEX)
    for path in region_files:
        for _cx, _cz, _hm, sections in iter_chunks(path):
            for _sy, palette, _sd in sections:
                all_keys.update(palette)
    log(f"{len(all_keys)} clés de blocs dans le monde")
    for key in sorted(all_keys):
        catalog.geometry(key)
    kinds = Counter(catalog.key_kind.values())
    log(f"catalogue : {len(catalog.shapes)} formes, "
        f"{len(catalog.new_cells)} nouvelles cellules, kinds={dict(kinds)}")
    rows = write_atlas2(catalog)
    client = {
        "atlas": "shapes/atlas2.png", "cell_px": 16, "atlas_cols": 32,
        "atlas_rows": rows,
        "dirs": DIRS,
        "shapes": [compact_shape(s) for s in catalog.shapes],
        "cells_alpha_test": [1 if c["alpha_test"] else 0
                             for c in catalog.cells],
    }
    (SHAPES / "shapes-client.json").write_text(
        json.dumps(client, separators=(",", ":"), ensure_ascii=False))
    catalog_hash = hashlib.sha256(
        json.dumps(catalog.shapes, sort_keys=True).encode()).hexdigest()[:16]

    state = {}
    if STATE.exists() and not force:
        try:
            state = json.loads(STATE.read_text())
        except Exception:
            state = {}
    if state.get("catalog_hash") != catalog_hash:
        state = {"catalog_hash": catalog_hash, "regions": {}}
    todo, skipped = [], 0
    for path in region_files:
        st = path.stat()
        sig = [st.st_size, int(st.st_mtime)]
        if (not force and state["regions"].get(path.name, {}).get("sig") == sig
                and not dry_run):
            skipped += 1
        else:
            todo.append((path.name, sig))
    log(f"régions : {len(todo)} à traiter, {skipped} inchangées")
    key_shape = {k: v for k, v in catalog.key_shape.items() if v is not None}
    census = Counter()
    all_tiles = []
    total_entries = total_bytes = 0
    if todo:
        with ProcessPoolExecutor(max_workers=3) as ex:
            jobs = [(name, key_shape, dry_run) for name, _sig in todo]
            for (name, sig), (_n, info, tiles) in zip(
                    todo, ex.map(render_region_file, jobs)):
                census.update(info.get("census", {}))
                all_tiles += tiles
                total_entries += info.get("stats", {}).get("entries", 0)
                total_bytes += info.get("stats", {}).get("bytes", 0)
                if not dry_run:
                    state["regions"][name] = {
                        "sig": sig, "tiles": tiles,
                        "stats": info.get("stats", {})}
    if skipped and not dry_run:
        for name, rec in state["regions"].items():
            if all(name != n for n, _ in todo):
                all_tiles += rec.get("tiles", [])
                total_entries += rec.get("stats", {}).get("entries", 0)
                total_bytes += rec.get("stats", {}).get("bytes", 0)
    if not dry_run:
        STATE.write_text(json.dumps(state))
        manifest = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "catalog_hash": catalog_hash,
            "shapes": len(catalog.shapes),
            "cells": len(catalog.cells),
            "new_cells": len(catalog.new_cells),
            "tiles": sorted(all_tiles,
                            key=lambda t: (t["region"], t["tile"])),
            "entries": total_entries, "bytes": total_bytes,
        }
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False))
        # échantillon autour de l'origine
        sample_dir = SHAPES / "sample"
        sample_dir.mkdir(exist_ok=True)
        sample = []
        for t in all_tiles:
            ox, oz = t["block_origin"]
            if ox in (-128, 0) and oz in (-128, 0):
                src = BASE / t["file"]
                dst = sample_dir / src.name
                dst.write_bytes(src.read_bytes())
                sample.append({**t, "file": f"shapes/sample/{src.name}"})
        (sample_dir / "sample-manifest.json").write_text(
            json.dumps({"tiles": sample}, ensure_ascii=False))
    # rapport recensement (régions traitées seulement si incrémental)
    if census:
        fam = Counter()
        kind_w = Counter()
        for key, count in census.items():
            kind = catalog.key_kind.get(key, "unknown")
            kind_w[kind] += count
            if kind in ("shaped", "generic"):
                fam[family_of(split_key(key)[1])] += count
        log(f"visible pondéré : {dict(kind_w)}")
        for name, count in fam.most_common():
            log(f"  {name} : {count}")
        (BASE / "shapes-census.json").write_text(json.dumps(
            {"kinds_weighted": dict(kind_w), "families": dict(fam),
             "census": dict(census)}, ensure_ascii=False))
    sizes = sorted(t["bytes"] for t in all_tiles)
    if sizes:
        log(f"tuiles {len(sizes)}, entrées {total_entries}, "
            f"total {total_bytes/1048576:.2f} Mio, médiane "
            f"{sizes[len(sizes)//2]/1024:.1f} Kio, p95 "
            f"{sizes[int(len(sizes)*0.95)]/1024:.1f} Kio, max "
            f"{sizes[-1]/1024:.1f} Kio")
    log(f"terminé en {time.time()-t0:.0f} s")


# ------------------------------------------------------------ aperçu
def make_preview():
    """Rendu isométrique texturé d'une zone 40x40 centrée sur
    --preview X Z (défaut 0 0), depuis les données formes + atlas2, pour
    contrôler portes/vitres/barrières."""
    client = json.loads((SHAPES / "shapes-client.json").read_text())
    atlas = Image.open(SHAPES / "atlas2.png").convert("RGBA")
    assets = Assets()
    catalog = Catalog(assets)
    # reconstruire le catalogue dans le même ordre que main() pour que
    # les ids de formes/cellules correspondent à shapes-client.json
    all_keys = set(BLOCK_TEX)
    for path in sorted(REGIONS.glob("r.*.*.mca")):
        for _cx, _cz, _hm, sections in iter_chunks(path):
            for _sy, palette, _sd in sections:
                all_keys.update(palette)
    for key in sorted(all_keys):
        catalog.geometry(key)
    cx, cz = (int(a) for a in (sys.argv[sys.argv.index('--preview')+1:
            sys.argv.index('--preview')+3] or [0, 0])) \
        if len(sys.argv) > sys.argv.index('--preview') + 2 else (0, 0)
    x0, x1, z0, z1 = cx - 20, cx + 20, cz - 20, cz + 20
    rx, rz = x0 // 512, z0 // 512
    blocks = {}   # (x,y,z) -> clé
    surf = {}
    for cx, cz, hm, sections in iter_chunks(REGIONS / f"r.{rx}.{rz}.mca"):
        for lx in range(16):
            for lz in range(16):
                wx, wz = rx * 512 + cx * 16 + lx, rz * 512 + cz * 16 + lz
                if x0 <= wx < x1 and z0 <= wz < z1:
                    surf[(wx, wz)] = int(hm[lz, lx])
        for sy, palette, sdata in sections:
            arr = decode_section_indices(palette, sdata).reshape(16, 16, 16)
            for ly in range(16):
                for lz in range(16):
                    for lx in range(16):
                        wx = rx * 512 + cx * 16 + lx
                        wz = rz * 512 + cz * 16 + lz
                        if x0 <= wx < x1 and z0 <= wz < z1:
                            k = palette[arr[ly, lz, lx]]
                            if "air" not in k.split("[")[0].split(":")[-1]:
                                blocks[(wx, sy * 16 + ly, wz)] = k
    # ne garder que les blocs exposés ou proches de la surface
    keep = {}
    for (x, y, z), k in blocks.items():
        s = surf.get((x, z), y)
        if y > s or y < s - 10:
            continue
        neigh = [blocks.get((x + dx, y + dy, z + dz))
                 for dx, dy, dz in ((1, 0, 0), (-1, 0, 0), (0, 1, 0),
                                    (0, -1, 0), (0, 0, 1), (0, 0, -1))]
        if y == s or any(n is None or not is_opaque(n) for n in neigh):
            keep[(x, y, z)] = k
    log(f"aperçu : {len(keep)} blocs gardés")
    # faces à dessiner
    faces = []  # (depth, quad[(sx,sy)], cell, uv, shade)
    SX, SY, SZ = 13.0, 13.0, 6.5  # px par bloc

    def proj(x, y, z):
        return ((x - z) * SX, (x + z) * SZ - y * SY)

    def cell_img(cid):
        return atlas.crop(((cid % 32) * 16, (cid // 32) * 16,
                           (cid % 32) * 16 + 16, (cid // 32) * 16 + 16))

    # coins d'une face : (dx,dy,dz) relatifs, ordre horaire vu de l'extérieur
    FACE_CORNERS = {
        "up": [(0, 1, 0), (1, 1, 0), (1, 1, 1), (0, 1, 1)],
        "down": [(0, 0, 1), (1, 0, 1), (1, 0, 0), (0, 0, 0)],
        "south": [(0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)],
        "east": [(1, 0, 1), (1, 0, 0), (1, 1, 0), (1, 1, 1)],
        "north": [(1, 0, 0), (0, 0, 0), (0, 1, 0), (1, 1, 0)],
        "west": [(0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)],
    }
    SHADE = {"up": 1.0, "south": 0.82, "east": 0.68, "north": 0.6,
             "west": 0.75, "down": 0.5}
    for (x, y, z), key in keep.items():
        sid = catalog.geometry(key)
        if sid is None:
            # cube plein : jeu de textures existant
            set_id = BLOCK_TEX.get(key, 0)
            if not set_id:
                continue
            s = _ATLAS["sets"][set_id - 1]
            boxes = [{"from": [0, 0, 0], "to": [16, 16, 16], "faces": {
                d: {"cell": s["top"] if d == "up" else
                    s["bottom"] if d == "down" else s["side"],
                    "uv": [0, 0, 16, 16], "rot": 0}
                for d in ("up", "south", "east")}}]
        else:
            boxes = []
            for cb in client["shapes"][sid]:
                b = {"from": cb[0:3], "to": cb[3:6], "faces": {
                    DIRS[f[0]]: {"cell": f[1], "uv": f[2:6], "rot": f[6]}
                    for f in cb[6]}}
                if len(cb) > 7:
                    r = cb[7]
                    b["rotation"] = {"origin": r[0:3],
                                     "axis": "xyz"[r[3]], "angle": r[4],
                                     "rescale": bool(r[5])}
                boxes.append(b)
        set_id = BLOCK_TEX.get(key, 0)
        for box in boxes:
            frm = [v / 16 for v in box["from"]]
            to = [v / 16 for v in box["to"]]
            rot = box.get("rotation")
            for direction, face in box["faces"].items():
                if direction not in ("up", "south", "east") and not rot:
                    continue
                cid = face["cell"]
                if cid < 0:
                    if not set_id:
                        continue
                    s = _ATLAS["sets"][set_id - 1]
                    cid = s["top"] if cid == -1 else \
                        s["bottom"] if cid == -3 else s["side"]
                corners = []
                for dx, dy, dz in FACE_CORNERS[direction]:
                    px = x + (frm[0] if dx == 0 else to[0])
                    py = y + (frm[1] if dy == 0 else to[1])
                    pz = z + (frm[2] if dz == 0 else to[2])
                    if rot:
                        px, py, pz = rotate_point(px - x, py - y, pz - z,
                                                  rot)
                        px, py, pz = px + x, py + y, pz + z
                    corners.append(proj(px, py, pz))
                depth = ((x + frm[0] + x + to[0]) / 2 +
                         (z + frm[2] + z + to[2]) / 2, y)
                faces.append((depth, corners, cid, face["uv"],
                              SHADE[direction], direction))
    faces.sort(key=lambda f: f[0])
    allx = [c[0] for _d, q, *_ in faces for c in q]
    ally = [c[1] for _d, q, *_ in faces for c in q]
    ox, oy = -min(allx) + 10, -min(ally) + 10
    W, H = int(max(allx) - min(allx)) + 20, int(max(ally) - min(ally)) + 20
    img = Image.new("RGBA", (W, H), (135, 190, 235, 255))
    px = img.load()
    cell_cache = {}
    for _depth, quad, cid, uv, shade, direction in faces:
        if cid not in cell_cache:
            cell_cache[cid] = np.asarray(cell_img(cid)).astype(np.float32)
        tex = cell_cache[cid]
        quad = [(qx + ox, qy + oy) for qx, qy in quad]
        if direction == "up":
            uvs = [(uv[0], uv[1]), (uv[2], uv[1]),
                   (uv[2], uv[3]), (uv[0], uv[3])]
        else:
            uvs = [(uv[0], uv[3]), (uv[2], uv[3]),
                   (uv[2], uv[1]), (uv[0], uv[1])]
        minx = max(0, int(min(q[0] for q in quad)))
        maxx = min(W - 1, int(max(q[0] for q in quad)) + 1)
        miny = max(0, int(min(q[1] for q in quad)))
        maxy = min(H - 1, int(max(q[1] for q in quad)) + 1)
        for tri in ((0, 1, 2), (0, 2, 3)):
            (ax, ay), (bx, by), (cx2, cy2) = [quad[i] for i in tri]
            (au, av), (bu, bv), (cu, cv) = [uvs[i] for i in tri]
            den = (by - cy2) * (ax - cx2) + (cx2 - bx) * (ay - cy2)
            if abs(den) < 1e-9:
                continue
            for yy in range(miny, maxy + 1):
                for xx in range(minx, maxx + 1):
                    w0 = ((by - cy2) * (xx - cx2) +
                          (cx2 - bx) * (yy - cy2)) / den
                    w1 = ((cy2 - ay) * (xx - cx2) +
                          (ax - cx2) * (yy - cy2)) / den
                    w2 = 1 - w0 - w1
                    if w0 < -0.01 or w1 < -0.01 or w2 < -0.01:
                        continue
                    u = w0 * au + w1 * bu + w2 * cu
                    v = w0 * av + w1 * bv + w2 * cv
                    tx = min(15, max(0, int(u)))
                    ty = min(15, max(0, int(v)))
                    r, g, b, a = tex[ty, tx]
                    if a < 40:
                        continue
                    if a >= 250:
                        px[xx, yy] = (int(r * shade), int(g * shade),
                                      int(b * shade), 255)
                    else:
                        br, bg, bb, _ba = px[xx, yy]
                        f = a / 255
                        px[xx, yy] = (int(r * shade * f + br * (1 - f)),
                                      int(g * shade * f + bg * (1 - f)),
                                      int(b * shade * f + bb * (1 - f)),
                                      255)
    out = BASE / "shapes-preview.png"
    img.save(out)
    log(f"aperçu écrit : {out} ({W}x{H}, {len(faces)} faces)")


def rotate_point(x, y, z, rot):
    """Rotation d'élément (coordonnées en blocs, origine en seizièmes)."""
    import math
    ox, oy, oz = [v / 16 for v in rot["origin"]]
    ang = math.radians(rot["angle"])
    c, s = math.cos(ang), math.sin(ang)
    x, y, z = x - ox, y - oy, z - oz
    if rot["axis"] == "x":
        y, z = y * c - z * s, y * s + z * c
    elif rot["axis"] == "y":
        x, z = x * c + z * s, -x * s + z * c
    else:
        x, y = x * c - y * s, x * s + y * c
    return x + ox, y + oy, z + oz


if __name__ == "__main__":
    main()
