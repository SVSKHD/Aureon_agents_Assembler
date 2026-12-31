import type { Clip, Easing, Keyframe, Transform, MotionPath } from './types'

export const PROPS = ['x', 'y', 'scale', 'scaleX', 'scaleY', 'rotation', 'anchorX', 'anchorY', 'opacity'] as const
export type TransformProp = (typeof PROPS)[number]
export const PROP_DEFAULT: Record<TransformProp, number> = { x: 50, y: 50, scale: 1, scaleX: 1, scaleY: 1, rotation: 0, anchorX: 50, anchorY: 50, opacity: 1 }

const cubic = (a: number, b: number, t: number) => 3 * a * t * (1 - t) ** 2 + 3 * b * t * t * (1 - t) + t ** 3
function bezierEase([x1, y1, x2, y2]: [number, number, number, number], t: number) {
  if (t <= 0 || t >= 1) return t <= 0 ? 0 : 1
  let lo = 0, hi = 1
  // bisection: monotonic in x for x1, x2 within [0, 1], and identical on every seek
  for (let i = 0; i < 30; i++) { const m = (lo + hi) / 2; if (cubic(x1, x2, m) < t) lo = m; else hi = m }
  return cubic(y1, y2, (lo + hi) / 2)
}
const bounce = (t: number) => {
  const n = 7.5625, d = 2.75
  if (t < 1 / d) return n * t * t
  if (t < 2 / d) return n * (t -= 1.5 / d) * t + 0.75
  if (t < 2.5 / d) return n * (t -= 2.25 / d) * t + 0.9375
  return n * (t -= 2.625 / d) * t + 0.984375
}
export const EASE: Record<Exclude<Easing, 'bezier'>, (t: number) => number> = {
  linear: (t) => t, in: (t) => t * t, out: (t) => 1 - (1 - t) ** 2, inout: (t) => (t < 0.5 ? 2 * t * t : 1 - (-2 * t + 2) ** 2 / 2),
  hold: (t) => (t >= 1 ? 1 : 0), spring: (t) => (t >= 1 ? 1 : 1 - Math.exp(-6 * t) * Math.cos(11 * t)), bounce,
  elastic: (t) => (t <= 0 ? 0 : t >= 1 ? 1 : 2 ** (-10 * t) * Math.sin((t * 10 - 0.75) * ((2 * Math.PI) / 3)) + 1),
  back: (t) => (t <= 0 ? 0 : t >= 1 ? 1 : 1 + 2.70158 * (t - 1) ** 3 + 1.70158 * (t - 1) ** 2),
}
export const ease = (k: Pick<Keyframe, 'easing' | 'bezier'>, t: number) => (k.easing === 'bezier' ? bezierEase(k.bezier ?? [0.25, 0.1, 0.25, 1], t) : EASE[k.easing ?? 'linear'](t))

const rgb = (h: string) => { const m = /^#?([0-9a-f]{6})$/i.exec(h); const n = m ? parseInt(m[1]!, 16) : 0; return [n >> 16, (n >> 8) & 255, n & 255] as const }
function lerp(a: number | string, b: number | string, t: number): number | string {
  if (typeof a === 'number' && typeof b === 'number') return a + (b - a) * t
  const x = rgb(String(a)), y = rgb(String(b))
  return '#' + x.map((v, i) => Math.round(Math.max(0, Math.min(255, v + (y[i]! - v) * t))).toString(16).padStart(2, '0')).join('')
}
/** Value of one property's keys at a frame. A pure function: seeking and playing give the same answer. */
export function keyValue(keys: Keyframe[], frame: number): number | string | undefined {
  let prev: Keyframe | undefined, next: Keyframe | undefined
  for (const k of keys) {
    if (k.frame <= frame && (!prev || k.frame >= prev.frame)) prev = k
    if (k.frame >= frame && (!next || k.frame <= next.frame)) next = k
  }
  if (!prev) return next?.value
  if (!next || next.frame === prev.frame) return prev.value
  return lerp(prev.value, next.value, ease(prev, (frame - prev.frame) / (next.frame - prev.frame)))
}
export function valueAt(keys: Keyframe[], frame: number, fallback: number): number {
  const v = keyValue(keys, frame)
  return typeof v === 'number' ? v : fallback
}
export const keysOf = (c: Pick<Clip, 'keyframes'>, prop: string) => c.keyframes.filter((k) => k.prop === prop)
/**
 * Frame at which the keys are read, given the clip's playback mode. The animated span runs from
 * the first key to the last; looping repeats that span, ping-pong runs it forwards then back.
 */
export function playbackFrame(c: Pick<Clip, 'keyframes' | 'playback' | 'duration'>, local: number) {
  const mode = c.playback?.mode ?? 'once'
  if (mode === 'once') return local
  let a = Infinity, b = -Infinity
  for (const k of c.keyframes) if (k.prop !== 'speed') { a = Math.min(a, k.frame); b = Math.max(b, k.frame) }
  const span = b - a
  if (mode === 'reverse') return span > 0 ? a + b - local : local
  if (!(span > 0) || local < a) return local
  if (mode === 'loop') return a + ((local - a) % span)
  const m = (local - a) % (span * 2)
  return a + (m <= span ? m : span * 2 - m)
}
/** Point and heading on a Catmull-Rom curve through the path points, at progress t in [0, 1]. */
export function pathAt(path: MotionPath, t: number) {
  const P = path.points, n = P.length
  if (n < 2) return { x: P[0]?.x ?? 50, y: P[0]?.y ?? 50, angle: 0 }
  const u = Math.max(0, Math.min(0.999999, t)) * (n - 1), i = Math.floor(u), k = u - i
  const p0 = P[Math.max(0, i - 1)]!, p1 = P[i]!, p2 = P[i + 1]!, p3 = P[Math.min(n - 1, i + 2)]!
  const axis = (q: 'x' | 'y') => 0.5 * (2 * p1[q] + (p2[q] - p0[q]) * k + (2 * p0[q] - 5 * p1[q] + 4 * p2[q] - p3[q]) * k * k + (3 * p1[q] - p0[q] - 3 * p2[q] + p3[q]) * k ** 3)
  const slope = (q: 'x' | 'y') => 0.5 * (p2[q] - p0[q] + 2 * (2 * p0[q] - 5 * p1[q] + 4 * p2[q] - p3[q]) * k + 3 * (3 * p1[q] - p0[q] - 3 * p2[q] + p3[q]) * k * k)
  return { x: axis('x'), y: axis('y'), angle: (Math.atan2(slope('y'), slope('x')) * 180) / Math.PI }
}
export function transformAt(c: Clip, local: number): Transform & Record<TransformProp, number> {
  const t = { ...PROP_DEFAULT } as Record<TransformProp, number>
  // the keys of a part count from its own start, so a part repeats what the whole did
  const at = playbackFrame(c, local)
  for (const prop of PROPS) t[prop] = valueAt(keysOf(c, prop), at, c.transform[prop] ?? PROP_DEFAULT[prop])
  const path = c.motionPath
  if (path && path.points.length > 1) {
    const span = Math.max(1, path.to - path.from), p = pathAt(path, EASE[path.easing === 'bezier' ? 'inout' : path.easing](Math.max(0, Math.min(1, (local + (c.lead ?? 0) - path.from) / span))))
    t.x = p.x; t.y = p.y
    if (path.orient) t.rotation += p.angle
  }
  return t
}
/**
 * Keyframes for the piece [from, to) of a clip, re-based to the piece. Keys just outside the
 * piece are kept, so every frame inside it evaluates exactly as before, whatever the easing.
 */
export function sliceKeyframes(c: Pick<Clip, 'keyframes'>, from: number, to: number): Keyframe[] {
  const out: Keyframe[] = []
  for (const prop of new Set(c.keyframes.map((k) => k.prop))) {
    const keys = keysOf(c, prop).sort((a, b) => a.frame - b.frame)
    let lo = 0, hi = keys.length - 1
    while (lo < keys.length - 1 && keys[lo + 1]!.frame <= from) lo++
    while (hi > 0 && keys[hi - 1]!.frame >= (prop === 'speed' ? to : to - 1)) hi-- // a speed counts in the middle of a frame, so the last one still needs the key after it
    out.push(...keys.slice(lo, Math.max(lo, hi) + 1).map((k) => ({ ...k, frame: k.frame - from })))
  }
  return out
}
/** Keys for two adjacent pieces joined, or null when no single set of keys reproduces both. */
export function joinKeyframes(a: { keyframes: Keyframe[]; duration: number; base: (p: string) => number | string }, b: { keyframes: Keyframe[]; duration: number; base: (p: string) => number | string }): Keyframe[] | null {
  const out: Keyframe[] = []
  const same = (x: number | string | undefined, y: number | string | undefined) => (typeof x === 'number' && typeof y === 'number' ? Math.abs(x - y) < 1e-6 : x === y)
  for (const prop of new Set([...a.keyframes, ...b.keyframes].map((k) => k.prop))) {
    const ka = keysOf(a, prop), kb = keysOf(b, prop)
    const want = (f: number) => (f < a.duration ? keyValue(ka, f) ?? a.base(prop) : keyValue(kb, f - a.duration) ?? b.base(prop))
    const exact = (keys: Keyframe[]) => { for (let f = 0; f < a.duration + b.duration; f++) if (!same(keyValue(keys, f), want(f))) return false; return true }
    const shifted = kb.map((k) => ({ ...k, frame: k.frame + a.duration }))
    const union = [...ka, ...shifted.filter((k) => !ka.some((x) => x.frame === k.frame))].sort((x, y) => x.frame - y.frame)
    // second choice: pin the values on both sides of the join
    const inA = ka.filter((k) => k.frame < a.duration - 1), inB = shifted.filter((k) => k.frame > a.duration)
    const pinned: Keyframe[] = [...inA, { prop, frame: a.duration - 1, value: want(a.duration - 1), easing: 'hold' }, { prop, frame: a.duration, value: want(a.duration), easing: kb[0]?.easing ?? 'linear' }, ...inB]
    const pick = exact(union) ? union : exact(pinned) ? pinned : null
    if (!pick) return null
    out.push(...pick)
  }
  return out
}
