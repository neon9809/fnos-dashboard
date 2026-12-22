//! One JSON object per line, u32 little-endian length + opaque BGRA bytes.
//! Zero signals a rejected request. With partial=true a shorter response is
//! a whole number of leading screen rows (the clock changed on its own).
//! rotate=90/180/270 returns the canvas turned for a display mounted sideways;
//! such requests are always answered with a whole frame.
mod dashboard;
mod layout;
mod media;
mod paint;

use layout::{LayoutBox, Node};
use paint::Painter;
use serde_json::Value;
use std::io::{self, BufRead, Write};
use std::path::PathBuf;
use tiny_skia::Pixmap;

struct Frame {
    rotate: u32,
    page: Node,
    layout: LayoutBox,
    pixels: Pixmap,
}

fn dimensions(v: &Value) -> Result<(u32, u32), String> {
    let w = v["width"].as_u64().unwrap_or(0);
    let h = v["height"].as_u64().unwrap_or(0);
    if !(240..=4096).contains(&w) || !(240..=4096).contains(&h) || w * h > 4096 * 2160 {
        return Err(format!("unsupported size {w}x{h}"));
    }
    Ok((w as u32, h as u32))
}

fn rotation(v: &Value) -> u32 {
    match v["rotate"].as_u64() {
        Some(90) => 90,
        Some(180) => 180,
        Some(270) => 270,
        _ => 0,
    }
}

fn render<'a>(
    v: &Value,
    painter: &'a mut Painter,
    state: &'a mut Option<Frame>,
) -> Result<&'a [u8], String> {
    let (w, h) = dimensions(v)?;
    let rotate = rotation(v);
    let page = dashboard::page(v, w, h);
    let previous = state
        .take()
        .filter(|s| s.pixels.width() == w && s.pixels.height() == h);
    let same_angle = previous.as_ref().is_some_and(|old| old.rotate == rotate);
    let (mut pixels, layout, header_only) = match previous {
        Some(old) if page.same_layout(&old.page) => {
            let partial =
                old.page.background == page.background && old.page.children[1] == page.children[1];
            (old.pixels, old.layout, partial)
        }
        other => {
            let layout = page.layout(w, h).map_err(|e| e.to_string())?;
            let pixels = match other {
                Some(old) => old.pixels,
                None => Pixmap::new(w, h).ok_or("pixel allocation failed")?,
            };
            (pixels, layout, false)
        }
    };
    // Cache the unrotated body even when the display needs a complete rotated frame.
    let size = painter.frame(&mut pixels, &page, &layout, header_only);
    let current = state.insert(Frame {
        rotate,
        page,
        layout,
        pixels,
    });
    if rotate != 0 {
        let rows = if same_angle {
            size / (w as usize * 4)
        } else {
            h as usize
        };
        return Ok(painter.rotate(&current.pixels, rotate, rows));
    }
    let bytes = current.pixels.data();
    // After 180 -> 0 (or a turn on a square screen) the display still holds
    // rotated pixels even though the logical canvas has not changed size.
    Ok(if same_angle && v["partial"] == true {
        &bytes[..size]
    } else {
        bytes
    })
}

fn main() -> io::Result<()> {
    if std::env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("--check-jpeg")) {
        return media::check_jpeg(io::stdin().lock());
    }
    let path = std::env::args_os()
        .nth(1)
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("app/fonts/NotoSansSC-Regular.otf"));
    let mut painter = Painter::new(&path)?;
    painter.photos = std::env::args_os().nth(2).unwrap_or_default().into();
    let mut state = None;
    let mut out = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let line = line?;
        let result = serde_json::from_str::<Value>(&line)
            .map_err(|e| e.to_string())
            .and_then(|v| render(&v, &mut painter, &mut state));
        match result {
            Ok(frame) => {
                out.write_all(&(frame.len() as u32).to_le_bytes())?;
                out.write_all(frame)?;
            }
            Err(e) => {
                eprintln!("[native] {e}");
                out.write_all(&0u32.to_le_bytes())?;
            }
        }
        out.flush()?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::path::Path;

    fn check(l: &LayoutBox) {
        let a = l.area;
        assert!(a.w > 0 && a.h > 0, "collapsed {a:?}");
        for (i, c) in l.children.iter().enumerate() {
            let b = c.area;
            assert!(
                b.x >= a.x && b.y >= a.y && b.x + b.w <= a.x + a.w && b.y + b.h <= a.y + a.h,
                "outside parent {a:?}: {b:?}"
            );
            for s in &l.children[..i] {
                let d = s.area;
                assert!(
                    b.x + b.w <= d.x || d.x + d.w <= b.x || b.y + b.h <= d.y || d.y + d.h <= b.y,
                    "overlap {b:?} and {d:?}"
                );
            }
            check(c);
        }
    }

    #[test]
    fn check_every_sibling_and_parent() {
        for (w, h) in [
            (320, 240),
            (480, 800),
            (800, 480),
            (800, 600),
            (1024, 768),
            (1280, 800),
            (1920, 1080),
            (1080, 1920),
            (1400, 1000),
            (1399, 1000),
            (3840, 2160),
        ] {
            for count in [0, 1, 2, 3, 4, 6, 7, 9, 10, 12, 15] {
                let v = json!({"status":{
                    "cpu":{"usage":13,"cores":[99.8,75.3,1,2,3,4,5,6]},
                    "temps":{"sensors":vec![json!({"label":"极长的传感器名称","celsius":88});count]},
                    "disks":vec![json!({"mount":"/vol1","usage":93});count]
                }});
                check(&dashboard::page(&v, w, h).layout(w, h).unwrap());
            }
        }
    }

    #[test]
    fn layout_reusable_only_when_geometry_unchanged() {
        let mut v = json!({"status":{"cpu":{"cores":[1,2,3,4]},"disks":[{"usage":5}]}});
        let page = dashboard::page(&v, 800, 600);
        v["status"]["cpu"]["cores"][0] = json!(97.);
        assert!(page.same_layout(&dashboard::page(&v, 800, 600)));
        v["status"]["disks"] = json!([]);
        assert!(!page.same_layout(&dashboard::page(&v, 800, 600)));
    }

    #[test]
    fn all_module_layouts_stay_inside_their_cells() {
        let today = json!({"d":1,"today":true});
        let calendar = json!({"weeks":vec![vec![today;7];6]});
        let weather = json!({"current":{"temp":25},"hourly":vec![json!({"temp":22});6],
            "daily":vec![json!({"min":0,"max":30});5],"indices":vec![json!({"name":"天气"});4]});
        let plan = json!({"windows":vec![json!({"pct":0,"label":"用量","span_s":123,"remain_s":0,"used":"0"});4]});
        let legacy = json!({"lines":vec![json!(["标题","值"]);8],"bars":vec![json!(["使用率",50]);4],"text":"摘要"});
        for page in [
            json!({"kind":"calwx","calendar":calendar,"weather":weather}),
            json!({"kind":"calwx","calendar":calendar}),
            json!({"kind":"calwx","weather":weather}),
            json!({"kind":"plans","list":[plan,plan]}),
            json!({"kind":"plans","list":[plan],"photo":"jpg:0"}),
            json!({"kind":"legacy","payload":legacy}),
            json!({"kind":"album","photo":"png:0"}),
        ] {
            let v = json!({"page":page,"inches":7});
            for (w, h) in [
                (320, 240),
                (480, 800),
                (800, 480),
                (800, 600),
                (1280, 800),
                (1080, 1920),
                (3840, 2160),
            ] {
                check(&dashboard::page(&v, w, h).layout(w, h).unwrap());
            }
        }
    }

    #[test]
    fn dimensions_checked_before_narrowing() {
        for (w, h) in [(0_u64, 600), (800, 0), (4_294_968_096, 600), (4096, 4096)] {
            assert!(dimensions(&json!({"width":w,"height":h})).is_err());
        }
    }

    #[test]
    fn rotation_keeps_every_pixel_in_its_place() {
        // A 3x2 canvas whose pixels carry their index in the red channel.
        let mut canvas = Pixmap::new(3, 2).unwrap();
        for i in 0..6usize {
            canvas.data_mut()[i * 4..i * 4 + 4].copy_from_slice(&[i as u8, 0, 0, 255]);
        }
        let font = Path::new("../app/fonts/NotoSansSC-Regular.otf");
        let mut painter = Painter::new(font).unwrap();
        let first = |b: &[u8]| (0..b.len() / 4).map(|i| b[i * 4]).collect::<Vec<_>>();
        // Display (x, y) reads canvas (w - 1 - y, x), (w - 1 - x, h - 1 - y)
        // and (y, h - 1 - x) for 90, 180 and 270 degrees.
        assert_eq!(first(painter.rotate(&canvas, 90, 2)), [2u8, 5, 1, 4, 0, 3]);
        assert_eq!(first(painter.rotate(&canvas, 180, 2)), [5u8, 4, 3, 2, 1, 0]);
        assert_eq!(first(painter.rotate(&canvas, 270, 2)), [3u8, 0, 4, 1, 5, 2]);
        // Larger than one tile, both directions, odd sizes: each source pixel lands once.
        let (w, h) = (71, 45);
        let mut canvas = Pixmap::new(w, h).unwrap();
        for y in 0..h {
            for x in 0..w {
                let i = ((y * w + x) * 4) as usize;
                canvas.data_mut()[i..i + 4].copy_from_slice(&[x as u8, y as u8, 7, 255]);
            }
        }
        for rotate in [90, 180, 270] {
            let out = painter.rotate(&canvas, rotate, h as usize);
            assert_eq!(out.len(), (w * h * 4) as usize);
            let (fw, fh) = if rotate == 180 { (w, h) } else { (h, w) };
            for y in 0..fh {
                for x in 0..fw {
                    let (cx, cy) = match rotate {
                        90 => (w - 1 - y, x),
                        180 => (w - 1 - x, h - 1 - y),
                        _ => (y, h - 1 - x),
                    };
                    let i = ((y * fw + x) * 4) as usize;
                    assert_eq!(
                        &out[i..i + 4],
                        &[cx as u8, cy as u8, 7, 255],
                        "{rotate}° at {x},{y}"
                    );
                }
            }
        }
    }

    #[test]
    fn rotated_requests_always_answer_a_whole_frame() {
        let font = Path::new("../app/fonts/NotoSansSC-Regular.otf");
        let mut painter = Painter::new(font).unwrap();
        let mut state = None;
        let mut v = json!({"width":480,"height":600,"rotate":90,"partial":true,
                           "status":{"cpu":{"usage":10,"cores":[1,2]}}});
        let turned = render(&v, &mut painter, &mut state).unwrap().len();
        assert_eq!(turned, 600 * 480 * 4);
        v["clock"] = json!("23:59:59");
        assert_eq!(render(&v, &mut painter, &mut state).unwrap().len(), turned);
        v["rotate"] = json!(180);
        assert_eq!(render(&v, &mut painter, &mut state).unwrap().len(), turned);
        v["rotate"] = json!(0);
        assert_eq!(render(&v, &mut painter, &mut state).unwrap().len(), turned);
        v["rotate"] = json!(45);
        let upright = render(&v, &mut painter, &mut state).unwrap().len();
        assert!(upright < turned, "unknown angle keeps the partial path");
    }
}
