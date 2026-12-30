import type { Project, Clip, Keyframe } from './types'
import { ease } from './keyframes'
export const projectFrames = (p: Project) => p.scenes.reduce((n, s) => n + s.duration, 0)
const startsOf = new WeakMap<Project['scenes'], { n: number; out: Readonly<Record<string, number>> }>()
/** Kept with the list of scenes: a stored document is never changed in place, and every clip of a long timeline asks. */
export function sceneStarts(p: Pick<Project, 'scenes'>): Readonly<Record<string, number>> {
  const known = startsOf.get(p.scenes)
  if (known?.n === p.scenes.length) return known.out
  let at = 0
  const out: Record<string, number> = {}
  for (const s of p.scenes) { out[s.id] = at; at += s.duration }
  startsOf.set(p.scenes, { n: p.scenes.length, out })
  return out
}
export const clipStart = (p: Project, c: Clip) => (c.sceneId ? (sceneStarts(p)[c.sceneId] ?? 0) : 0) + c.start
export function sceneAt(p: Project, frame: number) {
  let at = 0
  for (const s of p.scenes) { if (frame < at + s.duration) return { scene: s, start: at }; at += s.duration }
  const last = p.scenes[p.scenes.length - 1]
  return last ? { scene: last, start: at - last.duration } : null
}
export const MIN_SPEED = 0.25, MAX_SPEED = 4
interface Ramp { first: number; sum: Float64Array; before: number; after: number }
const ramps = new WeakMap<Keyframe[], { ramp: Ramp | null }>()
/** The sum of the speed over each timeline frame, taken in its middle. Kept with the list of keys, which is never changed in place. */
function rampOf(c: Pick<Clip, 'keyframes'>): Ramp | null {
  const known = ramps.get(c.keyframes)
  if (known) return known.ramp
  const at = new Map<number, Keyframe>()
  for (const k of c.keyframes) if (k.prop === 'speed' && typeof k.value === 'number') at.set(k.frame, k)
  const keys = [...at.values()].sort((a, b) => a.frame - b.frame), speed = (v: number) => Math.max(MIN_SPEED, Math.min(MAX_SPEED, v))
  let ramp: Ramp | null = null
  if (keys.length) {
    const first = keys[0]!.frame, sum = new Float64Array(keys.at(-1)!.frame - first + 1)
    for (let i = 1; i < keys.length; i++) {
      const a = keys[i - 1]!, b = keys[i]!, from = a.value as number, by = (b.value as number) - from, len = b.frame - a.frame
      for (let f = 0; f < len; f++) { const n = a.frame - first + f; sum[n + 1] = sum[n]! + speed(from + by * ease(a, (f + 0.5) / len)) }
    }
    ramp = { first, sum, before: speed(keys[0]!.value as number), after: speed(keys.at(-1)!.value as number) }
  }
  ramps.set(c.keyframes, { ramp })
  return ramp
}
export const hasRamp = (c: Pick<Clip, 'keyframes'>) => !!rampOf(c)
/** Timeline frames of normal-speed footage used up between the start of the clip and `local`; negative before the start. */
export function played(c: Pick<Clip, 'keyframes' | 'speed'>, local: number): number {
  const r = rampOf(c)
  if (!r) return local * c.speed
  const n = r.sum.length - 1
  const to = (x: number) => { if (x <= 0) return x * r.before; if (x >= n) return r.sum[n]! + (x - n) * r.after; const i = Math.floor(x); return r.sum[i]! + (r.sum[i + 1]! - r.sum[i]!) * (x - i) }
  return to(local - r.first) - to(-r.first)
}
/** How fast the footage runs during one timeline frame. */
export const speedAt = (c: Pick<Clip, 'keyframes' | 'speed'>, local: number) => (rampOf(c) ? played(c, Math.floor(local) + 1) - played(c, Math.floor(local)) : c.speed)
/** The most whole timeline frames whose footage fits in `room` normal-speed frames: after the start, or before it. */
export function framesWithin(c: Pick<Clip, 'keyframes' | 'speed'>, room: number, dir: 1 | -1 = 1): number {
  if (room === Infinity) return Infinity
  if (!rampOf(c)) return Math.max(0, Math.floor(room / c.speed + 1e-6))
  let lo = 0, hi = Math.ceil(Math.max(0, room) / MIN_SPEED) + 1
  while (lo < hi) { const m = Math.ceil((lo + hi) / 2); if (Math.abs(played(c, dir * m)) <= room + 1e-6) lo = m; else hi = m - 1 }
  return lo
}
/** How far the source position moves over `frames` timeline frames from the start of this clip, in source frames. Backwards footage moves down. */
export const sourceSpan = (p: Pick<Project, 'fps'>, c: Clip, frames: number) => ((rampOf(c) ? played(c, frames) : frames * c.speed) * c.sourceFps) / p.fps * (c.reverse ? -1 : 1)
/** Source time in seconds shown at a clip-local timeline frame. */
export function sourceTime(p: Pick<Project, 'fps'>, c: Clip, local: number, sourceDuration?: number) {
  if (c.extend === 'freeze') return c.sourceIn / c.sourceFps
  let t: number
  if (c.reverse) {
    // a frame that covers a stretch of footage shows where that stretch begins, as forwards; the millisecond keeps rounding from showing the one before
    t = c.sourceIn / c.sourceFps - played(c, local + 1) / p.fps + 0.001
    if (t < 0) t = c.extend === 'loop' && sourceDuration ? ((t % sourceDuration) + sourceDuration) % sourceDuration : 0
  } else t = c.sourceIn / c.sourceFps + (rampOf(c) ? played(c, local) / p.fps : (local / p.fps) * c.speed)
  if (sourceDuration && t >= sourceDuration) t = c.extend === 'loop' ? t % sourceDuration : Math.max(0, sourceDuration - 1 / c.sourceFps)
  return t
}
/** Non-drop timecode MM:SS:FF */
export function timecode(frame: number, fps: number) {
  const f = Math.max(0, Math.floor(frame)), s = Math.floor(f / fps)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(Math.floor(s / 60))}:${p(s % 60)}:${p(f % Math.round(fps))}`
}
/** Layers of one track that overlap in time get a line each, so none lies hidden under another. */
export function lanes(p: Project, clips: readonly Clip[]): { of: Record<string, number>; count: number } {
  const ends: number[] = [], of: Record<string, number> = {}
  for (const [c, from] of clips.map((c) => [c, clipStart(p, c)] as const).sort((a, b) => a[1] - b[1])) {
    let i = ends.findIndex((e) => e <= from)
    if (i < 0) i = ends.length
    ends[i] = from + c.duration; of[c.id] = i
  }
  return { of, count: Math.max(1, ends.length) }
}
