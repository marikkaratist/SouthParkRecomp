"""Upscales every PNG in a folder with a PyTorch model (.pth / .safetensors) through spandrel, the
model loader chaiNNer uses, so models from OpenModelDB run without conversion.

    python tools/upscale_torch.py <model> <input folder> <output folder> [--tile 192]

Called by make_texture_pack.py when --model is a model file; run it with the interpreter that
has torch and spandrel (see README: HD textures).
"""
import argparse
import sys
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from spandrel import ImageModelDescriptor, ModelLoader


def run(model, x, tile, overlap=16):
    """x: 1x3xHxW in 0..1. Splits into overlapping tiles so large inputs fit in a small GPU."""
    _, _, h, w = x.shape
    if max(h, w) <= tile:
        return model(x)
    s = model.scale
    out = torch.zeros((1, 3, h * s, w * s), device=x.device)
    weight = torch.zeros_like(out)
    step = tile - overlap
    for y0 in range(0, max(h - overlap, 1), step):
        for x0 in range(0, max(w - overlap, 1), step):
            y1, x1 = min(y0 + tile, h), min(x0 + tile, w)
            ya, xa = max(y1 - tile, 0), max(x1 - tile, 0)
            out[..., ya * s:y1 * s, xa * s:x1 * s] += model(x[..., ya:y1, xa:x1])
            weight[..., ya * s:y1 * s, xa * s:x1 * s] += 1
    return out / weight


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model", type=Path)
    ap.add_argument("src", type=Path)
    ap.add_argument("dst", type=Path)
    ap.add_argument("--tile", type=int, default=192, help="largest input side processed in one piece")
    a = ap.parse_args()

    desc = ModelLoader().load_from_file(str(a.model))
    if not isinstance(desc, ImageModelDescriptor):
        sys.exit(f"{a.model} is not an image-to-image model")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = desc.to(device).eval()
    print(f"{a.model.name}: {desc.architecture.name}, x{desc.scale}, on {device}")

    a.dst.mkdir(parents=True, exist_ok=True)
    files = sorted(a.src.glob("*.png"))
    with torch.inference_mode():
        for i, f in enumerate(files, 1):
            img = np.array(Image.open(f).convert("RGB"), np.float32) / 255
            x = torch.from_numpy(img).permute(2, 0, 1)[None].to(device)
            y = run(model, x, a.tile).clamp(0, 1)[0].permute(1, 2, 0).cpu().numpy()
            Image.fromarray((y * 255).round().astype(np.uint8), "RGB").save(a.dst / f.name)
            if i % 100 == 0 or i == len(files):
                print(f"  {i}/{len(files)}", flush=True)
    print(f"model scale {desc.scale}")


if __name__ == "__main__":
    main()
