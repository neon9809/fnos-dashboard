use super::*;

fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}

fn reset(w: &Value) -> String {
    let Some(s) = number(&w["remain_s"]) else {
        return "重置时间未知".into();
    };
    let s = s.max(0.) as u64;
    let remaining = if s >= 86400 {
        format!("{}天 {}小时", s / 86400, s / 3600 % 24)
    } else if s >= 3600 {
        format!("{}小时 {}分", s / 3600, s / 60 % 60)
    } else if s > 60 {
        format!("{} 分钟", s / 60)
    } else {
        format!("{s} 秒")
    };
    format!("{remaining}后重置  {}", string(&w["reset_at"]))
}

fn pace(w: &Value) -> &'static str {
    if let (Some(p), Some(span), Some(left)) = (
        number(&w["pct"]),
        number(&w["span_s"]),
        number(&w["remain_s"]),
    ) {
        if span > left && span > 0. {
            let rate = p / ((span - left) / span * 100.).max(1.);
            return if rate > 1.15 {
                "消耗偏快"
            } else if rate >= 0.85 {
                "节奏正常"
            } else {
                "平缓"
            };
        }
    }
    ""
}

impl Theme {
    fn module_card(&self, title: &str, badge: &str, body: Node) -> Node {
        let head = row(vec![
            label(title, 26. * self.font, self.text, Left).grow(1.45),
            label(badge, 18. * self.font, self.dim, Right),
        ])
        .gap(8. * self.unit);
        col(vec![head, body.grow(10.)])
            .gap(10. * self.unit)
            .panel(self.panel, 18. * self.unit)
    }

    fn calendar(&self, c: &Value) -> Node {
        let f = self.font;
        let hero = row(vec![
            label(
                format!("{}月{}日", c["month"], c["day"]),
                62. * f,
                self.accent,
                Left,
            )
            .grow(1.8),
            label(
                string(&c["weekday"]).replace('周', "星期"),
                32. * f,
                self.text,
                Right,
            ),
        ]);
        let mut cells = "一二三四五六日"
            .chars()
            .map(|k| label(k.to_string(), 19. * f, self.dim, Center))
            .collect::<Vec<_>>();
        for wk in items(&c["weeks"]).iter().take(6) {
            for i in 0..7 {
                let day = &wk[i];
                let today = day["today"] == true;
                let s = day["day"]
                    .as_i64()
                    .or_else(|| day["d"].as_i64())
                    .map(|n| n.to_string())
                    .unwrap_or_default();
                let n = label(
                    s,
                    27. * f,
                    if today {
                        [255; 3]
                    } else if i >= 5 {
                        self.accent
                    } else {
                        self.text
                    },
                    Center,
                );
                cells.push(if today { n.panel(self.accent, 0.) } else { n });
            }
        }
        self.module_card(
            "日历",
            &format!("{} 年", c["year"]),
            col(vec![hero, grid(7, cells).gap(3. * self.unit).grow(4.6)]).gap(6. * self.unit),
        )
    }

    fn weather(&self, wx: &Value, night: bool) -> Node {
        let f = self.font;
        let cur = &wx["current"];
        let days = items(&wx["daily"]);
        let hrs = items(&wx["hourly"]);
        let mut rows = Vec::new();
        let error = string(&wx["error"]);
        let mut caption = string(&wx["city"]).to_string();
        if cur["temp"].is_null()
            && string(&cur["text"]).is_empty()
            && days.is_empty()
            && hrs.is_empty()
        {
            return self.module_card(
                "天气",
                &caption,
                label(
                    if error.is_empty() {
                        "暂无数据"
                    } else {
                        error
                    },
                    22. * f,
                    self.warn,
                    Center,
                ),
            );
        }
        if !error.is_empty() {
            caption.push_str(if wx["stale"] == true {
                " · 缓存"
            } else {
                " · 更新失败"
            });
        }
        let mut details = vec![label(name(&cur["text"]), 25. * f, self.text, Center)];
        if let Some(h) = number(&cur["humidity"]) {
            details.push(label(format!("湿度 {h:.0}%"), 18. * f, self.dim, Center));
        }
        rows.push(
            row(vec![
                weather_icon(cur, night),
                label(
                    self.temp(number(&cur["temp"]), 0),
                    55. * f,
                    self.text,
                    Center,
                )
                .grow(1.5),
                col(details).grow(1.3),
            ])
            .grow(2.5),
        );
        if !hrs.is_empty() {
            rows.push(
                row(hrs
                    .iter()
                    .take(6)
                    .map(|hr| {
                        col(vec![
                            label(string(&hr["time"]), 15. * f, self.dim, Center),
                            weather_icon(hr, false).grow(1.3),
                            label(
                                self.temp(number(&hr["temp"]), 0),
                                18. * f,
                                self.text,
                                Center,
                            ),
                        ])
                        .panel(self.tile, 3. * self.unit)
                    })
                    .collect())
                .gap(5. * self.unit)
                .grow(2.2),
            );
        }
        let min = days
            .iter()
            .filter_map(|d| number(&d["min"]))
            .fold(f64::INFINITY, f64::min);
        let max = days
            .iter()
            .filter_map(|d| number(&d["max"]))
            .fold(f64::NEG_INFINITY, f64::max);
        for (i, d) in days.iter().take(5).enumerate() {
            let (lo, hi) = (number(&d["min"]), number(&d["max"]));
            let date = string(&d["date"]);
            let day = match i {
                0 => "今天",
                1 => "明天",
                _ => date.get(5..).unwrap_or(date),
            };
            let position = |val: f64| (val - min) / (max - min).max(1.);
            let range = match (lo, hi) {
                (Some(l), Some(r)) => leaf(Content::Range(
                    position(l),
                    position(r),
                    self.accent,
                    self.track,
                )),
                _ => label("--", 18. * f, self.dim, Center),
            };
            rows.push(
                row(vec![
                    label(day, 19. * f, self.text, Left),
                    weather_icon(d, false).grow(0.65),
                    label(self.temp(lo, 0), 19. * f, self.dim, Center),
                    range.grow(1.65),
                    label(self.temp(hi, 0), 19. * f, self.text, Right),
                ])
                .gap(5. * self.unit),
            );
        }
        let indices = items(&wx["indices"]);
        if !indices.is_empty() {
            let tiles = indices
                .iter()
                .take(4)
                .map(|v| {
                    let level = v["category"]
                        .as_str()
                        .or(v["level"].as_str())
                        .unwrap_or_default();
                    label(
                        format!("{}  {level}", name(&v["name"])),
                        16. * f,
                        self.dim,
                        Center,
                    )
                    .panel(self.tile, 0.)
                })
                .collect();
            rows.push(grid(2, tiles).gap(4. * self.unit).grow(1.7));
        }
        self.module_card("天气", &caption, col(rows).gap(6. * self.unit))
    }

    fn payload(&self, p: &Value) -> Node {
        let f = self.font;
        let mut rows = Vec::new();
        let windows = items(&p["windows"]);
        if !string(&p["error"]).is_empty() {
            rows.push(label(name(&p["error"]), 24. * f, self.danger, Center));
        } else if !windows.is_empty() {
            for win in windows.iter().take(2) {
                let value = number(&win["pct"]);
                let c = self.usage(value.unwrap_or_default());
                let ring = leaf(Content::Ring(value, c, self.track, self.text));
                let mut detail = vec![label(name(&win["label"]), 24. * f, self.text, Left)];
                let used = string(&win["used"]);
                if !used.is_empty() {
                    detail.push(label(
                        format!(
                            "已用 {used} / {} {}",
                            string(&win["total"]),
                            string(&win["unit"])
                        ),
                        19. * f,
                        self.text,
                        Left,
                    ));
                }
                detail.push(label(reset(win), 17. * f, self.dim, Left));
                if !pace(win).is_empty() {
                    detail.push(label(pace(win), 18. * f, c, Left));
                }
                rows.push(
                    row(vec![ring, col(detail).grow(1.8)])
                        .gap(13. * self.unit)
                        .panel(self.tile, 12. * self.unit)
                        .grow(4.),
                );
            }
            let extra = windows
                .iter()
                .skip(2)
                .map(|x| {
                    format!(
                        "{} {} {}",
                        name(&x["label"]),
                        pct(number(&x["pct"])),
                        reset(x)
                    )
                })
                .chain(items(&p["extra"]).iter().map(|x| string(x).to_string()))
                .collect::<Vec<_>>()
                .join(" · ");
            if !extra.is_empty() {
                rows.push(label(extra, 17. * f, self.dim, Left));
            }
        } else {
            for line in items(&p["lines"]).iter().take(8) {
                rows.push(
                    row(vec![
                        label(name(&line[0]), 22. * f, self.dim, Left),
                        label(name(&line[1]), 25. * f, self.text, Right).grow(1.6),
                    ])
                    .gap(5. * self.unit),
                );
            }
            for bar in items(&p["bars"]).iter().take(4) {
                let n = number(&bar[1]);
                let c = self.usage(n.unwrap_or_default());
                rows.push(
                    row(vec![
                        label(name(&bar[0]), 20. * f, self.text, Left),
                        leaf(Content::Range(
                            0.,
                            n.unwrap_or_default() / 100.,
                            c,
                            self.track,
                        ))
                        .grow(2.5),
                        label(pct(n), 20. * f, c, Right).grow(0.6),
                    ])
                    .gap(7. * self.unit),
                );
            }
            if !string(&p["text"]).is_empty() {
                rows.push(label(name(&p["text"]), 20. * f, self.dim, Left));
            }
        }
        if rows.is_empty() {
            rows.push(label("暂无数据", 20. * f, self.dim, Center));
        }
        self.module_card(
            name(&p["title"]),
            string(&p["subtitle"]),
            col(rows).gap(9. * self.unit),
        )
    }

    pub(super) fn other(&self, pg: &Value, clock: &str) -> Node {
        let mut cards = Vec::new();
        let photo = string(&pg["photo"]);
        match string(&pg["kind"]) {
            "calwx" => {
                if pg["calendar"].is_object() {
                    cards.push(self.calendar(&pg["calendar"]));
                }
                if pg["weather"].is_object() {
                    let hour = clock
                        .get(..2)
                        .and_then(|s| s.parse::<u8>().ok())
                        .unwrap_or(12);
                    cards.push(self.weather(&pg["weather"], !(6..19).contains(&hour)));
                }
            }
            "plans" => {
                for p in items(&pg["list"]).iter().take(2) {
                    cards.push(self.payload(p))
                }
            }
            "legacy" => cards.push(self.payload(&pg["payload"])),
            _ => (),
        }
        if !photo.is_empty() {
            cards.push(leaf(Content::Photo(photo.into())));
        }
        (if self.portrait {
            col(cards)
        } else {
            row(cards)
        })
        .gap(12. * self.unit)
    }
}

fn weather_icon(v: &Value, night: bool) -> Node {
    let text = string(&v["text"]);
    let code = v["code"].as_u64().unwrap_or(0);
    let symbol = if code >= 95 || text.contains('雷') {
        "雷"
    } else if (71..=77).contains(&code) || matches!(code, 85 | 86) || text.contains('雪') {
        "雪"
    } else if (51..=82).contains(&code) || text.contains('雨') {
        "雨"
    } else if matches!(code, 45 | 48) || text.contains('雾') {
        "雾"
    } else if (1..=3).contains(&code) || text.contains(['云', '阴']) {
        "云"
    } else if night {
        "月"
    } else {
        "日"
    };
    leaf(Content::Weather(symbol))
}
