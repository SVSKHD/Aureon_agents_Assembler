/**
 * Declarative effects. An effect is data: an id, a version and parameters. What it looks like
 * is computed by a pure function of (parameters, time), so any frame can be drawn directly.
 * No effect carries code of its own into a project file.
 */
import type { ClipKind } from '../ops'
import { FLAT_CURVE, curveTable, writeCurve, type CurveTable } from './curves'

export type ParamValue = number | string | boolean
export interface Param { key: string; label: string; type: 'number' | 'color' | 'select' | 'text' | 'bool'; def: ParamValue; min?: number; max?: number; step?: number; options?: string[]; keyframe?: boolean }
export type FxCategory = 'text' | 'camera' | 'visual' | 'composite' | 'unavailable'
export type Blend = 'normal' | 'screen' | 'overlay' | 'soft-light' | 'multiply' | 'lighter'
/** Painted over the layer. Positions are fractions of the layer box. */
export type Overlay = { blend?: Blend; opacity?: number } & (
  | { kind: 'fill'; color: string }
  | { kind: 'linear'; angle: number; from: string; to: string }
  | { kind: 'radial'; x: number; y: number; rx: number; ry: number; inner: number; color: string; outer: string }
  | { kind: 'dots'; color: string; dots: [number, number, number][] }
  | { kind: 'flare'; x: number; y: number; size: number; color: string })
export type ClipShape =
  | { kind: 'circle'; r: number }
  | { kind: 'polygon'; points: [number, number][] }
  | { kind: 'inset'; t: number; r: number; b: number; l: number; round?: number }
export type Mask = { kind: 'ellipse'; size: number; feather: number } | { kind: 'band'; size: number; feather: number }
/** One outline of a mask. Lengths are shares of the layer: across for x, w, round, feather and grow, down for y and h. */
export interface MaskShape { kind: 'rectangle' | 'ellipse' | 'polygon'; mode: 'add' | 'subtract' | 'intersect'; x: number; y: number; w: number; h: number; rotate: number; round: number; feather: number; grow: number; invert: boolean; points: [number, number][] }
export const MASKS = 8, MASK_POINTS = 16
type Rgb = [number, number, number]
/** Pixel work done by the GPU after the CSS filters. */
export type Pass =
  | { type: 'sharpen'; amount: number }
  | { type: 'split'; dx: number; dy: number; radial: number }
  | { type: 'key'; strength: number }
  | { type: 'dirblur'; x: number; y: number }
  | { type: 'radialblur'; amount: number; x: number; y: number }
  | { type: 'dof'; x: number; y: number; range: number; blur: number }
  | { type: 'distort'; k: number }
  | { type: 'wave'; amount: number; scale: number; phase: number }
  | { type: 'noise'; amount: number; seed: number }
  | { type: 'glitch'; amount: number; seed: number }
  | { type: 'damage'; amount: number; seed: number }
  | { type: 'rays'; x: number; y: number; strength: number; threshold: number }
  | { type: 'bloom'; strength: number; threshold: number; radius: number }
  | { type: 'grade'; lift: number; gamma: number; gain: number }
  | { type: 'grain'; amount: number; seed: number }
  | { type: 'lut'; id: string; mix: number }
  | { type: 'wheels'; lift: Rgb; gamma: Rgb; gain: Rgb; saturation: number }
  | { type: 'curves'; table: CurveTable; mix: number }
  | { type: 'hues'; bands: Rgb[] }
  | { type: 'tilt'; x: number; y: number; depth: number }
  | { type: 'outline'; color: Rgb; width: number; inside: boolean }
  | { type: 'chroma'; key: Rgb; tolerance: number; softness: number; spill: number; edge: number }
  | { type: 'mask'; shapes: MaskShape[] }
export interface Unit { opacity?: number; x?: number; y?: number; scale?: number; blur?: number; rotate?: number; color?: string; caret?: boolean }
export interface TextLook { gradient?: { a: string; b: string; angle: number }; stroke?: { color: string; width: number }; glow?: { color: string; radius: number }; tracking?: number }
export interface Look {
  dx: number; dy: number; sx: number; sy: number; rotate: number; opacity: number
  /** canvas / CSS filter functions; px values are for a 400 px wide frame */
  filters: string[]; overlays: Overlay[]; clip?: ClipShape; mask?: Mask; passes: Pass[]
  text?: string; unit?: 'letter' | 'word'; units?: (i: number, n: number) => Unit
  textStyle: TextLook; highlight?: { progress: number; color: string }; underline?: { progress: number; color: string }
}
export const emptyLook = (): Look => ({ dx: 0, dy: 0, sx: 1, sy: 1, rotate: 0, opacity: 1, filters: [], overlays: [], passes: [], textStyle: {} })
export interface Ctx {
  /** frames since the animation began, and its full length */
  t: number; duration: number; fps: number; seed: string
  /** word timing relative to the same origin, when known */
  words?: { t: string; from: number; to: number }[]
  text?: string
}
export interface EffectDef {
  id: string; version: number; name: string; category: FxCategory; kinds: ClipKind[]; params: Param[]
  /** its look changes with time */
  animated: boolean
  support: 'preview' | 'approximate' | 'unavailable'; note?: string
  /** drawn by the browser's PNG / JPEG export */
  still: boolean
  /** what a renderer needs besides the clip itself */
  deps: string[]
  apply(p: Record<string, ParamValue>, c: Ctx, out: Look): void
}
const clamp = (v: number, a = 0, b = 1) => Math.max(a, Math.min(b, v))
const outC = (t: number) => 1 - (1 - clamp(t)) ** 3
const back = (t: number) => { const x = clamp(t) - 1; return 1 + 2.7 * x ** 3 + 1.7 * x ** 2 }
/** Deterministic noise in [0, 1): the same seed and index always give the same value. */
export function noise(seed: string, i: number) {
  let h = 2166136261
  const s = `${seed}:${i}`
  for (let k = 0; k < s.length; k++) h = Math.imul(h ^ s.charCodeAt(k), 16777619)
  h ^= h >>> 15; h = Math.imul(h, 2246822519); h ^= h >>> 13
  return (h >>> 0) / 4294967296
}
const num = (key: string, label: string, def: number, min: number, max: number, step = 1, keyframe = true): Param => ({ key, label, type: 'number', def, min, max, step, keyframe })
const col = (key: string, label: string, def: string): Param => ({ key, label, type: 'color', def, keyframe: true })
const sel = (key: string, label: string, options: string[], def = options[0]!): Param => ({ key, label, type: 'select', def, options })
const dur = (def = 0.6) => num('seconds', 'Duration (s)', def, 0.1, 10, 0.1, false)
const N = (p: Record<string, ParamValue>, k: string) => Number(p[k])
const S = (p: Record<string, ParamValue>, k: string) => String(p[k])
/** progress through an entrance that lasts `seconds` */
const prog = (p: Record<string, ParamValue>, c: Ctx) => clamp(c.t / Math.max(1, N(p, 'seconds') * c.fps))
const DIRS = ['up', 'down', 'left', 'right']
const offset = (dir: string, d: number) => (dir === 'up' ? { y: d } : dir === 'down' ? { y: -d } : dir === 'left' ? { x: d } : { x: -d })
/** The point of a colour wheel (red to the right, green and blue a third of a turn further) as an offset that keeps the brightness of grey. */
const wheel = (x: number, y: number): Rgb => [x, -x / 2 + y * 0.866, -x / 2 - y * 0.866]
const rgb = (hex: string): Rgb => { const n = parseInt(hex.slice(1), 16); return [(n >> 16) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255] }
/** Warmth and tint as gains of the three channels that leave the brightness of grey as it is. Null when nothing changes. */
export function balance(warm: number, tint: number): Rgb | null {
  if (!warm && !tint) return null
  const g: Rgb = [2 ** (0.45 * warm + 0.15 * tint), 2 ** (-0.3 * tint), 2 ** (-0.45 * warm + 0.15 * tint)], y = 0.2126 * g[0] + 0.7152 * g[1] + 0.0722 * g[2]
  return g.map((v) => v / y) as Rgb
}
export const TONES = [['blacks', 'Blacks'], ['shadows', 'Shadows'], ['highlights', 'Highlights'], ['whites', 'Whites']] as const
/** A smooth hill: 1 at `top`, 0 from `left` down and from `right` up. */
const hill = (x: number, left: number, top: number, right: number) => (x <= left || x >= right ? 0 : 0.5 + 0.5 * Math.cos((Math.PI * (x - top)) / (x < top ? top - left : right - top)))
const TONE_AT = [0, 12, 24, 40, 56, 72, 90, 108, 128, 147, 165, 183, 199, 215, 231, 255]
/** The brightness curve of four bands. Each moves its own tones only, and a darker tone never becomes lighter than a lighter one. */
export function toneCurve(blacks: number, shadows: number, highlights: number, whites: number): string {
  const y = TONE_AT.map((x) => x + 20 * blacks * hill(x, -80, 12, 72) + 36 * shadows * hill(x, 0, 64, 128) + 36 * highlights * hill(255 - x, 0, 64, 127) + 20 * whites * hill(255 - x, -80, 12, 72)), mid = TONE_AT.indexOf(128)
  // from the middle outwards, where nothing moves
  for (let i = mid - 1; i >= 0; i--) y[i] = Math.max(0, Math.min(y[i]!, y[i + 1]! - 1))
  for (let i = mid + 1; i < y.length; i++) y[i] = Math.min(255, Math.max(y[i]!, y[i - 1]! + 1))
  return writeCurve(TONE_AT.map((x, i) => [x, y[i]!]))
}
/** The colours that can be changed by themselves; the drawing knows their places on the circle (gl.ts, `hc`). */
export const HUES = [['red', 'Red', '#ff4040'], ['orange', 'Orange', '#ff9f40'], ['yellow', 'Yellow', '#f0e040'], ['green', 'Green', '#40d050'], ['aqua', 'Aqua', '#40d8d8'], ['blue', 'Blue', '#4070ff'], ['purple', 'Purple', '#9050ff'], ['magenta', 'Magenta', '#ff40c0']] as const
/** Corners of a mask, in per cent of its own box: "x,y x,y". */
export const readPoints = (text: string): [number, number][] => text.trim().split(/\s+/).slice(0, MASK_POINTS).flatMap((s) => { const m = /^(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$/.exec(s); return m ? [[Number(m[1]), Number(m[2])] as [number, number]] : [] })
export const writePoints = (points: [number, number][]) => points.map((p) => p.map((v) => Math.round(v * 10) / 10).join(',')).join(' ')
/** per-unit entrance, staggered so the last unit finishes at `seconds` */
const stagger = (p: Record<string, ParamValue>, c: Ctx, i: number, n: number) => { const total = Math.max(1, N(p, 'seconds') * c.fps), each = total * 0.4, step = n > 1 ? (total - each) / (n - 1) : 0; return clamp((c.t - i * step) / each) }

interface Init { name: string; category: FxCategory; params?: Param[]; animated?: boolean; support?: EffectDef['support']; note?: string; still?: boolean; kinds?: ClipKind[]; deps?: string[] }
const VIS: ClipKind[] = ['media', 'text', 'shape', 'adjust']
const def = (id: string, i: Init, apply: EffectDef['apply']): EffectDef => ({ id, version: 1, params: [], animated: false, support: 'preview', still: false, kinds: VIS, deps: [], ...i, apply })
const text = (id: string, name: string, params: Param[], apply: EffectDef['apply'], extra: Partial<Init> = {}) => def(id, { name, category: 'text', kinds: ['text'], animated: true, params, ...extra }, apply)
const cam = (id: string, name: string, params: Param[], apply: EffectDef['apply'], extra: Partial<Init> = {}) => def(id, { name, category: 'camera', kinds: ['media', 'text', 'shape'], animated: true, params, ...extra }, apply)
const vis = (id: string, name: string, params: Param[], apply: EffectDef['apply'], extra: Partial<Init> = {}) => def(id, { name, category: 'visual', params, still: false, ...extra }, apply)
const filter = (id: string, name: string, p: Param, css: (v: number) => string) => vis(id, name, [p], (v, _, o) => { o.filters.push(css(N(v, p.key))) }, { still: true })
const gone = (id: string, name: string, note: string) => def(id, { name, category: 'unavailable', support: 'unavailable', note, kinds: ['media'] }, () => {})

const PRESETS: Record<string, string> = { 'teal and orange': 'contrast(1.12) saturate(1.25) sepia(.18) hue-rotate(-8deg)', noir: 'grayscale(1) contrast(1.35) brightness(.92)', 'warm film': 'sepia(.28) saturate(1.15) contrast(.96) brightness(1.03)', 'bleach bypass': 'saturate(.55) contrast(1.38)', 'cool steel': 'saturate(.85) hue-rotate(14deg) contrast(1.1)' }

export const EFFECTS: EffectDef[] = [
  text('fade', 'Fade in and out', [num('in', 'In (s)', 0.4, 0, 10, 0.1, false), num('out', 'Out (s)', 0.4, 0, 10, 0.1, false)], (p, c, o) => {
    const i = N(p, 'in') * c.fps, u = N(p, 'out') * c.fps
    o.opacity *= Math.min(i ? clamp(c.t / i) : 1, u ? clamp((c.duration - 1 - c.t) / u) : 1)
  }, { kinds: VIS, still: false }),
  text('typewriter', 'Typewriter', [num('cps', 'Characters per second', 18, 1, 80, 1, false), { key: 'caret', label: 'Show caret', type: 'bool', def: true }], (p, c, o) => {
    const full = o.text ?? c.text ?? '', n = Math.min(full.length, Math.floor((c.t / c.fps) * N(p, 'cps')))
    o.unit = 'letter'; o.units = (i) => ({ opacity: i < n ? 1 : 0, ...(p.caret && i === n - 1 && n < full.length ? { caret: true } : {}) })
  }),
  text('wordReveal', 'Word by word', [dur(1.2)], (p, c, o) => { o.unit = 'word'; o.units = (i, n) => { const k = stagger(p, c, i, n); return { opacity: k, y: (1 - outC(k)) * 0.4 } } }),
  text('letterReveal', 'Letter by letter', [dur(1.2)], (p, c, o) => { o.unit = 'letter'; o.units = (i, n) => ({ opacity: stagger(p, c, i, n) }) }),
  text('stagger', 'Staggered rise', [dur(0.9), sel('direction', 'From', DIRS)], (p, c, o) => { o.unit = 'word'; o.units = (i, n) => { const k = stagger(p, c, i, n); return { opacity: k, ...offset(S(p, 'direction'), (1 - outC(k)) * 0.9) } } }),
  text('pop', 'Pop and bounce', [dur(0.5), num('overshoot', 'Start size', 0.4, 0, 1, 0.05, false)], (p, c, o) => { const k = prog(p, c), s = N(p, 'overshoot') + (1 - N(p, 'overshoot')) * back(k); o.sx *= s; o.sy *= s; o.opacity *= clamp(k * 3) }, { kinds: VIS }),
  text('slide', 'Slide in', [dur(0.5), sel('direction', 'From', DIRS), num('distance', 'Distance (%)', 30, 0, 120, 1, false)], (p, c, o) => { const d = (1 - outC(prog(p, c))) * N(p, 'distance'), v = offset(S(p, 'direction'), d); o.dx += v.x ?? 0; o.dy += v.y ?? 0; o.opacity *= clamp(prog(p, c) * 2) }, { kinds: VIS }),
  text('scaleReveal', 'Scale reveal', [dur(0.6), num('from', 'Start scale', 1.6, 0.1, 4, 0.1, false)], (p, c, o) => { const k = outC(prog(p, c)), s = N(p, 'from') + (1 - N(p, 'from')) * k; o.sx *= s; o.sy *= s; o.opacity *= clamp(k * 1.5) }, { kinds: VIS }),
  text('maskReveal', 'Mask reveal', [dur(0.7), sel('direction', 'Wipe', ['right', 'left', 'down', 'up'])], (p, c, o) => {
    const r = (1 - outC(prog(p, c))) * 100, d = S(p, 'direction')
    o.clip = { kind: 'inset', t: d === 'up' ? r / 100 : 0, r: d === 'right' ? r / 100 : 0, b: d === 'down' ? r / 100 : 0, l: d === 'left' ? r / 100 : 0 }
  }, { kinds: VIS }),
  text('blurReveal', 'Blur reveal', [dur(0.7), num('amount', 'Blur', 14, 0, 60, 1, false)], (p, c, o) => { const k = prog(p, c); o.filters.push(`blur(${((1 - k) * N(p, 'amount')).toFixed(2)}px)`); o.opacity *= clamp(k * 2) }, { kinds: VIS }),
  text('kinetic', 'Kinetic typography', [dur(1), num('spin', 'Tilt (deg)', 14, 0, 90, 1, false)], (p, c, o) => { o.unit = 'word'; o.units = (i, n) => { const k = stagger(p, c, i, n), e = back(k); return { opacity: clamp(k * 2), scale: 0.3 + 0.7 * e, rotate: (i % 2 ? 1 : -1) * N(p, 'spin') * (1 - e), y: (1 - e) * 0.5 } } }),
  text('counter', 'Number counter', [num('from', 'From', 0, -1e6, 1e6, 1, false), num('to', 'To', 100, -1e6, 1e6, 1, false), num('decimals', 'Decimals', 0, 0, 3, 1, false), dur(1.5), { key: 'group', label: 'Lakh separators', type: 'bool', def: false }, { key: 'prefix', label: 'Prefix', type: 'text', def: '' }, { key: 'suffix', label: 'Suffix', type: 'text', def: '' }], (p, c, o) => {
    const n = N(p, 'from') + (N(p, 'to') - N(p, 'from')) * outC(prog(p, c)), d = Math.round(N(p, 'decimals'))
    const v = S(p, 'prefix') + (p.group ? n.toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d }) : n.toFixed(d)) + S(p, 'suffix')
    const src = c.text ?? '{n}'
    o.text = src.includes('{n}') ? src.replaceAll('{n}', v) : v
  }),
  text('highlight', 'Text highlight', [col('color', 'Colour', '#ff7a1a'), dur(0.6)], (p, c, o) => { o.highlight = { progress: outC(prog(p, c)), color: S(p, 'color') } }),
  text('keywords', 'Highlight chosen words', [{ key: 'words', label: 'Words, with commas between', type: 'text', def: '' }, col('color', 'Colour', '#ffd23f'), num('scale', 'Size', 1.08, 1, 1.6, 0.01, false)], (p, c, o) => {
    // 10,000 and 1,00,000 are one number each, 1,2,3 are three, and 2.5 is not 25
    const plain = (s: string) => s.normalize('NFC').toLowerCase().replace(/(?<!\p{N})\.|\.(?!\p{N})|[^\p{L}\p{M}\p{N}.]+/gu, ''), want = S(p, 'words').replace(/(?<!\p{N}|\p{N},)\d{1,3}(?:,\d{2,3})*,\d{3}(?!\d|,\d)/gu, (n) => n.replaceAll(',', '')).split(',').map((x) => x.trim().split(/\s+/).map(plain).filter(Boolean)).filter((x) => x.length)
    if (!want.length) return
    const said = (o.text ?? c.text ?? '').split(/\s+/).filter(Boolean).map((w, at) => ({ w: plain(w), at })).filter((x) => x.w), hot = new Set<number>()
    for (const w of want) for (let i = 0; i + w.length <= said.length; i++) if (w.every((x, k) => said[i + k]!.w === x)) w.forEach((_, k) => hot.add(said[i + k]!.at))
    // an entrance or karaoke before it keeps its part; one that works letter by letter does not know words
    const before = o.unit === 'word' ? o.units : undefined
    if (o.units && !before) return
    o.unit = 'word'; o.units = (i, n) => { const u = before?.(i, n) ?? {}; return hot.has(i) ? { ...u, color: S(p, 'color'), scale: (u.scale ?? 1) * N(p, 'scale') } : u }
  }, { animated: false, still: true, note: 'Put it after an entrance or karaoke in the list.' }),
  text('karaoke', 'Karaoke captions', [col('color', 'Spoken word', '#ffd23f'), num('dim', 'Unspoken opacity', 0.55, 0, 1, 0.05, false)], (p, c, o) => {
    o.unit = 'word'
    // real word timing when the clip has it, otherwise words are spread evenly
    o.units = (i, n) => { const w = c.words?.[i], from = w ? w.from : (i * c.duration) / n, to = w ? w.to : ((i + 1) * c.duration) / n; return c.t >= from && c.t < to ? { color: S(p, 'color'), scale: 1.08 } : { opacity: c.t >= to ? 1 : N(p, 'dim') } }
  }),
  text('underline', 'Animated underline', [col('color', 'Colour', '#ff7a1a'), dur(0.7)], (p, c, o) => { o.underline = { progress: outC(prog(p, c)), color: S(p, 'color') } }),
  text('gradientText', 'Gradient text', [col('a', 'Start', '#ffffff'), col('b', 'End', '#ff7a1a'), num('angle', 'Angle', 90, 0, 360, 1)], (p, _, o) => {
    o.textStyle.gradient = { a: S(p, 'a'), b: S(p, 'b'), angle: N(p, 'angle') }
  }, { animated: false }),
  text('strokeGlow', 'Stroke and glow', [col('stroke', 'Stroke', '#000000'), num('width', 'Stroke width', 2, 0, 10, 0.5), col('glow', 'Glow', '#ff7a1a'), num('radius', 'Glow radius', 12, 0, 60, 1)], (p, _, o) => {
    if (N(p, 'width')) o.textStyle.stroke = { color: S(p, 'stroke'), width: N(p, 'width') / 10 }
    if (N(p, 'radius')) o.textStyle.glow = { color: S(p, 'glow'), radius: N(p, 'radius') / 10 }
  }, { animated: false }),

  cam('pan', 'Pan', [num('x', 'Horizontal travel (%)', 8, -50, 50), num('y', 'Vertical travel (%)', 0, -50, 50)], (p, c, o) => { const k = c.t / Math.max(1, c.duration - 1) - 0.5; o.dx += N(p, 'x') * k; o.dy += N(p, 'y') * k }),
  cam('zoom', 'Zoom', [num('from', 'From', 1, 0.2, 4, 0.01), num('to', 'To', 1.2, 0.2, 4, 0.01)], (p, c, o) => { const s = N(p, 'from') + (N(p, 'to') - N(p, 'from')) * clamp(c.t / Math.max(1, c.duration - 1)); o.sx *= s; o.sy *= s }),
  cam('kenburns', 'Ken Burns', [num('zoom', 'Zoom', 1.18, 1, 3, 0.01), num('x', 'Drift X (%)', 4, -30, 30), num('y', 'Drift Y (%)', -3, -30, 30)], (p, c, o) => { const k = clamp(c.t / Math.max(1, c.duration - 1)), s = 1 + (N(p, 'zoom') - 1) * k; o.sx *= s; o.sy *= s; o.dx += N(p, 'x') * k; o.dy += N(p, 'y') * k }),
  cam('push', 'Push in / pull out', [sel('direction', 'Direction', ['push in', 'pull out']), num('amount', 'Amount', 0.25, 0, 2, 0.01), dur(1)], (p, c, o) => { const k = outC(prog(p, c)), a = N(p, 'amount'), s = S(p, 'direction') === 'push in' ? 1 + a * k : 1 + a * (1 - k); o.sx *= s; o.sy *= s }),
  cam('shake', 'Camera shake', [num('amount', 'Amount (%)', 1.2, 0, 10, 0.1), num('speed', 'Changes per second', 24, 1, 60, 1, false), num('decay', 'Settle after (s, 0 = never)', 0.6, 0, 10, 0.1, false)], (p, c, o) => {
    const step = Math.floor((c.t / c.fps) * N(p, 'speed')), d = N(p, 'decay') ? clamp(1 - c.t / (N(p, 'decay') * c.fps)) : 1, a = N(p, 'amount') * d
    o.dx += (noise(c.seed, step) - 0.5) * 2 * a; o.dy += (noise(c.seed, step + 7919) - 0.5) * 2 * a
  }),
  cam('spin', 'Rotation', [num('degrees', 'Degrees', 360, -1440, 1440), dur(2)], (p, c, o) => { o.rotate += N(p, 'degrees') * outC(prog(p, c)) }),
  cam('parallax', 'Parallax layer', [num('depth', 'Depth (0 far, 1 near)', 0.5, 0, 1, 0.05), num('travel', 'Camera travel (%)', 12, -60, 60)], (p, c, o) => {
    const k = c.t / Math.max(1, c.duration - 1) - 0.5, d = N(p, 'depth'); o.dx += N(p, 'travel') * k * (0.2 + d); const s = 1 + d * 0.06; o.sx *= s; o.sy *= s
  }, { note: 'Apply to separate layers with different depths.' }),
  cam('focusReveal', 'Focus reveal', [num('amount', 'Starting blur', 18, 0, 60), dur(0.8)], (p, c, o) => { const k = outC(prog(p, c)); o.filters.push(`blur(${((1 - k) * N(p, 'amount')).toFixed(2)}px)`); const s = 1.08 - 0.08 * k; o.sx *= s; o.sy *= s }),
  cam('motionBlur', 'Motion blur', [num('amount', 'Strength', 1, 0, 4, 0.1)], () => {}, { support: 'approximate', note: 'Blurs along the layer’s own keyframed movement. Not true shutter sampling.' }),

  filter('brightness', 'Brightness', num('value', 'Brightness', 1.15, 0, 3, 0.01), (v) => `brightness(${v})`),
  filter('contrast', 'Contrast', num('value', 'Contrast', 1.2, 0, 3, 0.01), (v) => `contrast(${v})`),
  filter('saturation', 'Saturation', num('value', 'Saturation', 1.3, 0, 3, 0.01), (v) => `saturate(${v})`),
  filter('exposure', 'Exposure', num('stops', 'Stops', 0.4, -3, 3, 0.05), (v) => `brightness(${(2 ** v).toFixed(3)})`),
  filter('hue', 'Hue', num('degrees', 'Degrees', 30, -180, 180), (v) => `hue-rotate(${v}deg)`),
  filter('grayscale', 'Grayscale', num('value', 'Amount', 1, 0, 1, 0.05), (v) => `grayscale(${v})`),
  filter('blur', 'Blur', num('px', 'Radius', 6, 0, 60), (v) => `blur(${v}px)`),
  vis('temperature', 'Temperature and tint', [num('temperature', 'Cool to warm', 0.4, -1, 1, 0.05), num('tint', 'Green to magenta', 0, -1, 1, 0.05)], (p, _, o) => {
    const t = N(p, 'temperature'), g = N(p, 'tint')
    if (t) o.overlays.push({ kind: 'fill', color: t > 0 ? '#ff8a00' : '#0a7bff', blend: 'soft-light', opacity: Math.abs(t) })
    if (g) o.overlays.push({ kind: 'fill', color: g > 0 ? '#ff00c8' : '#00d26a', blend: 'soft-light', opacity: Math.abs(g) })
  }),
  vis('vignette', 'Vignette', [num('amount', 'Darkness', 0.6, 0, 1, 0.05), num('size', 'Clear centre (%)', 45, 0, 90)], (p, _, o) => { o.overlays.push({ kind: 'radial', x: 0.5, y: 0.5, rx: 0.707, ry: 0.707, inner: N(p, 'size') / 100, color: 'rgba(0,0,0,0)', outer: `rgba(0,0,0,${N(p, 'amount')})` }) }),
  vis('sharpen', 'Sharpen', [num('amount', 'Amount', 0.6, 0, 2, 0.05)], (p, _, o) => { o.passes.push({ type: 'sharpen', amount: N(p, 'amount') }) }),
  vis('glow', 'Glow', [col('color', 'Colour', '#ffffff'), num('radius', 'Radius', 16, 0, 80)], (p, _, o) => { o.filters.push(`drop-shadow(0 0 ${N(p, 'radius')}px ${S(p, 'color')})`) }, { still: true }),
  vis('shadow', 'Drop shadow', [num('x', 'X', 0, -60, 60), num('y', 'Y', 12, -60, 60), num('blur', 'Blur', 24, 0, 100), col('color', 'Colour', '#000000')], (p, _, o) => { o.filters.push(`drop-shadow(${N(p, 'x')}px ${N(p, 'y')}px ${N(p, 'blur')}px ${S(p, 'color')})`) }, { still: true }),
  vis('grain', 'Film grain', [num('amount', 'Amount', 0.25, 0, 1, 0.05)], (p, c, o) => { o.passes.push({ type: 'grain', amount: N(p, 'amount'), seed: Math.floor(noise(c.seed, c.t) * 1000) }) }, { animated: true }),
  vis('gradient', 'Gradient overlay', [col('a', 'From', '#000000'), col('b', 'To', '#ff7a1a'), num('angle', 'Angle', 180, 0, 360), num('opacity', 'Opacity', 0.45, 0, 1, 0.05)], (p, _, o) => { o.overlays.push({ kind: 'linear', angle: N(p, 'angle'), from: S(p, 'a'), to: S(p, 'b'), opacity: N(p, 'opacity') }) }),
  vis('lightLeak', 'Light leak', [col('color', 'Colour', '#ff9a3c'), num('opacity', 'Opacity', 0.6, 0, 1, 0.05), num('speed', 'Cycles', 1, 0.1, 5, 0.1, false)], (p, c, o) => {
    const k = (c.t / Math.max(1, c.duration)) * N(p, 'speed')
    o.overlays.push({ kind: 'radial', x: 0.2 + 0.6 * (0.5 + 0.5 * Math.sin(k * Math.PI * 2)), y: 0.2, rx: 0.6, ry: 0.45, inner: 0, color: S(p, 'color'), outer: 'rgba(0,0,0,0)', blend: 'screen', opacity: N(p, 'opacity') })
  }, { animated: true }),
  vis('rgbSplit', 'RGB split', [num('x', 'Horizontal', 4, -30, 30), num('y', 'Vertical', 0, -30, 30)], (p, _, o) => { o.passes.push({ type: 'split', dx: N(p, 'x'), dy: N(p, 'y'), radial: 0 }) }),
  vis('chromatic', 'Chromatic aberration', [num('amount', 'Amount', 2, 0, 12, 0.5)], (p, _, o) => { o.passes.push({ type: 'split', dx: 0, dy: 0, radial: N(p, 'amount') }) }),
  vis('particles', 'Particles', [num('count', 'Count', 40, 1, 150, 1, false), col('color', 'Colour', '#ffffff'), num('size', 'Size', 0.8, 0.2, 4, 0.1), num('speed', 'Rise (% per second)', 8, -60, 60, 1, false)], (p, c, o) => {
    const n = Math.round(N(p, 'count')), r = N(p, 'size'), sec = c.t / c.fps
    const dots = Array.from({ length: n }, (_, i) => { const x = noise(c.seed, i) * 100, y = (((noise(c.seed, i + 500) * 100 - sec * N(p, 'speed') * (0.5 + noise(c.seed, i + 900))) % 100) + 100) % 100; return [x / 100, y / 100, r * (0.3 + noise(c.seed, i + 77) * 0.7)] as [number, number, number] })
    o.overlays.push({ kind: 'dots', color: S(p, 'color'), dots, opacity: 0.8 })
  }, { animated: true }),
  vis('cinematic', 'Cinematic colour', [sel('preset', 'Look', Object.keys(PRESETS))], (p, _, o) => { o.filters.push(PRESETS[S(p, 'preset')] ?? '') }, { still: true }),

  def('featherMask', { name: 'Feathered mask', category: 'composite', params: [sel('shape', 'Shape', ['ellipse', 'box']), num('size', 'Size (%)', 70, 5, 140), num('feather', 'Feather (%)', 20, 0, 60)] }, (p, _, o) => {
    o.mask = { kind: S(p, 'shape') === 'ellipse' ? 'ellipse' : 'band', size: N(p, 'size') / 100, feather: N(p, 'feather') / 100 }
  }),
  def('animatedMask', { name: 'Animated mask', category: 'composite', animated: true, params: [sel('shape', 'Shape', ['circle', 'diamond', 'bars']), dur(0.8)] }, (p, c, o) => {
    const k = outC(prog(p, c)), s = S(p, 'shape'), r = k * 75
    const q = r / 100
    o.clip = s === 'circle' ? { kind: 'circle', r: q } : s === 'diamond' ? { kind: 'polygon', points: [[0.5, 0.5 - q * 1.4], [0.5 + q * 1.4, 0.5], [0.5, 0.5 + q * 1.4], [0.5 - q * 1.4, 0.5]] } : { kind: 'inset', t: (1 - k) * 0.5, r: 0, b: (1 - k) * 0.5, l: 0 }
  }),
  def('roundedMask', { name: 'Rounded mask', category: 'composite', still: true, params: [num('radius', 'Radius (%)', 8, 0, 50)] }, (p, _, o) => { o.clip = { kind: 'inset', t: 0, r: 0, b: 0, l: 0, round: N(p, 'radius') / 100 } }),
  def('chromaKey', { name: 'Chroma key (green)', category: 'composite', kinds: ['media'], support: 'approximate', note: 'Colour keying with basic spill suppression; no edge refinement.', params: [num('strength', 'Strength', 1, 0, 3, 0.05)] }, (p, _, o) => { o.passes.push({ type: 'key', strength: N(p, 'strength') }) }),

  vis('bloom', 'Bloom', [num('strength', 'Strength', 0.9, 0, 3, 0.05), num('threshold', 'Threshold', 0.6, 0, 1, 0.05), num('radius', 'Radius', 14, 1, 60)], (p, _, o) => { o.passes.push({ type: 'bloom', strength: N(p, 'strength'), threshold: N(p, 'threshold'), radius: N(p, 'radius') }) }),
  vis('lightRays', 'Light rays', [num('x', 'Source X (%)', 50, -20, 120), num('y', 'Source Y (%)', 15, -20, 120), num('strength', 'Strength', 0.8, 0, 3, 0.05), num('threshold', 'Threshold', 0.55, 0, 1, 0.05)], (p, _, o) => { o.passes.push({ type: 'rays', x: N(p, 'x') / 100, y: N(p, 'y') / 100, strength: N(p, 'strength'), threshold: N(p, 'threshold') }) }),
  vis('lensFlare', 'Lens flare', [num('x', 'Source X (%)', 25, -20, 120), num('y', 'Source Y (%)', 20, -20, 120), num('size', 'Size', 0.6, 0.05, 2, 0.05), col('color', 'Colour', '#ffd9a0'), num('travel', 'Travel (%)', 20, -100, 100)], (p, c, o) => { o.overlays.push({ kind: 'flare', x: (N(p, 'x') + N(p, 'travel') * (c.t / Math.max(1, c.duration))) / 100, y: N(p, 'y') / 100, size: N(p, 'size'), color: S(p, 'color'), blend: 'screen' }) }, { animated: true }),
  vis('lensDistortion', 'Lens distortion', [num('amount', 'Barrel (+) or pincushion (-)', 0.18, -0.6, 0.6, 0.01)], (p, _, o) => { o.passes.push({ type: 'distort', k: N(p, 'amount') }) }),
  vis('depthOfField', 'Depth of field', [num('x', 'Focus X (%)', 50, 0, 100), num('y', 'Focus Y (%)', 50, 0, 100), num('range', 'Sharp area (%)', 22, 0, 90), num('blur', 'Blur', 12, 0, 40)], (p, _, o) => { o.passes.push({ type: 'dof', x: N(p, 'x') / 100, y: N(p, 'y') / 100, range: N(p, 'range') / 100, blur: N(p, 'blur') }) }, { support: 'approximate', note: 'Focus falls off with distance from a point. 2D layers carry no depth map.' }),
  vis('radialBlur', 'Zoom blur', [num('amount', 'Amount', 0.12, 0, 0.6, 0.01)], (p, _, o) => { o.passes.push({ type: 'radialblur', amount: N(p, 'amount'), x: 0.5, y: 0.5 }) }),
  vis('directionalBlur', 'Directional blur', [num('x', 'Horizontal', 16, 0, 60), num('y', 'Vertical', 0, 0, 60)], (p, _, o) => { o.passes.push({ type: 'dirblur', x: N(p, 'x'), y: N(p, 'y') }) }),
  vis('displacement', 'Liquid displacement', [num('amount', 'Amount', 8, 0, 40), num('scale', 'Ripple size', 8, 1, 40), num('speed', 'Speed', 1, 0, 6, 0.1, false)], (p, c, o) => { o.passes.push({ type: 'wave', amount: N(p, 'amount'), scale: N(p, 'scale'), phase: (c.t / c.fps) * N(p, 'speed') }) }, { animated: true }),
  vis('noise', 'Digital noise', [num('amount', 'Amount', 0.2, 0, 1, 0.01)], (p, c, o) => { o.passes.push({ type: 'noise', amount: N(p, 'amount'), seed: Math.floor(noise(c.seed, c.t) * 1000) }) }, { animated: true }),
  vis('glitch', 'Glitch', [num('amount', 'Amount', 0.5, 0, 1, 0.05), num('rate', 'Changes per second', 12, 1, 60, 1, false)], (p, c, o) => { const step = Math.floor((c.t / c.fps) * N(p, 'rate')); if (noise(c.seed, step + 31) > 0.35) o.passes.push({ type: 'glitch', amount: N(p, 'amount'), seed: Math.floor(noise(c.seed, step) * 1000) }) }, { animated: true }),
  vis('filmDamage', 'Film damage', [num('amount', 'Amount', 0.5, 0, 1, 0.05)], (p, c, o) => { o.passes.push({ type: 'damage', amount: N(p, 'amount'), seed: Math.floor(noise(c.seed, Math.floor(c.t / 2)) * 1000) }) }, { animated: true }),
  vis('colorGrade', 'Colour grade', [num('lift', 'Shadows', 0, -0.3, 0.3, 0.01), num('gamma', 'Midtones', 1, 0.4, 2.5, 0.01), num('gain', 'Highlights', 1, 0.3, 2, 0.01)], (p, _, o) => { o.passes.push({ type: 'grade', lift: N(p, 'lift'), gamma: N(p, 'gamma'), gain: N(p, 'gain') }) }),
  vis('lut', 'LUT', [{ key: 'lut', label: 'LUT id (import a .cube file)', type: 'text', def: '' }, num('mix', 'Mix', 1, 0, 1, 0.05)], (p, _, o) => { if (S(p, 'lut')) o.passes.push({ type: 'lut', id: S(p, 'lut'), mix: N(p, 'mix') }) }),

  vis('colorWheels', 'Colour wheels', [...(['lift', 'gamma', 'gain'] as const).flatMap((k) => { const name = { lift: 'Shadows', gamma: 'Midtones', gain: 'Highlights' }[k]; return [num(`${k}X`, `${name}: towards red`, 0, -1, 1, 0.01), num(`${k}Y`, `${name}: towards green`, 0, -1, 1, 0.01), num(`${k}M`, `${name}: brightness`, 0, -1, 1, 0.01)] }), num('saturation', 'Saturation', 1, 0, 3, 0.01)], (p, _, o) => {
    if (['liftX', 'liftY', 'liftM', 'gammaX', 'gammaY', 'gammaM', 'gainX', 'gainY', 'gainM'].every((k) => !N(p, k)) && N(p, 'saturation') === 1) return
    const at = (k: string, f: (off: number, all: number) => number) => wheel(N(p, `${k}X`), N(p, `${k}Y`)).map((v) => f(v, N(p, `${k}M`))) as Rgb
    o.passes.push({ type: 'wheels', lift: at('lift', (v, m) => 0.25 * v + 0.4 * m), gamma: at('gamma', (v, m) => 2 ** (0.7 * v + 1.3 * m)), gain: at('gain', (v, m) => Math.max(0, 1 + 0.5 * v + m)), saturation: N(p, 'saturation') })
  }),
  vis('curves', 'Curves', [...([['master', 'All channels'], ['luma', 'Brightness only'], ['red', 'Red'], ['green', 'Green'], ['blue', 'Blue']] as const).map(([key, label]): Param => ({ key, label, type: 'text', def: FLAT_CURVE })), num('mix', 'Strength', 1, 0, 1, 0.01)], (p, _, o) => {
    const table = curveTable(S(p, 'master'), S(p, 'red'), S(p, 'green'), S(p, 'blue'), S(p, 'luma'))
    if (table && N(p, 'mix')) o.passes.push({ type: 'curves', table, mix: N(p, 'mix') })
  }),
  vis('whiteBalance', 'White balance', [num('temperature', 'Cool to warm', 0, -1, 1, 0.01), num('tint', 'Green to magenta', 0, -1, 1, 0.01)], (p, _, o) => {
    const gain = balance(N(p, 'temperature'), N(p, 'tint'))
    if (gain) o.passes.push({ type: 'wheels', lift: [0, 0, 0], gamma: [1, 1, 1], gain, saturation: 1 })
  }),
  vis('tones', 'Blacks, shadows, highlights, whites', TONES.map(([key, label]) => num(key, label, 0, -1, 1, 0.01)), (p, _, o) => {
    const table = curveTable(FLAT_CURVE, FLAT_CURVE, FLAT_CURVE, FLAT_CURVE, toneCurve(N(p, 'blacks'), N(p, 'shadows'), N(p, 'highlights'), N(p, 'whites')))
    if (table) o.passes.push({ type: 'curves', table, mix: 1 })
  }),
  vis('hueBands', 'Single colours', HUES.flatMap(([key, name]) => [num(`${key}H`, `${name}: hue`, 0, -1, 1, 0.01), num(`${key}S`, `${name}: saturation`, 0, -1, 1, 0.01), num(`${key}L`, `${name}: brightness`, 0, -1, 1, 0.01)]), (p, _, o) => {
    const bands = HUES.map(([k]): Rgb => [N(p, `${k}H`), N(p, `${k}S`), N(p, `${k}L`)])
    if (bands.some((b) => b.some((v) => v))) o.passes.push({ type: 'hues', bands })
  }),
  def('tilt', { name: 'Tilt in depth', category: 'composite', note: 'Turns the picture of the layer around its middle. What lies outside the frame is not there to be tilted in, and the handles on the picture stay where the layer is without the tilt.', params: [num('x', 'Top away (+) or near (-)', 0, -80, 80, 0.5), num('y', 'Right side away (+) or near (-)', 25, -80, 80, 0.5), num('depth', 'Perspective', 0.5, 0, 1, 0.01)] }, (p, _, o) => {
    if (N(p, 'x') || N(p, 'y')) o.passes.push({ type: 'tilt', x: (N(p, 'x') * Math.PI) / 180, y: (N(p, 'y') * Math.PI) / 180, depth: N(p, 'depth') })
  }),
  def('outline', { name: 'Outline', category: 'composite', kinds: ['media', 'text', 'shape'], note: 'Follows what can be seen of the layer, also after a key or a mask above it in the list. Shadow and glow go around the outline. A layer that reaches out of the frame ends at the frame.', params: [col('color', 'Colour', '#ffffff'), num('width', 'Width', 4, 0, 20, 0.1), sel('side', 'Where', ['outside', 'inside'])] }, (p, _, o) => {
    if (N(p, 'width') > 0) o.passes.push({ type: 'outline', color: rgb(S(p, 'color')), width: N(p, 'width'), inside: S(p, 'side') === 'inside' })
  }),
  def('keyer', { name: 'Chroma key (any colour)', category: 'composite', kinds: ['media'], params: [col('color', 'Colour to remove', '#10c040'), num('tolerance', 'Tolerance', 0.3, 0, 1, 0.01), num('softness', 'Softness', 0.12, 0, 1, 0.01), num('spill', 'Remove colour spill', 0.7, 0, 1, 0.01), num('edge', 'Edge: shrink (-) or grow (+)', 0, -4, 4, 0.1)] }, (p, _, o) => {
    o.passes.push({ type: 'chroma', key: rgb(S(p, 'color')), tolerance: N(p, 'tolerance'), softness: N(p, 'softness'), spill: N(p, 'spill'), edge: N(p, 'edge') })
  }),
  def('shapeMask', { name: 'Mask with a shape', category: 'composite', note: 'Several masks on one layer work together, in their order.', params: [sel('shape', 'Shape', ['rectangle', 'ellipse', 'polygon']), sel('mode', 'With the masks before it', ['add', 'subtract', 'intersect']), num('x', 'Centre X (%)', 50, -100, 200, 0.1), num('y', 'Centre Y (%)', 50, -100, 200, 0.1), num('w', 'Width (%)', 70, 0, 400, 0.1), num('h', 'Height (%)', 50, 0, 400, 0.1), num('rotate', 'Rotation', 0, -720, 720, 0.5), num('round', 'Round corners (%)', 0, 0, 50, 0.5), num('feather', 'Feather (%)', 4, 0, 100, 0.5), num('grow', 'Shrink (-) or grow (+) (%)', 0, -50, 50, 0.5), { key: 'invert', label: 'Invert: keep what is outside', type: 'bool', def: false }, { key: 'points', label: 'Corners (x,y in % of the box)', type: 'text', def: '50,0 100,38 81,100 19,100 0,38' }] }, (p, _, o) => {
    let m = o.passes.find((x) => x.type === 'mask')
    if (!m) o.passes.push(m = { type: 'mask', shapes: [] })
    if (m.shapes.length >= MASKS) return
    m.shapes.push({ kind: S(p, 'shape') as MaskShape['kind'], mode: S(p, 'mode') as MaskShape['mode'], x: N(p, 'x') / 100, y: N(p, 'y') / 100, w: N(p, 'w') / 100, h: N(p, 'h') / 100, rotate: (N(p, 'rotate') * Math.PI) / 180, round: N(p, 'round') / 100, feather: N(p, 'feather') / 100, grow: N(p, 'grow') / 100, invert: !!p.invert, points: readPoints(S(p, 'points')) })
  }),

  text('tracking', 'Tracking', [num('from', 'From (%)', 40, -10, 100), num('to', 'To (%)', 0, -10, 100), dur(1)], (p, c, o) => { o.textStyle.tracking = (N(p, 'from') + (N(p, 'to') - N(p, 'from')) * outC(prog(p, c))) / 100; o.opacity *= clamp(prog(p, c) * 2) }),
  text('wave', 'Character wave', [num('height', 'Height', 0.18, 0, 1, 0.01), num('speed', 'Cycles per second', 1.5, 0.1, 6, 0.1, false)], (p, c, o) => { o.unit = 'letter'; o.units = (i) => ({ y: Math.sin((c.t / c.fps) * N(p, 'speed') * Math.PI * 2 - i * 0.55) * N(p, 'height') }) }),
  text('charSpin', 'Character flip-in', [dur(1)], (p, c, o) => { o.unit = 'letter'; o.units = (i, n) => { const k = stagger(p, c, i, n); return { opacity: k, rotate: (1 - outC(k)) * -90, scale: 0.4 + 0.6 * back(k) } } }),
  def('logoReveal', { name: 'Logo reveal', category: 'camera', animated: true, params: [dur(0.9), col('color', 'Glint', '#ffffff')] }, (p, c, o) => {
    const k = prog(p, c), s = 0.82 + 0.18 * back(k); o.sx *= s; o.sy *= s
    o.clip = { kind: 'inset', t: 0, b: 0, l: 0, r: 1 - outC(clamp(k * 1.4)) }
    if (k < 1) o.overlays.push({ kind: 'linear', angle: 100, from: 'rgba(255,255,255,0)', to: S(p, 'color'), blend: 'screen', opacity: Math.sin(clamp(k) * Math.PI) * 0.8 })
  }),

  gone('backgroundRemoval', 'Background removal', 'Needs a segmentation model on a server. Not connected.'),
  gone('objectTracking', 'Object tracking', 'Needs video analysis on a server. Not connected.'),
  gone('render3d', 'Path-traced 3D render', 'Needs an offline renderer such as the Blender pipeline. Not connected. Real-time 3D layers are available.'),
  gone('upscale', 'AI upscale', 'Needs a paid or GPU service. Not connected.'),
]

const BY_ID = new Map(EFFECTS.map((e) => [e.id, e]))
export const effectDef = (id: string) => BY_ID.get(id)
export const defaults = (d: EffectDef): Record<string, ParamValue> => Object.fromEntries(d.params.map((p) => [p.key, p.def]))
/** Validate parameters against the effect's schema. Unknown keys and out-of-range values are refused. */
export function checkParams(id: string, v: number, params: Record<string, unknown>): string | null {
  const d = BY_ID.get(id)
  if (!d) return `Unknown effect “${id}”.`
  if (v !== d.version) return `${d.name} version ${v} is not supported (this build has ${d.version}).`
  for (const [k, val] of Object.entries(params)) {
    const p = d.params.find((x) => x.key === k)
    if (!p) return `${d.name} has no parameter “${k}”.`
    const ok = p.type === 'number' ? typeof val === 'number' && Number.isFinite(val) && val >= p.min! && val <= p.max!
      : p.type === 'bool' ? typeof val === 'boolean' : p.type === 'color' ? typeof val === 'string' && /^#[0-9a-f]{6}$/i.test(val)
      : p.type === 'select' ? p.options!.includes(val as string) : typeof val === 'string' && val.length <= 200
    if (!ok) return `${d.name}: “${p.label}” has an invalid value.`
  }
  return null
}
