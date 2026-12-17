r"""Builds an upscaled texture pack (.rtz) from textures dumped by the game.

    1. Dump: play with  SouthParkRecompiled.exe --dump-textures [dump folder]
       (without a folder: %LOCALAPPDATA%\SouthParkRecompiled\texture_dump)
       Every texture the game uses is written once (raw TMEM and tile parameters, named by
       its RT64 hash). Play through the parts of the game you want covered.
    2. Build:
       python tools/make_texture_pack.py all <dump folder> <work folder> [--scale 4] [--model realesrgan-x4plus-anime]
       or the steps one by one: decode, upscale, pack.
    3. Put <work folder>/southpark_hd.rtz into the game's mods/ folder and enable it in Mods.

Steps:
  decode   turns each dump into a PNG at the original size (work/native), decoding TMEM exactly as
           RT64's sampler does (shaders/TextureDecoder.hlsli): odd-row word swap, RGBA32 split
           across the two TMEM halves, palettes in the upper half.
  upscale  runs Real-ESRGAN (ncnn-vulkan) over the colour and the alpha separately (work/hd):
           the texture is padded the way the game samples it (wrap, mirror or clamp) so tiling
           textures stay seamless, colour under transparent pixels is bled in from the
           neighbours so edges get no halo, and one-bit alpha stays one-bit.
           Small textures (both sides up to --prescale-max, 32 by default) are first doubled
           with nearest-neighbour: to the model a one-texel detail such as a pupil in a 32x32
           portrait looks like noise and is smoothed away, a 2x2 block survives. The result is
           brought back down to --scale.
           Letters, digits and other solid shapes with an anti-aliased rim keep their outline from
           the original instead (smooth enlargement cut at half coverage): the model drew the
           font's faint bottom row as a separate line under each letter.
  pack     writes rt64.json (textures matched by their RT64 hash) and mod.json (fields in
           work/mod.json, if present, replace the defaults: authors, version, description; a
           work/thumb.png, about 256x256, becomes the picture on the Mods page), then runs
           RT64's texture_packer to make the .rtz.

Hand-made fixes: put a PNG named after the texture's hash into work/overrides (find the hash
in work/native, where every texture is saved at its original size under its hash). Any size
works; the pack uses it instead of the upscaled one, and rebuilding keeps it.

The pack is made from your own copy of the game and is meant for your own use.
"""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ESRGAN = ROOT.parent / "Tools" / "realesrgan" / "realesrgan-ncnn-vulkan.exe"
DEFAULT_PACKER = ROOT / "build" / "texture_packer.exe"
DEFAULT_TORCH_PYTHON = ROOT / ".venv-upscale" / "Scripts" / "python.exe"
MODEL_FILES = (".pth", ".safetensors")

G_IM_FMT_RGBA, G_IM_FMT_YUV, G_IM_FMT_CI, G_IM_FMT_IA, G_IM_FMT_I = 0, 1, 2, 3, 4
G_IM_SIZ_4b, G_IM_SIZ_8b, G_IM_SIZ_16b, G_IM_SIZ_32b = 0, 1, 2, 3
G_TX_MIRROR, G_TX_CLAMP = 1, 2
TMEM_PALETTE = 0x800
PAD = 8  # texels of padding around each texture before upscaling


# --- decode -------------------------------------------------------------------------------------

def expand5(v):
    return ((v << 3) | (v >> 2)).astype(np.uint8)


def rgba16(v):
    v = v.astype(np.uint32)
    r, g, b = expand5((v >> 11) & 31), expand5((v >> 6) & 31), expand5((v >> 1) & 31)
    a = np.where(v & 1, 255, 0).astype(np.uint8)
    return np.stack([r, g, b, a], -1)


def ia16(v):
    v = v.astype(np.uint32)
    i, a = (v >> 8).astype(np.uint8), (v & 0xFF).astype(np.uint8)
    return np.stack([i, i, i, a], -1)


def decode_texture(tmem, tile, width, height, tlut):
    """RGBA uint8 array (height, width, 4), sampling TMEM like RT64's sampleTMEM."""
    fmt, siz = tile["fmt"], tile["siz"]
    address, stride = tile["tmem"] * 8, tile["line"] * 8
    if stride == 0 or width == 0 or height == 0:
        return None
    is_rgba32 = fmt == G_IM_FMT_RGBA and siz == G_IM_SIZ_32b
    uses_tlut = tlut in ("RGBA16", "IA16", 1, 2)
    shift = 2 if is_rgba32 else siz
    mask = 0x7FF if (is_rgba32 or uses_tlut) else 0xFFF

    y, x = np.mgrid[0:height, 0:width].astype(np.int64)
    odd_row = (y & 1).astype(bool)

    def load(rel, or_address=0):
        row_start = (rel // stride) * stride
        word = (rel - row_start) // 4
        swapped = address + row_start + ((word ^ 1) * 4) + (rel & 3)
        final = np.where(odd_row, swapped, address + rel)
        return tmem[((final & mask) | or_address) & 0xFFF].astype(np.uint32)

    pixel = y * stride + ((x << shift) >> 1)
    p0, p1 = load(pixel), load(pixel + 1)
    nibble = np.where((x & 1).astype(bool), p0 & 0xF, (p0 >> 4) & 0xF)

    if uses_tlut:
        if siz == G_IM_SIZ_4b:
            pal = TMEM_PALETTE + (tile["palette"] << 7) + (nibble << 3)
        else:
            pal = TMEM_PALETTE + (p0 << 3)
        value = (tmem[pal & 0xFFF].astype(np.uint32) << 8) | tmem[(pal + 1) & 0xFFF]
        return rgba16(value) if tlut in ("RGBA16", 1) else ia16(value)

    if siz == G_IM_SIZ_4b:
        if fmt == G_IM_FMT_IA:
            i = (((nibble >> 1) & 7) * 255 // 7).astype(np.uint8)
            return np.stack([i, i, i, np.where(nibble & 1, 255, 0).astype(np.uint8)], -1)
        if fmt == G_IM_FMT_CI:
            i = ((tile["palette"] << 4) | nibble).astype(np.uint8)
            return np.stack([i, i, i, i], -1)
        i = (nibble * 17).astype(np.uint8)
        return np.stack([i, i, i, i], -1)
    if siz == G_IM_SIZ_8b:
        if fmt == G_IM_FMT_IA:
            i, a = ((p0 >> 4) * 17).astype(np.uint8), ((p0 & 0xF) * 17).astype(np.uint8)
            return np.stack([i, i, i, a], -1)
        i = p0.astype(np.uint8)
        return np.stack([i, i, i, i], -1)
    if siz == G_IM_SIZ_16b:
        v = (p0 << 8) | p1
        if fmt == G_IM_FMT_RGBA:
            return rgba16(v)
        if fmt == G_IM_FMT_IA:
            return ia16(v)
        a, b = p0.astype(np.uint8), p1.astype(np.uint8)
        return np.stack([a, b, a, b], -1)
    if siz == G_IM_SIZ_32b and is_rgba32:
        p2, p3 = load(pixel, 0x800), load(pixel + 1, 0x800)
        return np.stack([p0, p1, p2, p3], -1).astype(np.uint8)
    return None


def cmd_decode(dump, work):
    native = work / "native"
    native.mkdir(parents=True, exist_ok=True)
    index = {}
    skipped = dynamic = 0
    # Sources the game found drawing a new texture every frame (the radar): it stops dumping them
    # after a few, and the few it wrote are left out here. Same key as RT64's dump writer.
    dynamic_path = dump / "rt64_dynamic_textures.txt"
    dynamic_sources = set(dynamic_path.read_text().split("\n")) - {""} if dynamic_path.exists() else set()
    for tile_path in sorted(dump.glob("*.tile.json")):
        name = tile_path.name[: -len(".tile.json")]      # "<hash>.v<version>"
        rt64_hash, version = name.split(".v")
        tmem_path = dump / f"{name}.tmem"
        if not tmem_path.exists():
            continue
        info = json.loads(tile_path.read_text())
        rice_path = dump / f"{name}.rice.json"
        if dynamic_sources and rice_path.exists():
            source = json.loads(rice_path.read_text())["texture"]
            key = f"{source['address']:08x} {info['width']} {info['height']} {source['fmt']} {source['siz']}"
            if key in dynamic_sources:
                dynamic += 1
                continue
        tmem = np.frombuffer(tmem_path.read_bytes(), dtype=np.uint8)
        rgba = decode_texture(tmem, info["tile"], info["width"], info["height"], info["tlut"])
        if rgba is None:
            skipped += 1
            continue
        Image.fromarray(rgba, "RGBA").save(native / f"{rt64_hash}.png")
        tile = info["tile"]
        index[rt64_hash] = {
            "version": int(version),
            "width": info["width"], "height": info["height"],
            "clamp_s": bool(tile["cms"] & G_TX_CLAMP) or tile["masks"] == 0,
            "clamp_t": bool(tile["cmt"] & G_TX_CLAMP) or tile["maskt"] == 0,
            "mirror_s": bool(tile["cms"] & G_TX_MIRROR), "mirror_t": bool(tile["cmt"] & G_TX_MIRROR),
        }
    (work / "textures.json").write_text(json.dumps(index, indent=1))
    print(f"decoded {len(index)} textures into {native} ({skipped} in unsupported formats skipped"
          + (f", {dynamic} redrawn every frame left out" if dynamic else "") + ")")


# --- upscale ------------------------------------------------------------------------------------

def pad_axis(a, axis, clamp, mirror):
    mode = "edge" if clamp else ("symmetric" if mirror else "wrap")
    widths = [(0, 0)] * a.ndim
    widths[axis] = (PAD, PAD)
    return np.pad(a, widths, mode=mode)


def bleed_colour(rgba):
    """Fills the colour of fully transparent pixels from opaque neighbours (no dark halos)."""
    rgb = rgba[..., :3].astype(np.float32)
    known = rgba[..., 3] > 0
    if known.all() or not known.any():
        return rgba[..., :3]
    for _ in range(16):
        if known.all():
            break
        acc = np.zeros_like(rgb)
        cnt = np.zeros(known.shape, np.float32)
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            k = np.roll(known, (dy, dx), (0, 1))
            acc += np.roll(rgb, (dy, dx), (0, 1)) * k[..., None]
            cnt += k
        fill = (~known) & (cnt > 0)
        rgb[fill] = acc[fill] / cnt[fill][:, None]
        known = known | fill
    return rgb.clip(0, 255).astype(np.uint8)


def to_ycc(rgb):
    rgb = rgb.astype(np.float32)
    y = rgb @ np.array([0.299, 0.587, 0.114], np.float32)
    return y, (rgb[..., 2] - y) * 0.564, (rgb[..., 0] - y) * 0.713


def from_ycc(y, cb, cr):
    r = y + cr / 0.713
    b = y + cb / 0.564
    g = (y - 0.299 * r - 0.114 * b) / 0.587
    return np.stack([r, g, b], -1).clip(0, 255).round().astype(np.uint8)


def resize_f(a, size, resample):
    return np.array(Image.fromarray(a.astype(np.float32), "F").resize(size, resample))


def fix_colour(rgb, reference):
    """Gives the upscaled colour the chroma of the original at the original's resolution, keeping
    the upscaled brightness detail: the model tints faint details (a light grey pupil turned red)
    and adds colour fringes, while the original's colours are what the game was drawn with."""
    y, cb, cr = to_ycc(rgb)
    _, ref_cb, ref_cr = to_ycc(reference)
    size, small = (rgb.shape[1], rgb.shape[0]), (reference.shape[1], reference.shape[0])
    cb = cb + resize_f(ref_cb - resize_f(cb, small, Image.BOX), size, Image.BILINEAR)
    cr = cr + resize_f(ref_cr - resize_f(cr, small, Image.BOX), size, Image.BILINEAR)
    return from_ycc(y, cb, cr)


def dilate(mask):
    padded = np.pad(mask, 1)
    out = np.zeros_like(mask)
    for dy in range(3):
        for dx in range(3):
            out |= padded[dy:dy + mask.shape[0], dx:dx + mask.shape[1]]
    return out


def count_blobs(mask, limit):
    """Connected areas (8-neighbour) of a mask, counting stops past limit."""
    seen = np.zeros_like(mask)
    count = 0
    for y, x in zip(*np.nonzero(mask)):
        if seen[y, x]:
            continue
        count += 1
        if count > limit:
            break
        seen[y, x] = True
        stack = [(y, x)]
        while stack:
            cy, cx = stack.pop()
            for ny in range(max(cy - 1, 0), min(cy + 2, mask.shape[0])):
                for nx in range(max(cx - 1, 0), min(cx + 2, mask.shape[1])):
                    if mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
    return count


def is_shape(a):
    """A solid shape with an anti-aliased rim: a letter, a digit, a piece of a sprite. Nearly every
    partly transparent texel touches a solid one, and there are only a few separate shapes (noise
    and smoke have dozens of specks, or broad soft areas)."""
    top = int(a.max())
    solid = a >= top * 0.8
    rim = (a > 0) & ~solid
    if not rim.any() or not solid.any():
        return False
    return (rim & dilate(solid)).sum() >= 0.75 * rim.sum() and count_blobs(a >= top * 0.5, 6) <= 6


def open_edges(a, meta):
    """The clamped edges of a shape where it ends, as (axis, side) pairs. Past a clamped edge the
    game repeats the last row or column, and the letters are drawn about a texel beyond their
    texture: a faint anti-aliasing row at the bottom showed as a streak under each letter, the
    round bottom of C, G or S as a tail like a cedilla. An edge without fully solid texels is the
    anti-aliased end of the shape; one with solid texels (a big letter cut into strips) carries
    on into the next piece."""
    top = int(a.max())
    edges = []
    for axis, clamp in ((1, meta["clamp_s"]), (0, meta["clamp_t"])):
        if clamp:
            for side, edge in ((0, 0), (1, a.shape[axis] - 1)):
                if np.take(a, edge, axis).max() < top * 0.95:
                    edges.append((axis, side))
    return edges


def pad_shape(a, meta):
    """Pads a shape's alpha for shape_alpha, the way the game samples it, except that past an
    edge where the shape ends there is nothing."""
    ends = open_edges(a, meta)
    for axis, clamp, mirror in ((1, meta["clamp_s"], meta["mirror_s"]), (0, meta["clamp_t"], meta["mirror_t"])):
        padded = pad_axis(a, axis, clamp, mirror)
        for side in (0, 1):
            if (axis, side) in ends:
                index = [slice(None)] * 2
                index[axis] = slice(0, PAD) if side == 0 else slice(PAD + a.shape[axis], None)
                padded[tuple(index)] = 0
        a = padded
    return a


def clear_open_edges(a_hd, native_a, meta):
    """Empties the outermost upscaled row or column at the edges where the shape ends: the game
    repeats it past the edge, and a letter reaching that close to the edge would get a tail."""
    for axis, side in open_edges(native_a, meta):
        index = [slice(None)] * 2
        index[axis] = 0 if side == 0 else -1
        a_hd[tuple(index)] = 0
    return a_hd


def shape_alpha(a, scale):
    """The alpha of a shape, upscaled as an outline: a smooth enlargement cut at half coverage,
    with a one-pixel soft edge. The model takes a faint anti-aliasing row (under the font's
    letters) for a stroke of its own and draws it as a thin line apart from the letter; cut at
    half coverage it is part of the edge, as it was drawn to be."""
    top = float(a.max())
    big = resize_f(a.astype(np.float32), (a.shape[1] * scale, a.shape[0] * scale), Image.BICUBIC)
    ramp = 0.12 * top
    t = ((big - 0.5 * top + ramp) / (2 * ramp)).clip(0, 1)
    return (t * t * (3 - 2 * t) * top).round().astype(np.uint8)


def run_esrgan(esrgan, model, scale, src, dst, torch_python):
    dst.mkdir(parents=True, exist_ok=True)
    if Path(model).suffix.lower() in MODEL_FILES:
        # A PyTorch model (OpenModelDB): spandrel in the interpreter that has torch.
        cmd = [str(torch_python), str(Path(__file__).with_name("upscale_torch.py")), str(model), str(src), str(dst)]
        print("running", " ".join(cmd))
        subprocess.run(cmd, check=True)
        return
    cmd = [str(esrgan), "-i", str(src), "-o", str(dst), "-n", model, "-s", str(scale),
           "-m", str(esrgan.parent / "models"), "-f", "png"]
    print("running", " ".join(cmd))
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)


def read_hash_list(path):
    if not path.exists():
        return set()
    return {line.split("#")[0].strip() for line in path.read_text().splitlines()} - {""}


def is_detailed(rgba, rgb):
    """Which model a texture goes to in the mixed mode. The cartoon model draws flat colour and
    clean edges, right for letters, the interface and anything with transparency; on wood, brick,
    ground or noise it paints streaks and scales, where the game-texture model keeps the look."""
    if min(rgba.shape[:2]) < 32:
        return False  # letters, icons
    y = rgb.astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32)
    if np.abs(np.diff(y, axis=1)).mean() + np.abs(np.diff(y, axis=0)).mean() > 100:
        return True  # noise (smoke, dust): the cartoon model turns it into scales
    opaque = (rgba[..., 3] == 255).all()
    grey = (rgba[..., 0] == rgba[..., 1]).all() and (rgba[..., 1] == rgba[..., 2]).all()
    return opaque and not grey


def cmd_upscale(work, esrgan, model, model_detailed, scale, min_size, prescale_max, skip_sparse, torch_python):
    index = json.loads((work / "textures.json").read_text())
    groups = {"flat": model} if not model_detailed else {"flat": model, "detailed": model_detailed}
    force = {g: read_hash_list(work / f"{g}.txt") for g in ("flat", "detailed")}
    hd = work / "hd"
    for d in (work / "stage", work / "up", hd, *(work / n for n in ("stage_rgb", "stage_alpha", "up_rgb", "up_alpha"))):
        shutil.rmtree(d, ignore_errors=True)
    hd.mkdir(parents=True)
    dirs = {g: {(step, k): work / step / g / k for step in ("stage", "up") for k in ("rgb", "alpha")} for g in groups}
    for g in dirs.values():
        for d in g.values():
            d.mkdir(parents=True)

    alpha_kind, group_of, prescaled, shapes, sparse = {}, {}, set(), {}, 0
    for h, meta in index.items():
        rgba = np.array(Image.open(work / "native" / f"{h}.png").convert("RGBA"))
        if min(rgba.shape[:2]) < min_size:
            continue
        a = rgba[..., 3]
        if min(rgba.shape[:2]) >= 32 and (a > 0).mean() < skip_sparse:
            sparse += 1  # a few dots on a transparent field: the radar, redrawn every frame
            continue
        alpha_kind[h] = "opaque" if (a == 255).all() else ("binary" if np.isin(a, (0, 255)).all() else
                                                           ("shape" if is_shape(a) else "soft"))
        rgb = bleed_colour(rgba)
        if "detailed" in groups and h not in force["flat"] and (h in force["detailed"] or is_detailed(rgba, rgb)):
            g = "detailed"
        else:
            g = "flat"
        group_of[h] = g
        if alpha_kind[h] == "shape":
            shapes[h] = pad_shape(a, meta)
        for axis, clamp, mirror in ((1, meta["clamp_s"], meta["mirror_s"]), (0, meta["clamp_t"], meta["mirror_t"])):
            rgb = pad_axis(rgb, axis, clamp, mirror)
            a = pad_axis(a, axis, clamp, mirror)
        # Doubling helps the cartoon model keep one-texel details; the game-texture model takes the
        # 2x2 blocks for real detail and keeps them, so it gets the texture as it is.
        if g == "flat" and max(rgba.shape[:2]) <= prescale_max:
            prescaled.add(h)
            rgb = rgb.repeat(2, 0).repeat(2, 1)
            a = a.repeat(2, 0).repeat(2, 1)
        Image.fromarray(rgb, "RGB").save(dirs[g]["stage", "rgb"] / f"{h}.png")
        if alpha_kind[h] not in ("opaque", "shape"):
            Image.fromarray(np.stack([a, a, a], -1), "RGB").save(dirs[g]["stage", "alpha"] / f"{h}.png")

    for g, m in groups.items():
        for k in ("rgb", "alpha"):
            if any(dirs[g]["stage", k].iterdir()):
                run_esrgan(esrgan, m, scale, dirs[g]["stage", k], dirs[g]["up", k], torch_python)

    for h, kind in alpha_kind.items():
        meta = index[h]
        size = (meta["width"] * scale, meta["height"] * scale)
        pre = 2 if h in prescaled else 1
        staged_width = (meta["width"] + 2 * PAD) * pre

        def load(k, mode):
            im = Image.open(dirs[group_of[h]]["up", k] / f"{h}.png").convert(mode)
            crop = PAD * pre * im.width // staged_width  # the model's own scale may differ from --scale
            im = im.crop((crop, crop, im.width - crop, im.height - crop))
            return np.array(im if im.size == size else im.resize(size, Image.LANCZOS))

        native = np.array(Image.open(work / "native" / f"{h}.png").convert("RGBA"))
        rgb = load("rgb", "RGB")
        if kind == "opaque":
            a = np.full(rgb.shape[:2], 255, np.uint8)
        else:
            if kind == "shape":
                a = shape_alpha(shapes[h], scale)[PAD * scale:-PAD * scale, PAD * scale:-PAD * scale]
                a = clear_open_edges(a, native[..., 3], meta)
            else:
                a = load("alpha", "L")
            if kind == "binary":
                a = np.where(a >= 128, 255, 0).astype(np.uint8)
            # The model draws dark outlines where the colour meets the bled-in background; along a
            # transparent edge they show as a dark fringe (under letters, for one). Take the edge
            # colour from the solid inside instead.
            solid = a >= 0.94 * a.max()
            if solid.any():
                rgb = bleed_colour(np.dstack([rgb, np.where(solid, 255, 0).astype(np.uint8)]))
        rgb = fix_colour(rgb, bleed_colour(native))
        seen = native[..., 3] > 0
        if seen.any() and (native[..., 0] == native[..., 1])[seen].all() and (native[..., 1] == native[..., 2])[seen].all():
            y = to_ycc(rgb)[0].clip(0, 255).round().astype(np.uint8)  # grey (I, IA) stays grey
            rgb = np.stack([y, y, y], -1)
        Image.fromarray(np.dstack([rgb, a]), "RGBA").save(hd / f"{h}.png")
    detailed = sum(g == "detailed" for g in group_of.values())
    (work / "groups.json").write_text(json.dumps(group_of, indent=0))
    print(f"upscaled {len(alpha_kind)} textures x{scale} into {hd} "
          f"({detailed} with the detailed model, {len(prescaled)} small ones doubled first, "
          f"{sparse} sparse ones left alone)")


# --- pack ---------------------------------------------------------------------------------------

def cmd_pack(work, packer, name):
    index = json.loads((work / "textures.json").read_text())
    pack = work / "pack"
    shutil.rmtree(pack, ignore_errors=True)
    (pack / "textures").mkdir(parents=True)
    entries = []
    versions = set()
    overrides = work / "overrides"
    overridden = {p.stem for p in overrides.glob("*.png")} if overrides.is_dir() else set()
    for unknown in sorted(overridden - index.keys()):
        print(f"warning: overrides/{unknown}.png matches no dumped texture; skipped")
    for h, meta in sorted(index.items()):
        src = (overrides if h in overridden else work / "hd") / f"{h}.png"
        if not src.exists():
            continue
        shutil.copy2(src, pack / "textures" / f"{h}.png")
        entries.append({"hashes": {"rt64": h, "rice": ""}, "path": f"textures/{h}.png"})
        versions.add(meta["version"])
    if len(versions) > 1:
        sys.exit(f"dumps with different hash versions {sorted(versions)}; dump again with one build")
    extra = ["mod.json"]
    # work/thumb.png, if there is one, is the picture the launcher's Mods page shows for the pack.
    if (work / "thumb.png").exists():
        shutil.copy2(work / "thumb.png", pack / "thumb.png")
        extra.append("thumb.png")
    database = {
        "configuration": {"autoPath": "rt64", "configurationVersion": 3, "hashVersion": versions.pop()},
        "extraFiles": extra,
        "operationFilters": [],
        "textures": entries,
    }
    (pack / "rt64.json").write_text(json.dumps(database, indent=4))
    mod = {
        "id": "southpark_hd_textures",
        "display_name": "South Park HD Textures",
        "short_description": "Upscaled textures",
        "description": "Textures dumped from your own copy of the game and upscaled with Real-ESRGAN "
                       "(tools/make_texture_pack.py).",
        "authors": ["you"],
        "game_id": "southpark",
        "version": "1.0.0",
        "minimum_recomp_version": "0.9.0",
        "dependencies": [],
    }
    # work/mod.json, if there is one, replaces any of these fields (authors, version, description).
    custom = work / "mod.json"
    if custom.exists():
        mod.update(json.loads(custom.read_text(encoding="utf-8")))
    (pack / "mod.json").write_text(json.dumps(mod, indent=4))
    # The packer insists on the low mip cache (it only holds DDS mips, so for PNG it stays small)
    # and writes "<folder name>.rtz" inside the folder it packs.
    subprocess.run([str(packer), str(pack), "--create-low-mip-cache"], check=True)
    subprocess.run([str(packer), str(pack), "--create-pack"], check=True)
    made = pack / f"{pack.name}.rtz"
    target = work / f"{name}.rtz"
    if not made.exists():
        sys.exit("texture_packer made no .rtz; see its output above")
    made.replace(target)
    print(f"{len(entries)} textures in {target} ({len(overridden & index.keys())} from overrides)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["decode", "upscale", "pack", "all"])
    ap.add_argument("dump", type=Path, nargs="?", help="folder written by --dump-textures (decode, all)")
    ap.add_argument("work", type=Path, help="work folder for the intermediate files and the pack")
    ap.add_argument("--scale", type=int, default=4, choices=[2, 3, 4])
    ap.add_argument("--model", default="realesrgan-x4plus-anime",
                    help="a Real-ESRGAN ncnn model name, or a .pth/.safetensors file (e.g. from "
                         "OpenModelDB), run through tools/upscale_torch.py")
    ap.add_argument("--model-detailed", default=None,
                    help="mixed mode: a second model for wood, brick, ground and noise (opaque textures "
                         "of 32 texels or more that are not grey, and noisy ones); --model does the rest. "
                         "work/flat.txt and work/detailed.txt (one hash per line) force a texture either way")
    ap.add_argument("--torch-python", type=Path, default=DEFAULT_TORCH_PYTHON,
                    help="Python with torch and spandrel, for model files")
    ap.add_argument("--min-size", type=int, default=8, help="leave textures smaller than this alone")
    ap.add_argument("--prescale-max", type=int, default=32,
                    help="double textures up to this size with nearest-neighbour before the model "
                         "so one-texel details survive (0: never)")
    ap.add_argument("--skip-sparse", type=float, default=0.05,
                    help="leave textures of 32 texels or more alone when less than this share of them "
                         "is visible (the radar, redrawn every frame, would add thousands)")
    ap.add_argument("--esrgan", type=Path, default=DEFAULT_ESRGAN)
    ap.add_argument("--packer", type=Path, default=DEFAULT_PACKER)
    ap.add_argument("--name", default="southpark_hd")
    a = ap.parse_args()
    a.work.mkdir(parents=True, exist_ok=True)
    if a.step in ("decode", "all"):
        if a.dump is None:
            sys.exit("decode needs the dump folder")
        cmd_decode(a.dump, a.work)
    if a.step in ("upscale", "all"):
        cmd_upscale(a.work, a.esrgan, a.model, a.model_detailed, a.scale, a.min_size, a.prescale_max, a.skip_sparse, a.torch_python)
    if a.step in ("pack", "all"):
        cmd_pack(a.work, a.packer, a.name)


if __name__ == "__main__":
    main()
