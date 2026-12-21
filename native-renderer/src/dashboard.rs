//! System page for the public /api/status schema. Only component relationships
//! and proportions live here. Taffy resolves all child origins and extents.
use crate::layout::{col, grid, label, leaf, row, Align::*, Content, Node, Rgb};
use serde_json::Value;
mod pages;

fn number(v: &Value) -> Option<f64> {
    v.as_f64().filter(|n| n.is_finite())
}
fn items(v: &Value) -> &[Value] {
    v.as_array().map_or(&[], Vec::as_slice)
}
fn name(v: &Value) -> &str {
    v.as_str().unwrap_or("--")
}
fn pct(v: Option<f64>) -> String {
    v.map_or_else(|| "--".into(), |x| format!("{x:.0}%"))
}

fn bytes(n: Option<f64>) -> String {
    let Some(mut n) = n else { return "--".into() };
    let units = ["B", "KB", "MB", "GB", "TB", "PB", "EB"];
    let mut i = 0;
    while n >= 1024. && i < units.len() - 1 {
        n /= 1024.;
        i += 1;
    }
    if n >= 10. || i == 0 {
        format!("{n:.0}{}", units[i])
    } else {
        format!("{n:.1}{}", units[i])
    }
}

fn summary(sorted: &[f64]) -> [f64; 4] {
    let n = sorted.len();
    [
        sorted[0],
        sorted.iter().sum::<f64>() / n as f64,
        (sorted[(n - 1) / 2] + sorted[n / 2]) / 2.,
        sorted[n - 1],
    ]
}

fn color(v: &Value, fallback: Rgb) -> Rgb {
    name(v)
        .strip_prefix('#')
        .filter(|s| s.len() == 6)
        .and_then(|s| u32::from_str_radix(s, 16).ok())
        .map(|n| [(n >> 16) as u8, (n >> 8) as u8, n as u8])
        .unwrap_or(fallback)
}

struct Theme {
    bg: Rgb,
    panel: Rgb,
    tile: Rgb,
    text: Rgb,
    dim: Rgb,
    accent: Rgb,
    danger: Rgb,
    warn: Rgb,
    down: Rgb,
    up: Rgb,
    track: Rgb,
    unit: f32,
    font: f32,
    fahrenheit: bool,
    wide: bool,
    portrait: bool,
}

impl Theme {
    fn new(v: &Value, w: u32, h: u32) -> Self {
        let p = &v["palette"];
        let text = color(&p["text"], [232, 238, 251]);
        let panel = color(&p["panel"], [15, 27, 48]);
        let track =
            std::array::from_fn(|i| ((panel[i] as u16 * 82 + text[i] as u16 * 18) / 100) as u8);
        let (w, h) = (w as f32, h as f32);
        let unit = w.min(h) / 800.;
        let inches = number(&v["inches"]).unwrap_or_default() as f32;
        let zoom = if inches > 0. {
            (w.hypot(h) / inches / 150.).clamp(0.75, 2.2)
        } else {
            1.
        };
        Self {
            text,
            panel,
            track,
            unit,
            font: unit * zoom,
            wide: w / h >= 1.4,
            portrait: w / h < 0.83,
            bg: color(&p["bg"], [10, 19, 34]),
            tile: color(&p["panel2"], [18, 32, 58]),
            dim: color(&p["dim"], [147, 165, 196]),
            accent: color(&p["accent"], [59, 130, 246]),
            danger: color(&p["danger"], [248, 113, 113]),
            warn: color(&p["warn"], [245, 158, 11]),
            up: color(&p["up"], [251, 191, 36]),
            down: color(&p["down"], [52, 211, 153]),
            fahrenheit: v["unit"] == "F",
        }
    }

    fn usage(&self, u: f64) -> Rgb {
        if u >= 85. {
            self.danger
        } else if u >= 60. {
            self.warn
        } else {
            self.accent
        }
    }
    fn heat(&self, t: f64) -> Rgb {
        if t >= 80. {
            self.danger
        } else if t >= 65. {
            self.warn
        } else {
            self.text
        }
    }
    fn temp(&self, t: Option<f64>, digits: usize) -> String {
        let Some(t) = t else { return "--".into() };
        if self.fahrenheit {
            format!("{:.digits$}℉", t * 1.8 + 32.)
        } else {
            format!("{t:.digits$}℃")
        }
    }
    fn card(&self, title: &str, badge: String, body: Node) -> Node {
        let is_cpu = title == "CPU";
        let title = row(vec![
            label(title, 23. * self.font, self.text, Left),
            label(badge, 17. * self.font, self.dim, Right).grow(2.5),
        ])
        .gap(4. * self.unit);
        let weight = if self.wide && is_cpu {
            16.
        } else if self.portrait {
            5.
        } else {
            6.
        };
        col(vec![title, body.grow(weight)])
            .gap(6. * self.unit)
            .panel(self.panel, 14. * self.unit)
    }

    fn cpu(&self, c: &Value) -> Node {
        let mut cores: Vec<_> = items(&c["cores"])
            .iter()
            .enumerate()
            .filter_map(|(i, v)| number(v).map(|n| (i, n)))
            .collect();
        cores.sort_by(|a, b| b.1.total_cmp(&a.1));
        let load = items(&c["load"])
            .iter()
            .filter_map(number)
            .take(3)
            .map(|v| format!("{v:.2}"))
            .collect::<Vec<_>>()
            .join("  ");
        let f = self.font;
        let u = number(&c["usage"]);
        let top = row(vec![
            label(pct(u), 54. * f, self.usage(u.unwrap_or_default()), Left),
            label(
                if load.is_empty() {
                    String::new()
                } else {
                    format!("负载  {load}")
                },
                17. * f,
                self.dim,
                Right,
            )
            .grow(1.8),
        ])
        .gap(5. * self.unit);
        let count = c["core_count"].as_u64().unwrap_or(cores.len() as u64);
        let mut body = vec![top.grow(1.5)];
        if !cores.is_empty() {
            let mut bars = vec![];
            for &(i, n) in cores.iter().take(4) {
                let t = number(&c["core_temps"][i.to_string()]);
                let freq = number(&c["freqs"][i])
                    .filter(|&v| v > 0.)
                    .map_or_else(|| "--".into(), |v| format!("{:.2}G", v / 1000.));
                let chart = leaf(Content::Bar(n, self.usage(n), self.track)).grow(if self.wide {
                    10.
                } else {
                    2.5
                });
                bars.push(
                    col(vec![
                        label(
                            self.temp(t, 0),
                            18. * f,
                            self.heat(t.unwrap_or_default()),
                            Center,
                        ),
                        chart,
                        label(pct(Some(n)), 20. * f, self.text, Center),
                        label(format!("C{i} · {freq}"), 16. * f, self.dim, Center),
                    ])
                    .gap(3. * self.unit),
                );
            }
            body.push(
                row(bars)
                    .gap(12. * self.unit)
                    .grow(if self.wide { 9. } else { 4. }),
            );
            let vals = cores.iter().rev().map(|p| p.1).collect::<Vec<_>>();
            let [lo, av, md, hi] = summary(&vals);
            let stats = [("最高", hi), ("最低", lo), ("中位", md), ("平均", av)]
                .into_iter()
                .map(|(k, value)| {
                    col(vec![
                        label(k, 16. * f, self.dim, Center),
                        label(pct(Some(value)), 23. * f, self.text, Center).grow(1.3),
                    ])
                    .panel(self.tile, 4. * self.unit)
                })
                .collect();
            body.push(row(stats).gap(6. * self.unit).grow(1.8));
        }
        self.card("CPU", format!("{count} 核"), col(body).gap(6. * self.unit))
    }

    fn memory(&self, m: &Value) -> Node {
        let swap = number(&m["swap_total"])
            .filter(|&x| x > 0.)
            .and_then(|x| number(&m["swap_used"]).map(|y| 100. * y / x));
        let badge = swap.map_or_else(String::new, |x| format!("Swap  {x:.0}%"));
        let ring = leaf(Content::Ring(
            number(&m["usage"]),
            self.accent,
            self.track,
            self.text,
        ));
        let values = [
            ("已用", "used"),
            ("总计", "total"),
            ("缓存", "cached"),
            ("可用", "available"),
        ]
        .into_iter()
        .map(|(k, key)| {
            row(vec![
                label(k, 17. * self.font, self.dim, Left),
                label(bytes(number(&m[key])), 21. * self.font, self.text, Right).grow(1.8),
            ])
        })
        .collect();
        self.card(
            "内存",
            badge,
            row(vec![ring, col(values)]).gap(14. * self.unit),
        )
    }

    fn network(&self, net: &Value) -> Node {
        let p = &net["ifaces"][0];
        let dirs = [("rx", false, self.down), ("tx", true, self.up)]
            .into_iter()
            .map(|(k, up, c)| {
                let rate = number(&p[format!("{k}_rate")]);
                let rate = if rate.is_some() {
                    format!("{}/s", bytes(rate))
                } else {
                    "--".into()
                };
                col(vec![
                    leaf(Content::Icon(up, c)),
                    label(rate, 33. * self.font, c, Center).grow(1.45),
                    label(
                        format!("累计 {}", bytes(number(&p[k]))),
                        16. * self.font,
                        self.dim,
                        Center,
                    ),
                ])
                .panel(self.tile, 7. * self.unit)
            })
            .collect();
        self.card(
            "网络",
            name(&p["name"]).into(),
            row(dirs).gap(10. * self.unit),
        )
    }

    fn temps(&self, temps: &Value) -> Node {
        let mut sensors = items(&temps["sensors"])
            .iter()
            .filter_map(|s| number(&s["celsius"]).map(|v| (name(&s["label"]), v)))
            .collect::<Vec<_>>();
        let n = sensors.len();
        if n == 0 {
            return self.card(
                "温度",
                String::new(),
                label("暂无传感器", 19. * self.font, self.dim, Center),
            );
        }
        let mut badge = format!("{n} 个传感器");
        if n > 4 {
            sensors.sort_by(|a, b| a.1.total_cmp(&b.1));
            let vals = sensors.iter().map(|s| s.1).collect::<Vec<_>>();
            badge = format!("最热  {}", sensors[n - 1].0);
            sensors = ["最低", "平均", "中位", "最高"]
                .into_iter()
                .zip(summary(&vals))
                .collect();
        }
        let cols = if self.wide { n.min(2) } else { n.min(4) };
        let cards = sensors
            .into_iter()
            .map(|(k, t)| {
                col(vec![
                    label(k, 17. * self.font, self.dim, Center),
                    label(self.temp(Some(t), 1), 26. * self.font, self.heat(t), Center).grow(1.4),
                ])
                .panel(self.tile, 5. * self.unit)
            })
            .collect();
        self.card("温度", badge, grid(cols, cards).gap(6. * self.unit))
    }

    fn storage(&self, disks: &Value) -> Node {
        let disks = items(disks);
        let n = disks.len();
        if n == 0 {
            return self.card(
                "存储",
                String::new(),
                label("暂无存储卷", 19. * self.font, self.dim, Center),
            );
        }
        let mut shown: Vec<_> = disks
            .iter()
            .map(|d| {
                let tail = name(&d["mount"])
                    .trim_end_matches('/')
                    .rsplit('/')
                    .next()
                    .unwrap_or("");
                let short = match tail {
                    "" => "sys".into(),
                    _ if tail.starts_with("vol") && tail[3..].parse::<u32>().is_ok() => {
                        format!("v{}", &tail[3..])
                    }
                    _ => tail.to_string(),
                };
                let free =
                    number(&d["free"]).or_else(|| Some(number(&d["total"])? - number(&d["used"])?));
                (short, number(&d["usage"]), free)
            })
            .collect();
        if n > 12 {
            shown.sort_by(|a, b| b.1.unwrap_or_default().total_cmp(&a.1.unwrap_or_default()));
            shown.truncate(11);
            let sum = |k: &str| disks.iter().filter_map(|d| number(&d[k])).sum::<f64>();
            let (total, used) = (sum("total"), sum("used"));
            shown.push((
                "合计".into(),
                (total > 0.).then(|| 100. * used / total),
                Some(total - used),
            ));
        }
        let cols = if self.portrait {
            n.min(4)
        } else if n > 9 {
            4
        } else {
            n.min(3)
        };
        let cards = shown
            .into_iter()
            .map(|(title, u, free)| {
                let ring = leaf(Content::Ring(
                    u,
                    self.usage(u.unwrap_or_default()),
                    self.track,
                    self.text,
                ));
                let captions = vec![
                    label(title, 18. * self.font, self.text, Center),
                    label(
                        format!("余 {}", bytes(free)),
                        16. * self.font,
                        self.dim,
                        Center,
                    ),
                ];
                if n > 6 && !self.portrait {
                    row(vec![ring, col(captions).grow(1.25)]).gap(2. * self.unit)
                } else {
                    col(vec![ring.grow(3.2), col(captions).grow(2.)])
                }
            })
            .collect();
        let badge = if n > 12 {
            format!("{n} 卷 · 前 11 + 合计")
        } else {
            format!("{n} 卷 · 85% 警戒")
        };
        self.card("存储", badge, grid(cols, cards).gap(6. * self.unit))
    }
}

pub fn page(v: &Value, w: u32, h: u32) -> Node {
    let t = Theme::new(v, w, h);
    let st = &v["status"];
    let host = &st["host"];
    let days = host["uptime"].as_f64().unwrap_or_default() as u64 / 86400;
    let mut title = host["hostname"].as_str().unwrap_or("fnOS").to_string();
    if days > 0 {
        title.push_str(&format!("  ·  运行 {days} 天"));
    }
    let offline = v["offline"] == true;
    let pg = &v["page"];
    let mut heading = match pg["kind"].as_str() {
        Some("calwx") if !pg["calendar"].is_object() => "天气",
        Some("calwx") if !pg["weather"].is_object() => "日历",
        Some("calwx") => "日历与天气",
        Some("plans") => "用量",
        Some("legacy") => "扩展模组",
        Some("album") => "相册",
        _ => "系统监控",
    }
    .to_string();
    if offline {
        heading = "离线".into();
    }
    if pg["count"].as_u64().unwrap_or_default() > 1 {
        heading.push_str(&format!(
            "  {}/{}  {}s",
            pg["index"], pg["count"], pg["remaining"]
        ));
    }
    let header = row(vec![
        label(title, 24. * t.font, t.text, Left).grow(2.3),
        label(
            heading,
            19. * t.font,
            if offline { t.danger } else { t.dim },
            Center,
        )
        .grow(1.7),
        label(name(&v["clock"]), 32. * t.font, t.text, Right).grow(1.3),
    ])
    .gap(8. * t.unit);
    if matches!(
        pg["kind"].as_str(),
        Some("calwx" | "plans" | "legacy" | "album")
    ) {
        let body = t.other(pg, name(&v["clock"]));
        return col(vec![header, body.grow(if t.portrait { 22. } else { 14. })])
            .gap(12. * t.unit)
            .panel(t.bg, 18. * t.unit);
    }
    let cpu = t.cpu(&st["cpu"]);
    let mem = t.memory(&st["memory"]);
    let net = t.network(&st["net"]);
    let temps = t.temps(&st["temps"]);
    let disks = t.storage(&st["disks"]);
    let gap = 12. * t.unit;
    let body = if t.wide {
        row(vec![
            cpu,
            col(vec![mem, net]).gap(gap),
            col(vec![temps, disks.grow(1.2)]).gap(gap),
        ])
    } else if t.portrait {
        col(vec![
            cpu.grow(1.8),
            row(vec![mem, net]).gap(gap).grow(1.05),
            temps.grow(0.83),
            disks.grow(1.45),
        ])
    } else {
        col(vec![
            row(vec![cpu, disks]).gap(gap).grow(1.8),
            row(vec![mem, net]).gap(gap).grow(1.23),
            temps.grow(0.9),
        ])
    }
    .gap(gap);
    col(vec![header, body.grow(if t.portrait { 22. } else { 14. })])
        .gap(gap)
        .panel(t.bg, 18. * t.unit)
}
