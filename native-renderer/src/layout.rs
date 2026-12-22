//! The layout tree is independent of glyph widths and changing metric values.
use taffy::prelude::*;

#[derive(PartialEq, Clone, Copy)]
pub enum Axis {
    Row,
    Column,
    Grid(usize),
}

#[derive(Clone, Copy, PartialEq)]
pub enum Align {
    Left,
    Center,
    Right,
}

pub type Rgb = [u8; 3];

#[derive(PartialEq)]
pub enum Content {
    Group,
    Text(String, f32, Rgb, Align),
    Ring(Option<f64>, Rgb, Rgb, Rgb),
    Bar(f64, Rgb, Rgb),
    Icon(bool, Rgb),
    Weather(&'static str),
    Range(f64, f64, Rgb, Rgb),
    Photo(String),
}

#[derive(PartialEq)]
pub struct Node {
    pub content: Content,
    pub children: Vec<Node>,
    pub background: Option<Rgb>,
    axis: Axis,
    weight: f32,
    gap: f32,
    padding: f32,
}

pub fn leaf(content: Content) -> Node {
    Node {
        content,
        children: Vec::new(),
        background: None,
        axis: Axis::Row,
        weight: 1.,
        gap: 0.,
        padding: 0.,
    }
}

fn group(axis: Axis, children: Vec<Node>) -> Node {
    Node {
        axis,
        children,
        ..leaf(Content::Group)
    }
}

pub fn row(children: Vec<Node>) -> Node {
    group(Axis::Row, children)
}
pub fn col(children: Vec<Node>) -> Node {
    group(Axis::Column, children)
}
pub fn grid(cols: usize, children: Vec<Node>) -> Node {
    group(Axis::Grid(cols), children)
}

pub fn label(s: impl Into<String>, size: f32, color: Rgb, align: Align) -> Node {
    leaf(Content::Text(s.into(), size, color, align))
}

impl Node {
    pub fn grow(mut self, weight: f32) -> Self {
        self.weight = weight;
        self
    }
    pub fn gap(mut self, gap: f32) -> Self {
        self.gap = gap;
        self
    }
    pub fn panel(mut self, bg: Rgb, padding: f32) -> Self {
        self.background = Some(bg);
        self.padding = padding;
        self
    }
    pub fn same_layout(&self, other: &Self) -> bool {
        self.axis == other.axis
            && self.weight == other.weight
            && self.gap == other.gap
            && self.padding == other.padding
            && self.children.len() == other.children.len()
            && self
                .children
                .iter()
                .zip(&other.children)
                .all(|(a, b)| a.same_layout(b))
    }

    fn insert(&self, tree: &mut TaffyTree<()>) -> Result<NodeId, taffy::TaffyError> {
        let children = self
            .children
            .iter()
            .map(|n| n.insert(tree))
            .collect::<Result<Vec<_>, _>>()?;
        let mut style = Style {
            flex_grow: self.weight,
            flex_basis: length(0f32),
            min_size: Size {
                width: length(0f32),
                height: length(0f32),
            },
            gap: Size {
                width: length(self.gap),
                height: length(self.gap),
            },
            padding: taffy::geometry::Rect {
                left: length(self.padding),
                right: length(self.padding),
                top: length(self.padding),
                bottom: length(self.padding),
            },
            ..Default::default()
        };
        match self.axis {
            Axis::Column => style.flex_direction = FlexDirection::Column,
            Axis::Row => (),
            Axis::Grid(cols) => {
                style.display = Display::Grid;
                style.grid_template_columns = vec![fr(1f32); cols];
                style.grid_template_rows = vec![fr(1f32); children.len().div_ceil(cols)];
            }
        }
        tree.new_with_children(style, &children)
    }

    pub fn layout(&self, width: u32, height: u32) -> Result<LayoutBox, taffy::TaffyError> {
        let mut tree = TaffyTree::new();
        tree.disable_rounding();
        let root = self.insert(&mut tree)?;
        let mut style = tree.style(root)?.clone();
        style.size = Size {
            width: length(width as f32),
            height: length(height as f32),
        };
        tree.set_style(root, style)?;
        tree.compute_layout(
            root,
            Size {
                width: length(width as f32),
                height: length(height as f32),
            },
        )?;
        LayoutBox::read(&tree, root, 0., 0.)
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Area {
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
}

pub struct LayoutBox {
    pub area: Area,
    pub children: Vec<LayoutBox>,
}

impl LayoutBox {
    fn read(tree: &TaffyTree<()>, id: NodeId, x: f32, y: f32) -> Result<Self, taffy::TaffyError> {
        let l = tree.layout(id)?;
        // Round absolute edges once. Rounding nested offsets independently
        // can move a child one pixel outside its parent on compact screens.
        let (x, y) = (x + l.location.x, y + l.location.y);
        let area = Area {
            x: x.round() as i32,
            y: y.round() as i32,
            w: (x + l.size.width).round() as i32 - x.round() as i32,
            h: (y + l.size.height).round() as i32 - y.round() as i32,
        };
        let children = tree
            .children(id)?
            .into_iter()
            .map(|c| Self::read(tree, c, x, y))
            .collect::<Result<_, _>>()?;
        Ok(Self { area, children })
    }
}
