"""Measure a persistent native renderer with the real Python BGRA transport on Linux."""
import argparse
from pathlib import Path
import statistics
import os
import time
from native_preview import example, fb_render, fb_native, ROOT


def benchmark(binary, samples):
    worker = fb_native.NativeDriver(binary, fb_render._BUNDLED_FONT, timeout=30)
    def cpu_ms():
        fields = Path("/proc/%s/stat" % worker.p.pid).read_text().rsplit(")", 1)[-1].split()
        return (int(fields[11]) + int(fields[12])) * 1000 / os.sysconf("SC_CLK_TCK")

    try:
        req = fb_native.request(1920, 1080, example(), {}, fb_render.PALETTES)
        worker.render(req)
        full, top = [], []
        cpu_start = cpu_ms()
        for i in range(samples):
            req["status"]["cpu"]["usage"] = i % 100
            start = time.perf_counter()
            frame = worker.render(req, partial=True)
            full.append((time.perf_counter() - start)*1000)
            assert len(frame) == 1920*1080*4
            req["clock"] = "14:32:%02d" % (i % 60)
            start = time.perf_counter()
            header = worker.render(req, partial=True)
            top.append((time.perf_counter() - start)*1000)
            assert len(header) < len(frame)
        cpu_total = cpu_ms() - cpu_start
        fields = Path("/proc/%s/smaps_rollup" % worker.p.pid).read_text().splitlines()
        print("1920x1080 · %d pairs · Rust process · excluding /dev/fb0" % samples)
        print(next(line for line in fields if line.startswith("Pss:")))
        print("CPU time per body + clock pair: %.2f ms" % (cpu_total / samples))
        for name, times, size in (("body",full,len(frame)), ("clock",top,len(header))):
            print("%s: median %.2f ms, max %.2f ms, %d bytes" %
                  (name,statistics.median(times),max(times),size))
    finally:
        worker.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, default=ROOT / "native-renderer/target/release/fnos-native-renderer")
    parser.add_argument("--samples", type=int, default=30)
    args = parser.parse_args()
    benchmark(args.binary, args.samples)
