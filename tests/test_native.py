"""Renderer protocol and config tests. Run cargo build --release first for pixel tests."""
import os
import struct
import sys
import tempfile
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


@unittest.skipUnless(BINARY.is_file(), "build native-renderer with cargo build --release")
class NativePixels(unittest.TestCase):
    def setUp(self):
        self.driver = fb_native.NativeDriver(BINARY, fb_render._BUNDLED_FONT, timeout=30)
        self.addCleanup(self.driver.close)

    def test_photo_formats_and_replacement(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            driver = fb_native.NativeDriver(BINARY, fb_render._BUNDLED_FONT,
                                            timeout=30, photos=directory)
            try:
                req = fb_native.request(480, 320, {}, {}, fb_render.PALETTES)
                for ext in ("jpg", "png", "webp"):
                    path = Path(directory) / ("current." + ext)
                    img = Image.new("RGB", (160, 40), (25, 105, 195))
                    img.paste((200, 20, 20), (0,0,30,40))
                    img.save(path)
                    req["page"] = {"kind": "album", "photo": fb_native.photo_version(directory)}
                    out = driver.render(req, partial=True)
                    for x in [25,240,455]:
                        idx = (160*480+x)*4
                        self.assertLess(max(abs(a-b) for a,b in zip(
                            out[idx:idx+4],(195,105,25,255))),5)
                    path.unlink()
                path.write_bytes(b"invalid")
                req["page"]["photo"] = fb_native.photo_version(directory)
                self.assertEqual(len(driver.render(req)), 480*320*4)
                path.unlink()
                self.assertFalse(fb_native.photo_version(directory))
                req["page"] = {"kind":"system"}
                self.assertEqual(len(driver.render(req)), 480*320*4)
            finally:
                driver.close()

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
