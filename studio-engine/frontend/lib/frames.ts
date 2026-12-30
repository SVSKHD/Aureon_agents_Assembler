import type { Project, Clip } from './types'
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
/** Source frames consumed by `frames` timeline frames of this clip. */
export const sourceSpan = (p: Project, c: Clip, frames: number) => (frames * c.speed * c.sourceFps) / p.fps
/** Source time in seconds shown at a clip-local timeline frame. */
export function sourceTime(p: Pick<Project, 'fps'>, c: Clip, local: number, sourceDuration?: number) {
  if (c.extend === 'freeze') return c.sourceIn / c.sourceFps
  let t = c.sourceIn / c.sourceFps + (local / p.fps) * c.speed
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
