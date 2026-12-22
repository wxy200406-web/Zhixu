import { memo, useLayoutEffect, useRef, useState } from 'react';
import temml from 'temml';
import 'temml/dist/Temml-Local.css';
import { Btn } from './Icons';

function Formula({ source }: { source: string }) {
  const node = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const target = node.current!;
    const displayMode = source.startsWith('$$') || source.startsWith('\\[');
    const trim = source.startsWith('$') && !displayMode ? 1 : 2;
    try {
      temml.render(source.slice(trim, -trim), target, {
        displayMode, trust: false, throwOnError: true, maxExpand: 200, maxSize: [20, 20],
      });
    } catch {
      target.textContent = source;
    }
  }, [source]);
  return <span ref={node}/>;
}

// Only explicit TeX delimiters are interpreted. Other input stays React text.
export const MathText = memo(function MathText({ text = '' }: { text?: string }) {
  const parts = text.split(/(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$[^$\n]+\$)/g);
  return <span className="math-text">{parts.map((part, i) =>
    i % 2 && part.length <= 2000 ? <Formula key={i} source={part}/> : part
  )}</span>;
});

function emphasis(text: string) {
  return text.split(/(\*\*.+?\*\*|`[^`]+`)/g).map((piece, i) => {
    if (i % 2 === 0) return <MathText key={i} text={piece}/>;
    return piece.startsWith('`') ? <code key={i}>{piece.slice(1,-1)}</code>
      : <strong key={i}><MathText text={piece.slice(2,-2)}/></strong>;
  });
}

// Only render supported blocks as React nodes, keeping provider HTML inert.
export const Answer = memo(function Answer({text}: {text: string}) {
  const blocks = text.replace(/\r\n?/g, '\n').split(/(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\])/g);
  return <div className="answer">{blocks.map((block, k) => {
    if (k % 2) return <div key={k} className="display-formula"><MathText text={block}/></div>;
    const lines = block.split('\n');
    const nodes = [];
    const list = /^\s*([-*+]|\d+[.)、])\s+(.+)$/;
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line) continue;
      const heading = line.match(/^(#{1,6})\s+(.+)$/);
      const item = line.match(list);
      if (heading) {
        const Tag = heading[1].length <= 2 ? 'h2' : 'h3';
        nodes.push(<Tag key={i}>{emphasis(heading[2])}</Tag>);
      } else if (item) {
        const ordered = /^\d/.test(item[1]);
        const items = [<li key={i}>{emphasis(item[2])}</li>];
        while (i + 1 < lines.length) {
          const next = lines[i+1].match(list);
          if (!next || /^\d/.test(next[1]) !== ordered) break;
          items.push(<li key={++i}>{emphasis(next[2])}</li>);
        }
        nodes.push(ordered ? <ol key={i} start={parseInt(item[1])}>{items}</ol> : <ul key={i}>{items}</ul>);
      } else if (/^(-{3,}|\*{3,})$/.test(line)) nodes.push(<hr key={i}/>);
      else if (line.startsWith('> ')) nodes.push(<blockquote key={i}>{emphasis(line.slice(2))}</blockquote>);
      else nodes.push(<p key={i} className={/^\*\*.+\*\*$/.test(line) ? 'step' : undefined}>{emphasis(line)}</p>);
    }
    return <div key={k}>{nodes}</div>;
  })}</div>;
});

const fmt = (n:number) => String(n).replace('-', '−');
export function Plot(){
 const [h,shift]=useState(2)
 const [zoom,setZoom]=useState(false)
 const x=(n:number)=>330+n*62,y=(n:number)=>198-n*40
 const curve=(a:number)=>'M'+x(a-3)+' '+y(9)+' Q'+x(a)+' '+y(-9)+' '+x(a+3)+' '+y(9)
 return <div className={zoom?'backdrop':''} onClick={()=>setZoom(false)}>
 <div className="plot" onClick={e=>e.stopPropagation()}>
 <div className="legend"><span><i/><em>y = x²</em></span><span><i/><em>y = {h ? `(x ${h>0?"−":"+"} ${Math.abs(h)})²` : "x²"}</em></span>
 <Btn name={zoom?'close':'expand'} label={zoom?'关闭':'放大图像'} onClick={()=>setZoom(!zoom)}/></div>
 <svg className="grid" viewBox={innerWidth<560?(h>0?'164 0 444 242':h<0?'52 0 444 242':'108 0 444 242'):'0 0 660 242'} role="img" aria-label="二次函数平移对比图">
 <defs><pattern id="mesh" width="31" height="20" x="330" y="198" patternUnits="userSpaceOnUse"><path d="M31 0H0V20" stroke="#e6eeed" fill="none" strokeWidth="1.3"/></pattern></defs>
 <rect width="660" height="242" fill="url(#mesh)"/>
 <path d="M0 198H652m-6 -4 6 4 -6 4 M330 242V7m-4 6 4 -6 4 6" stroke="#8e9b9e" strokeWidth="1.3" fill="none"/>
 <g fill="#717d82" fontSize="12">{[-5,-4,-3,-2,-1,0,1,2,3,4,5].map(i=><text key={i} x={x(i)-(i?0:12)} y="216" textAnchor="middle">{fmt(i)}</text>)}
 {[1,2,3,4].map(i=><text key={i} x="318" y={y(i)+4} textAnchor="end">{i}</text>)}
 <text x="638" y="186" fontStyle="italic">x</text><text x="342" y="18" fontStyle="italic">y</text></g>
 <path d={curve(0)} stroke="#99a6b2" strokeWidth="2.5" fill="none" strokeDasharray="6 5"/>
 <path d={curve(h)} stroke="#008774" strokeWidth="3" fill="none"/>
 {h!==0&&<g transform={'translate(330 174) scale('+Math.sign(h)+' 1)'}><path d={'M5 0H'+(Math.abs(h)*62-6)+'l-6 -4m6 4 -6 4'} fill="none" stroke="#008774" strokeWidth="1.8" strokeLinejoin="round"/></g>}
 <circle cx="330" cy="198" r="4.8" fill="#8d9aa8" stroke="white" strokeWidth="2"/>
 <circle cx={x(h)} cy="198" r="5.5" fill="#008774" stroke="white" strokeWidth="2"/>
 <g transform={'translate('+(x(h)+13)+' 154)'}><rect width="62" height="29" rx="7" fill="#e1f4ee"/><text x="31" y="19" textAnchor="middle" fill="#007763" fontSize="14">({fmt(h)}, 0)</text></g>
 </svg>
 <div className="slide"><em>h = {fmt(h)}</em><input type="range" aria-label="水平平移量" min={-3} max={3} step={1} value={h} onChange={e=>shift(+e.target.value)}/><span>{h?'向'+(h>0?'右':'左')+'平移 '+Math.abs(h)+' 个单位':'原始位置'}</span><Btn name="reset" label="恢复示例" onClick={()=>shift(2)}/></div>
 </div></div>
}
