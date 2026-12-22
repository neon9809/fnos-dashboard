"""Renderer protocol and config tests. Run cargo build --release first for pixel tests."""
import os
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app/bin"), str(ROOT / "tools")]
import dash_config
import dash_http
import fb_native
import fb_render
import native_preview

BINARY = Path(os.environ.get("NATIVE_TEST_BINARY", ROOT / "native-renderer/target/release/fnos-native-renderer"))


class NativeSettings(unittest.TestCase):
    def test_architecture_aliases_and_rejection(self):
        for machine, directory in [("amd64", "x86_64"), ("x86_64", "x86_64"),
                                   ("arm64", "aarch64"), ("aarch64", "aarch64")]:
            self.assertEqual(Path(fb_native.native_binary(machine)).parent.name, directory)
        with self.assertRaises(RuntimeError):
            fb_native.native_binary("armv7l")

    def test_page_order_and_filler(self):
        modules = {"calendar": {"day": 1}, "ext": {
            "z": {"layout": "half", "title": "Z"}, "a": {"windows": [{}], "title": "A"},
            "b": {"windows": [{}], "title": "B"}, "l": {"text": "legacy"}}}
        for mode in ["filler", "page", "both"]:
            pages = fb_native.build_pages(modules, mode, "png:123")
            expected = ["system","calwx","plans","plans","legacy"]
            if mode != "filler":
                expected.append("album")
            self.assertEqual([p["kind"] for p in pages], expected)
            self.assertEqual([x["title"] for x in pages[2]["list"]], ["A","B"])
            self.assertFalse(pages[2]["photo"])
            self.assertEqual(bool(pages[3]["photo"]), mode != "page")
        self.assertEqual(len(fb_native.build_pages({"weather": {"error": "no data"}}, "both", "")), 2)

    def test_deadlines_survive_metric_updates(self):
        show = fb_native.Slideshow()
        pages = [{"kind": "system"}, {"kind": "album"}]
        self.assertEqual(show.select(pages, 5, 0)["index"], 1)
        self.assertEqual(show.select(pages, 5, 4)["remaining"], 1)
        self.assertEqual(show.select(pages, 5, 5)["index"], 2)
        self.assertEqual(show.select(pages[:1], 5, 6)["index"], 1)
        self.assertEqual(show.select(pages, 10, 7)["remaining"], 10)

    def test_full_partial_and_invalid_stride(self):
        fb = fb_render.FB.__new__(fb_render.FB)
        fb._row, fb.stride, fb.h = 8, 12, 3
        fb.mm = bytearray(36)
        fb.blit(b"A"*24)
        fb.blit(b"B"*8)
        self.assertEqual(fb.mm, b"B"*8+b"\0"*4+(b"A"*8+b"\0"*4)*2)
        for n in [0, 1, 7, 28, 32]:
            with self.assertRaises(ValueError):
                fb.blit(b"A"*n)

    def test_reject_invalid_frame_and_reap_stalled_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            for response, error in [
                    ("import time; time.sleep(30)", TimeoutError),
                    ("pass", EOFError),
                    ("import os; os.write(1, b'abc')", EOFError),
                    ("import os; os.write(1, %r)" % struct.pack("<I", 0xffffffff), ValueError)]:
                path = Path(tmp) / "child.py"
                path.write_text("import sys; sys.stdin.readline()\n" + response)
                driver = fb_native.NativeDriver(sys.executable, path,
                                                timeout=0.2 if error is TimeoutError else 5)
                try:
                    with self.assertRaises(error):
                        driver.render({"width": 800, "height": 480})
                finally:
                    driver.close()
                self.assertIsNotNone(driver.p.poll())


def _rotate_reference(buf, w, h, rotate):
    """Pixel mapping of the former fb_render.rotate_bgra (90° counter-clockwise)."""
    px = memoryview(buf).cast("I")
    out = bytearray()
    if rotate == 90:
        for dy in range(w):
            out += px[w - 1 - dy::w].tobytes()
    elif rotate == 180:
        for dy in range(h):
            base = (h - 1 - dy) * w
            out += px[base:base + w][::-1].tobytes()
    else:
        for dy in range(w):
            out += px[dy::w][::-1].tobytes()
    return bytes(out)


@unittest.skipUnless(BINARY.is_file(), "build native-renderer with cargo build --release")
class NativePixels(unittest.TestCase):
    def setUp(self):
        self.driver = fb_native.NativeDriver(BINARY, fb_render._BUNDLED_FONT, timeout=30)
        self.addCleanup(self.driver.close)

    def test_photo_jpeg_only_and_replacement(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            driver = fb_native.NativeDriver(BINARY, fb_render._BUNDLED_FONT,
                                            timeout=30, photos=directory)
            try:
                req = fb_native.request(480, 320, {}, {}, fb_render.PALETTES)
                path = Path(directory) / "current.jpg"
                img = Image.new("RGB", (160, 40), (25, 105, 195))
                img.paste((200, 20, 20), (0,0,30,40))
                img.save(path, "JPEG", quality=95)
                req["page"] = {"kind": "album", "photo": fb_native.photo_version(directory)}
                self.assertTrue(req["page"]["photo"].startswith("jpg:"))
                out = driver.render(req, partial=True)
                for x in [25,240,455]:       # JPEG is lossy: allow a small deviation
                    idx = (160*480+x)*4
                    self.assertLess(max(abs(a-b) for a,b in zip(
                        out[idx:idx+4],(195,105,25,255))), 12)
                # A new JPEG under the same name is a new stamp, so it is painted again.
                first = req["page"]["photo"]
                time.sleep(0.01)
                Image.new("RGB", (160, 40), (10, 200, 10)).save(path, "JPEG", quality=95)
                self.assertNotEqual(fb_native.photo_version(directory), first)
                # PNG and WebP are not album formats any more: never published, no page.
                path.unlink()
                for ext in ("png", "webp"):
                    Image.new("RGB", (160, 40), (25, 105, 195)).save(
                        Path(directory) / ("current." + ext))
                    self.assertFalse(fb_native.photo_version(directory))
                    self.assertFalse(any(p["kind"] == "album" for p in fb_native.build_pages(
                        {}, "both", fb_native.photo_version(directory))))
                for ext in ("png", "webp"):
                    (Path(directory) / ("current." + ext)).unlink()
                # Damaged JPEG bytes under the right name: the page still renders.
                path.write_bytes(b"\xff\xd8\xffinvalid")
                req["page"]["photo"] = fb_native.photo_version(directory)
                self.assertTrue(req["page"]["photo"])
                self.assertEqual(len(driver.render(req)), 480*320*4)
                path.unlink()
                self.assertFalse(fb_native.photo_version(directory))
                req["page"] = {"kind":"system"}
                self.assertEqual(len(driver.render(req)), 480*320*4)
            finally:
                driver.close()

    def test_rotated_clock_reuses_body_and_returns_complete_updated_frame(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            driver = fb_native.NativeDriver(BINARY, fb_render._BUNDLED_FONT,
                                            timeout=30, photos=directory)
            try:
                w, h = 481, 321
                path = Path(directory) / "current.jpg"
                Image.new("RGB", (160, 40), "blue").save(path)
                req = fb_native.request(w, h, {}, {}, fb_render.PALETTES, clock="13:00:00")
                req["page"] = {"kind": "album", "photo": fb_native.photo_version(directory)}
                reference = bytes(driver.render(dict(req, clock="13:00:01")))
                # Keep the same stamp but remove the file. A repaint would lose the blue body.
                path.unlink()
                for angle in (90, 180, 270, 90):
                    first = bytes(driver.render(dict(req, rotate=angle), partial=True))
                    tick = bytes(driver.render(dict(req, rotate=angle, clock="13:00:01"),
                                               partial=True))
                    self.assertNotEqual(first, tick)
                    self.assertEqual(tick, _rotate_reference(reference, w, h, angle))
                driver.render(dict(req, rotate=180))
                upright = driver.render(dict(req, rotate=0, clock="13:00:01"), partial=True)
                self.assertEqual(bytes(upright), reference)
                Image.new("RGB", (160, 40), "red").save(path)
                req["page"]["photo"] = fb_native.photo_version(directory)
                new = bytes(driver.render(dict(req, rotate=90, clock="13:00:01"), partial=True))
                center = ((w // 2) * h + h // 2) * 4
                self.assertGreater(new[center + 2], 240)
                self.assertLess(new[center], 12)
            finally:
                driver.close()

    def test_non_finite_numbers_render_as_unknown(self):
        req = fb_native.request(480, 320, native_preview.example(), {}, fb_render.PALETTES)
        self.assertGreater(len(self.driver.render(req)), 0)
        req["status"]["cpu"]["usage"] = float("nan")
        req["status"]["memory"]["usage"] = float("inf")
        req["page"] = {"kind": "legacy", "payload": {"title": "m", "windows": [
            {"label": "x", "pct": float("nan"), "remain_s": float("-inf"), "span_s": 3600}]}}
        frame = self.driver.render(req)
        # The same request with the unknown marker (None) must paint identical pixels.
        unknown = fb_native.request(480, 320, native_preview.example(), {}, fb_render.PALETTES,
                                    clock=req["clock"])
        unknown["status"]["cpu"]["usage"] = None
        unknown["status"]["memory"]["usage"] = None
        unknown["page"] = {"kind": "legacy", "payload": {"title": "m", "windows": [
            {"label": "x", "pct": None, "remain_s": None, "span_s": 3600}]}}
        self.assertEqual(bytes(frame), bytes(self.driver.render(unknown)))

    def test_module_numbers_out_of_range_are_unknown(self):
        import dash_modules
        for bad in (float("nan"), float("inf"), float("-inf"), "nan", "Infinity", 10 ** 400):
            self.assertIsNone(dash_modules._num_or_none(bad), bad)
            self.assertIsNone(dash_modules._int_or_none(bad), bad)
        self.assertEqual(dash_modules._num_or_none("12.5"), 12.5)
        self.assertEqual(dash_modules._num_or_none(0), 0.0)
        out = dash_modules.normalize_ext_payload({"windows": [
            {"label": "w", "pct": float("nan"), "remain_s": float("inf"), "span_s": 3600}]}, "m")
        self.assertEqual(out["windows"][0]["pct"], None)
        self.assertEqual(out["windows"][0]["remain_s"], None)
        self.assertEqual(out["windows"][0]["span_s"], 3600)

    def test_rotation_moved_to_rust_keeps_the_former_mapping(self):
        from PIL import Image
        w, h = 23, 11
        raw = bytes(i % 256 for i in range(w * h * 4))
        img = Image.frombytes("RGBA", (w, h), raw)
        for angle in (90, 180, 270):      # the reference itself agrees with Pillow
            self.assertEqual(_rotate_reference(raw, w, h, angle),
                             img.rotate(angle, expand=True).tobytes())
        req = fb_native.request(640, 480, native_preview.example(), {}, fb_render.PALETTES,
                                clock="07:07:07")
        upright = bytes(self.driver.render(req))
        turned = self.driver.render(dict(req, rotate=180, partial=True))
        self.assertEqual(len(turned), len(upright))
        self.assertEqual(bytes(turned), _rotate_reference(upright, 640, 480, 180))
        portrait = fb_native.request(480, 640, native_preview.example(), {}, fb_render.PALETTES,
                                     clock="07:07:07")
        canvas = bytes(self.driver.render(portrait))
        for angle in (90, 270):
            turned = self.driver.render(dict(portrait, rotate=angle, partial=True))
            self.assertEqual(len(turned), 640 * 480 * 4)
            self.assertEqual(bytes(turned), _rotate_reference(canvas, 480, 640, angle))

    def test_clock_only_matches_full_frame(self):
        req = fb_native.request(800, 600, native_preview.example(15), {}, fb_render.PALETTES,
                                clock="09:59:59")
        initial = bytes(self.driver.render(req, partial=True))
        self.assertEqual(len(initial), 800*600*4)
        self.assertEqual(initial[:4], bytes((34, 19, 10, 255)))
        req["clock"] = "10:00:00"
        top = bytes(self.driver.render(req, partial=True))
        self.assertLess(len(top), len(initial)//5)
        self.assertNotEqual(initial[:len(top)], top)
        # The reference must be a cold full paint, never a replay of the same cache.
        fresh = fb_native.NativeDriver(BINARY, fb_render._BUNDLED_FONT, timeout=30)
        self.addCleanup(fresh.close)
        self.assertEqual(top + initial[len(top):], bytes(fresh.render(req)))
        req["status"]["cpu"]["usage"] = 12
        self.assertEqual(len(self.driver.render(req, partial=True)), len(initial))
        req.update(width=600, height=800)
        self.assertEqual(len(self.driver.render(req, partial=True)), len(initial))

    def test_themes_colors_and_missing_data(self):
        for theme, pal in fb_render.PALETTES.items():
            req = fb_native.request(480, 320, {}, {"theme": theme}, fb_render.PALETTES, True)
            frame = self.driver.render(req)
            self.assertEqual(bytes(frame[:4]), bytes.fromhex(pal["bg"][1:])[::-1]+b"\xff")
            self.assertGreater(len(set(frame[0::4])), 20)

    def test_temperature_unit_accent_and_weather_fallback(self):
        req = fb_native.request(800, 600, native_preview.example(), {}, fb_render.PALETTES,
                                clock="12:00:00")
        celsius = bytes(self.driver.render(req))
        req["unit"] = "F"
        fahrenheit = bytes(self.driver.render(req))
        self.assertNotEqual(celsius, fahrenheit)
        req["palette"]["accent"] = "#fe3390"
        self.assertIn(bytes((144, 51, 254, 255)), bytes(self.driver.render(req)))
        weather = {"city": "杭州", "current": {"temp": 24, "text": "晴", "code": 0}}
        req["page"] = {"kind": "calwx", "weather": weather}
        sunny = bytes(self.driver.render(req, partial=True))
        self.assertIn(bytes((36, 191, 251, 255)), sunny)
        req["clock"] = "20:00:00"
        night = bytes(self.driver.render(req, partial=True))
        self.assertEqual(len(night), 800 * 600 * 4)
        self.assertIn(bytes((138, 227, 255, 255)), night)
        weather.update(error="timeout", stale=True)
        cached = bytes(self.driver.render(req))
        self.assertNotEqual(cached, night)
        self.assertIn(bytes((138, 227, 255, 255)), cached)
        weather.pop("current")
        error = bytes(self.driver.render(req))
        self.assertNotIn(bytes((138, 227, 255, 255)), error)
