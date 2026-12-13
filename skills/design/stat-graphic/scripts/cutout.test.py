#!/usr/bin/env python3
"""Self-tests for cutout.py. The segmenter is replaced, so no model is downloaded.

Run: python3 -B skills/design/stat-graphic/scripts/cutout.test.py

Needs Pillow for the cutout cases (skipped with a message without it). Set
STAT_GRAPHIC_REMBG_E2E=1 with rembg installed to also run the real model once.
"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cutout

Image: Any = None
try:
    from PIL import Image  # pyright: ignore[reportMissingImports]
except ImportError:
    print(
        "skip: Pillow is not installed; the cutout cases are not run", file=sys.stderr
    )

try:
    import rembg  # noqa: F401  # pyright: ignore[reportMissingImports]

    HAVE_REMBG = True
except ImportError:
    HAVE_REMBG = False

WIDTH, HEIGHT = 120, 200
TOP = 30  # planted subject rectangle: rows TOP..TOP+h, columns 40..80


def run_cli(*args, env_extra=None):
    env = dict(os.environ, **(env_extra or {}))
    return subprocess.run(
        [sys.executable, "-B", str(HERE / "cutout.py"), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def planted_segmenter(subject_height, size=None, alpha=255):
    """Keeps the photo's pixels; alpha is `alpha` inside a planted rectangle, else 0."""

    def segment(photo):
        out = photo.convert("RGBA")
        out.putalpha(0)
        if subject_height:
            out.paste(
                Image.new(
                    "RGBA", (40, subject_height), photo.getpixel((50, TOP)) + (alpha,)
                ),
                (40, TOP),
            )
        return out.resize(size) if size else out

    return segment


class MissingRembg(unittest.TestCase):
    def test_exits_2_and_names_the_install_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stubs" / "rembg"
            stub.mkdir(parents=True)
            (stub / "__init__.py").write_text(
                "raise ImportError('rembg is not installed')\n"
            )
            result = run_cli(
                str(Path(tmp) / "in.jpg"),
                str(Path(tmp) / "out.png"),
                env_extra={"PYTHONPATH": str(stub.parent)},
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn('python3 -m pip install "rembg[cpu,cli]"', result.stderr)
            self.assertIn("no generative fallback", result.stderr.lower())
            self.assertFalse((Path(tmp) / "out.png").exists())


@unittest.skipIf(Image is None, "Pillow is not installed")
class Cut(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.src = self.tmp / "photo.png"
        Image.new("RGB", (WIDTH, HEIGHT), (200, 30, 30)).save(self.src)
        self.out = self.tmp / "cut.png"

    def cut(self, segment, **kwargs):
        return cutout.cut(self.src, self.out, segment, **kwargs)

    def test_height_check_edges_at_scale_2(self):
        # Floor is the target at 1x (fits); the target at 2x is sharp.
        target = 50
        for height, fits, sharp in (
            (2 * target, True, True),
            (2 * target - 1, True, False),
            (target, True, False),
            (target - 1, False, False),
        ):
            with self.subTest(subject_height=height):
                result = self.cut(
                    planted_segmenter(height), target_height=target, scale=2
                )
                self.assertEqual(result.subject_px, height)
                self.assertEqual(result.max_css_height, height // 2)
                self.assertIs(result.fits, fits)
                self.assertIs(result.sharp, sharp)

    def test_no_target_is_always_fit_and_sharp(self):
        result = self.cut(planted_segmenter(10))
        self.assertTrue(result.fits)
        self.assertTrue(result.sharp)

    def test_cli_exit_code_and_warning_follow_the_height_check(self):
        # main() builds a rembg segmenter; swap in the planted one and a stub rembg module.
        # Target 50 at 2x: sharp from 100, usable but soft from 50, rejected below.
        for height, code, warns in ((100, 0, False), (99, 0, True), (49, 1, False)):
            with self.subTest(subject_height=height):
                argv = [str(self.src), str(self.out), "--target-height", "50"]
                stderr = io.StringIO()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(
                        mock.patch.dict(sys.modules, {"rembg": mock.Mock()})
                    )
                    stack.enter_context(
                        mock.patch.object(
                            cutout,
                            "build_rembg_segmenter",
                            return_value=planted_segmenter(height),
                        )
                    )
                    stack.enter_context(contextlib.redirect_stderr(stderr))
                    stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    self.assertEqual(cutout.main(argv), code)
                err = stderr.getvalue()
                self.assertEqual("slightly soft" in err, warns)
                self.assertEqual("must not be upscaled" in err, code == 1)

    def run_main(self, rembg_stub, bg_stub, *extra, input_path=None):
        """main() against stub rembg modules; returns (exit code, stderr text)."""
        argv = [str(input_path or self.src), str(self.out), *extra]
        stderr = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(sys.modules, {"rembg": rembg_stub, "rembg.bg": bg_stub})
            )
            stack.enter_context(contextlib.redirect_stderr(stderr))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            return cutout.main(argv), stderr.getvalue()

    def test_failed_alpha_matting_exits_1_and_is_not_silently_replaced(self):
        mask = Image.new("L", (WIDTH, HEIGHT), 255)
        stub = mock.Mock()
        stub.remove.return_value = mask
        bg = mock.Mock()
        bg.alpha_matting_cutout.side_effect = ValueError("trimap is empty")
        code, err = self.run_main(
            stub,
            bg,
            "--fg-threshold",
            "200",
            "--bg-threshold",
            "20",
            "--erode",
            "5",
        )
        self.assertEqual(code, 1)
        self.assertIn("alpha matting failed (trimap is empty)", err)
        self.assertFalse(self.out.exists())
        # Matting is called directly with the CLI values, never via remove(alpha_matting=True).
        self.assertEqual(bg.alpha_matting_cutout.call_args.args[1:], (mask, 200, 20, 5))
        self.assertNotIn("alpha_matting", stub.remove.call_args.kwargs)

    def test_other_failures_are_one_line_with_exit_1(self):
        for name, stub_error in (
            ("model load", RuntimeError("could not load the model")),
            ("memory", MemoryError("out of memory")),
        ):
            with self.subTest(failure=name):
                stub = mock.Mock()
                stub.new_session.side_effect = stub_error
                code, err = self.run_main(stub, mock.Mock())
                self.assertEqual(code, 1)
                self.assertEqual(
                    err.strip(), f"cutout.py: {type(stub_error).__name__}: {stub_error}"
                )

    def test_keyboard_interrupt_is_not_swallowed(self):
        stub = mock.Mock()
        stub.new_session.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_main(stub, mock.Mock())

    def test_missing_input_exits_1_before_the_model_loads(self):
        stub = mock.Mock()
        code, err = self.run_main(
            stub, mock.Mock(), input_path=self.tmp / "missing.jpg"
        )
        self.assertEqual(code, 1)
        self.assertIn("missing.jpg is not a file", err)
        stub.new_session.assert_not_called()

    def test_never_resizes_even_when_the_check_fails(self):
        result = self.cut(planted_segmenter(60), target_height=100, scale=2)
        self.assertFalse(result.fits)  # below the 1x floor
        dark, light = cutout.preview_paths(self.out)
        for path in (self.out, dark, light):
            with self.subTest(path=path.name), Image.open(path) as img:
                self.assertEqual(img.size, (WIDTH, HEIGHT))
        with Image.open(self.out) as img:
            self.assertEqual(img.mode, "RGBA")
            self.assertEqual(img.getchannel("A").getbbox(), (40, TOP, 80, TOP + 60))

    def test_previews_sit_on_dark_and_light_backgrounds(self):
        self.cut(planted_segmenter(60))
        dark, light = cutout.preview_paths(self.out)
        with Image.open(dark) as d, Image.open(light) as lt:
            self.assertLess(sum(d.convert("RGB").getpixel((0, 0))), 150)
            self.assertGreater(sum(lt.convert("RGB").getpixel((0, 0))), 600)

    def test_faint_fuzz_does_not_inflate_the_subject(self):
        result = self.cut(planted_segmenter(80, alpha=16))  # at the threshold counts
        self.assertEqual(result.subject_px, 80)
        with self.assertRaises(cutout.CutoutError):
            self.cut(planted_segmenter(80, alpha=15))

    def test_a_segmenter_that_changes_the_size_is_refused(self):
        with self.assertRaisesRegex(cutout.CutoutError, "resample"):
            self.cut(planted_segmenter(60, size=(WIDTH * 2, HEIGHT * 2)))
        self.assertFalse(self.out.exists())

    def test_empty_alpha_is_an_error(self):
        with self.assertRaisesRegex(cutout.CutoutError, "empty"):
            self.cut(planted_segmenter(0))


@unittest.skipUnless(
    HAVE_REMBG
    and Image is not None
    and os.environ.get("STAT_GRAPHIC_REMBG_E2E") == "1",
    "set STAT_GRAPHIC_REMBG_E2E=1 with rembg and Pillow installed (downloads a model)",
)
class RealModel(unittest.TestCase):
    def test_cli_cuts_a_clear_subject_at_the_input_resolution(self):
        from PIL import ImageDraw  # pyright: ignore[reportMissingImports]

        size = (256, 384)
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "in.png", Path(tmp) / "out.png"
            img = Image.new("RGB", size, (235, 235, 235))
            draw = ImageDraw.Draw(img)
            draw.ellipse((78, 40, 178, 140), fill=(200, 60, 40))  # head
            draw.rounded_rectangle((58, 140, 198, 340), radius=30, fill=(30, 60, 160))
            img.save(src)
            result = run_cli(str(src), str(out), "--model", "isnet-general-use")
            self.assertEqual(result.returncode, 0, result.stderr)
            dark, light = cutout.preview_paths(out)
            for path in (out, dark, light):
                with self.subTest(path=path.name), Image.open(path) as produced:
                    self.assertEqual(produced.size, size)


if __name__ == "__main__":
    unittest.main()
