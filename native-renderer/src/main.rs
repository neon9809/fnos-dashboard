use std::io::{self, BufRead, Write};
use cosmic_text::{Attrs, Buffer, Color, FontSystem, Metrics, Shaping, SwashCache};
use serde_json::Value;
use taffy::prelude::*;
use tiny_skia::{Paint, Pixmap, Rect as PixelRect, Transform};

fn rect(p: &mut Pixmap, x:f32,y:f32,w:f32,h:f32,c:[u8;4]) {
    if let Some(r)=PixelRect::from_xywh(x,y,w,h) {
        let mut paint=Paint::default();
        paint.set_color_rgba8(c[0],c[1],c[2],c[3]);
        p.fill_rect(r,&paint,Transform::identity(),None);
    }
}
fn label(p:&mut Pixmap, fonts:&mut FontSystem, cache:&mut SwashCache,
         x:f32,y:f32,w:f32,h:f32,size:f32,s:&str) {
    let mut b=Buffer::new(fonts,Metrics::new(size,size*1.25));
    b.set_size(fonts,Some(w),Some(h));
    b.set_text(fonts,s,Attrs::new(),Shaping::Advanced);
    b.shape_until_scroll(fonts,false);
    b.draw(fonts,cache,Color::rgb(225,235,245),|px,py,pw,ph,c|{
        if px>=0 && py>=0 && px as f32+pw as f32<=w && py as f32+ph as f32<=h {
            rect(p,x+px as f32,y+py as f32,pw as f32,ph as f32,[c.r(),c.g(),c.b(),c.a()]);
        }
    });
}
fn render(v:&Value,fonts:&mut FontSystem,cache:&mut SwashCache)->Result<Pixmap,String>{
    let w=v["width"].as_u64().unwrap_or(0) as u32;
    let h=v["height"].as_u64().unwrap_or(0) as u32;
    if !(160..=4096).contains(&w)||!(120..=4096).contains(&h){return Err("invalid dimensions".into());}
    let st=&v["status"];
    let mut p=Pixmap::new(w,h).ok_or("allocation failed")?;
    p.fill(tiny_skia::Color::from_rgba8(12,20,32,255));
    let mut tree:TaffyTree<()> = TaffyTree::new();
    let gap=(w.min(h) as f32*0.018).max(4.);
    let mut nodes=Vec::new();
    for _ in 0..5 {
        nodes.push(tree.new_leaf(Style{flex_grow:1.,flex_basis:Dimension::Length(0.),min_size:Size{width:Dimension::Length(0.),height:Dimension::Length(0.)},..Default::default()}).unwrap());
    }
    let row=|tree:&mut TaffyTree<()>, children:&[NodeId]|tree.new_with_children(Style{display:Display::Flex,flex_grow:1.,flex_basis:Dimension::Length(0.),gap:Size{width:LengthPercentage::Length(gap),height:LengthPercentage::Length(gap)},..Default::default()},children).unwrap();
    let a=row(&mut tree,&nodes[..2]); let b=row(&mut tree,&nodes[2..]);
    let root=tree.new_with_children(Style{display:Display::Flex,flex_direction:FlexDirection::Column,size:Size{width:Dimension::Length(w as f32),height:Dimension::Length(h as f32)},padding:taffy::geometry::Rect{left:LengthPercentage::Length(gap),right:LengthPercentage::Length(gap),top:LengthPercentage::Length(gap),bottom:LengthPercentage::Length(gap)},gap:Size{width:LengthPercentage::Length(gap),height:LengthPercentage::Length(gap)},..Default::default()},&[a,b]).unwrap();
    tree.compute_layout(root,Size{width:AvailableSpace::Definite(w as f32),height:AvailableSpace::Definite(h as f32)}).map_err(|e|format!("{e:?}"))?;
    let usage=|key:&str|st[key]["usage"].as_f64().filter(|x|x.is_finite()).map(|x|format!("{x:.0}%")).unwrap_or("--".into());
    let cards=[("CPU",usage("cpu")),("内存",usage("memory")),("网络",format!("{} 接口",st["net"]["ifaces"].as_array().map_or(0,|a|a.len()))),("温度",format!("{} 传感器",st["temps"]["sensors"].as_array().map_or(0,|a|a.len()))),("磁盘",format!("{} 卷",st["disks"].as_array().map_or(0,|a|a.len())))];
    for (i,node) in nodes.iter().enumerate(){
        let l=tree.layout(*node).unwrap(); let parent=tree.layout(if i<2{a}else{b}).unwrap();
        let x=l.location.x+parent.location.x;let y=l.location.y+parent.location.y;
        let cw=l.size.width;let ch=l.size.height;
        rect(&mut p,x,y,cw,ch,[27,42,60,255]);
        let pad=gap.min(cw/8.);let fs=(cw/9.).min(ch/5.).min(28.).max(8.);
        label(&mut p,fonts,cache,x+pad,y+pad,cw-2.*pad,ch/3.,fs,cards[i].0);
        label(&mut p,fonts,cache,x+pad,y+ch*0.38,cw-2.*pad,ch*0.5,fs*1.3,&cards[i].1);
    }
    Ok(p)
}
fn main()->io::Result<()> {
    let mut fonts=FontSystem::new();let mut cache=SwashCache::new();
    let mut out=io::stdout().lock();
    for line in io::stdin().lock().lines(){
        let line=line?;
        let frame=serde_json::from_str::<Value>(&line).map_err(|e|e.to_string()).and_then(|v|render(&v,&mut fonts,&mut cache));
        match frame {
            Ok(p)=>{let mut bytes=p.data().to_vec();for px in bytes.chunks_exact_mut(4){px.swap(0,2);}out.write_all(&(bytes.len() as u32).to_le_bytes())?;out.write_all(&bytes)?;}
            Err(e)=>{eprintln!("{e}");out.write_all(&0u32.to_le_bytes())?;}
        }
        out.flush()?;
    }
    Ok(())
}
