/**
 * Pure, non-destructive edit operations.
 * Every function returns a new Project, or throws EditError and changes nothing.
 *
 * Protected content rule: a locked clip (or any clip on a locked track) keeps its own
 * timing and source. Moving a whole scene with its clips is allowed. Any operation that
 * would cut, stretch, shift or remove protected content is rejected as a whole.
 */
import type { Project, Clip, Scene, TrackType, Transform, TextStyle, Asset, Transition, Marker } from './types'
import { AUDIO_TRACKS } from './types'
import { partId, uid } from './ids'
import { sceneStarts, sceneAt, projectFrames, sourceSpan, sourceTime, clipStart, framesWithin, hasRamp, played, speedAt, MIN_SPEED, MAX_SPEED } from './frames'
import { sliceKeyframes, joinKeyframes, transformAt, keyValue, PROP_DEFAULT, type TransformProp } from './keyframes'
import { makeTrack, trackLabel } from './tracks'

export class EditError extends Error {}
const fail = (m: string): never => { throw new EditError(m) }

export const DEFAULT_TRANSFORM: Transform = { x: 50, y: 50, scale: 1, rotation: 0, opacity: 1 }
export const DEFAULT_STYLE: TextStyle = { font: 'Geist', size: 7, color: '#ffffff', weight: 700, align: 'center' }
export { MIN_SPEED, MAX_SPEED }

/** Deleting a parent leaves its children where their own transform puts them. */
export function tidyParents(p: Project): Project {
  const ids = new Set(p.clips.map((c) => c.id))
  return p.clips.every((c) => !c.parentId || ids.has(c.parentId)) ? p : { ...p, clips: p.clips.map((c) => (c.parentId && !ids.has(c.parentId) ? { ...c, parentId: undefined } : c)) }
}
export function makeClip(c: Partial<Clip> & Pick<Clip, 'track' | 'name' | 'duration'>): Clip {
  return { id: uid('clip'), sceneId: null, start: 0, sourceIn: 0, sourceFps: 30, extend: 'none', trackId: c.track, transform: { ...DEFAULT_TRANSFORM }, volume: 1, speed: 1, fadeIn: 0, fadeOut: 0, keyframes: [], locked: false, hidden: false, ...c }
}
/** Source length in source frames, or null when the clip has no time-based source. */
export type SourceInfo = (assetId: string) => (Pick<Asset, 'durationSec' | 'kind'> & { brandId?: string }) | undefined
export type ClipKind = 'audio' | 'shape' | 'text' | 'adjust' | 'media'
export const kindOfClip = (c: Pick<Clip, 'track' | 'shape' | 'text' | 'assetId'>): ClipKind => (AUDIO_TRACKS.includes(c.track) ? 'audio' : c.shape ? 'shape' : c.track === 'adjustment' ? 'adjust' : c.text !== undefined ? 'text' : 'media')
const ACCEPTS: Record<ClipKind, TrackType[]> = { audio: ['voiceover', 'music', 'sfx'], text: ['text', 'subtitle', 'logo', 'overlay'], shape: ['shape', 'mask', 'overlay', 'animation'], adjust: ['adjustment'], media: ['video', 'image', 'overlay', 'animation', 'logo', 'model3d', 'mask'] }
export const trackAccepts = (track: TrackType, c: Pick<Clip, 'track' | 'shape' | 'text' | 'assetId'>) => ACCEPTS[kindOfClip(c)].includes(track)
/** Private assets never cross brands. */
function guardAsset(p: Project, assetId: string | undefined, info?: SourceInfo) {
  const brand = assetId ? info?.(assetId)?.brandId : undefined
  if (brand && brand !== 'shared' && brand !== p.brandId) fail('That asset belongs to another brand.')
}
export const trackOf = (p: Project, c: Clip) => p.tracks.find((t) => t.id === c.trackId)
export const isLocked = (p: Project, c: Clip) => c.locked || !!trackOf(p, c)?.locked
/** Clips whose picture or sound advances with time. Text, logos and stills do not. */
export const isTimed = (c: Clip) => ['video', 'voiceover', 'music', 'sfx', 'animation', 'subtitle'].includes(c.track)
const guard = (p: Project, c: Clip, what: string) => { if (isLocked(p, c)) fail(`${what} is blocked: “${c.name}” is locked. Unlock the ${trackLabel(c.track)} track or clip first.`) }
const need = (p: Project, id: string) => p.clips.find((x) => x.id === id) ?? fail('That clip no longer exists.')
const sceneOf = (p: Project, id: string) => p.scenes.find((s) => s.id === id) ?? fail('That scene no longer exists.')
const int = (n: number, what: string) => (Number.isFinite(n) ? Math.round(n) : fail(`${what} must be a number.`))

/** Longest a clip may run inside its scene (scene clips) or the project. */
export function maxEnd(p: Project, c: Clip) { return c.sceneId ? sceneOf(p, c.sceneId).duration : projectFrames(p) }
/** Longest duration the source allows, or Infinity for stills, loops and freezes. */
/** Whole frames in a file. Lengths are kept in milliseconds, so the last frame may have been rounded away: Aureon allows for the same. */
export const framesIn = (sec: number, fps: number) => Math.max(0, Math.floor((sec + 0.0005) * fps + 1e-6))
export function maxSourceDuration(p: Project, c: Clip, info?: SourceInfo) {
  const sec = c.assetId ? info?.(c.assetId)?.durationSec : undefined
  if (!sec || c.extend !== 'none') return Infinity
  // backwards, the footage before the position is what there is; the position itself may be the very end of the file
  if (c.reverse) return c.sourceIn / c.sourceFps > sec + 0.002 ? 0 : framesWithin(c, (c.sourceIn / c.sourceFps) * p.fps)
  if (hasRamp(c)) return framesWithin(c, (sec - c.sourceIn / c.sourceFps + 0.0005) * p.fps)
  return framesIn(sec - c.sourceIn / c.sourceFps, p.fps / c.speed)
}
/** Timeline frames a clip can grow at its start before its footage runs out. */
export function roomBefore(p: Project, c: Clip, info?: SourceInfo) {
  if (!isTimed(c) || !c.assetId || c.extend === 'freeze') return Infinity
  if (!c.reverse) return hasRamp(c) ? framesWithin(c, (c.sourceIn / c.sourceFps) * p.fps, -1) : Math.floor(c.sourceIn / c.sourceFps * p.fps / c.speed + 1e-6)
  const sec = info?.(c.assetId)?.durationSec
  return sec ? framesWithin(c, Math.max(0, sec - c.sourceIn / c.sourceFps + 0.0005) * p.fps, -1) : Infinity
}
/** A browser and FFmpeg can measure the same sound a few frames apart. Where the file turns out that much
 * shorter, its last moment is held: nothing on the timeline moves, and the project can be saved. */
export function holdEnds(p: Project, info: SourceInfo, most = 5): Project {
  const fix = (c: Clip) => {
    // backwards, the clip may begin a little past the end of the file: then it begins at the end
    const sec = c.reverse && c.extend === 'none' && c.assetId ? info(c.assetId)?.durationSec : undefined, past = sec ? c.sourceIn / c.sourceFps - sec : 0
    const d = sec && past > 0.002 && past * p.fps <= most + 1e-6 ? { ...c, sourceIn: round6(sec * c.sourceFps) } : c
    // the slower it runs, the more frames the same little stretch of the file fills
    const over = d.duration - maxSourceDuration(p, d, info), slow = Math.min(1, d.speed, ...d.keyframes.flatMap((k) => (k.prop === 'speed' && typeof k.value === 'number' ? [k.value] : [])))
    return over <= 0 ? d : over * slow <= most ? { ...d, extend: 'hold' as const } : c
  }
  const clips = p.clips.map(fix)
  return clips.some((c, i) => c !== p.clips[i]) ? { ...p, clips } : p
}
export function validateClip(p: Project, c: Clip, info?: SourceInfo) {
  if (!Number.isInteger(c.start) || c.start < 0) fail(`“${c.name}” has an invalid start frame.`)
  if (!Number.isInteger(c.duration) || c.duration < 1) fail(`“${c.name}” must last at least one frame.`)
  if (!(c.sourceIn >= 0) || !(c.sourceFps > 0)) fail(`“${c.name}” has an invalid source offset or frame rate.`)
  if (!(c.speed >= MIN_SPEED && c.speed <= MAX_SPEED)) fail(`Speed must be between ${MIN_SPEED}× and ${MAX_SPEED}×.`)
  if (c.keyframes.some((k) => k.prop === 'speed' && !(typeof k.value === 'number' && k.value >= MIN_SPEED && k.value <= MAX_SPEED))) fail(`Every speed key must be between ${MIN_SPEED}× and ${MAX_SPEED}×.`)
  if (c.sceneId && !p.scenes.some((s) => s.id === c.sceneId)) fail(`“${c.name}” refers to a missing scene.`)
  if (c.start + c.duration > maxEnd(p, c)) fail(`“${c.name}” would run past the end of its ${c.sceneId ? 'scene' : 'project'}.`)
  if (c.duration > maxSourceDuration(p, c, info)) fail(`“${c.name}” would run past the end of its source media. Set loop or freeze to extend it.`)
}
const replace = (p: Project, id: string, ...next: Clip[]): Project => ({ ...p, clips: p.clips.flatMap((x) => (x.id === id ? next : [x])) })

export function updateClip(p: Project, id: string, patch: Partial<Clip>, info?: SourceInfo): Project {
  const c = need(p, id); guard(p, c, 'Editing')
  const next = { ...c, ...patch, id: c.id }
  if (patch.trackId) { const t = p.tracks.find((x) => x.id === patch.trackId) ?? fail('No such track.'); if (t.locked) fail('The target track is locked.'); next.track = t.type }
  if (next.trackId !== c.trackId && !trackAccepts(next.track, c)) fail(`A ${kindOfClip(c)} clip cannot go on a ${trackLabel(next.track)} track.`)
  if (patch.assetId && patch.assetId !== c.assetId) guardAsset(p, patch.assetId, info)
  // an edited fade is measured from this clip's own edge again
  if (patch.fadeIn !== undefined) next.lead = 0
  if (patch.fadeOut !== undefined) next.trail = 0
  validateClip(p, next, info)
  return replace(p, id, next)
}
/** Turns footage or sound around: the same stretch of the file, from its end to its beginning. */
export function setReverse(p: Project, id: string, on: boolean, info?: SourceInfo): Project {
  const c = need(p, id)
  if (!!c.reverse === on) return p
  if (!isTimed(c) || !c.assetId) fail(`“${c.name}” has no footage or sound to play backwards.`)
  if (c.extend === 'freeze') fail(`“${c.name}” is a still frame.`)
  const sec = info?.(c.assetId!)?.durationSec, far = Math.max(0, round6(c.sourceIn + sourceSpan(p, c, c.duration)))
  const next: Partial<Clip> = { sourceIn: on && sec ? Math.min(far, round6((sec + 0.0005) * c.sourceFps)) : far, reverse: on || undefined }
  return updateClip(p, id, next, info)
}
export function setClipFlags(p: Project, id: string, flags: { locked?: boolean; hidden?: boolean }): Project {
  return replace(p, id, { ...need(p, id), ...flags })
}
export function addClip(p: Project, c: Clip, info?: SourceInfo): Project {
  // makeClip names no track, only a kind. A project made elsewhere may call that track differently or not have it yet
  if (c.trackId === c.track && !p.tracks.some((x) => x.id === c.trackId)) {
    if (!p.tracks.some((x) => x.type === c.track)) p = addTrack(p, c.track)
    c = { ...c, trackId: p.tracks.findLast((x) => x.type === c.track)!.id }
  }
  const t = p.tracks.find((x) => x.id === c.trackId) ?? fail('No such track.')
  if (t.locked) fail(`The ${t.name} track is locked.`)
  if (p.clips.some((x) => x.id === c.id)) fail('A clip with this ID already exists.')
  if (!trackAccepts(t.type, c)) fail(`A ${kindOfClip(c)} clip cannot go on the ${t.name} track.`)
  guardAsset(p, c.assetId, info)
  validateClip(p, c, info)
  return { ...p, clips: [...p.clips, c] }
}
export function removeClip(p: Project, id: string): Project {
  const c = need(p, id); guard(p, c, 'Delete')
  return { ...p, clips: p.clips.filter((x) => x.id !== id) }
}

const round6 = (n: number) => Math.round(n * 1e6) / 1e6
/** Where a part of a backwards clip begins. Before the beginning of the file a loop goes on from its end, in (0, end]; anything else stays at the beginning. */
function settled(c: Clip, sourceIn: number, info?: SourceInfo): number {
  const at = round6(sourceIn)
  if (!c.reverse || at > 0) return at
  const sec = c.extend === 'loop' && c.assetId ? info?.(c.assetId)?.durationSec : undefined
  if (!sec) return 0
  const end = sec * c.sourceFps
  return round6((((sourceIn % end) + end) % end) || end)
}
/** Anything that changes over the life of a clip, so cutting it must keep track of position. */
const isAnimated = (c: Clip) => c.keyframes.length > 0 || !!c.effects?.length || !!c.fadeIn || !!c.fadeOut || !!c.words?.length
/** The piece [from, to) of a clip, in clip-local frames. Source, keyframes, fades and word timing follow. */
function piece(p: Project, c: Clip, from: number, to: number, info?: SourceInfo, id = c.id): Clip {
  const out: Clip = { ...c, id, start: c.start + from, duration: to - from,
    // fractional source positions are kept, so repeated cuts never drift
    sourceIn: isTimed(c) && c.extend !== 'freeze' ? settled(c, c.sourceIn + sourceSpan(p, c, from), info) : c.sourceIn,
    // repeated movement goes by the whole span of its keys
    keyframes: (c.playback?.mode ?? 'once') === 'once' ? sliceKeyframes(c, from, to) : c.keyframes.map((k) => ({ ...k, frame: k.frame - from })) }
  const lead = (c.lead ?? 0) + from, trail = (c.trail ?? 0) + (c.duration - to)
  if (lead) out.lead = lead; else delete out.lead
  if (trail) out.trail = trail; else delete out.trail
  if (c.words) out.words = c.words.map((w) => ({ ...w, from: w.from - from, to: w.to - from })) // all of them: an effect finds its word by counting, and the text stays whole
  return out
}
/** Split at an absolute timeline frame. */
export function splitClip(p: Project, id: string, frame: number, info?: SourceInfo): Project {
  const c = need(p, id); guard(p, c, 'Split')
  const local = int(frame, 'Frame') - clipStart(p, c)
  if (local <= 0 || local >= c.duration) fail('Move the playhead inside the clip to split it.')
  return replace(p, id, piece(p, c, 0, local, info), piece(p, c, local, c.duration, info, partId(c.id)))
}
export function trimClip(p: Project, id: string, edge: 'start' | 'end', delta: number, info?: SourceInfo): Project {
  const c = need(p, id); guard(p, c, 'Trim')
  const d = int(delta, 'Trim amount')
  if (edge === 'end') {
    const duration = Math.max(1, Math.min(maxEnd(p, c) - c.start, maxSourceDuration(p, c, info), c.duration + d))
    return replace(p, id, { ...c, duration })
  }
  // the head may move left only as far as there is unused source before it
  const back = roomBefore(p, c, info)
  const shift = Math.max(-Math.min(c.start, back), Math.min(c.duration - 1, d))
  // a still frame has one source position: trimming it must not change the picture
  const sourceIn = isTimed(c) && c.extend !== 'freeze' ? Math.max(0, settled(c, c.sourceIn + sourceSpan(p, c, shift), info)) : c.sourceIn
  const next: Clip = { ...c, start: c.start + shift, duration: c.duration - shift, sourceIn, keyframes: c.keyframes.map((k) => ({ ...k, frame: k.frame - shift })) }
  if (c.words) next.words = c.words.map((w) => ({ ...w, from: w.from - shift, to: w.to - shift }))
  return replace(p, id, next)
}
/** How far the source of a clip can move under it, in timeline frames: [back, on]. */
export function slipRoom(p: Project, c: Clip, info?: SourceInfo): [number, number] {
  if (!isTimed(c) || !c.assetId || c.extend === 'freeze') return [0, 0]
  const sec = info?.(c.assetId)?.durationSec
  if (c.reverse || hasRamp(c)) {
    // measured in frames at the speed the clip starts with; what it plays now lies between lo and hi
    const at = (c.sourceIn / c.sourceFps) * p.fps, used = c.extend === 'none' ? played(c, c.duration) : 1, step = speedAt(c, 0)
    const lo = c.reverse ? at - used : at, hi = c.reverse ? at : at + used
    return [-Math.max(0, Math.floor(lo / step + 1e-6)), sec ? Math.max(0, Math.floor(((sec + 0.0005) * p.fps - hi) / step + 1e-6)) : 0]
  }
  const back = Math.floor(c.sourceIn / c.sourceFps * p.fps / c.speed + 1e-6)
  if (!sec) return [-back, 0]
  // a layer that ends with its file keeps a full picture; one that loops or holds may start anywhere in it
  const left = framesIn(sec - c.sourceIn / c.sourceFps, p.fps / c.speed)
  return [-back, Math.max(0, left - (c.extend === 'none' ? c.duration : 1))]
}
/** Slip: another part of the footage in the same place. Nothing moves on the timeline. */
export function slipClip(p: Project, id: string, delta: number, info?: SourceInfo): Project {
  const c = need(p, id); guard(p, c, 'Slip')
  const [back, on] = slipRoom(p, c, info)
  if (!back && !on) fail(`“${c.name}” has no more footage before or after what it shows.`)
  const d = Math.max(back, Math.min(on, int(delta, 'Slip amount')))
  if (!d) return p
  return replace(p, id, { ...c, sourceIn: Math.max(0, round6(c.sourceIn + (d * speedAt(c, 0) * c.sourceFps) / p.fps)) })
}
/** The layer that begins where this one ends (or ends where it begins), on the same track and in the same scene. */
export function neighbour(p: Project, c: Clip, edge: 'start' | 'end'): Clip | undefined {
  return p.clips.find((x) => x.id !== c.id && x.trackId === c.trackId && x.sceneId === c.sceneId && (edge === 'end' ? x.start === c.start + c.duration : x.start + x.duration === c.start))
}
/** Rolling edit: the cut between two layers moves, and everything else stays where it is. */
export function rollEdit(p: Project, id: string, edge: 'start' | 'end', delta: number, info?: SourceInfo): Project {
  const c = need(p, id), other = neighbour(p, c, edge) ?? fail(`No other layer touches this end of “${c.name}”. Drag it without rolling, or move the layers together first.`)
  const [a, b] = edge === 'end' ? [c, other] : [other, c]
  guard(p, a, 'Roll'); guard(p, b, 'Roll')
  const back = roomBefore(p, b, info)
  const d = Math.max(-(a.duration - 1), -back, Math.min(b.duration - 1, Math.max(0, maxSourceDuration(p, a, info) - a.duration), int(delta, 'Roll amount')))
  if (!d) return p
  // the side that gives way first, so that neither ever covers the other
  return d > 0 ? trimClip(trimClip(p, b.id, 'start', d, info), a.id, 'end', d, info) : trimClip(trimClip(p, a.id, 'end', d, info), b.id, 'start', d, info)
}
/** Why two clips cannot be joined without losing something, or null when they can. */
export function mergeBlocker(p: Project, a: Clip, b: Clip, info?: SourceInfo): string | null {
  if (a.trackId !== b.trackId || a.sceneId !== b.sceneId || a.start + a.duration !== b.start) return 'Only adjacent clips on one track in one scene can be merged.'
  if (a.assetId !== b.assetId || a.text !== b.text) return 'The clips come from different sources.'
  const json = (v: unknown) => JSON.stringify(v ?? null)
  const settings: [string, unknown, unknown][] = [['volume', a.volume, b.volume], ['speed', a.speed, b.speed], ['direction', a.reverse ?? false, b.reverse ?? false], ['pitch', a.keepPitch ?? false, b.keepPitch ?? false], ['source frame rate', a.sourceFps, b.sourceFps], ['end-of-source mode', a.extend, b.extend],
    ['audio processing', a.audioFx, b.audioFx], ['position or size', a.transform, b.transform], ['text style', a.style, b.style], ['effects', a.effects?.map((e) => [e.id, e.on, e.params]), b.effects?.map((e) => [e.id, e.on, e.params])],
    ['colour preset', a.effect, b.effect], ['crop, mask or fit', [a.crop, a.mask, a.fit], [b.crop, b.mask, b.fit]], ['adjustments', a.adjust, b.adjust], ['blend mode', a.blend, b.blend], ['shape', a.shape, b.shape], ['visibility', a.hidden, b.hidden]]
  const differ = settings.filter(([, x, y]) => json(x) !== json(y)).map(([n]) => n)
  if (differ.length) return `Merging would lose the separate ${differ.join(', ')} of these clips. Match them first.`
  if (isTimed(a) && a.assetId && a.extend !== 'freeze' && Math.abs(b.sourceIn - settled(a, a.sourceIn + sourceSpan(p, a, a.duration), info)) > 0.5) return 'The source footage does not continue from one clip to the next.'
  if (a.extend === 'freeze' && a.sourceIn !== b.sourceIn) return 'The clips hold different frames.'
  const continues = (b.lead ?? 0) === (a.lead ?? 0) + a.duration && (a.trail ?? 0) === (b.trail ?? 0) + b.duration && a.fadeIn === b.fadeIn && a.fadeOut === b.fadeOut
  if (!continues && (a.fadeOut || b.fadeIn)) return 'A fade at the join would be lost.'
  if (!continues && a.effects?.length) return 'Each clip runs its own effect animation, which merging would change.'
  return null
}
export const canMerge = (p: Project, a: Clip, b: Clip, info?: SourceInfo) => !mergeBlocker(p, a, b, info)
/** The words of two parts of one caption, each with the time at which it is seen. One that was cut out between them has no time left. */
function joinWords(a: Clip, b: Clip): Clip['words'] {
  const count = (a.text ?? '').split(/\s+/).filter(Boolean).length
  if (!a.words || !b.words || a.words.length !== count || b.words.length !== count || a.words.some((w, i) => w.t !== b.words![i]!.t)) return undefined
  const seen = (c: Clip, w: { from: number; to: number }) => w.to > 0 && w.from < c.duration, d = a.duration
  return a.words.map((w, i) => {
    const v = b.words![i]!, x = seen(a, w), y = seen(b, v)
    if (x || y) return { t: w.t, from: x ? w.from : d + Math.max(0, v.from), to: y ? d + v.to : Math.min(d, w.to) }
    // in neither part: cut off before the first, still to come after the second, or cut out between them
    return w.to <= 0 ? w : v.from >= b.duration ? { t: w.t, from: d + v.from, to: d + v.to } : { t: w.t, from: d, to: d }
  })
}
export function mergeClips(p: Project, ids: string[], info?: SourceInfo): Project {
  const list = ids.map((i) => need(p, i)).sort((a, b) => a.start - b.start)
  if (list.length < 2) fail('Select two or more adjacent clips to merge.')
  list.forEach((c) => guard(p, c, 'Merge'))
  let acc = list[0]!
  for (const c of list.slice(1)) {
    const why = mergeBlocker(p, acc, c, info)
    if (why) fail(why)
    const side = (x: Clip) => ({ keyframes: x.keyframes, duration: x.duration, base: (prop: string) => x.transform[prop as TransformProp] ?? (prop === 'volume' ? x.volume : prop === 'speed' ? x.speed : PROP_DEFAULT[prop as TransformProp]) })
    const keys = joinKeyframes(side(acc), side(c)) ?? fail('The two animations cannot be joined into one without changing them.')
    const continues = (c.lead ?? 0) === (acc.lead ?? 0) + acc.duration && acc.fadeIn === c.fadeIn && acc.fadeOut === c.fadeOut
    const all = joinWords(acc, c), words = all ?? (acc.words || c.words ? [...(acc.words ?? []), ...(c.words ?? []).map((w) => ({ ...w, from: w.from + acc.duration, to: w.to + acc.duration }))] : undefined)
    const merged: Clip = { ...acc, duration: acc.duration + c.duration, keyframes: keys!, ...(words ? { words: all ?? words.filter((w, i) => words.findIndex((v) => v.t === w.t && v.from === w.from) === i) } : {}) }
    if (hasRamp(merged) && Math.abs(sourceSpan(p, merged, merged.duration) - sourceSpan(p, acc, acc.duration) - sourceSpan(p, c, c.duration)) > 0.5) fail('The two speed ramps cannot be joined without moving the footage.')
    if (!continues) merged.fadeOut = c.fadeOut
    if (c.trail) merged.trail = c.trail; else delete merged.trail
    acc = merged
  }
  const drop = new Set(ids)
  return { ...p, clips: p.clips.flatMap((x) => (x.id === acc.id ? [acc] : drop.has(x.id) ? [] : [x])) }
}
/** Move to a new absolute start. Scene clips follow into the scene under their new start. */
export function moveClip(p: Project, id: string, absStart: number, trackId?: string): Project {
  const c = need(p, id); guard(p, c, 'Move')
  const target = trackId ? p.tracks.find((t) => t.id === trackId) ?? fail('No such track.') : trackOf(p, c)!
  if (target.locked) fail(`The ${target.name} track is locked.`)
  if (target.id !== c.trackId && !trackAccepts(target.type, c)) fail(`A ${kindOfClip(c)} clip cannot go on the ${target.name} track.`)
  const total = projectFrames(p), at = Math.max(0, Math.min(int(absStart, 'Start'), total - 1))
  const duration = c.duration
  let sceneId = c.sceneId, start: number
  if (c.sceneId) {
    const hit = sceneAt(p, at)!
    sceneId = hit.scene.id
    // moving never cuts footage: a clip that cannot fit is refused, not shortened
    if (duration > hit.scene.duration) fail(`“${c.name}” is ${duration} frames and ${hit.scene.name} only ${hit.scene.duration}. Trim it first.`)
    start = Math.min(at - hit.start, hit.scene.duration - duration)
  } else start = Math.min(at, total - duration)
  return replace(p, id, { ...c, trackId: target.id, track: target.type, sceneId, start, duration })
}
export function duplicateClip(p: Project, id: string): Project {
  const c = need(p, id)
  if (trackOf(p, c)?.locked) fail('The track is locked.')
  const room = maxEnd(p, c) - (c.start + c.duration)
  const copy = { ...c, id: uid('clip'), locked: false, name: `${c.name} copy`, start: room > 0 ? c.start + c.duration : c.start, duration: room > 0 ? Math.min(c.duration, room) : c.duration }
  return { ...p, clips: [...p.clips, copy] }
}
export function replaceSource(p: Project, id: string, assetId: string, info?: SourceInfo, sourceFps = p.fps): Project {
  const c = need(p, id); guard(p, c, 'Replace')
  guardAsset(p, assetId, info)
  const next: Clip = { ...c, assetId, sourceIn: 0, sourceFps, soundFrom: undefined }
  if (c.reverse && c.extend !== 'freeze') {
    // backwards, it begins where the footage it plays ends, or at the end of a shorter file
    const sec = info?.(assetId)?.durationSec, span = -sourceSpan(p, next, c.duration)
    next.sourceIn = round6(sec ? Math.min(span, sec * sourceFps) : span)
  }
  const max = maxSourceDuration(p, next, info)
  // shorter footage holds its last frame instead of silently changing the timeline
  if (c.duration > max) next.extend = 'hold'
  return replace(p, id, next)
}

export function newScene(fps: number, name = 'New scene'): Scene {
  return { id: uid('scene'), name, duration: fps * 3, background: '#101013', transition: { type: 'cut', frames: 0 } }
}
/** Locked global content is tied to absolute time, so scene changes must not slide content under it. */
function guardGlobals(p: Project, from: number, what: string) {
  for (const c of p.clips) if (!c.sceneId && isLocked(p, c) && c.start + c.duration > from) guard(p, c, what)
}
export function insertScene(p: Project, index: number, scene: Scene = newScene(p.fps), info?: SourceInfo): Project {
  const i = Math.max(0, Math.min(index, p.scenes.length))
  const at = p.scenes.slice(0, i).reduce((n, s) => n + s.duration, 0)
  if (at >= projectFrames(p)) { const scenes = [...p.scenes, scene]; return { ...p, scenes } }
  // content after the insertion point ripples, including global audio
  return rippleGap(p, at, scene.duration, false, (q) => { const scenes = [...q.scenes]; scenes.splice(i, 0, scene); return { ...q, scenes } }, info)
}
export function deleteScene(p: Project, sceneId: string, info?: SourceInfo): Project {
  if (p.scenes.length <= 1) fail('A project needs at least one scene.')
  const s = sceneOf(p, sceneId), a = sceneStarts(p)[sceneId]!
  return removeFrameRange(p, a, a + s.duration, info)
}
export function duplicateScene(p: Project, sceneId: string, info?: SourceInfo): Project {
  const i = p.scenes.findIndex((s) => s.id === sceneId)
  if (i < 0) fail('That scene no longer exists.')
  const copy = { ...p.scenes[i]!, id: uid('scene'), name: `${p.scenes[i]!.name} copy` }
  const originals = p.clips.filter((c) => c.sceneId === sceneId), ids = new Map(originals.map((c) => [c.id, uid('clip')]))
  const clips = originals.map((c) => ({ ...c, id: ids.get(c.id)!, sceneId: copy.id, ...(c.parentId ? { parentId: ids.get(c.parentId) ?? c.parentId } : {}) }))
  const q = insertScene(p, i + 1, copy, info)
  return { ...q, clips: [...q.clips, ...clips] }
}
export function moveScene(p: Project, sceneId: string, to: number): Project {
  const from = p.scenes.findIndex((s) => s.id === sceneId)
  if (from < 0) fail('That scene no longer exists.')
  const target = Math.max(0, Math.min(to, p.scenes.length - 1))
  if (target === from) return p
  const total = projectFrames(p)
  for (const c of p.clips) if (!c.sceneId && isLocked(p, c) && !(c.start === 0 && c.duration === total)) guard(p, c, 'Reorder')
  const scenes = [...p.scenes]; const [s] = scenes.splice(from, 1)
  scenes.splice(target, 0, s!)
  return { ...p, scenes }
}
/** Ripple-delete the absolute frame range [from, to). Remaining footage keeps its own source frames. */
export function removeFrameRange(p: Project, from: number, to: number, info?: SourceInfo): Project {
  const total = projectFrames(p)
  const a = Math.max(0, Math.min(int(from, 'From'), int(to, 'To'))), b = Math.min(total, Math.max(Math.round(from), Math.round(to)))
  if (b <= a) fail('Choose a range of at least one frame.')
  if (b - a >= total) fail('That would remove the whole timeline.')
  const len = b - a, starts = sceneStarts(p)
  const scenes = p.scenes.flatMap((s) => {
    const s0 = starts[s.id]!, left = s.duration - Math.max(0, Math.min(b, s0 + s.duration) - Math.max(a, s0))
    if (left <= 0) return []
    // camera keys inside the removed span go; later ones move back with the picture
    const x = Math.max(0, a - s0), y = Math.min(s.duration, b - s0), cut = Math.max(0, y - x)
    const camera = s.camera && cut ? { keyframes: s.camera.keyframes.filter((k) => k.frame < x || k.frame >= y).map((k) => (k.frame >= y ? { ...k, frame: k.frame - cut } : k)) } : s.camera
    return [{ ...s, duration: left, ...(camera ? { camera } : {}) }]
  })
  const next: Project = { ...p, scenes, clips: [] }
  const newStarts = sceneStarts(next), newTotal = projectFrames(next)
  const clips = p.clips.flatMap((c): Clip[] => {
    const s = clipStart(p, c), e = s + c.duration
    if (e <= a) return [c]
    const inScene = c.sceneId !== null
    // a whole scene sliding earlier is not a change to its clips
    const sceneUntouched = inScene && starts[c.sceneId!]! >= b
    if (sceneUntouched) return [c]
    guard(p, c, 'Removing frames')
    const rel = (abs: number) => (inScene ? abs - (newStarts[c.sceneId!] ?? 0) : abs)
    if (s >= b) return [{ ...c, start: rel(s - len) }]
    if (inScene && !Object.hasOwn(newStarts, c.sceneId!)) return []
    const head = Math.max(0, a - s), tail = Math.max(0, e - b)
    if (!head && !tail) return []
    // plain static layers stay one clip; timed or animated ones split so each side keeps its own timing
    if ((!isTimed(c) || c.extend === 'freeze') && !isAnimated(c)) return [{ ...c, start: rel(Math.min(s, a)), duration: head + tail }]
    const out: Clip[] = []
    if (head) out.push({ ...piece(p, c, 0, head, info), start: rel(s) })
    if (tail) out.push({ ...piece(p, c, c.duration - tail, c.duration, info, head ? partId(c.id) : c.id), start: rel(a) })
    return out
  }).map((c) => (c.sceneId ? c : { ...c, duration: Math.min(c.duration, newTotal - c.start) })).filter((c) => c.duration > 0)
  return { ...next, clips }
}
/** Open a gap of n frames at an absolute frame inside `grow`, splitting timed media so source is preserved. */
function rippleGap(p: Project, at: number, n: number, hostGrows: boolean, grow: (q: Project) => Project, info?: SourceInfo): Project {
  const starts = sceneStarts(p), host = sceneAt(p, at)!
  const clips = p.clips.flatMap((c): Clip[] => {
    const s = clipStart(p, c), e = s + c.duration
    const inScene = c.sceneId !== null
    if (inScene && (!hostGrows || c.sceneId !== host.scene.id)) return [c] // other scenes move as a whole
    if (e <= at) return [c]
    guard(p, c, 'Inserting')
    const base = inScene ? starts[c.sceneId!]! : 0
    if (s >= at) return [{ ...c, start: s + n - base }]
    const cut = at - s
    const after = { ...piece(p, c, cut, c.duration, info, partId(c.id)), start: at + n - base }
    if (isTimed(c) && c.extend !== 'freeze') return [piece(p, c, 0, cut, info), after]
    if (!isAnimated(c)) return [{ ...c, duration: c.duration + n }]
    // the layer holds its pose through the inserted frames, then carries on where it was
    const held: Clip = { ...c, id: partId(c.id), name: `${c.name} (held)`, start: s + cut - base, duration: n, transform: transformAt(c, cut), keyframes: [], fadeIn: 0, fadeOut: 0, words: undefined, lead: undefined, trail: undefined }
    return [piece(p, c, 0, cut, info), held, after]
  })
  return grow({ ...p, clips })
}
export type InsertSpec =
  | { mode: 'gap' }
  | { mode: 'footage'; assetId: string; sourceIn?: number; sourceFps?: number }
  | { mode: 'image'; assetId: string }
  | { mode: 'freeze' }
  | { mode: 'scene'; name?: string }
/** Insert n frames at an absolute frame using an explicit mode. */
export function insertFrames(p: Project, at: number, n: number, spec: InsertSpec = { mode: 'gap' }, info?: SourceInfo): Project {
  const total = projectFrames(p), d = int(n, 'Length'), t = Math.max(0, Math.min(int(at, 'Frame'), total))
  if (d < 1) fail('Insert at least one frame.')
  if (spec.mode === 'scene') {
    let acc = 0, index = 0
    for (const s of p.scenes) { if (acc >= t) break; acc += s.duration; index++ }
    return insertScene(p, index, { ...newScene(p.fps, spec.name ?? 'Inserted scene'), duration: d }, info)
  }
  const hit = sceneAt(p, Math.min(t, total - 1))!
  const local = t >= total ? hit.scene.duration : t - hit.start
  const frozen = spec.mode === 'freeze' ? p.clips.find((c) => { const s = clipStart(p, c); return c.track === 'video' && c.assetId && s < t && s + c.duration >= t }) : undefined
  if (spec.mode === 'freeze' && !frozen) fail('Freeze frame needs video footage just before the playhead.')
  const grow = (q: Project): Project => ({ ...q, scenes: q.scenes.map((s) => (s.id === hit.scene.id ? { ...s, duration: s.duration + d } : s)) })
  let q = t >= total ? grow(p) : rippleGap(p, t, d, true, grow, info)
  if (spec.mode === 'gap') return q
  const common = { sceneId: hit.scene.id, start: local, duration: d, fit: 'contain' as const }
  if (spec.mode === 'freeze') {
    const f = frozen!, cut = t - clipStart(p, f)
    q = addClip(q, makeClip({ ...common, track: 'video', trackId: f.trackId, name: 'Freeze frame', assetId: f.assetId, sourceFps: f.sourceFps, sourceIn: f.reverse || hasRamp(f) ? Math.max(0, Math.floor(sourceTime(p, f, cut - 1, info?.(f.assetId!)?.durationSec) * f.sourceFps + 1e-3)) : Math.max(0, Math.round(f.sourceIn + sourceSpan(p, f, cut) - 1)), extend: 'freeze', transform: { ...f.transform }, fit: f.fit }))
  } else if (spec.mode === 'footage') {
    q = addClip(q, makeClip({ ...common, track: 'video', name: 'Inserted footage', assetId: spec.assetId, sourceIn: spec.sourceIn ?? 0, sourceFps: spec.sourceFps ?? p.fps }), info)
  } else q = addClip(q, makeClip({ ...common, track: 'image', name: 'Inserted image', assetId: spec.assetId }))
  return q
}
export function setSceneDuration(p: Project, sceneId: string, frames: number, info?: SourceInfo): Project {
  const d = int(frames, 'Duration'); const old = sceneOf(p, sceneId)
  if (d < 1) fail('A scene must last at least one frame.')
  if (d === old.duration) return p
  const s0 = sceneStarts(p)[sceneId]!
  if (d < old.duration) return removeFrameRange(p, s0 + d, s0 + old.duration, info)
  const extra = d - old.duration, total = projectFrames(p)
  guardGlobals(p, s0 + old.duration, 'Changing the scene length')
  const stretch = (c: Clip) => Math.min(c.duration + extra, maxSourceDuration(p, c, info))
  const clips = p.clips.map((c) => {
    if (c.sceneId === sceneId && c.start + c.duration === old.duration && !['voiceover', 'sfx'].includes(c.track)) { guard(p, c, 'Changing the scene length'); return { ...c, duration: stretch(c) } }
    if (!c.sceneId && c.start === 0 && c.duration === total) return isLocked(p, c) ? c : { ...c, duration: stretch(c) }
    if (!c.sceneId && c.start >= s0 + old.duration) return { ...c, start: c.start + extra }
    return c
  })
  return { ...p, clips, scenes: p.scenes.map((s) => (s.id === sceneId ? { ...s, duration: d } : s)) }
}

export function addTrack(p: Project, type: TrackType): Project {
  const n = p.tracks.filter((t) => t.type === type).length + 1
  return { ...p, tracks: [...p.tracks, makeTrack(type, uid('trk'), `${trackLabel(type)} ${n}`)] }
}
export function renameTrack(p: Project, trackId: string, name: string): Project {
  const n = name.trim()
  if (!n) fail('A track needs a name.')
  return setTrack(p, trackId, { name: n.slice(0, 80) })
}
/** Order decides stacking within a track type and the row order of the timeline. */
export function moveTrack(p: Project, trackId: string, dir: -1 | 1): Project {
  const i = p.tracks.findIndex((t) => t.id === trackId), j = i + dir
  if (i < 0) fail('No such track.')
  if (j < 0 || j >= p.tracks.length) return p
  const tracks = [...p.tracks]; [tracks[i], tracks[j]] = [tracks[j]!, tracks[i]!]
  return { ...p, tracks }
}
export function setTransition(p: Project, sceneId: string, t: Transition): Project {
  const i = p.scenes.findIndex((s) => s.id === sceneId)
  if (i < 0) fail('That scene no longer exists.')
  const scene = p.scenes[i]!, prev = p.scenes[i - 1]
  if (t.type !== 'cut') {
    if (!prev && t.type !== 'fade') fail('The first scene has nothing to transition from. Use a fade or a cut.')
    const max = Math.min(scene.duration, prev?.duration ?? scene.duration)
    if (!Number.isInteger(t.frames) || t.frames < 1 || t.frames > max) fail(`A transition must be between 1 and ${max} frames.`)
  }
  return { ...p, scenes: p.scenes.map((s) => (s.id === sceneId ? { ...s, transition: t.type === 'cut' ? { type: 'cut', frames: 0 } : t } : s)) }
}
/** Ripple delete several clips' spans, latest first, so earlier positions stay valid. */
export function rippleDelete(p: Project, ids: string[], info?: SourceInfo): Project {
  const spans = ids.map((i) => { const c = need(p, i); guard(p, c, 'Ripple delete'); const a = clipStart(p, c); return [a, a + c.duration] as const }).sort((x, y) => x[0] - y[0])
  const merged: [number, number][] = []
  for (const [a, b] of spans) { const last = merged[merged.length - 1]; if (last && a <= last[1]) last[1] = Math.max(last[1], b); else merged.push([a, b]) }
  return merged.reverse().reduce((q, [a, b]) => removeFrameRange(q, a, b, info), p)
}
export function groupClips(p: Project, ids: string[]): Project {
  if (ids.length < 2) fail('Select two or more clips to group.')
  const gid = uid('grp'), set = new Set(ids)
  ids.forEach((i) => guard(p, need(p, i), 'Grouping'))
  return { ...p, clips: p.clips.map((c) => (set.has(c.id) ? { ...c, groupId: gid } : c)) }
}
export function ungroupClips(p: Project, ids: string[]): Project {
  const groups = new Set(ids.map((i) => need(p, i).groupId).filter(Boolean))
  return { ...p, clips: p.clips.map((c) => { if (!c.groupId || !groups.has(c.groupId)) return c; const n = { ...c }; delete n.groupId; return n }) }
}
export const withGroup = (p: Project, ids: string[]) => { const g = new Set(p.clips.filter((c) => ids.includes(c.id)).map((c) => c.groupId).filter(Boolean)); return [...new Set([...ids, ...p.clips.filter((c) => c.groupId && g.has(c.groupId)).map((c) => c.id)])] }
/** Move several clips by the same number of frames; all move or none do. */
export function nudgeClips(p: Project, ids: string[], delta: number): Project {
  const list = ids.map((i) => need(p, i))
  if (!delta) return p
  return list.reduce((q, c) => moveClip(q, c.id, clipStart(q, c) + delta), p)
}
/** Paste clips so the earliest lands on `at`. Each goes into the scene under its new start. */
export function pasteClips(p: Project, clips: Clip[], at: number, info?: SourceInfo): Project {
  if (!clips.length) fail('Copy a clip first.')
  const origin = Math.min(...clips.map((c) => c.start)), total = projectFrames(p)
  return clips.reduce((q, c) => {
    const want = Math.max(0, Math.min(total - 1, at + (c.start - origin)))
    const track = q.tracks.find((t) => t.id === c.trackId) ?? q.tracks.find((t) => t.type === c.track) ?? fail(`This project has no ${trackLabel(c.track)} track.`)
    const hit = c.sceneId ? sceneAt(q, want)! : null
    const start = hit ? want - hit.start : want
    const room = (hit ? hit.scene.duration : total) - start
    if (c.duration > room) fail(`“${c.name}” does not fit at the playhead: it needs ${c.duration} frames and there are ${room}.`)
    const copy: Clip = { ...structuredClone(c), id: uid('clip'), trackId: track.id, track: track.type, sceneId: hit?.scene.id ?? null, start, locked: false }
    delete copy.groupId
    return addClip(q, copy, info)
  }, p)
}
export const ATTRIBUTES = ['transform', 'keyframes', 'effects', 'style', 'volume', 'speed', 'fades', 'color'] as const
export type Attribute = (typeof ATTRIBUTES)[number]
export function pasteAttributes(p: Project, from: Clip, ids: string[], what: Attribute[], info?: SourceInfo): Project {
  return ids.reduce((q, id) => {
    const c = need(q, id), v: Partial<Clip> = {}
    if (what.includes('transform')) v.transform = { ...from.transform }
    if (what.includes('keyframes')) v.keyframes = from.keyframes.map((k) => ({ ...k }))
    if (what.includes('effects')) v.effects = (from.effects ?? []).map((e) => ({ ...e, iid: uid('fx'), params: { ...e.params } }))
    if (what.includes('style') && from.style && c.text !== undefined) v.style = { ...from.style }
    if (what.includes('volume')) v.volume = from.volume
    if (what.includes('speed')) {
      v.speed = from.speed; v.keepPitch = from.keepPitch
      const own = v.keyframes ?? c.keyframes, ramp = from.keyframes.filter((k) => k.prop === 'speed')
      if (ramp.length || own.some((k) => k.prop === 'speed')) v.keyframes = [...own.filter((k) => k.prop !== 'speed'), ...ramp.map((k) => ({ ...k }))]
    }
    if (what.includes('fades')) { v.fadeIn = Math.min(from.fadeIn, c.duration); v.fadeOut = Math.min(from.fadeOut, c.duration) }
    if (what.includes('color')) { v.effect = from.effect ?? 'none'; if (from.adjust) v.adjust = { ...from.adjust } }
    // effect keyframes follow their effects to the new instance ids
    if (v.effects && v.keyframes) v.keyframes = v.keyframes.map((k) => { const m = /^fx:([^:]+):(.+)$/.exec(k.prop); const i = m ? (from.effects ?? []).findIndex((e) => e.iid === m[1]) : -1; return i >= 0 ? { ...k, prop: `fx:${v.effects![i]!.iid}:${m![2]}` } : k })
    return updateClip(q, id, v, info)
  }, p)
}
export function setMarker(p: Project, m: Marker): Project {
  const marker = { ...m, frame: Math.max(0, Math.min(projectFrames(p) - 1, int(m.frame, 'Frame'))) }
  return { ...p, markers: [...(p.markers ?? []).filter((x) => x.id !== m.id), marker].sort((a, b) => a.frame - b.frame) }
}
export const removeMarker = (p: Project, id: string): Project => ({ ...p, markers: (p.markers ?? []).filter((m) => m.id !== id) })
/** Value of an animatable property at a clip-local frame, falling back to the clip's own setting. */
export function propAt(c: Clip, prop: string, local: number): number | string {
  const keys = c.keyframes.filter((k) => k.prop === prop), v = keyValue(keys, local)
  if (v !== undefined) return v
  if (prop === 'volume') return c.volume
  if (prop === 'speed') return c.speed
  const fx = /^fx:([^:]+):(.+)$/.exec(prop)
  if (fx) return (c.effects?.find((e) => e.iid === fx[1])?.params[fx[2]!] as number | string) ?? 0
  return c.transform[prop as TransformProp] ?? PROP_DEFAULT[prop as TransformProp] ?? 0
}
export function removeTrack(p: Project, trackId: string): Project {
  const t = p.tracks.find((x) => x.id === trackId) ?? fail('No such track.')
  if (t.locked) fail('Unlock the track before removing it.')
  if (p.clips.some((c) => c.trackId === trackId)) fail('Move or delete this track’s clips before removing it.')
  return { ...p, tracks: p.tracks.filter((x) => x.id !== trackId) }
}
export function setTrack(p: Project, trackId: string, patch: Partial<{ locked: boolean; hidden: boolean; muted: boolean; solo: boolean; volume: number; name: string; pan: number }>): Project {
  return { ...p, tracks: p.tracks.map((t) => (t.id === trackId ? { ...t, ...patch } : t)) }
}
export function toggleTrack(p: Project, trackId: string, key: 'locked' | 'hidden' | 'muted' | 'solo'): Project {
  return { ...p, tracks: p.tracks.map((t) => (t.id === trackId ? { ...t, [key]: !t[key] } : t)) }
}
/** Gain applied to a clip once track mute, solo and volume are considered. */
export function clipGain(p: Project, c: Clip) {
  const t = trackOf(p, c)
  if (!t || t.muted || c.hidden) return 0
  if (p.tracks.some((x) => x.solo) && !t.solo) return 0
  return c.volume * t.volume
}
export function snapPoints(p: Project, skip: string | null, playhead: number) {
  const out = new Set([0, projectFrames(p), playhead, ...Object.values(sceneStarts(p))])
  for (const c of p.clips) if (c.id !== skip) { const s = clipStart(p, c); out.add(s); out.add(s + c.duration); for (const k of c.keyframes) if (k.frame >= 0 && k.frame < c.duration) out.add(s + k.frame) }
  for (const m of p.markers ?? []) out.add(m.frame)
  return [...out]
}
export function snap(frame: number, points: number[], tolerance: number) {
  let best = frame, dist = tolerance + 1
  for (const x of points) { const d = Math.abs(x - frame); if (d < dist) { best = x; dist = d } }
  return best
}
