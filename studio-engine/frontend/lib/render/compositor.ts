/**
 * The one renderer. Preview, thumbnails, still export and video export all call renderFrame,
 * so what is seen while editing is what gets written to the file.
 * Drawing is a pure function of (project, frame, loaded resources).
 */
import { expand } from '../compose'
import { ONE_WEIGHT, type Asset, type Clip, type Font, type Project, type Scene } from '../types'
import { sceneAt, sceneStarts } from '../frames'
import { transformAt, valueAt, keysOf } from '../keyframes'
import { lookAt, fadeAt } from '../fx/evaluate'
import { transitionAt, type LayerStyle } from '../fx/transitions'
import { noise, type Look, type Overlay, type ClipShape } from '../fx/registry'
import { shapeSvg } from '../shapes'
import { applyPass, applyPasses, mixFrames, type Box } from './gl'
import { drawParticles } from './particles'

export const VISUAL = ['video', 'image', 'animation', 'model3d', 'shape', 'overlay', 'adjustment', 'mask', 'text', 'subtitle', 'logo']
export const HUD = ['text', 'subtitle', 'logo']
export interface Item { clip: Clip; local: number }
export function visibleAt(p: Project, frame: number) {
  const hit = sceneAt(p, frame)
  if (!hit) return { hit, list: [] as Item[] }
  const layer = (c: Clip) => VISUAL.indexOf(c.track) * 1000 + p.tracks.findIndex((t) => t.id === c.trackId)
  const list = p.clips.filter((c) => VISUAL.includes(c.track) && !c.hidden && !p.tracks.find((t) => t.id === c.trackId)?.hidden && (!c.sceneId || c.sceneId === hit.scene.id))
    .map((clip) => ({ clip, local: frame - (clip.sceneId ? hit.start : 0) - clip.start }))
    .filter((x) => x.local >= 0 && x.local < x.clip.duration)
    .sort((a, b) => layer(a.clip) - layer(b.clip))
  return { hit, list }
}

export interface Sized { src: CanvasImageSource; w: number; h: number }
export interface Marker3D { kind: 'angle' | 'label'; x: number; y: number; text: string }
export interface Resources {
  asset(p: Project, id: string | undefined): Asset | undefined
  /** null while loading; the loader tracks the work so callers can await it */
  image(url: string): Sized | null
  video(p: Project, clip: Clip, asset: Asset, local: number): Sized | null
  three(p: Project, clip: Clip, local: number, w: number, h: number): { canvas: HTMLCanvasElement; markers: Marker3D[] } | null
}
export interface RenderOptions { transparent?: boolean; /** layer ids not drawn */ skip?: Set<string>; onion?: boolean }

const pool = new Map<string, CanvasRenderingContext2D>()
function buffer(name: string, W: number, H: number) {
  let g = pool.get(name)
  if (!g) { g = document.createElement('canvas').getContext('2d')!; pool.set(name, g) }
  if (g.canvas.width !== W || g.canvas.height !== H) { g.canvas.width = W; g.canvas.height = H }
  else { g.setTransform(1, 0, 0, 1, 0, 0); g.clearRect(0, 0, W, H) }
  g.globalAlpha = 1; g.globalCompositeOperation = 'source-over'; g.filter = 'none'
  return g
}

export interface World { x: number; y: number; scaleX: number; scaleY: number; rotation: number; opacity: number; anchorX: number; anchorY: number; /** -1 where the layers it follows mirror it: its own turn and the ways of its effects run the other way */ mx: number; my: number }
/** A layer's transform in frame pixels, following its parent chain. */
export function worldAt(p: Project, c: Clip, frame: number, W: number, H: number, seen = new Set<string>()): World {
  const starts = c.sceneId ? sceneStarts(p)[c.sceneId] ?? 0 : 0
  const local = Math.max(0, Math.min(c.duration - 1, frame - starts - c.start))
  const t = transformAt(c, local)
  const own = { scaleX: t.scale * t.scaleX, scaleY: t.scale * t.scaleY, rotation: t.rotation, opacity: t.opacity, anchorX: t.anchorX, anchorY: t.anchorY, mx: 1, my: 1 }
  const parent = c.parentId && !seen.has(c.id) ? p.clips.find((x) => x.id === c.parentId) : undefined
  if (!parent) return { ...own, x: (t.x / 100) * W, y: (t.y / 100) * H }
  seen.add(c.id)
  const up = worldAt(p, parent, frame, W, H, seen)
  const dx = ((t.x - 50) / 100) * W * up.scaleX, dy = ((t.y - 50) / 100) * H * up.scaleY, a = (up.rotation * Math.PI) / 180, mx = up.scaleX < 0 ? -1 : 1, my = up.scaleY < 0 ? -1 : 1
  return { ...own, mx, my, x: up.x + dx * Math.cos(a) - dy * Math.sin(a), y: up.y + dx * Math.sin(a) + dy * Math.cos(a), scaleX: own.scaleX * up.scaleX, scaleY: own.scaleY * up.scaleY, rotation: own.rotation * mx * my + up.rotation, opacity: own.opacity * up.opacity }
}
export function cameraAt(scene: Scene, local: number) {
  const k = scene.camera?.keyframes ?? [], at = (prop: string, d: number) => valueAt(keysOf({ keyframes: k }, prop), local, d)
  return { x: at('camX', 0), y: at('camY', 0), zoom: at('zoom', 1), roll: at('roll', 0) }
}
export const depthOf = (c: Clip) => c.depth ?? (HUD.includes(c.track) || !c.sceneId ? 0 : 1)
function applyCamera(g: CanvasRenderingContext2D, cam: ReturnType<typeof cameraAt>, depth: number, W: number, H: number) {
  if (!depth || (!cam.x && !cam.y && cam.zoom === 1 && !cam.roll)) return
  const z = Math.max(0.05, 1 + (cam.zoom - 1) * depth)
  g.translate(W / 2, H / 2); g.scale(z, z); g.rotate((-cam.roll * depth * Math.PI) / 180); g.translate(-W / 2 - (cam.x / 100) * W * depth, -H / 2 - (cam.y / 100) * H * depth)
}

const TELUGU = "'Noto Sans Telugu Variable', sans-serif", FAMILY: Record<Font, string> = {
  Geist: `'Geist Variable', ${TELUGU}`, 'Geist Mono': "'Geist Mono Variable', monospace", Georgia: 'Georgia, serif',
  Montserrat: `'Montserrat Variable', ${TELUGU}`, Anton: `'Anton', 'Ramabhadra', ${TELUGU}`, 'Baloo Tammudu 2': `'Baloo Tammudu 2 Variable', ${TELUGU}`, Ramabhadra: `'Ramabhadra', ${TELUGU}`,
}
const family = (f?: Font) => FAMILY[f ?? 'Geist'] ?? FAMILY.Geist
const weightOf = (s?: { font: Font; weight: number }) => (s && ONE_WEIGHT.includes(s.font) ? 400 : s?.weight ?? 700)
export const fontSpecs = (p: Project) => [...new Set(expand(p).clips.filter((c) => c.text !== undefined && c.style).map((c) => `${weightOf(c.style)} 40px ${family(c.style!.font)}`))]
const segmenter = typeof Intl !== 'undefined' && 'Segmenter' in Intl ? new Intl.Segmenter(undefined, { granularity: 'grapheme' }) : null
/** Telugu and other complex scripts must be split by grapheme, not code point. */
export const graphemes = (w: string) => (segmenter ? [...segmenter.segment(w)].map((s) => s.segment) : [...w])

interface TextLayout { lines: string[]; size: number; lh: number; w: number; h: number; font: string }
function layoutText(g: CanvasRenderingContext2D, c: Clip, look: Look, text: string, W: number): TextLayout {
  const size = ((c.style?.size ?? 7) / 100) * W, font = `${weightOf(c.style)} ${size}px ${family(c.style?.font)}`
  g.font = font; g.letterSpacing = `${(look.textStyle.tracking ?? 0) * size}px`
  const paras = text.split('\n'), lines: string[] = []
  const max = c.track === 'logo' ? Math.max(1, ...paras.map((l) => g.measureText(l).width)) : W * 0.86
  for (const para of paras) {
    let line = ''
    for (const word of para.split(' ')) { const next = line ? `${line} ${word}` : word; if (g.measureText(next).width > max + 0.5 && line) { lines.push(line); line = word } else line = next }
    lines.push(line)
  }
  const lh = size * 1.18
  return { lines, size, lh, w: max, h: lines.length * lh, font }
}
/** An outline follows what can be seen, so soft shadows are drawn after it. */
const outlined = (look: Look) => look.passes.some((x) => x.type === 'outline')
function drawText(g: CanvasRenderingContext2D, c: Clip, look: Look, t: TextLayout, W: number) {
  const st = c.style!, style = look.textStyle
  g.font = t.font; g.letterSpacing = `${(style.tracking ?? 0) * t.size}px`; g.textBaseline = 'middle'; g.textAlign = 'left'
  let paint: string | CanvasGradient = st.color
  if (style.gradient) {
    const a = ((style.gradient.angle - 90) * Math.PI) / 180, dx = (Math.cos(a) * t.w) / 2, dy = (Math.sin(a) * t.h) / 2
    const gr = g.createLinearGradient(-dx, -dy, dx, dy); gr.addColorStop(0, style.gradient.a); gr.addColorStop(1, style.gradient.b); paint = gr
  }
  const widths = t.lines.map((l) => g.measureText(l).width), total = widths.reduce((a, b) => a + b, 0) || 1
  const left = (w: number) => (st.align === 'left' ? -t.w / 2 : st.align === 'right' ? t.w / 2 - w : -w / 2)
  const y = (i: number) => (i - (t.lines.length - 1) / 2) * t.lh
  const bar = look.highlight ?? look.underline
  if (bar) {
    let done = bar.progress * total
    g.fillStyle = bar.color
    t.lines.forEach((_, i) => { const w = Math.max(0, Math.min(widths[i]!, done)); done -= widths[i]!; const pad = t.size * 0.14; if (w <= 0) return; if (look.highlight) g.fillRect(left(widths[i]!) - pad, y(i) - t.lh / 2, w + pad * 2, t.lh); else g.fillRect(left(widths[i]!), y(i) + t.size * 0.5, w, t.size * 0.12) })
  }
  const word = (s: string, x: number, yy: number) => {
    if (style.stroke) { g.lineWidth = (style.stroke.width / 100) * W * 2; g.lineJoin = 'round'; g.strokeStyle = style.stroke.color; g.strokeText(s, x, yy) }
    if (style.glow) { g.shadowColor = style.glow.color; g.shadowBlur = (style.glow.radius / 100) * W; g.fillText(s, x, yy); g.shadowBlur = ((style.glow.radius * 2) / 100) * W; g.fillText(s, x, yy) }
    else if (!style.gradient && !style.stroke && !outlined(look)) { g.shadowColor = 'rgba(0,0,0,.55)'; g.shadowBlur = W * 0.03; g.shadowOffsetY = W * 0.0025 }
    g.fillText(s, x, yy)
    g.shadowColor = 'transparent'; g.shadowBlur = 0; g.shadowOffsetY = 0
  }
  if (!look.unit || !look.units) { g.fillStyle = paint; t.lines.forEach((l, i) => word(l, left(widths[i]!), y(i))); return }
  const tokens = t.lines.map((l) => l.split(/(\s+)/))
  const n = tokens.flat().filter((x) => x.trim()).reduce((a, x) => a + (look.unit === 'word' ? 1 : graphemes(x).length), 0)
  let index = 0
  tokens.forEach((line, li) => {
    let before = ''
    for (const token of line) {
      if (token.trim()) {
        const parts = look.unit === 'word' ? [token] : graphemes(token)
        let head = ''
        for (const part of parts) {
          const u = look.units!(index++, n), x = left(widths[li]!) + g.measureText(before + head).width, w = g.measureText(part).width, yy = y(li)
          g.save()
          g.globalAlpha *= u.opacity ?? 1
          g.translate(x + w / 2 + (u.x ?? 0) * t.size, yy + (u.y ?? 0) * t.size)
          g.rotate(((u.rotate ?? 0) * Math.PI) / 180); g.scale(u.scale ?? 1, u.scale ?? 1)
          if (u.blur) g.filter = `blur(${(u.blur * W) / 400}px)`
          g.fillStyle = u.color ?? paint
          if (g.globalAlpha > 0.003) word(part, -w / 2, 0)
          if (u.caret) g.fillRect(w / 2 + t.size * 0.03, -t.size * 0.45, t.size * 0.08, t.size * 0.9)
          g.restore()
          head += part
        }
      }
      before += token
    }
  })
}

function clipPathFor(g: CanvasRenderingContext2D, s: ClipShape, w: number, h: number) {
  g.beginPath()
  if (s.kind === 'circle') g.arc(0, 0, Math.max(0, s.r) * Math.hypot(w, h) / Math.SQRT2, 0, Math.PI * 2)
  else if (s.kind === 'polygon') s.points.forEach(([x, y], i) => g[i ? 'lineTo' : 'moveTo']((x - 0.5) * w, (y - 0.5) * h))
  else { const x = -w / 2 + s.l * w, y = -h / 2 + s.t * h, cw = Math.max(0, w * (1 - s.l - s.r)), ch = Math.max(0, h * (1 - s.t - s.b)); if (s.round) g.roundRect(x, y, cw, ch, s.round * Math.min(w, h)); else g.rect(x, y, cw, ch) }
  g.clip()
}
function paintOverlay(g: CanvasRenderingContext2D, o: Overlay, w: number, h: number, W: number) {
  if (o.kind === 'fill') { g.fillStyle = o.color; g.fillRect(-w / 2, -h / 2, w, h) }
  else if (o.kind === 'linear') {
    const a = ((o.angle - 90) * Math.PI) / 180, len = Math.abs(w * Math.cos(a)) + Math.abs(h * Math.sin(a)), dx = (Math.cos(a) * len) / 2, dy = (Math.sin(a) * len) / 2
    const gr = g.createLinearGradient(-dx, -dy, dx, dy); gr.addColorStop(0, o.from); gr.addColorStop(1, o.to); g.fillStyle = gr; g.fillRect(-w / 2, -h / 2, w, h)
  } else if (o.kind === 'radial') {
    g.save(); g.translate((o.x - 0.5) * w, (o.y - 0.5) * h); g.scale(Math.max(1e-3, o.rx * w), Math.max(1e-3, o.ry * h))
    const gr = g.createRadialGradient(0, 0, 0, 0, 0, 1); gr.addColorStop(0, o.color); gr.addColorStop(Math.max(0, Math.min(0.999, o.inner)), o.color); gr.addColorStop(1, o.outer)
    g.fillStyle = gr; g.fillRect(-4 / Math.max(0.05, o.rx), -4 / Math.max(0.05, o.ry), 8 / Math.max(0.05, o.rx), 8 / Math.max(0.05, o.ry)); g.restore()
  } else if (o.kind === 'dots') {
    g.fillStyle = o.color
    for (const [x, y, r] of o.dots) { g.beginPath(); g.arc((x - 0.5) * w, (y - 0.5) * h, (r / 100) * W, 0, Math.PI * 2); g.fill() }
  } else {
    const fx = (o.x - 0.5) * w, fy = (o.y - 0.5) * h, R = o.size * W * 0.45
    g.globalCompositeOperation = 'lighter'
    const glow = (x: number, y: number, r: number, a: number) => { const gr = g.createRadialGradient(x, y, 0, x, y, Math.max(1, r)); gr.addColorStop(0, o.color); gr.addColorStop(1, 'rgba(0,0,0,0)'); g.globalAlpha = a; g.fillStyle = gr; g.beginPath(); g.arc(x, y, Math.max(1, r), 0, Math.PI * 2); g.fill() }
    glow(fx, fy, R, 1); glow(fx, fy, R * 0.25, 1)
    g.save(); g.translate(fx, fy); g.scale(1, 0.035); glow(0, 0, R * 3.2, 0.9); g.restore()
    // ghosts along the line through the centre of the frame
    ;[[0.45, 0.16, 0.35], [-0.35, 0.1, 0.45], [-0.8, 0.24, 0.22], [-1.25, 0.07, 0.4]].forEach(([k, r, a]) => glow(fx * k!, fy * k!, R * r!, a!))
    g.globalAlpha = 1
  }
}

interface Content { w: number; h: number; draw(g: CanvasRenderingContext2D): void }
const lastShape = new Map<string, Sized>()
function placeholder(W: number, H: number, label: string): Content {
  const w = W * 0.6, h = H * 0.1
  return { w, h, draw: (g) => { g.strokeStyle = '#888'; g.setLineDash([W * 0.015, W * 0.01]); g.lineWidth = Math.max(1, W * 0.004); g.strokeRect(-w / 2, -h / 2, w, h); g.setLineDash([]); g.fillStyle = '#ddd'; g.font = `500 ${W * 0.032}px ${family()}`; g.textAlign = 'center'; g.textBaseline = 'middle'; g.fillText(label, 0, 0, w * 0.92) } }
}
/** What a layer draws, centred on (0, 0), and the size of its box. */
export function contentOf(g: CanvasRenderingContext2D, p: Project, c: Clip, local: number, look: Look, res: Resources, W: number, H: number): Content {
  const fps = p.fps
  if (c.comp) return { w: W, h: H, draw: () => {} }
  if (c.particles) { const conf = c.particles; return { w: W, h: H, draw: (x) => { x.save(); x.translate(-W / 2, -H / 2); drawParticles(x, conf, (local + (c.lead ?? 0)) / fps, W, H); x.restore() } } }
  if (c.scene3d) {
    const hit = res.three(p, c, local, W, H)
    if (!hit) return placeholder(W, H, `${c.name}: loading 3D`)
    return { w: W, h: H, draw: (x) => { x.drawImage(hit.canvas, -W / 2, -H / 2, W, H); drawMarkers(x, hit.markers, W, H) } }
  }
  if (c.shape) {
    const s = c.shape, drawn = shapeSvg(s, s.draw ? Math.min(1, (local + (c.lead ?? 0)) / (s.draw * fps)) : 1)
    const w = (drawn.w / 100) * W, h = (drawn.h / 100) * W
    const url = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(drawn.svg.replace('width="100%" height="100%"', `width="${Math.ceil(w)}" height="${Math.max(1, Math.ceil(h))}"`))}`
    const img = res.image(url) ?? lastShape.get(c.id) ?? null
    if (img) lastShape.set(c.id, img)
    return { w, h, draw: (x) => { if (img) x.drawImage(img.src, -w / 2, -h / 2, w, h) } }
  }
  if (c.text !== undefined && c.track !== 'video' && c.style) {
    const t = layoutText(g, c, look, look.text ?? c.text, W)
    return { w: t.w, h: t.h, draw: (x) => drawText(x, c, look, t, W) }
  }
  const a = res.asset(p, c.assetId)
  const isVideo = !!a?.url && (a.kind === 'video' || a.kind === 'stock')
  if (!a?.url) return placeholder(W, H, `${c.name}: ${c.track === 'model3d' ? 'no 3D scene' : 'no media file'}`)
  const full = isVideo || c.fit === 'cover'
  const w = full ? W : W * (c.track === 'video' ? 0.96 : 0.5), h = full ? H : H * (c.track === 'video' ? 0.54 : 0.36)
  const media = isVideo ? res.video(p, c, a, local) : res.image(a.url)
  return { w, h, draw: (x) => {
    if (!media) return
    const cover = (c.fit ?? (isVideo ? 'cover' : 'contain')) === 'cover'
    const k = (cover ? Math.max : Math.min)(w / media.w, h / media.h), dw = media.w * k, dh = media.h * k
    x.save(); x.beginPath()
    if (c.mask === 'circle') x.arc(0, 0, Math.min(w, h) / 2, 0, Math.PI * 2)
    else if (c.mask === 'rounded') x.roundRect(-w / 2, -h / 2, w, h, W * 0.06)
    else { const cr = c.crop ?? { l: 0, t: 0, r: 0, b: 0 }; x.rect(-w / 2 + (cr.l / 100) * w, -h / 2 + (cr.t / 100) * h, w * (1 - (cr.l + cr.r) / 100), h * (1 - (cr.t + cr.b) / 100)) }
    x.clip(); x.drawImage(media.src, -dw / 2, -dh / 2, dw, dh); x.restore()
  } }
}
/** Callouts and joint angles projected from a 3D scene. Coordinates are fractions of the frame. */
function drawMarkers(g: CanvasRenderingContext2D, list: Marker3D[], W: number, H: number) {
  g.save(); g.textBaseline = 'middle'; g.font = `600 ${W * 0.03}px ${family()}`
  const placed: { x: number; y: number; w: number }[] = []
  for (const m of [...list].sort((a, b) => a.y - b.y)) {
    const x = (m.x - 0.5) * W, y = (m.y - 0.5) * H, right = m.x < 0.5
    const lx = x + (right ? -1 : 1) * W * 0.13, tw = g.measureText(m.text).width + W * 0.03
    const bx = Math.max(-W / 2 + W * 0.01, Math.min(W / 2 - tw - W * 0.01, right ? lx - tw : lx))
    // labels that would cover each other step downwards
    let ly = y - H * 0.025
    while (placed.some((o) => bx < o.x + o.w && o.x < bx + tw && Math.abs(ly - o.y) < W * 0.054)) ly += W * 0.055
    placed.push({ x: bx, y: ly, w: tw })
    g.strokeStyle = m.kind === 'angle' ? '#7ef0ff' : '#ffffff'; g.fillStyle = g.strokeStyle; g.lineWidth = Math.max(1, W * 0.003)
    g.beginPath(); g.moveTo(x, y); g.lineTo(lx, ly); g.stroke(); g.beginPath(); g.arc(x, y, W * 0.007, 0, Math.PI * 2); g.fill()
    g.fillStyle = 'rgba(8,10,16,.82)'; g.beginPath(); g.roundRect(bx, ly - W * 0.025, tw, W * 0.05, W * 0.012); g.fill()
    g.fillStyle = '#fff'; g.textAlign = 'left'; g.fillText(m.text, bx + W * 0.015, ly)
  }
  g.restore()
}

const PRESET = { none: '', mono: 'grayscale(1)', warm: 'sepia(.35)', cool: 'hue-rotate(20deg) saturate(1.1)' }
const inPixels = (list: string[], W: number) => (list.length ? list.join(' ').replace(/(-?\d*\.?\d+)px/g, (_, n) => `${((Number(n) * W) / 400).toFixed(2)}px`) : 'none')
export function filterOf(c: Clip, look: Look, W: number) {
  const a = c.adjust, late = outlined(look)
  const list = [PRESET[c.effect ?? 'none'], a && a.brightness !== 1 ? `brightness(${a.brightness})` : '', a && a.contrast !== 1 ? `contrast(${a.contrast})` : '', a && a.saturation !== 1 ? `saturate(${a.saturation})` : '', a?.blur ? `blur(${a.blur}px)` : '', ...look.filters.filter((f) => !late || !f.startsWith('drop-shadow'))].filter(Boolean)
  return inPixels(list, W)
}
/** Shadows and glows of an outlined layer: around the outline, not under it. */
const lateFilterOf = (look: Look, W: number) => inPixels(outlined(look) ? look.filters.filter((f) => f.startsWith('drop-shadow')) : [], W)
const blendOf = (b?: string) => (b && b !== 'normal' ? b : 'source-over') as GlobalCompositeOperation

/** Where a layer's box sits on the frame, for selection handles. Fractions of the frame. */
export function layerBox(p: Project, frame: number, item: Item, res: Resources, W: number, H: number) {
  const { clip: c, local } = item, g = buffer('measure', 2, 2)
  const look = lookAt(c, local, p.fps), t = worldAt(p, c, frame, W, H), size = contentOf(g, p, c, local, look, res, W, H)
  const sx = t.scaleX * look.sx, sy = t.scaleY * look.sy, rot = t.rotation + look.rotate * t.mx * t.my
  const a = (rot * Math.PI) / 180, ox = (0.5 - t.anchorX / 100) * size.w * sx, oy = (0.5 - t.anchorY / 100) * size.h * sy
  let cx = t.x + (look.dx / 100) * t.mx * W + ox * Math.cos(a) - oy * Math.sin(a), cy = t.y + (look.dy / 100) * t.my * H + ox * Math.sin(a) + oy * Math.cos(a)
  let w = size.w * sx, h = size.h * sy
  const scene = p.scenes.find((s) => s.id === c.sceneId), depth = depthOf(c)
  if (scene && depth) {
    const cam = cameraAt(scene, frame - (sceneStarts(p)[scene.id] ?? 0)), z = 1 + (cam.zoom - 1) * depth
    cx = W / 2 + (cx - (cam.x / 100) * W * depth - W / 2) * z; cy = H / 2 + (cy - (cam.y / 100) * H * depth - H / 2) * z; w *= z; h *= z
  }
  return { cx: cx / W, cy: cy / H, w: Math.abs(w) / W, h: Math.abs(h) / H, rot }
}

function drawLayer(into: CanvasRenderingContext2D, p: Project, frame: number, item: Item, scene: Scene, local0: number, res: Resources) {
  const { clip: c, local } = item, W = into.canvas.width, H = into.canvas.height
  const look = lookAt(c, local, p.fps), t = worldAt(p, c, frame, W, H)
  const alpha = t.opacity * fadeAt(c, local) * look.opacity
  if (alpha <= 0.001) return
  const size = contentOf(into, p, c, local, look, res, W, H), cam = cameraAt(scene, local0)
  const place = (g: CanvasRenderingContext2D) => {
    applyCamera(g, cam, depthOf(c), W, H)
    g.translate(t.x + (look.dx / 100) * t.mx * W, t.y + (look.dy / 100) * t.my * H)
    g.rotate(((t.rotation + look.rotate * t.mx * t.my) * Math.PI) / 180); g.scale(t.scaleX * look.sx, t.scaleY * look.sy)
    g.translate((0.5 - t.anchorX / 100) * size.w, (0.5 - t.anchorY / 100) * size.h)
  }
  const filter = filterOf(c, look, W)
  const isolated = look.passes.length || look.overlays.length || look.mask || filter !== 'none'
  if (!isolated) {
    into.save(); into.globalAlpha = alpha; into.globalCompositeOperation = blendOf(c.blend); place(into)
    if (look.clip) clipPathFor(into, look.clip, size.w, size.h)
    size.draw(into); into.restore()
    return
  }
  const g = buffer('layer', W, H)
  g.save(); place(g)
  if (look.clip) clipPathFor(g, look.clip, size.w, size.h)
  size.draw(g); g.restore()
  if (look.mask) {
    g.save(); place(g); g.globalCompositeOperation = 'destination-in'
    const m = look.mask, big = 4 * Math.max(W, H)
    if (m.kind === 'ellipse') { g.scale(Math.max(1, (size.w * m.size) / 2), Math.max(1, (size.h * m.size) / 2)); const gr = g.createRadialGradient(0, 0, 0, 0, 0, 1); gr.addColorStop(Math.max(0, Math.min(0.999, 1 - m.feather)), '#000'); gr.addColorStop(1, 'rgba(0,0,0,0)'); g.fillStyle = gr; g.fillRect(-50, -50, 100, 100) }
    else { const lo = (1 - m.size) / 2, hi = 1 - lo, f = Math.max(0.001, m.feather / 2), gr = g.createLinearGradient(-size.w / 2, 0, size.w / 2, 0), stop = (v: number, col: string) => gr.addColorStop(Math.max(0, Math.min(1, v)), col); stop(lo, 'rgba(0,0,0,0)'); stop(lo + f, '#000'); stop(Math.max(lo + f, hi - f), '#000'); stop(hi, 'rgba(0,0,0,0)'); g.fillStyle = gr; g.fillRect(-big / 2, -big / 2, big, big) }
    g.restore()
  }
  for (const o of look.overlays) {
    const q = buffer('overlay', W, H)
    q.save(); place(q); paintOverlay(q, o, size.w, size.h, W); q.restore()
    if (o.kind !== 'dots' && o.kind !== 'flare') { q.globalCompositeOperation = 'destination-in'; q.drawImage(g.canvas, 0, 0) }
    g.save(); g.globalAlpha = o.opacity ?? 1; g.globalCompositeOperation = blendOf(o.blend); g.drawImage(q.canvas, 0, 0); g.restore()
  }
  if (filter !== 'none') { const q = buffer('filtered', W, H); q.filter = filter; q.drawImage(g.canvas, 0, 0); q.filter = 'none'; g.globalCompositeOperation = 'copy'; g.drawImage(q.canvas, 0, 0); g.globalCompositeOperation = 'source-over' }
  let box: Box | undefined
  if (look.passes.some((x) => x.type === 'mask' || x.type === 'tilt')) { g.save(); place(g); box = { inverse: g.getTransform().inverse(), w: size.w, h: size.h }; g.restore() }
  applyPasses(g, look.passes, W / 400, p.luts, box)
  into.save(); into.globalAlpha = alpha; into.globalCompositeOperation = blendOf(c.blend); into.filter = lateFilterOf(look, W); into.drawImage(g.canvas, 0, 0); into.restore()
}

export function paintBackground(g: CanvasRenderingContext2D, background: string, W: number, H: number) {
  const stops = background.match(/#[0-9a-fA-F]{3,8}/g) ?? []
  if (background.startsWith('linear-gradient') && stops.length > 1) { const gr = g.createLinearGradient(0, 0, 0, H); stops.forEach((c, i) => gr.addColorStop(i / (stops.length - 1), c)); g.fillStyle = gr }
  else if (background.startsWith('radial-gradient') && stops.length > 1) { const gr = g.createRadialGradient(W / 2, H * 0.42, 0, W / 2, H * 0.42, Math.hypot(W, H) * 0.6); stops.forEach((c, i) => gr.addColorStop(i / (stops.length - 1), c)); g.fillStyle = gr }
  else g.fillStyle = stops[0] ?? '#000000'
  g.fillRect(0, 0, W, H)
}

/** One scene's picture at an absolute frame, without its incoming transition. */
function drawScene(into: CanvasRenderingContext2D, p: Project, frame: number, res: Resources, o: RenderOptions, globals: boolean, name: string) {
  const { hit, list } = visibleAt(p, frame)
  if (!hit) return
  const W = into.canvas.width, H = into.canvas.height
  const layers = buffer(name, W, H)
  for (const item of list) {
    const c = item.clip
    if (o.skip?.has(c.id) || (!globals && !c.sceneId)) continue
    if (c.track === 'adjustment') {
      // grades everything drawn beneath it
      const look = lookAt(c, item.local, p.fps), q = buffer('adjust', W, H), much = Math.max(0, Math.min(1, fadeAt(c, item.local) * look.opacity * transformAt(c, item.local).opacity)) // its own strength: a composition around it fades the finished picture
      if (much <= 0.001) continue
      q.filter = filterOf(c, look, W); q.drawImage(layers.canvas, 0, 0); q.filter = 'none'
      for (const v of look.overlays) { q.save(); q.translate(W / 2, H / 2); q.globalAlpha = v.opacity ?? 1; q.globalCompositeOperation = blendOf(v.blend); paintOverlay(q, v, W, H, W); q.restore() }
      applyPasses(q, look.passes.filter((x) => x.type !== 'mask'), W / 400, p.luts)
      const masks = look.passes.filter((x) => x.type === 'mask')
      if (masks.length || much < 1) {
        // inside the mask the graded picture, outside it the one below, and between them, or while it fades, a share of both
        const m = buffer('adjustmask', W, H); m.fillStyle = `rgba(255,255,255,${much})`; m.fillRect(0, 0, W, H)
        if (masks.length) applyPasses(m, masks, W / 400, p.luts, { inverse: new DOMMatrix([1, 0, 0, 1, W / 2, H / 2]).inverse(), w: W, h: H })
        q.globalCompositeOperation = 'destination-in'; q.drawImage(m.canvas, 0, 0)
        const under = buffer('underneath', W, H); under.drawImage(layers.canvas, 0, 0); under.globalCompositeOperation = 'destination-out'; under.drawImage(m.canvas, 0, 0)
        q.globalCompositeOperation = 'lighter'; q.drawImage(under.canvas, 0, 0); q.globalCompositeOperation = 'source-over'
      }
      layers.save(); layers.setTransform(1, 0, 0, 1, 0, 0)
      if (look.clip) { layers.translate(W / 2, H / 2); clipPathFor(layers, look.clip, W, H); layers.translate(-W / 2, -H / 2) }
      layers.clearRect(0, 0, W, H); layers.drawImage(q.canvas, 0, 0); layers.restore()
    } else if (c.track === 'mask' && (c.shape || c.text !== undefined)) {
      // a shape or text mask keeps only what lies inside it
      const m = buffer('maskshape', W, H), look = lookAt(c, item.local, p.fps), t = worldAt(p, c, frame, W, H)
      const solid = c.shape ? { ...c, shape: { ...c.shape, fill: '#ffffff' } } : c
      const size = contentOf(m, p, solid, item.local, look, res, W, H)
      m.save(); m.translate(t.x, t.y); m.rotate((t.rotation * Math.PI) / 180); m.scale(t.scaleX * look.sx, t.scaleY * look.sy)
      if (c.shape && (c.shape.kind === 'circle' || c.shape.kind === 'rect')) { m.fillStyle = '#fff'; m.beginPath(); if (c.shape.kind === 'circle') m.ellipse(0, 0, size.w / 2, size.h / 2, 0, 0, Math.PI * 2); else m.rect(-size.w / 2, -size.h / 2, size.w, size.h); m.fill() } else size.draw(m)
      m.restore()
      layers.save(); layers.globalCompositeOperation = 'destination-in'; layers.drawImage(m.canvas, 0, 0); layers.restore()
    } else drawLayer(layers, p, frame, item, hit.scene, frame - hit.start, res)
  }
  if (!o.transparent) paintBackground(into, hit.scene.background, W, H)
  into.drawImage(layers.canvas, 0, 0)
}

function drawStyled(g: CanvasRenderingContext2D, src: HTMLCanvasElement, s: LayerStyle) {
  const W = g.canvas.width, H = g.canvas.height
  g.save()
  g.globalAlpha = s.opacity ?? 1
  if (s.additive) g.globalCompositeOperation = 'lighter'
  g.translate(W / 2 + (s.x ?? 0) * W, H / 2 + (s.y ?? 0) * H); g.scale(s.scale ?? 1, s.scale ?? 1)
  if (s.clip) clipPathFor(g, s.clip, W, H)
  const f = [s.blur ? `blur(${(s.blur * W) / 400}px)` : '', s.hue ? `hue-rotate(${s.hue}deg)` : '', s.saturate && s.saturate !== 1 ? `saturate(${s.saturate})` : ''].filter(Boolean).join(' ')
  if (f) g.filter = f
  let image: HTMLCanvasElement = src
  if ((s.dir && (s.dir.x > 0.2 || s.dir.y > 0.2)) || (s.radial ?? 0) > 0.002) {
    const q = buffer('smear', W, H); q.drawImage(src, 0, 0)
    if (applyPass(q, s.dir ? { type: 'dirblur', x: s.dir.x, y: s.dir.y } : { type: 'radialblur', amount: s.radial!, x: 0.5, y: 0.5 }, W / 400, undefined)) image = q.canvas
  }
  g.drawImage(image, -W / 2, -H / 2)
  g.restore()
}

export function renderFrame(g: CanvasRenderingContext2D, p: Project, frame: number, res: Resources, o: RenderOptions = {}) {
  const W = g.canvas.width, H = g.canvas.height
  p = expand(p)
  g.setTransform(1, 0, 0, 1, 0, 0); g.globalAlpha = 1; g.globalCompositeOperation = 'source-over'; g.filter = 'none'
  g.clearRect(0, 0, W, H)
  const hit = sceneAt(p, frame)
  if (!hit) return
  const tr = transitionAt(hit.scene.transition, frame - hit.start)
  const index = p.scenes.findIndex((s) => s.id === hit.scene.id)
  if (!tr) drawScene(g, p, frame, res, o, true, 'layers')
  else {
    const incoming = buffer('incoming', W, H)
    drawScene(incoming, p, frame, res, o, true, 'layers-in')
    let outgoing: CanvasRenderingContext2D | null = null
    if (tr.outgoing && index > 0) { outgoing = buffer('outgoing', W, H); drawScene(outgoing, p, hit.start - 1, res, o, false, 'layers-out') }
    const mixed = tr.shader && outgoing ? mixFrames(tr.shader.kind, outgoing.canvas, incoming.canvas, tr.shader.progress, tr.shader.dir) : null
    if (mixed) g.drawImage(mixed, 0, 0)
    else {
      if (!o.transparent) { if (tr.incoming.additive) { g.fillStyle = '#000'; g.fillRect(0, 0, W, H) } else paintBackground(g, hit.scene.background, W, H) }
      if (outgoing) drawStyled(g, outgoing.canvas, tr.outgoing!)
      drawStyled(g, incoming.canvas, tr.shader ? { opacity: tr.shader.progress } : tr.incoming)
    }
    if (tr.overlay) { g.save(); g.globalAlpha = tr.overlay.opacity; g.fillStyle = tr.overlay.color; g.fillRect(tr.overlay.x * W, 0, W, H); g.restore() }
  }
  if (o.onion && index > 0) {
    const ghost = buffer('onion', W, H)
    drawScene(ghost, p, hit.start - 1, res, { ...o, onion: false }, false, 'layers-onion')
    g.save(); g.globalAlpha = 0.35; g.drawImage(ghost.canvas, 0, 0); g.restore()
  }
}
export { noise }
