#!/usr/bin/env python3
"""Cut a subject out of a photo locally, at the photo's own resolution.

  cutout.py INPUT OUTPUT.png [--model birefnet-general|isnet-general-use]
            [--target-height CSS_PX] [--scale 2]
            [--fg-threshold 240] [--bg-threshold 10] [--erode 10]

Needs rembg (`python3 -m pip install "rembg[cpu,cli]"`) and Pillow. rembg downloads
its model on first run. No generative fallback is used: the output is only the
photo's own pixels with an alpha mask, never resized.

Writes OUTPUT.png plus `<stem>.dark.png` and `<stem>.light.png` previews beside it,
and prints the image size, the subject's bounding box and the tallest heights it can
fill at 1x (the floor) and sharply at the render scale. With --target-height, exits 1
when the subject is shorter than the target (below 1x; outputs are still written) and
exits 0 with a one-line warning on stderr when it is between 1x and target * scale
pixels: usable, slightly soft. Exit 1 also for a missing input, a failed alpha matting
and any other failure (a model download error, running out of memory), each as one
line on stderr. Exit 2: rembg missing.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Callable, NamedTuple

INSTALL = 'python3 -m pip install "rembg[cpu,cli]"'
ALPHA_MIN = 16  # faint matting fuzz below this does not count as subject
DARK = (16, 16, 16, 255)
LIGHT = (240, 240, 240, 255)


class CutoutError(Exception):
    pass


class Result(NamedTuple):
    size: tuple[int, int]
    bbox: tuple[int, int, int, int]  # left, top, right, bottom
    subject_px: int
    max_css_height: int
    fits: bool  # at least the target at 1x, the floor; True when no target was given
    sharp: bool  # at least the target at the render scale; True with no target


def preview_paths(output_path: Path) -> tuple[Path, Path]:
    stem = output_path.stem
    return (
        output_path.with_name(f"{stem}.dark.png"),
        output_path.with_name(f"{stem}.light.png"),
    )


def cut(
    input_path: Path,
    output_path: Path,
    segment: Callable,
    target_height: int | None = None,
    scale: int = 2,
) -> Result:
    """Segment `input_path` into an RGBA PNG at `output_path`; never resizes.

    `segment` maps a PIL RGB image to a PIL RGBA image of the same size.
    """
    from PIL import Image, ImageOps  # pyright: ignore[reportMissingImports]

    with Image.open(input_path) as opened:
        photo = ImageOps.exif_transpose(opened).convert("RGB")
    cutout = segment(photo)
    if cutout.size != photo.size:
        raise CutoutError(
            f"segmenter returned {cutout.size[0]}x{cutout.size[1]} for a "
            f"{photo.size[0]}x{photo.size[1]} photo; refusing to resample"
        )
    cutout = cutout.convert("RGBA")
    mask = cutout.getchannel("A").point(lambda v: 255 if v >= ALPHA_MIN else 0)
    bbox = mask.getbbox()
    if bbox is None:
        raise CutoutError(f"the cutout is empty: no pixel has alpha >= {ALPHA_MIN}")

    cutout.save(output_path, format="PNG")
    for path, color in zip(preview_paths(output_path), (DARK, LIGHT)):
        Image.alpha_composite(Image.new("RGBA", cutout.size, color), cutout).save(
            path, format="PNG"
        )

    subject_px = bbox[3] - bbox[1]
    fits = target_height is None or subject_px >= target_height
    sharp = target_height is None or subject_px >= target_height * scale
    return Result(cutout.size, bbox, subject_px, subject_px // scale, fits, sharp)


def build_rembg_segmenter(
    rembg, model: str, fg_threshold: int, bg_threshold: int, erode: int
) -> Callable:
    session = rembg.new_session(model)

    from rembg.bg import alpha_matting_cutout  # pyright: ignore[reportMissingImports]

    def segment(photo):
        # Matting is called directly: rembg.remove() quietly returns an unmatted
        # cutout when matting raises, and the owner would never know.
        mask = rembg.remove(photo, session=session, only_mask=True)
        try:
            return alpha_matting_cutout(photo, mask, fg_threshold, bg_threshold, erode)
        except ValueError as err:
            raise CutoutError(
                f"alpha matting failed ({err}); re-run with other "
                "--fg-threshold/--bg-threshold/--erode values or the other --model"
            ) from err

    return segment


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path, help="RGBA PNG to write")
    parser.add_argument(
        "--model",
        default="birefnet-general",
        choices=("birefnet-general", "isnet-general-use"),
    )
    parser.add_argument(
        "--target-height", type=int, help="rendered subject height in CSS px"
    )
    parser.add_argument(
        "--scale", type=int, default=2, help="render device scale factor"
    )
    parser.add_argument("--fg-threshold", type=int, default=240)
    parser.add_argument("--bg-threshold", type=int, default=10)
    parser.add_argument("--erode", type=int, default=10)
    args = parser.parse_args(argv)

    try:
        import rembg  # pyright: ignore[reportMissingImports]
    except ImportError:
        print(
            f"cutout.py: rembg is required and is not installed. Install it with:\n  {INSTALL}\n"
            "No generative fallback is used; the cutout is not attempted.",
            file=sys.stderr,
        )
        return 2

    if not args.input.is_file():  # before the model loads or downloads
        print(f"cutout.py: {args.input} is not a file", file=sys.stderr)
        return 1

    try:
        segment = build_rembg_segmenter(
            rembg, args.model, args.fg_threshold, args.bg_threshold, args.erode
        )
        result = cut(args.input, args.output, segment, args.target_height, args.scale)
    except (CutoutError, OSError) as err:
        print(f"cutout.py: {err}", file=sys.stderr)
        return 1
    except Exception as err:  # noqa: BLE001 - model download, out of memory, rembg errors
        print(f"cutout.py: {type(err).__name__}: {err}", file=sys.stderr)
        return 1

    left, top, right, bottom = result.bbox
    dark, light = preview_paths(args.output)
    print(f"image: {result.size[0]}x{result.size[1]} px")
    print(f"subject bbox: left={left} top={top} right={right} bottom={bottom}")
    print(f"subject height: {result.subject_px} px")
    print(
        f"largest sharp rendered height at {args.scale}x: {result.max_css_height} CSS px"
    )
    print(f"largest rendered height at 1x (floor): {result.subject_px} CSS px")
    print(f"wrote {args.output}, {dark}, {light}")
    if not result.fits:
        print(
            f"cutout.py: the subject is {result.subject_px} px tall; a {args.target_height} CSS px "
            f"placement needs at least {args.target_height} px at 1x. The largest height it can "
            f"fill at 1x is {result.subject_px} CSS px. It must not be upscaled: pick another "
            "photo or a smaller placement.",
            file=sys.stderr,
        )
        return 1
    if not result.sharp:
        print(
            f"cutout.py: the subject is {result.subject_px} px tall; a {args.target_height} CSS px "
            f"placement wants {args.target_height * args.scale} px for full sharpness at "
            f"{args.scale}x, so it will render slightly soft. It is above the 1x floor "
            f"({args.target_height} px), so it is usable.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
