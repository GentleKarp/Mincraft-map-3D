#!/usr/bin/env python3
"""Pipeline carte 3D d'un monde Minecraft (lecture seule, fichiers locaux).

- Lit les fichiers .mca du dossier region/ de votre monde
  (MC3D_WORLD, voir config.py), ne retraite que les régions
  nouvelles/modifiées (taille + date, état dans out/state.json).
- Parse chaque région modifiée : pour chaque chunk complet (Status full),
  hauteur WORLD_SURFACE (packée 9 bits, 7 valeurs/long) et bloc de surface
  via sections/palettes/block_states packés.
- Échantillonnage : 1 point tous les 2 blocs (STEP=2). Compromis : tuiles
  256x256 px par région (512x512 blocs), assez fin pour une vue 3D zoomable,
  ~4x plus léger que le pas de 1 bloc.
- Sorties dans tiles/ : color/r.X.Z.png (RGBA, transparent = chunk absent)
  et height/r.X.Z.png (PNG 16 bits, valeur = hauteur packée brute :
  y du bloc de surface = valeur - 65 ; 0 = vide). Plus manifest.json et
  overview.png (vue d'ensemble réduite, pour contrôle visuel).
- Relançable régulièrement : si rien n'a changé, sort vite.
  Codes de sortie : 0 ok, 1 erreur partielle (régions en échec), 2 fatal.
"""
import hashlib
import json
import os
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

from config import OUT as BASE, REGIONS  # noqa: E402
TILES_COLOR = BASE / "tiles" / "color"
TILES_HEIGHT = BASE / "tiles" / "height"
STATE_FILE = BASE / "state.json"
MANIFEST_FILE = BASE / "manifest.json"
STEP = 2                      # 1 échantillon tous les 2 blocs
TILE_PX = 512 // STEP         # 256 px par région
MAX_PARSE = 4

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

# ---------------------------------------------------------------- couleurs
VANILLA = {
    "grass_block": (106, 176, 64), "dirt": (134, 96, 67), "coarse_dirt": (119, 85, 59),
    "podzol": (106, 76, 42), "mycelium": (111, 99, 105), "rooted_dirt": (144, 104, 72),
    "mud": (62, 52, 54), "clay": (160, 166, 179), "gravel": (131, 126, 126),
    "sand": (219, 207, 163), "red_sand": (190, 102, 33), "sandstone": (216, 203, 155),
    "red_sandstone": (186, 99, 29), "stone": (125, 125, 125), "cobblestone": (110, 110, 110),
    "mossy_cobblestone": (100, 115, 95), "andesite": (136, 136, 136), "diorite": (188, 188, 188),
    "granite": (154, 106, 90), "deepslate": (80, 80, 85), "tuff": (108, 109, 102),
    "calcite": (223, 224, 220), "dripstone_block": (134, 107, 95), "bedrock": (85, 85, 85),
    "obsidian": (32, 24, 46), "water": (52, 95, 218), "lava": (232, 110, 20),
    "ice": (160, 200, 240), "packed_ice": (140, 180, 235), "blue_ice": (116, 168, 253),
    "snow": (240, 251, 251), "snow_block": (240, 251, 251), "powder_snow": (245, 253, 253),
    "oak_leaves": (72, 140, 40), "spruce_leaves": (52, 102, 56), "birch_leaves": (110, 160, 70),
    "jungle_leaves": (60, 150, 40), "acacia_leaves": (100, 150, 50), "dark_oak_leaves": (55, 110, 35),
    "mangrove_leaves": (90, 160, 60), "cherry_leaves": (235, 170, 200), "azalea_leaves": (90, 140, 60),
    "oak_log": (106, 85, 50), "spruce_log": (90, 64, 42), "birch_log": (200, 190, 170),
    "jungle_log": (95, 75, 45), "acacia_log": (130, 95, 60), "dark_oak_log": (70, 52, 32),
    "mangrove_log": (105, 60, 50), "cherry_log": (80, 55, 60), "oak_planks": (168, 136, 82),
    "spruce_planks": (114, 84, 48), "birch_planks": (196, 178, 128), "dark_oak_planks": (66, 43, 20),
    "grass": (110, 180, 70), "tall_grass": (110, 180, 70), "fern": (90, 160, 60),
    "seagrass": (60, 140, 90), "kelp": (70, 140, 70), "lily_pad": (60, 140, 60),
    "netherrack": (111, 54, 52), "soul_sand": (84, 64, 56), "soul_soil": (76, 58, 50),
    "basalt": (73, 73, 79), "blackstone": (42, 38, 46), "end_stone": (221, 223, 165),
    "terracotta": (152, 94, 68), "bricks": (150, 97, 83), "stone_bricks": (122, 122, 122),
    "glass": (210, 235, 240), "glowstone": (245, 200, 110), "magma_block": (180, 70, 30),
    "moss_block": (90, 140, 50), "farmland": (110, 75, 45), "path_block": (148, 122, 80),
    "dirt_path": (148, 122, 80), "cactus": (50, 130, 50), "bamboo": (110, 170, 70),
    "sugar_cane": (160, 210, 130), "wheat": (200, 180, 90), "pumpkin": (220, 140, 30),
    "melon": (140, 190, 40), "hay_block": (210, 180, 60), "bone_block": (225, 220, 200),
    "prismarine": (90, 170, 160), "dark_prismarine": (50, 110, 100), "sponge": (200, 195, 90),
    "wet_sponge": (170, 170, 80), "coral_block": (220, 110, 160), "sculk": (20, 40, 45),
    "amethyst_block": (160, 120, 220), "copper_block": (200, 120, 90), "iron_block": (220, 220, 220),
    "gold_block": (250, 215, 60), "diamond_block": (120, 230, 225), "emerald_block": (60, 220, 110),
    "netherite_block": (70, 60, 65), "redstone_block": (200, 40, 30), "lapis_block": (40, 80, 200),
    "coal_block": (30, 30, 30), "quartz_block": (235, 228, 220), "smooth_stone": (158, 158, 158),
    "white_wool": (235, 235, 235), "white_concrete": (210, 210, 210),
}
KEYWORDS = [
    ("water", (52, 95, 218)), ("lava", (232, 110, 20)), ("leaves", (70, 140, 45)),
    ("leaf", (70, 140, 45)), ("log", (100, 78, 48)), ("wood", (140, 110, 70)),
    ("planks", (168, 136, 82)), ("grass", (106, 176, 64)), ("snow", (240, 251, 251)),
    ("ice", (160, 200, 240)), ("sand", (219, 207, 163)), ("gravel", (131, 126, 126)),
    ("dirt", (134, 96, 67)), ("mud", (70, 58, 55)), ("clay", (160, 166, 179)),
    ("stone", (125, 125, 125)), ("rock", (120, 120, 120)), ("deepslate", (80, 80, 85)),
    ("cobble", (110, 110, 110)), ("brick", (150, 97, 83)), ("glass", (210, 235, 240)),
    ("terracotta", (152, 94, 68)), ("concrete", (170, 170, 170)), ("wool", (220, 220, 220)),
    ("moss", (90, 140, 50)), ("coral", (220, 110, 160)), ("nether", (130, 60, 55)),
    ("soul", (84, 64, 56)), ("basalt", (73, 73, 79)), ("obsidian", (32, 24, 46)),
    ("end", (221, 223, 165)), ("ore", (140, 130, 120)), ("crystal", (180, 160, 230)),
    ("flower", (200, 120, 180)), ("plant", (90, 160, 60)), ("crop", (170, 180, 80)),
    ("mushroom", (180, 90, 80)), ("fungus", (150, 90, 110)), ("vine", (70, 140, 50)),
    ("bamboo", (110, 170, 70)), ("cactus", (50, 130, 50)), ("kelp", (70, 140, 70)),
    ("seagrass", (60, 140, 90)), ("lily", (60, 140, 60)), ("path", (148, 122, 80)),
    ("farmland", (110, 75, 45)), ("hay", (210, 180, 60)), ("pumpkin", (220, 140, 30)),
    ("melon", (140, 190, 40)), ("bone", (225, 220, 200)), ("quartz", (235, 228, 220)),
    ("copper", (200, 120, 90)), ("iron", (200, 200, 200)), ("gold", (250, 215, 60)),
    ("diamond", (120, 230, 225)), ("emerald", (60, 220, 110)), ("amethyst", (160, 120, 220)),
    ("glow", (245, 200, 110)), ("magma", (180, 70, 30)), ("sculk", (20, 40, 45)),
    ("prismarine", (90, 170, 160)), ("sponge", (200, 195, 90)), ("slime", (120, 200, 90)),
    ("honey", (240, 180, 50)), ("tnt", (220, 60, 40)), ("bed", (200, 80, 80)),
    ("door", (150, 115, 70)), ("fence", (150, 115, 70)), ("stairs", (150, 130, 100)),
    ("slab", (160, 150, 130)), ("roof", (160, 90, 70)), ("tile", (170, 120, 100)),
]
_color_cache = {}

def block_color(name):
    c = _color_cache.get(name)
    if c is not None:
        return c
    short = name.split(":", 1)[-1]
    if short in VANILLA:
        c = VANILLA[short]
    else:
        c = None
        for kw, col in KEYWORDS:
            if kw in short:
                c = col
                break
        if c is None:
            h = int(hashlib.md5(name.encode()).hexdigest()[:6], 16)
            c = (90 + h % 110, 90 + (h >> 8) % 110, 90 + (h >> 16) % 110)
    _color_cache[name] = c
    return c

# ---------------------------------------------------------------- NBT sélectif
class NBT:
    """Parseur NBT minimal qui ne matérialise que ce qui nous intéresse."""
    __slots__ = ("b", "p")
    def __init__(self, b):
        self.b = b; self.p = 0
    def u1(self):
        v = self.b[self.p]; self.p += 1; return v
    def i2(self):
        v = struct.unpack_from(">h", self.b, self.p)[0]; self.p += 2; return v
    def i4(self):
        v = struct.unpack_from(">i", self.b, self.p)[0]; self.p += 4; return v
    def string(self):
        n = struct.unpack_from(">H", self.b, self.p)[0]; self.p += 2
        v = self.b[self.p:self.p + n].decode("utf-8", "replace"); self.p += n
        return v
    def skip(self, t):
        b = self.b
        if t == 1: self.p += 1
        elif t == 2: self.p += 2
        elif t in (3, 5): self.p += 4
        elif t in (4, 6): self.p += 8
        elif t == 7:
            n = self.i4(); self.p += n
        elif t == 8:
            n = struct.unpack_from(">H", b, self.p)[0]; self.p += 2 + n
        elif t == 9:
            et = self.u1(); n = self.i4()
            for _ in range(n):
                self.skip(et)
        elif t == 10:
            while True:
                tt = self.u1()
                if tt == 0: break
                n = struct.unpack_from(">H", b, self.p)[0]; self.p += 2 + n
                self.skip(tt)
        elif t == 11:
            n = self.i4(); self.p += 4 * n
        elif t == 12:
            n = self.i4(); self.p += 8 * n
        else:
            raise ValueError(f"type NBT inconnu {t}")
    def long_array(self):
        n = self.i4()
        vals = struct.unpack_from(f">{n}q", self.b, self.p); self.p += 8 * n
        return vals

def parse_chunk(raw):
    """Retourne (status, heightmap WS, heightmap OF, sections) ou None."""
    r = NBT(raw)
    if r.u1() != 10:
        return None
    r.string()
    status = None; ws = None; of = None; sections = []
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
    return status, ws, of, [s for s in sections if s]

def parse_section(r):
    """Section : (Y, palette[noms], data longs|None)."""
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
                        palette.append(parse_palette_entry(r) if et == 10 else (r.skip(et), "minecraft:air")[1])
                elif bn == "data" and tt == 12:
                    data = r.long_array()
                else:
                    r.skip(tt)
        else:
            r.skip(t)
    if y is None or not palette:
        return None
    return (y, palette, data)

def parse_palette_entry(r):
    name = "minecraft:air"
    while True:
        t = r.u1()
        if t == 0:
            break
        fn = r.string()
        if fn == "Name" and t == 8:
            name = r.string()
        else:
            r.skip(t)
    return name

def unpack_heightmap(longs):
    """37 longs, valeurs 9 bits, 7 par long -> 256 valeurs (z*16+x)."""
    out = np.empty(256, dtype=np.int32)
    i = 0
    for L in longs:
        u = L & ((1 << 64) - 1)
        for k in range(7):
            if i >= 256:
                return out
            out[i] = (u >> (k * 9)) & 0x1FF
            i += 1
    return out

# ---------------------------------------------------------------- région
def render_region(args):
    name, path = args
    m = re.match(r"r\.(-?\d+)\.(-?\d+)\.mca", name)
    rx, rz = int(m.group(1)), int(m.group(2))
    data = Path(path).read_bytes()
    color = np.zeros((TILE_PX, TILE_PX, 4), dtype=np.uint8)
    height = np.zeros((TILE_PX, TILE_PX), dtype=np.uint16)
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
            parsed = parse_chunk(raw)
        except Exception:
            continue
        if not parsed:
            continue
        status, ws, of, sections = parsed
        if status != "minecraft:full" or ws is None:
            continue
        cx, cz = idx % 32, idx // 32
        hm = unpack_heightmap(ws)
        ofm = unpack_heightmap(of) if of else None
        sec_by_y = {s[0]: s for s in sections}
        # pré-décodage par section utilisée : palette -> couleurs
        sec_colors = {}
        for sy, palette, sdata in sections:
            sec_colors[sy] = np.array([block_color(p) for p in palette], dtype=np.uint8)
        base_px, base_pz = cx * 16 // STEP, cz * 16 // STEP
        for lz in range(0, 16, STEP):
            row = base_pz + lz // STEP
            for lx in range(0, 16, STEP):
                v = int(hm[lz * 16 + lx])
                if v <= 0:
                    continue
                y = v - 65  # y du bloc de surface
                sy = y // 16
                sec = sec_by_y.get(sy)
                if sec is None:
                    continue
                _, palette, sdata = sec
                if len(palette) == 1 or sdata is None:
                    pi = 0
                else:
                    bits = max(4, (len(palette) - 1).bit_length())
                    per = 64 // bits
                    bi = ((y % 16) * 16 + lz) * 16 + lx
                    li, boff = bi // per, (bi % per) * bits
                    if li >= len(sdata):
                        continue
                    pi = ((sdata[li] & ((1 << 64) - 1)) >> boff) & ((1 << bits) - 1)
                    if pi >= len(palette):
                        continue
                col = sec_colors[sy][pi].astype(np.float32)
                bname = palette[pi]
                if bname.endswith(":water") and ofm is not None:
                    depth = v - int(ofm[lz * 16 + lx])
                    if depth > 1:
                        f = max(0.35, 1.0 - depth * 0.045)
                        col = col * f + np.array([10, 25, 80], dtype=np.float32) * (1 - f)
                px = base_px + lx // STEP
                color[row, px, 0:3] = np.clip(col, 0, 255).astype(np.uint8)
                color[row, px, 3] = 255
                height[row, px] = v
        chunks_ok += 1
    # ombrage simple selon le relief (gradient de hauteur)
    h = height.astype(np.float32)
    gx = np.zeros_like(h); gz = np.zeros_like(h)
    gx[:, 1:] = h[:, 1:] - h[:, :-1]
    gz[1:, :] = h[1:, :] - h[:-1, :]
    shade = np.clip(1.0 - (gx + gz) * 0.06, 0.55, 1.35)
    mask = color[:, :, 3] > 0
    for ch in range(3):
        c = color[:, :, ch].astype(np.float32) * shade
        color[:, :, ch] = np.where(mask, np.clip(c, 0, 255), 0).astype(np.uint8)
    TILES_COLOR.mkdir(parents=True, exist_ok=True)
    TILES_HEIGHT.mkdir(parents=True, exist_ok=True)
    Image.fromarray(color, "RGBA").save(TILES_COLOR / f"r.{rx}.{rz}.png", optimize=True)
    Image.fromarray(height, mode="I;16").save(TILES_HEIGHT / f"r.{rx}.{rz}.png", optimize=True)
    return name, chunks_ok, int(mask.sum())

# ---------------------------------------------------------------- synchro
def main():
    t0 = time.time()
    BASE.mkdir(parents=True, exist_ok=True)
    if not REGIONS.is_dir():
        log(f"ERREUR : dossier régions introuvable : {REGIONS} "
            "(définissez MC3D_WORLD, voir config.py)")
        return 2
    state = {}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text())
        except Exception:
            state = {}
    remote = {}
    for f in sorted(REGIONS.glob("r.*.*.mca")):
        if re.fullmatch(r"r\.-?\d+\.-?\d+\.mca", f.name):
            st = f.stat()
            remote[f.name] = {"size": st.st_size,
                              "modified_at": st.st_mtime}
    log(f"{len(remote)} régions locales, "
        f"{sum(v['size'] for v in remote.values())/1048576:.0f} Mio au total")

    to_download, to_render = [], []
    for name, meta in sorted(remote.items()):
        local = REGIONS / name
        known = state.get(name)
        unchanged = (known and known.get("size") == meta["size"]
                     and known.get("modified_at") == meta["modified_at"])
        if not unchanged:
            to_render.append(name)
        elif not (TILES_COLOR / name.replace(".mca", ".png")).exists():
            to_render.append(name)
    removed = [n for n in state if n not in remote]
    for n in removed:
        for d in (TILES_COLOR, TILES_HEIGHT):
            p = d / n.replace(".mca", ".png")
            if p.exists():
                p.unlink()
        state.pop(n, None)
    if removed:
        log(f"{len(removed)} régions disparues, tuiles supprimées")

    errors = []
    to_render = sorted(set(to_render))
    if to_render:
        log(f"Rendu de {len(to_render)} régions ({MAX_PARSE} processus)…")
        jobs = [(n, str(REGIONS / n)) for n in to_render]
        with ProcessPoolExecutor(max_workers=MAX_PARSE) as ex:
            for name, chunks, pixels in ex.map(render_region, jobs):
                log(f"  {name} : {chunks} chunks, {pixels} px")
                state[name] = {**remote[name], "chunks": chunks, "pixels": pixels,
                               "rendered_at": datetime.now(timezone.utc).isoformat()}
    # régions inchangées déjà rendues : conserver l'état ; nouvelles sans rendu ?
    for name, meta in remote.items():
        if name not in state and (TILES_COLOR / name.replace(".mca", ".png")).exists():
            state[name] = {**meta}
    STATE_FILE.write_text(json.dumps(state, indent=1, ensure_ascii=False))

    # manifest + overview
    tiles = []
    xs, zs = [], []
    for name in sorted(remote):
        m = re.match(r"r\.(-?\d+)\.(-?\d+)\.mca", name)
        rx, rz = int(m.group(1)), int(m.group(2))
        xs.append(rx); zs.append(rz)
        tiles.append({
            "region": [rx, rz],
            "color": f"tiles/color/r.{rx}.{rz}.png",
            "height": f"tiles/height/r.{rx}.{rz}.png",
            "block_origin": [rx * 512, rz * 512],
            "chunks": state.get(name, {}).get("chunks"),
            "pixels": state.get(name, {}).get("pixels"),
        })
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dimension": "overworld",
        "step_blocks": STEP,
        "tile_blocks": 512,
        "tile_pixels": TILE_PX,
        "height_encoding": "PNG 16 bits, valeur = hauteur packée brute ; y du bloc de surface = valeur - 65 ; 0 = vide",
        "color_encoding": "PNG RGBA, alpha 0 = chunk absent/non généré",
        "region_bounds": {"x": [min(xs), max(xs)], "z": [min(zs), max(zs)]},
        "block_bounds": {"x": [min(xs) * 512, (max(xs) + 1) * 512 - 1],
                         "z": [min(zs) * 512, (max(zs) + 1) * 512 - 1]},
        "tiles": tiles,
    }
    MANIFEST_FILE.write_text(json.dumps(manifest, indent=1, ensure_ascii=False))
    make_overview(manifest)
    dt = time.time() - t0
    log(f"Terminé en {dt:.0f}s — {len(to_render)} régions rendues, {len(errors)} erreurs")
    return 1 if errors else 0

def make_overview(manifest):
    """Vue d'ensemble réduite (facteur 4) pour contrôle visuel rapide."""
    (x0, x1), (z0, z1) = manifest["region_bounds"]["x"], manifest["region_bounds"]["z"]
    scale = 4
    w = (x1 - x0 + 1) * TILE_PX // scale
    h = (z1 - z0 + 1) * TILE_PX // scale
    canvas = Image.new("RGBA", (w, h), (24, 28, 36, 255))
    for t in manifest["tiles"]:
        p = BASE / t["color"]
        if not p.exists():
            continue
        img = Image.open(p).resize((TILE_PX // scale, TILE_PX // scale), Image.NEAREST)
        canvas.alpha_composite(img, ((t["region"][0] - x0) * TILE_PX // scale,
                                     (t["region"][1] - z0) * TILE_PX // scale))
    canvas.convert("RGB").save(BASE / "overview.png", optimize=True)

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"ERREUR FATALE : {e}")
        sys.exit(2)
