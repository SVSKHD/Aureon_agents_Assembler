/**
 * Reusable compositions. An instance is an ordinary layer; its children are inlined under it
 * before drawing, mixing or hashing, so the renderer needs no second code path.
 */
import type { Clip, Composition, Project } from './types'
import { EditError, makeClip, addTrack, isLocked } from './ops'
import { partId, uid } from './ids'

const TRANSFORM = new Set<string>(['x', 'y', 'scale', 'scaleX', 'scaleY', 'rotation', 'opacity', 'anchorX', 'anchorY'])
const EMPTY = { kind: 'rect', fill: 'transparent', stroke: 'transparent', strokeWidth: 0, w: 1, h: 1 } as const
const cache = new WeakMap<Project, Project>()
/** Composition layers live on a shape track; older projects may not have one. */
const withShapeTrack = (p: Project) => (p.tracks.some((t) => t.type === 'shape') ? p : addTrack(p, 'shape'))
export function expand(p: Project): Project {
  if (!p.compositions?.length || !p.clips.some((c) => c.comp)) return p
  const hit = cache.get(p)
  if (hit) return hit
  const clips: Clip[] = []
  for (const c of p.clips) {
    clips.push(c)
    const comp = c.comp ? p.compositions.find((x) => x.id === c.comp) : undefined
    if (!comp) continue
    for (const k of comp.clips) {
      const duration = Math.min(k.duration, c.duration - k.start)
      if (duration < 1) continue
      clips.push({ ...k, id: `${c.id}:${k.id}`, sceneId: c.sceneId, start: c.start + k.start, duration, parentId: k.parentId ? `${c.id}:${k.parentId}` : c.id, hidden: k.hidden || c.hidden, volume: k.volume * c.volume })
    }
  }
  const out = { ...p, clips }
  cache.set(p, out)
  return out
}
/** Turn the chosen layers of one scene into a composition and leave one instance in their place. */
export function precompose(p: Project, ids: string[], name: string, existingId?: string): Project {
  const chosen = p.clips.filter((c) => ids.includes(c.id))
  if (!chosen.length) throw new EditError('Select at least one layer to make a composition.')
  const sceneId = chosen[0]!.sceneId
  if (!sceneId || chosen.some((c) => c.sceneId !== sceneId)) throw new EditError('A composition is made from layers of one scene.')
  if (chosen.some((c) => c.comp)) throw new EditError('A composition cannot contain another composition.')
  if (chosen.some((c) => c.locked)) throw new EditError('Unlock the selected layers first.')
  if (chosen.some((c) => c.parentId && !ids.includes(c.parentId)) || p.clips.some((c) => c.parentId && ids.includes(c.parentId) && !ids.includes(c.id))) throw new EditError('Select parented layers together with their parent.')
  const start = Math.min(...chosen.map((c) => c.start)), end = Math.max(...chosen.map((c) => c.start + c.duration))
  const comp: Composition = { id: existingId ?? uid('comp'), name, duration: end - start, clips: chosen.map((c) => ({ ...c, sceneId: null, start: c.start - start })) }
  const base = withShapeTrack(p), track = base.tracks.find((t) => t.type === 'shape')!
  const instance = { ...makeClip({ sceneId, track: 'shape', trackId: track.id, name, start, duration: end - start, shape: { ...EMPTY } }), comp: comp.id }
  return { ...base, compositions: [...(p.compositions ?? []).filter((x) => x.id !== comp.id), comp], clips: [...p.clips.filter((c) => !ids.includes(c.id)), instance] }
}
export function insertComposition(p: Project, compId: string, sceneId: string): Project {
  const comp = p.compositions?.find((x) => x.id === compId), scene = p.scenes.find((s) => s.id === sceneId)
  if (!comp || !scene) throw new EditError('That composition or scene no longer exists.')
  const base = withShapeTrack(p), track = base.tracks.find((t) => t.type === 'shape')!
  const c = { ...makeClip({ sceneId, track: 'shape', trackId: track.id, name: comp.name, start: 0, duration: Math.min(comp.duration, scene.duration), shape: { ...EMPTY } }), comp: comp.id }
  return { ...base, clips: [...p.clips, c] }
}
/** Put an instance's layers back on the timeline, keeping the definition for other instances. */
export function unpack(p: Project, clipId: string): Project {
  const c = p.clips.find((x) => x.id === clipId), comp = p.compositions?.find((x) => x.id === c?.comp)
  if (!c || !comp) throw new EditError('Select a composition layer.')
  const map = new Map(comp.clips.map((k) => [k.id, partId(`${c.id}:${k.id}`)]))
  const t = c.transform, moves = (k: Clip) => !!k.motionPath || k.keyframes.some((x) => TRANSFORM.has(x.prop))
  // a placement that moves, turns, stretches or mirrors cannot be written into still values: the layers then follow an empty one that keeps it
  const holds = moves(c) || !!t.rotation || (t.scaleX ?? 1) !== 1 || (t.scaleY ?? 1) !== 1 || comp.clips.some((k) => !k.parentId && moves(k))
    // the same when it follows another layer, or another layer follows it
    || !!c.parentId || p.clips.some((x) => x.parentId === c.id)
  const own = comp.clips.flatMap((k) => {
    const duration = Math.min(k.duration, c.duration - k.start)
    if (duration < 1) return []
    // top-level children take on the instance's placement
    const transform = holds || k.parentId ? k.transform : { ...k.transform, x: t.x + (k.transform.x - 50) * t.scale, y: t.y + (k.transform.y - 50) * t.scale, scale: k.transform.scale * t.scale, opacity: k.transform.opacity * t.opacity, rotation: k.transform.rotation + t.rotation }
    return [{ ...k, id: map.get(k.id)!, sceneId: c.sceneId, start: c.start + k.start, duration, hidden: k.hidden || c.hidden, volume: Math.min(2, k.volume * c.volume), transform, parentId: k.parentId ? map.get(k.parentId) : holds ? c.id : undefined }]
  })
  if (!holds) return { ...p, clips: p.clips.flatMap((x) => (x.id === clipId ? own : [x])) }
  // a composition shows nothing of itself; what stays in its place must not either, whatever track it came on
  const base = withShapeTrack(p), holder: Clip = { ...c, name: `${c.name} (place)`.slice(0, 80), track: 'shape', trackId: base.tracks.find((t) => t.type === 'shape')!.id, shape: { ...EMPTY } }
  delete holder.comp; delete holder.text; delete holder.style; delete holder.assetId; delete holder.words
  return { ...base, clips: p.clips.flatMap((x) => (x.id === clipId ? [holder, ...own] : [x])) }
}
/** Changes one layer inside a composition, and with it every place the composition is used. */
export function updateInside(p: Project, compId: string, clipId: string, patch: Pick<Partial<Clip>, 'text' | 'style'>): Project {
  if (!p.compositions?.some((x) => x.id === compId && x.clips.some((c) => c.id === clipId))) throw new EditError('That composition no longer exists.')
  if (p.clips.some((c) => c.comp === compId && isLocked(p, c))) throw new EditError('This composition is used in a locked layer or scene. Unlock it first.')
  return { ...p, compositions: p.compositions.map((x) => (x.id === compId ? { ...x, clips: x.clips.map((c) => (c.id === clipId ? { ...c, ...patch } : c)) } : x)) }
}
