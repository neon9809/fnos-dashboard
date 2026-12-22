use crate::layout::Area;
use image::io::{Limits, Reader};
use image::{DynamicImage, ImageFormat};
use std::io::{Cursor, Read};
use std::path::Path;
use tiny_skia::{Pixmap, Transform};

enum PhotoError {
    Invalid,
    TooLarge,
}

// Check dimensions before allocating pixels. Uploads and display must use the same decoder.
fn decode_photo(buf: &[u8]) -> Result<DynamicImage, PhotoError> {
    let read = || Reader::with_format(Cursor::new(buf), ImageFormat::Jpeg);
    let (w, h) = read().into_dimensions().map_err(|_| PhotoError::Invalid)?;
    if w == 0 || h == 0 {
        return Err(PhotoError::Invalid);
    }
    if u64::from(w) * u64::from(h) > 32_000_000 {
        return Err(PhotoError::TooLarge);
    }
    let mut decoder = read();
    let mut limits = Limits::default();
    limits.max_alloc = Some(128 * 1024 * 1024);
    decoder.limits(limits);
    decoder.decode().map_err(|_| PhotoError::Invalid)
}

// One-shot upload validation: no font, framebuffer or access to the live photo.
pub fn check_jpeg(input: impl Read) -> std::io::Result<()> {
    const LIMIT: u64 = 2 * 1024 * 1024;
    let mut buf = Vec::new();
    input.take(LIMIT + 1).read_to_end(&mut buf)?;
    if buf.len() as u64 > LIMIT {
        std::process::exit(2);
    }
    match decode_photo(&buf) {
        Ok(_) => Ok(()),
        Err(PhotoError::Invalid) => std::process::exit(2),
        Err(PhotoError::TooLarge) => std::process::exit(3),
    }
}

// Restrict input to the dashboard's published photo, never a path supplied by a module.
// Crop before scaling so a panorama cannot allocate a huge intermediate canvas.
pub fn photo(dir: &Path, stamp: &str, a: Area) -> Option<Pixmap> {
    let ext = stamp.split_once(':')?.0;
    // The album accepts JPEG uploads only; anything else on disk is ignored.
    if dir.as_os_str().is_empty() || !matches!(ext, "jpg" | "jpeg") {
        return None;
    }
    let path = dir.join(format!("current.{ext}"));
    let meta = path.symlink_metadata().ok()?;
    if !meta.is_file() || meta.len() > 10 * 1024 * 1024 {
        return None;
    }
    let buf = std::fs::read(path).ok()?;
    let decoded = decode_photo(&buf).ok()?;
    let (w, h) = (decoded.width(), decoded.height());
    let (dw, dh) = (a.w as u32, a.h as u32);
    let ratio = (w as f64 / dw as f64).min(h as f64 / dh as f64);
    let cw = ((dw as f64 * ratio).round() as u32).clamp(1, w);
    let ch = ((dh as f64 * ratio).round() as u32).clamp(1, h);
    let mut rgba = decoded
        .crop_imm((w - cw) / 2, (h - ch) / 2, cw, ch)
        .resize_exact(dw, dh, image::imageops::FilterType::Triangle)
        .into_rgba8()
        .into_raw();
    for px in rgba.chunks_exact_mut(4) {
        px.swap(0, 2);
        let alpha = u16::from(px[3]);
        if alpha < 255 {
            for c in &mut px[..3] {
                *c = ((u16::from(*c) * alpha + 127) / 255) as u8;
            }
        }
    }
    Pixmap::from_vec(rgba, tiny_skia::IntSize::from_wh(dw, dh)?)
}

pub fn weather(code: &str, d: u32) -> Pixmap {
    // SVG palette uses the same BGRA canvas as the rest of the renderer.
    let cloud =
        r##"<path fill="#f4ddc8" d="M13 36a9 9 0 0 1-1-18 13 13 0 0 1 25 3 8 8 0 1 1 0 15Z"/>"##;
    let art = match code {
        "日" => {
            r##"<circle cx="24" cy="24" r="12" fill="#24bffb"/><path stroke="#24bffb" d="M24 3v4M24 41v4M3 24h4M41 24h4M9 9l3 3M36 36l3 3M9 39l3-3M36 12l3-3"/>"##
        }
        "月" => r##"<path fill="#8ae3ff" d="M35 35A18 18 0 0 1 18 6a19 19 0 1 0 23 26Z"/>"##,
        "雷" => r##"<path fill="#24bffb" d="M24 26h8l-6 9h6L18 48l4-10h-6Z"/>"##,
        "雨" => r##"<path stroke="#f9ae61" d="M14 37l-3 7M25 37l-3 7M36 37l-3 7"/>"##,
        "雪" => r##"<path stroke="#fff8dd" d="M12 42h1M24 42h1M36 42h1"/>"##,
        "雾" => r##"<path stroke="#f4ddc8" d="M10 41h30M16 46h18"/>"##,
        _ => "",
    };
    let base = if matches!(code, "日" | "月") {
        ""
    } else {
        cloud
    };
    let svg = format!(
        r#"<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" stroke-linecap="round" stroke-width="3">{base}{art}</svg>"#
    );
    let tree =
        resvg::usvg::Tree::from_str(&svg, &Default::default()).expect("built-in weather icon");
    let mut out = Pixmap::new(d, d).unwrap();
    let scale = d as f32 / 48.;
    resvg::render(
        &tree,
        Transform::from_scale(scale, scale),
        &mut out.as_mut(),
    );
    out
}
