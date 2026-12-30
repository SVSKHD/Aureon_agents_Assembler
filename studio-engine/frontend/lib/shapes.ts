/** Vector shapes and data graphics as SVG, used by both the preview and the image export. */
import type { Shape, ShapeKind } from './types'

export const SHAPE_LABEL: Record<ShapeKind, string> = { rect: 'Rectangle', circle: 'Circle', line: 'Line', arrow: 'Arrow', polygon: 'Polygon', highlight: 'Highlight box', outline: 'Animated outline', callout: 'Callout', progress: 'Progress bar', gauge: 'Gauge', chart: 'Bar chart', lowerthird: 'Lower third', comparison: 'Comparison', code: 'Code block' }
const base = (kind: ShapeKind, w: number, h: number, over: Partial<Shape> = {}): Shape => ({ kind, fill: '#ff7a1a', stroke: '#ffffff', strokeWidth: 0, w, h, ...over })
export const defaultShape = (kind: ShapeKind): Shape => ({
  rect: base('rect', 50, 24), circle: base('circle', 30, 30), line: base('line', 60, 2, { strokeWidth: 1, draw: 0.6 }), arrow: base('arrow', 40, 12, { fill: '#ff7a1a', draw: 0.6 }),
  polygon: base('polygon', 30, 30, { sides: 6 }), highlight: base('highlight', 46, 22, { fill: 'none', stroke: '#ffd23f', strokeWidth: 1, draw: 0.5 }), outline: base('outline', 60, 34, { fill: 'none', stroke: '#ff7a1a', strokeWidth: 0.8, draw: 1.2 }),
  callout: base('callout', 46, 18, { fill: '#111111', stroke: '#ff7a1a', strokeWidth: 0.6, label: 'Callout' }), progress: base('progress', 70, 5, { value: 70, draw: 1.2 }), gauge: base('gauge', 40, 24, { value: 65, draw: 1.2 }),
  chart: base('chart', 72, 44, { data: 'Week 1:40, Week 2:55, Week 3:70, Week 4:85', draw: 1.2 }), lowerthird: base('lowerthird', 70, 14, { fill: '#111111', stroke: '#ff7a1a', label: 'Name | Role', draw: 0.5 }),
  comparison: base('comparison', 80, 40, { data: 'Myth:Lift to failure every set | Fact:Leave a rep or two in reserve', draw: 0.6 }), code: base('code', 82, 46, { fill: '#0b1512', stroke: '#1fc7a5', strokeWidth: 0.3, data: 'const agent = loop(async () => {\n  const step = await plan()\n  return run(step)\n})', draw: 2 }),
} satisfies Record<ShapeKind, Shape>)[kind]

const esc = (s: string) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`)
const color = (c: string) => (/^(none|#[0-9a-fA-F]{3,8})$/.test(c) ? c : '#888888')
export const pairs = (data = '') => data.split(',').map((x) => { const [l, v] = x.split(':'); return { label: (l ?? '').trim().slice(0, 18), value: Number(v) } }).filter((x) => x.label && Number.isFinite(x.value)).slice(0, 12)
/** Units are percent of the frame width. `k` is the drawing progress, 0 to 1. */
export function shapeSvg(s: Shape, k = 1): { svg: string; w: number; h: number } {
  const w = s.w, h = Math.max(s.h, s.strokeWidth || 0.5), sw = s.strokeWidth, fill = color(s.fill), stroke = color(s.stroke), pad = sw / 2
  const text = (x: number, y: number, t: string, size: number, f = '#ffffff', anchor = 'middle', weight = 600, mono = false) => `<text x="${x}" y="${y}" font-size="${size}" fill="${f}" text-anchor="${anchor}" dominant-baseline="middle" font-weight="${weight}" font-family="${mono ? "'Geist Mono Variable',monospace" : "'Geist Variable','Noto Sans Telugu Variable',sans-serif"}" xml:space="preserve">${esc(t)}</text>`
  const rect = (x: number, y: number, rw: number, rh: number, f: string, r = 0, extra = '') => `<rect x="${x}" y="${y}" width="${Math.max(0, rw)}" height="${Math.max(0, rh)}" rx="${r}" fill="${f}" ${extra}/>`
  const dash = `pathLength="1" stroke-dasharray="1" stroke-dashoffset="${(1 - k).toFixed(3)}"`
  const line = `stroke="${stroke}" stroke-width="${sw}"`
  let b = ''
  switch (s.kind) {
    case 'rect': b = rect(pad, pad, w - sw, h - sw, fill, 1.5, sw ? line : ''); break
    case 'circle': b = `<ellipse cx="${w / 2}" cy="${h / 2}" rx="${w / 2 - pad}" ry="${h / 2 - pad}" fill="${fill}" ${sw ? line : ''}/>`; break
    case 'line': b = `<line x1="0" y1="${h / 2}" x2="${w}" y2="${h / 2}" ${line} stroke-linecap="round" ${dash}/>`; break
    case 'arrow': { const t = h * 0.34, head = Math.min(w * 0.4, h); const len = w * Math.max(0.05, k); b = `<path d="M0 ${h / 2 - t / 2}H${Math.max(0, len - head)}V0L${len} ${h / 2}L${Math.max(0, len - head)} ${h}V${h / 2 + t / 2}H0Z" fill="${fill}"/>`; break }
    case 'polygon': { const n = s.sides ?? 6; b = `<polygon points="${Array.from({ length: n }, (_, i) => { const a = (i / n) * Math.PI * 2 - Math.PI / 2; return `${(w / 2 + Math.cos(a) * (w / 2 - pad)).toFixed(2)},${(h / 2 + Math.sin(a) * (h / 2 - pad)).toFixed(2)}` }).join(' ')}" fill="${fill}" ${sw ? line : ''}/>`; break }
    case 'highlight': case 'outline': b = `<rect x="${pad}" y="${pad}" width="${w - sw}" height="${h - sw}" rx="${s.kind === 'highlight' ? 1 : 4}" fill="${fill}" ${line} ${dash}/>`; break
    case 'callout': b = `<path d="M${pad} ${pad}H${w - pad}V${h * 0.74}H${w * 0.34}L${w * 0.16} ${h - pad}L${w * 0.2} ${h * 0.74}H${pad}Z" fill="${fill}" ${line}/>` + text(w / 2, h * 0.38, s.label ?? '', Math.min(h * 0.28, (w / Math.max(6, (s.label ?? '').length)) * 1.6)); break
    case 'progress': b = rect(0, 0, w, h, '#ffffff33', h / 2) + rect(0, 0, (w * Math.max(0, Math.min(100, s.value ?? 0)) * k) / 100, h, fill, h / 2); break
    case 'gauge': { const r = w / 2 - 3, v = (Math.max(0, Math.min(100, s.value ?? 0)) * k) / 100, arc = `M${w / 2 - r} ${r + 3}A${r} ${r} 0 0 1 ${w / 2 + r} ${r + 3}`; b = `<path d="${arc}" fill="none" stroke="#ffffff33" stroke-width="4"/><path d="${arc}" fill="none" stroke="${fill}" stroke-width="4" pathLength="1" stroke-dasharray="${v.toFixed(3)} 1"/>` + text(w / 2, r, `${Math.round((s.value ?? 0) * k)}%`, w * 0.18, '#ffffff', 'middle', 700); break }
    case 'chart': { const list = pairs(s.data), max = Math.max(1, ...list.map((x) => x.value)), slot = w / Math.max(1, list.length), top = h - 9
      b = list.map((x, i) => { const bh = (Math.max(0, x.value) / max) * (top - 6) * k; return rect(i * slot + slot * 0.18, top - bh, slot * 0.64, bh, fill, 0.8) + text(i * slot + slot / 2, top - bh - 2.6, String(Math.round(x.value * k)), 3) + text(i * slot + slot / 2, h - 4, x.label, 2.8, '#c9ced8') }).join('') + `<line x1="0" y1="${top}" x2="${w}" y2="${top}" stroke="#ffffff55" stroke-width="0.3"/>`; break }
    case 'lowerthird': { const [name, role] = (s.label ?? '').split('|'); b = `<g transform="translate(${(-(1 - k) * w).toFixed(2)} 0)">` + rect(0, 0, w, h, fill, 2) + rect(0, 0, 1.6, h, stroke) + text(5, h * 0.36, (name ?? '').trim(), h * 0.34, '#ffffff', 'start', 700) + text(5, h * 0.74, (role ?? '').trim(), h * 0.23, '#c9ced8', 'start', 500) + '</g>'; break }
    case 'comparison': { const sides = (s.data ?? '').split('|').slice(0, 2); b = sides.map((side, i) => { const [title, ...rest] = side.split(':'), x = i * (w / 2 + 1), cw = w / 2 - 1, words = rest.join(':').trim().split(' '), lines: string[] = ['']
          for (const word of words) { if ((lines[lines.length - 1] + ' ' + word).length > 18 && lines[lines.length - 1]) lines.push(word); else lines[lines.length - 1] = `${lines[lines.length - 1]} ${word}`.trim() }
          return `<g opacity="${Math.max(0, Math.min(1, k * 2 - i)).toFixed(2)}">` + rect(x, 0, cw, h, '#111111e6', 2) + rect(x, 0, cw, 7, i ? fill : '#e5484d', 2) + text(x + cw / 2, 3.6, (title ?? '').trim(), 3.6, '#000000', 'middle', 800) + lines.slice(0, 5).map((l, n) => text(x + cw / 2, 13 + n * 5, l, 3.6)).join('') + '</g>' }).join(''); break }
    case 'code': { const src = s.data ?? '', shown = src.slice(0, Math.round(src.length * k)), lines = shown.split('\n').slice(0, 12), size = Math.min(3.6, (w - 6) / Math.max(20, ...src.split('\n').map((l) => l.length)) / 0.62)
      b = rect(pad, pad, w - sw, h - sw, fill, 2.5, line) + ['#e5484d', '#e5a200', '#23b978'].map((c, i) => `<circle cx="${4 + i * 3}" cy="4" r="1" fill="${c}"/>`).join('') + lines.map((l, n) => text(3.5, 10 + n * size * 1.45, l, size, '#d7f5ec', 'start', 500, true)).join(''); break }
  }
  return { svg: `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${w} ${h}" width="100%" height="100%" preserveAspectRatio="xMidYMid meet" overflow="visible">${b}</svg>`, w, h }
}
