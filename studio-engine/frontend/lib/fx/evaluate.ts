import type { Clip, Fx, Project, Word } from '../types'
import { keyValue, transformAt } from '../keyframes'
import { EditError, kindOfClip, updateClip } from '../ops'
import { uid } from '../ids'
import { effectDef, emptyLook, defaults, checkParams, type Look, type ParamValue } from './registry'

/** Parameters of one effect at a clip-local frame, with its keyframes applied. */
export function paramsAt(c: Pick<Clip, 'keyframes'>, fx: Fx, local: number): Record<string, ParamValue> {
  const d = effectDef(fx.id)
  const out = { ...(d ? defaults(d) : {}), ...fx.params }
  for (const p of d?.params ?? []) {
    const v = keyValue(c.keyframes.filter((k) => k.prop === `fx:${fx.iid}:${p.key}`), local)
    if (v !== undefined) out[p.key] = v
  }
  return out
}
/** Everything that changes a clip's look at one frame. Pure: no clocks, no randomness. */
export function lookAt(c: Clip, local: number, fps: number): Look {
  const out = emptyLook()
  const lead = c.lead ?? 0, t = local + lead, duration = c.duration + lead + (c.trail ?? 0)
  const words: Word[] | undefined = c.words?.map((w) => ({ ...w, from: w.from + lead, to: w.to + lead }))
  for (const fx of c.effects ?? []) {
    const d = effectDef(fx.id)
    if (!fx.on || !d) continue
    if (d.id === 'motionBlur') {
      const a = transformAt(c, local), b = transformAt(c, local - 1), k = Number(paramsAt(c, fx, local).amount)
      const x = Math.abs(a.x - b.x) * k * 3 + Math.abs(a.scale - b.scale) * k * 100, y = Math.abs(a.y - b.y) * k * 5 + Math.abs(a.scale - b.scale) * k * 100
      if (x > 0.05 || y > 0.05) out.passes.push({ type: 'dirblur', x: Math.min(40, x), y: Math.min(40, y) })
      continue
    }
    d.apply(paramsAt(c, fx, local), { t, duration, fps, seed: c.id.replace(/_.*/, '') + fx.id, words, text: c.text }, out)
  }
  return out
}
/** Fade gain from the clip's fade handles, continuous across splits. */
export function fadeAt(c: Clip, local: number) {
  const lead = c.lead ?? 0, trail = c.trail ?? 0
  return Math.max(0, Math.min(1, c.fadeIn ? (local + lead + 1) / c.fadeIn : 1, c.fadeOut ? (c.duration - local + trail) / c.fadeOut : 1))
}

export const compatible = (c: Clip, effectId: string) => { const d = effectDef(effectId); return !!d && d.support !== 'unavailable' && d.kinds.includes(kindOfClip(c)) }
export const MAX_EFFECTS = 16
export function addEffect(p: Project, clipId: string, effectId: string, params: Record<string, ParamValue> = {}): Project {
  const c = p.clips.find((x) => x.id === clipId), d = effectDef(effectId)
  if (!c) throw new EditError('That clip no longer exists.')
  if (!d) throw new EditError(`Unknown effect “${effectId}”.`)
  if (d.support === 'unavailable') throw new EditError(`${d.name} is not available: ${d.note}`)
  if (!compatible(c, effectId)) throw new EditError(`${d.name} does not work on a ${kindOfClip(c)} clip.`)
  const bad = checkParams(effectId, d.version, params)
  if (bad) throw new EditError(bad)
  if ((c.effects?.length ?? 0) >= MAX_EFFECTS) throw new EditError(`A clip can hold ${MAX_EFFECTS} effects.`)
  return updateClip(p, clipId, { effects: [...(c.effects ?? []), { iid: uid('fx'), id: effectId, v: d.version, on: true, params: { ...defaults(d), ...params } }] })
}
const fxOf = (p: Project, clipId: string, iid: string) => {
  const c = p.clips.find((x) => x.id === clipId), fx = c?.effects?.find((e) => e.iid === iid)
  if (!c || !fx) throw new EditError('That effect no longer exists.')
  return { c, fx }
}
export function updateEffect(p: Project, clipId: string, iid: string, change: { on?: boolean; params?: Record<string, ParamValue> }): Project {
  const { c, fx } = fxOf(p, clipId, iid)
  const params = { ...fx.params, ...change.params }
  const bad = checkParams(fx.id, fx.v, params)
  if (bad) throw new EditError(bad)
  return updateClip(p, clipId, { effects: c.effects!.map((e) => (e.iid === iid ? { ...e, on: change.on ?? e.on, params } : e)) })
}
export function removeEffect(p: Project, clipId: string, iid: string): Project {
  const { c } = fxOf(p, clipId, iid)
  return updateClip(p, clipId, { effects: c.effects!.filter((e) => e.iid !== iid), keyframes: c.keyframes.filter((k) => !k.prop.startsWith(`fx:${iid}:`)) })
}
export function duplicateEffect(p: Project, clipId: string, iid: string): Project {
  const { c, fx } = fxOf(p, clipId, iid), id = uid('fx')
  const keys = c.keyframes.filter((k) => k.prop.startsWith(`fx:${iid}:`)).map((k) => ({ ...k, prop: k.prop.replace(iid, id) }))
  return updateClip(p, clipId, { effects: [...c.effects!, { ...fx, iid: id, params: { ...fx.params } }], keyframes: [...c.keyframes, ...keys] })
}
