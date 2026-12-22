use crate::layout::{Align, Area, Content, LayoutBox, Node, Rgb};
use cosmic_text::{
    fontdb, Attrs, Buffer, Color as Ink, FontSystem, Metrics, Shaping, SwashCache, Wrap,
};
use std::collections::HashMap;
use std::f32::consts::{FRAC_PI_2, TAU};
use std::io;
use std::path::Path;
use tiny_skia::{
    Color, FillRule, LineCap, Paint, PathBuilder, Pixmap, PixmapPaint, Stroke, Transform,
};

// The canvas is opaque. Feed every primitive reversed channels so the backing
// store already has framebuffer byte order. No full-frame swizzle or copy.
fn color([r, g, b]: Rgb) -> Color {
    Color::from_rgba8(b, g, r, 255)
}
fn brush(c: Rgb) -> Paint<'static> {
    let mut p = Paint::default();
    p.set_color(color(c));
    p
}

fn panel(p: &mut Pixmap, a: Area, radius: f32, c: Rgb) {
    if a.w <= 0 || a.h <= 0 {
        return;
    }
    let (x, y, w, h) = (a.x as f32, a.y as f32, a.w as f32, a.h as f32);
    let r = radius.min(w * 0.5).min(h * 0.5);
    let mut b = PathBuilder::new();
    b.move_to(x + r, y);
    b.line_to(x + w - r, y);
    b.quad_to(x + w, y, x + w, y + r);
    b.line_to(x + w, y + h - r);
    b.quad_to(x + w, y + h, x + w - r, y + h);
    b.line_to(x + r, y + h);
    b.quad_to(x, y + h, x, y + h - r);
    b.line_to(x, y + r);
    b.quad_to(x, y, x + r, y);
    b.close();
    if let Some(path) = b.finish() {
        p.fill_path(
            &path,
            &brush(c),
            FillRule::Winding,
            Transform::identity(),
            None,
        );
    }
}

fn gauge(p: &mut Pixmap, a: Area, value: f64, fg: Rgb, bg: Rgb) -> Area {
    let d = a.w.min(a.h) as f32;
    let (cx, cy) = (a.x as f32 + a.w as f32 * 0.5, a.y as f32 + a.h as f32 * 0.5);
    let width = (d * 0.086).max(1.);
    let r = (d - width) * 0.5;
    let stroke = Stroke {
        width,
        line_cap: LineCap::Round,
        ..Default::default()
    };
    if let Some(path) = PathBuilder::from_circle(cx, cy, r) {
        p.stroke_path(&path, &brush(bg), &stroke, Transform::identity(), None);
        if value >= 100. {
            p.stroke_path(&path, &brush(fg), &stroke, Transform::identity(), None);
        } else if value > 0. {
            let mut b = PathBuilder::new();
            b.move_to(cx, cy - r);
            let angle = TAU * value as f32 / 100.;
            let steps = (angle * r.sqrt()).ceil().max(1.) as usize;
            for i in 1..=steps {
                let t = angle * i as f32 / steps as f32 - FRAC_PI_2;
                b.line_to(cx + r * t.cos(), cy + r * t.sin());
            }
            if let Some(path) = b.finish() {
                p.stroke_path(&path, &brush(fg), &stroke, Transform::identity(), None);
            }
        }
    }
    let (w, h) = ((d * 0.72) as i32, (d * 0.4) as i32);
    Area {
        x: a.x + (a.w - w) / 2,
        y: a.y + (a.h - h) / 2,
        w,
        h,
    }
}

pub struct Painter {
    pub photos: std::path::PathBuf,
    weather: HashMap<(&'static str, u32), Pixmap>,
    fonts: FontSystem,
    glyphs: SwashCache,
    icons: HashMap<(bool, Rgb, u32), Pixmap>,
    rotated: Vec<u8>,
}

fn shape(fonts: &mut FontSystem, s: &str, px: f32) -> (Buffer, f32) {
    let mut buf = Buffer::new(fonts, Metrics::new(px, px * 1.3));
    buf.set_wrap(fonts, Wrap::None);
    buf.set_text(fonts, s, Attrs::new(), Shaping::Advanced);
    buf.shape_until_scroll(fonts, false);
    let width = buf.layout_runs().next().map_or(0., |run| run.line_w);
    (buf, width)
}

impl Painter {
    pub fn new(path: &Path) -> io::Result<Self> {
        // Load just the bundled CJK face, without probing desktop fonts.
        let mut db = fontdb::Database::new();
        db.load_font_data(std::fs::read(path)?);
        let family = db
            .faces()
            .next()
            .and_then(|f| f.families.first())
            .map(|f| f.0.clone())
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid renderer font"))?;
        db.set_sans_serif_family(family);
        Ok(Self {
            fonts: FontSystem::new_with_locale_and_db("zh-CN".into(), db),
            glyphs: SwashCache::new(),
            icons: HashMap::new(),
            photos: Default::default(),
            weather: HashMap::new(),
            rotated: Vec::new(),
        })
    }

    /// Turn a painted canvas into the frame the display expects. The canvas is
    /// laid out with swapped sides for 90/270, so the result is always a whole
    /// frame. One buffer is reused; no allocation after the first request.
    pub fn rotate(&mut self, p: &Pixmap, rotate: u32, rows: usize) -> &[u8] {
        let (w, h) = (p.width() as usize, p.height() as usize);
        let (fw, fh) = if rotate == 180 { (w, h) } else { (h, w) };
        self.rotated.resize(fw * fh * 4, 0);
        let (src, dst) = (p.data(), &mut self.rotated);
        // Only the first 'rows' source rows changed. They map to a side or the bottom.
        let (left, right, top) = match rotate {
            90 => (0, rows, 0),
            180 => (0, fw, fh - rows),
            _ => (fw - rows, fw, 0),
        };
        // 32x32 tiles keep the strided side of the transpose inside L1.
        const T: usize = 32;
        for y0 in (top..fh).step_by(T) {
            for x0 in (left..right).step_by(T) {
                for y in y0..(y0 + T).min(fh) {
                    for x in x0..(x0 + T).min(right) {
                        let (sx, sy) = match rotate {
                            90 => (w - 1 - y, x),
                            180 => (w - 1 - x, h - 1 - y),
                            _ => (y, h - 1 - x),
                        };
                        dst[(y * fw + x) * 4..(y * fw + x) * 4 + 4]
                            .copy_from_slice(&src[(sy * w + sx) * 4..(sy * w + sx) * 4 + 4]);
                    }
                }
            }
        }
        dst
    }

    fn text(&mut self, p: &mut Pixmap, a: Area, s: &str, size: f32, [r, g, b]: Rgb, align: Align) {
        if a.w < 3 || a.h < 4 || s.is_empty() {
            return;
        }
        if self.glyphs.image_cache.len() > 2048 {
            self.glyphs.image_cache.clear();
        }
        let mut line: String = s.chars().filter(|c| !c.is_control()).take(96).collect();
        let mut px = size.min(a.h as f32 * 0.76).round().clamp(3., 160.);
        let (mut buf, mut width) = shape(&mut self.fonts, &line, px);
        let limit = (a.w - 2) as f32;
        if width > limit {
            px = (px * limit / width).floor().max((px * 0.72).round());
            (buf, width) = shape(&mut self.fonts, &line, px);
            if width > limit {
                let mut end = 0;
                if let Some(run) = buf.layout_runs().next() {
                    for glyph in run.glyphs {
                        if glyph.x + glyph.w + px > limit {
                            break;
                        }
                        end = glyph.end;
                    }
                }
                line.truncate(end);
                line.push('…');
                (buf, width) = shape(&mut self.fonts, &line, px);
            }
        }
        let dx = match align {
            Align::Left => 1,
            Align::Right => a.w - 1 - width.ceil() as i32,
            Align::Center => (a.w - width.round() as i32) / 2,
        };
        let dy = ((a.h as f32 - px * 1.3) * 0.5).round() as i32;
        let pitch = p.width() as usize;
        let dst = p.data_mut();
        buf.draw(
            &mut self.fonts,
            &mut self.glyphs,
            Ink::rgb(b, g, r),
            |x, y, _, _, ink| {
                let (x, y) = (dx + x, dy + y);
                if x < 0 || x >= a.w || y < 0 || y >= a.h {
                    return;
                }
                let idx = ((a.y + y) as usize * pitch + (a.x + x) as usize) * 4;
                let alpha = ink.a() as u32;
                for (out, src) in dst[idx..idx + 3]
                    .iter_mut()
                    .zip([ink.r(), ink.g(), ink.b()])
                {
                    *out = ((src as u32 * alpha + *out as u32 * (255 - alpha) + 127) / 255) as u8;
                }
            },
        );
    }

    fn icon(&mut self, p: &mut Pixmap, a: Area, up: bool, c: Rgb) {
        let d =
            a.w.min(a.h)
                .min((p.width().min(p.height()) as f32 * 0.055) as i32) as u32;
        if d == 0 {
            return;
        }
        if self.icons.len() >= 16 {
            self.icons.clear()
        }
        let icon=self.icons.entry((up,c,d)).or_insert_with(||{
            let path=if up {"M12 21V3m-8 8 8-8 8 8"}else{"M12 3v18m-8-8 8 8 8-8"};
            let [r,g,b]=c;
            let svg=format!(r##"<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"><path d="{path}" fill="none" stroke="#{b:02x}{g:02x}{r:02x}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>"##);
            let tree=resvg::usvg::Tree::from_str(&svg,&Default::default()).expect("built-in arrow");
            let mut icon=Pixmap::new(d,d).expect("bounded icon");
            let scale=d as f32 /24.;
            resvg::render(&tree,Transform::from_scale(scale,scale),&mut icon.as_mut());
            icon
        });
        p.draw_pixmap(
            a.x + (a.w - d as i32) / 2,
            a.y + (a.h - d as i32) / 2,
            icon.as_ref(),
            &PixmapPaint::default(),
            Transform::identity(),
            None,
        );
    }

    pub fn draw(&mut self, p: &mut Pixmap, node: &Node, layout: &LayoutBox) {
        let a = layout.area;
        if a.w <= 0 || a.h <= 0 {
            return;
        }
        if let Some(bg) = node.background {
            panel(
                p,
                a,
                (a.w.min(a.h) as f32 * 0.12).min(p.width().min(p.height()) as f32 * 0.021),
                bg,
            );
        }
        match &node.content {
            Content::Group => {
                for (n, l) in node.children.iter().zip(&layout.children) {
                    self.draw(p, n, l)
                }
            }
            Content::Text(s, size, c, align) => self.text(p, a, s, *size, *c, *align),
            Content::Ring(v, fg, bg, tc) => {
                let inner = gauge(p, a, v.unwrap_or_default(), *fg, *bg);
                let s = v.map_or_else(|| "--".into(), |n| format!("{n:.0}%"));
                self.text(p, inner, &s, a.w.min(a.h) as f32 * 0.24, *tc, Align::Center);
            }
            Content::Bar(u, c, bg) => {
                let w = (a.w * 2 / 3).max(1);
                let bar = Area {
                    w,
                    x: a.x + (a.w - w) / 2,
                    ..a
                };
                let radius = w as f32 * 0.22;
                panel(p, bar, radius, *bg);
                let h = (u.clamp(0., 100.) * a.h as f64 / 100.).round() as i32;
                panel(
                    p,
                    Area {
                        h,
                        y: a.y + a.h - h,
                        ..bar
                    },
                    radius,
                    *c,
                );
            }
            Content::Range(lo, hi, c, bg) => {
                let h = (a.h / 6).max(2).min(a.h);
                let bar = Area {
                    h,
                    y: a.y + (a.h - h) / 2,
                    ..a
                };
                panel(p, bar, h as f32, *bg);
                let left = (lo.clamp(0., 1.) * a.w as f64).round() as i32;
                let right = (hi.clamp(0., 1.) * a.w as f64).round() as i32;
                if right > left {
                    panel(
                        p,
                        Area {
                            x: a.x + left,
                            w: right - left,
                            ..bar
                        },
                        h as f32,
                        *c,
                    );
                }
            }
            Content::Photo(stamp) => {
                if let Some(photo) = crate::media::photo(&self.photos, stamp, a) {
                    p.draw_pixmap(
                        a.x,
                        a.y,
                        photo.as_ref(),
                        &PixmapPaint::default(),
                        Transform::identity(),
                        None,
                    );
                } else {
                    self.text(
                        p,
                        a,
                        "相册图片无法读取",
                        a.w.min(a.h) as f32 / 15.,
                        [147, 165, 196],
                        Align::Center,
                    );
                }
            }
            Content::Weather(code) => {
                let d = a.w.min(a.h).min(280) as u32;
                if self.weather.len() > 48 {
                    self.weather.clear();
                }
                let icon = self
                    .weather
                    .entry((*code, d))
                    .or_insert_with(|| crate::media::weather(code, d));
                p.draw_pixmap(
                    a.x + (a.w - d as i32) / 2,
                    a.y + (a.h - d as i32) / 2,
                    icon.as_ref(),
                    &PixmapPaint::default(),
                    Transform::identity(),
                    None,
                );
            }
            Content::Icon(up, c) => self.icon(p, a, *up, *c),
        }
    }

    pub fn frame(
        &mut self,
        p: &mut Pixmap,
        page: &Node,
        layout: &LayoutBox,
        header_only: bool,
    ) -> usize {
        let bg = page.background.expect("page background");
        let header = &layout.children[0];
        let rows = if header_only {
            let rows = (header.area.y + header.area.h) as u32;
            let rect = tiny_skia::Rect::from_xywh(0., 0., p.width() as f32, rows as f32).unwrap();
            p.fill_rect(rect, &brush(bg), Transform::identity(), None);
            self.draw(p, &page.children[0], header);
            rows
        } else {
            p.fill(color(bg));
            for (n, l) in page.children.iter().zip(&layout.children) {
                self.draw(p, n, l)
            }
            p.height()
        };
        (rows * p.width() * 4) as usize
    }
}
