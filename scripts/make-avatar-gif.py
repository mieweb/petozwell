#!/usr/bin/env python3
"""Build preview/ozwell-avatar.gif from the official preview animation and sprite sheet.

Frame order and per-frame delays are taken from preview/ozwell.gif. Each frame is
drawn from the matching 192 x 208 cell in the transparent ozwell/spritesheet.png
sheet. The preview caption bar is dropped, the cell is padded to a square
(never cropped or stretched), scaled to 256 x 256, and optimized with
gifsicle -O3.
"""

from __future__ import annotations

import argparse
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageSequence, ImageStat


CELL_W = 192
CELL_H = 208
COLUMNS = 8
ROWS = 11
SQUARE = 208
OUT_SIZE = 256
# Nearly transparent anti-aliased edge pixels become fully transparent in the GIF.
ALPHA_CUTOFF = 16
# Fill for transparent pixels during quantization so edges do not pick up black.
QUANTIZE_FILL = (250, 200, 40)
# Preview GIF body is a 2x scale of one sprite cell; the remainder is the caption.
PREVIEW_BODY_H = CELL_H * 2
PREVIEW_BODY_W = CELL_W * 2
MATCH_SIZE = (96, 104)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def load_cells(sheet: Image.Image) -> list[Image.Image]:
    if sheet.size != (CELL_W * COLUMNS, CELL_H * ROWS):
        raise ValueError(
            f"Expected a {CELL_W * COLUMNS} x {CELL_H * ROWS} sprite sheet, got {sheet.size[0]} x {sheet.size[1]}"
        )
    if sheet.mode != "RGBA":
        sheet = sheet.convert("RGBA")
    cells = []
    for row in range(ROWS):
        for col in range(COLUMNS):
            box = (col * CELL_W, row * CELL_H, (col + 1) * CELL_W, (row + 1) * CELL_H)
            cells.append(sheet.crop(box))
    return cells


def preview_background(frame: Image.Image) -> tuple[int, int, int]:
    rgb = frame.convert("RGB")
    return rgb.getpixel((0, 0))


def cell_composites(cells: list[Image.Image], background: tuple[int, int, int]) -> list[Image.Image]:
    """Downscaled RGB composites used only to match preview frames to cells."""
    composites = []
    for cell in cells:
        scaled = cell.resize((CELL_W, CELL_H), Image.Resampling.NEAREST)
        canvas = Image.new("RGB", (CELL_W, CELL_H), background)
        canvas.paste(scaled, (0, 0), scaled)
        composites.append(canvas.resize(MATCH_SIZE, Image.Resampling.BILINEAR))
    return composites


def rgb_mse(a: Image.Image, b: Image.Image) -> float:
    diff = ImageChops.difference(a, b)
    stats = ImageStat.Stat(diff)
    # Mean squared error across RGB channels, using sum of squares.
    pixel_count = a.size[0] * a.size[1]
    return sum(stats.sum2) / (pixel_count * 3)


def match_preview_frames(preview: Image.Image, cells: list[Image.Image]) -> list[tuple[int, int]]:
    """Return (cell_index, duration_ms) for each preview frame."""
    if preview.size[0] != PREVIEW_BODY_W:
        raise ValueError(
            f"Expected preview width {PREVIEW_BODY_W}, got {preview.size[0]}"
        )
    if preview.size[1] < PREVIEW_BODY_H:
        raise ValueError(
            f"Expected preview height of at least {PREVIEW_BODY_H}, got {preview.size[1]}"
        )

    first = preview.convert("RGB")
    background = preview_background(first)
    composites = cell_composites(cells, background)
    mapping: list[tuple[int, int]] = []

    for frame in ImageSequence.Iterator(preview):
        duration = int(frame.info.get("duration") or 100)
        body = frame.convert("RGB").crop((0, 0, PREVIEW_BODY_W, PREVIEW_BODY_H))
        body_small = body.resize(MATCH_SIZE, Image.Resampling.BILINEAR)
        best_idx = 0
        best_mse = float("inf")
        for idx, composite in enumerate(composites):
            err = rgb_mse(body_small, composite)
            if err < best_mse:
                best_mse = err
                best_idx = idx
        mapping.append((best_idx, duration))
    if not mapping:
        raise ValueError("The preview GIF has no frames")
    return mapping


def square_cell(cell: Image.Image) -> Image.Image:
    canvas = Image.new("RGBA", (SQUARE, SQUARE), (0, 0, 0, 0))
    x = (SQUARE - CELL_W) // 2
    y = (SQUARE - CELL_H) // 2
    canvas.paste(cell, (x, y), cell)
    return canvas.resize((OUT_SIZE, OUT_SIZE), Image.Resampling.LANCZOS)


def build_palette(frames: list[Image.Image]) -> Image.Image:
    opaque: list[tuple[int, int, int]] = []
    for im in frames:
        small = im.resize((96, 96), Image.Resampling.BILINEAR)
        pixels = small.load()
        width, height = small.size
        for y in range(height):
            for x in range(width):
                r, g, b, a = pixels[x, y]
                if a >= 128:
                    opaque.append((r, g, b))
    if not opaque:
        raise ValueError("No opaque pixels found in avatar frames")
    side = int(math.ceil(math.sqrt(len(opaque))))
    mosaic = Image.new("RGB", (side, side), QUANTIZE_FILL)
    mosaic.putdata(opaque + [QUANTIZE_FILL] * (side * side - len(opaque)))
    palette_img = mosaic.quantize(
        colors=255, method=Image.Quantize.MAXCOVERAGE, dither=Image.Dither.NONE
    )
    pal = palette_img.getpalette()[: 255 * 3]
    pal = pal + [0, 0, 0] * (256 - len(pal) // 3)
    ref = Image.new("P", (1, 1))
    ref.putpalette(pal)
    return ref


def quantize_frames(frames: list[Image.Image], palette_ref: Image.Image) -> list[Image.Image]:
    transparent = 255
    out = []
    for im in frames:
        alpha = im.getchannel("A")
        rgb = Image.new("RGB", im.size, QUANTIZE_FILL)
        rgb.paste(im.convert("RGB"), mask=alpha)
        quantized = rgb.quantize(palette=palette_ref, dither=Image.Dither.NONE)
        mask = alpha.point(lambda a: 255 if a < ALPHA_CUTOFF else 0)
        quantized.paste(transparent, mask=mask)
        out.append(quantized)
    return out


def find_gifsicle(explicit: str | None) -> str:
    if explicit:
        path = Path(explicit)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise FileNotFoundError(f"gifsicle not found at {explicit}")
        return str(path)
    env = os.environ.get("GIFSICLE")
    if env:
        return find_gifsicle(env)
    found = shutil.which("gifsicle")
    if not found:
        raise FileNotFoundError(
            "gifsicle is required to optimize the avatar GIF. "
            "Install it and make sure it is on PATH, or set GIFSICLE to the binary."
        )
    return found


def optimize_gif(gifsicle: str, src: Path, dest: Path) -> None:
    subprocess.run(
        [
            gifsicle,
            "-O3",
            "--careful",
            "--loopcount=forever",
            str(src),
            "-o",
            str(dest),
        ],
        check=True,
    )


def write_raw_gif(frames: list[Image.Image], durations: list[int], path: Path) -> None:
    transparent = 255
    frames[0].save(
        path,
        save_all=True,
        append_images=frames[1:],
        loop=0,
        duration=durations,
        disposal=2,
        transparency=transparent,
        optimize=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Output GIF path (default: preview/ozwell-avatar.gif)",
    )
    parser.add_argument(
        "--gifsicle",
        help="Path to the gifsicle binary (default: $GIFSICLE or PATH)",
    )
    args = parser.parse_args()

    root = repo_root()
    preview_path = root / "preview" / "ozwell.gif"
    sheet_path = root / "ozwell" / "spritesheet.png"
    output = args.output or (root / "preview" / "ozwell-avatar.gif")
    if not output.is_absolute():
        output = Path.cwd() / output

    if not preview_path.is_file():
        raise FileNotFoundError(preview_path)
    if not sheet_path.is_file():
        raise FileNotFoundError(sheet_path)

    gifsicle = find_gifsicle(args.gifsicle)
    preview = Image.open(preview_path)
    cells = load_cells(Image.open(sheet_path))
    mapping = match_preview_frames(preview, cells)

    frames = [square_cell(cells[idx]) for idx, _dur in mapping]
    durations = [dur for _idx, dur in mapping]
    quantized = quantize_frames(frames, build_palette(frames))

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "ozwell-avatar-raw.gif"
        write_raw_gif(quantized, durations, raw)
        optimize_gif(gifsicle, raw, output)

    print(
        f"Wrote {output} ({output.stat().st_size:,} bytes), "
        f"{len(frames)} frames, {sum(durations)} ms loop"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (FileNotFoundError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
