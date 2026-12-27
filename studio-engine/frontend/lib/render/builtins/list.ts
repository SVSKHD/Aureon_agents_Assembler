/** Names and parameters only, so the editor can list models without loading three.js. */
import type { BuiltinParam } from './types'
export interface BuiltinInfo { id: string; name: string; group: 'fitness' | 'water' | 'product'; note?: string; params: BuiltinParam[] }
const n = (key: string, label: string, def: number, min = 0, max = 1, step = 0.05): BuiltinParam => ({ key, label, type: 'number', def, min, max, step, animate: true })
const s = (key: string, label: string, options: string[]): BuiltinParam => ({ key, label, type: 'select', def: options[0]!, options })

export const MUSCLES = ['chest', 'front delts', 'side delts', 'biceps', 'triceps', 'forearms', 'trapezius', 'lats', 'lower back', 'abs', 'glutes', 'quads', 'hamstrings', 'calves'] as const
export const EXERCISES = ['squat', 'deadlift', 'biceps curl', 'overhead press', 'standing', 'custom pose']
const ANATOMY_NOTE = 'Schematic mannequin, not an anatomical model. Muscle emphasis is a general reference and joint angles describe this mannequin only. Have a qualified coach verify before publishing.'
const WATER_NOTE = 'Illustrative schematic, not an engineering drawing of a specific product. Water is shown with particles, not a fluid simulation.'

/** Framing that fits each model in a 9:16 frame. */
export const FRAMING: Record<string, { distance: number; target: [number, number, number]; azimuth?: number; elevation?: number }> = {
  anatomy: { distance: 8.5, target: [0, 1.25, 0], azimuth: 55 }, softener: { distance: 13, target: [0, 1.5, 0], azimuth: 14 }, resin: { distance: 13, target: [0, 1.3, 0], azimuth: 0, elevation: 4 },
  salt: { distance: 9, target: [0, 0.5, 0], elevation: 22 }, ro: { distance: 14, target: [0, 1.55, 0], azimuth: 12 }, shower: { distance: 10, target: [-0.3, 1.7, 0] },
  pipe: { distance: 13, target: [0, 1.2, 0], azimuth: 8 }, beforeafter: { distance: 13, target: [0, 1.35, 0], azimuth: 8 }, booster: { distance: 13, target: [0.35, 1.1, 0], azimuth: 14 },
  filter: { distance: 11.5, target: [0, 1.6, 0] }, room: { distance: 16, target: [0, 1.6, -0.5], azimuth: 24 },
}
export const BUILTINS: BuiltinInfo[] = [
  { id: 'anatomy', name: 'Exercise mannequin', group: 'fitness', note: ANATOMY_NOTE, params: [
    s('exercise', 'Exercise', EXERCISES), s('form', 'Form shown', ['reference', 'common fault']), n('period', 'Seconds per rep', 3, 1, 10, 0.25),
    s('primary', 'Primary muscle', ['from exercise', 'none', ...MUSCLES]), s('secondary', 'Secondary muscle', ['from exercise', 'none', ...MUSCLES]),
    n('glow', 'Activation glow', 1, 0, 2, 0.1), n('skin', 'Body opacity', 0.55, 0.05, 1), s('barbell', 'Weights', ['auto', 'hidden']),
    n('hip', 'Custom: hip flexion', 0, -20, 130, 5), n('knee', 'Custom: knee flexion', 0, 0, 140, 5), n('spine', 'Custom: spine bend', 0, -30, 60, 5), n('shoulder', 'Custom: shoulder raise', 0, -40, 180, 5), n('elbow', 'Custom: elbow flexion', 0, 0, 150, 5),
  ] },
  { id: 'softener', name: 'Water softener', group: 'water', note: WATER_NOTE, params: [s('mode', 'Mode', ['service', 'regeneration']), n('flow', 'Water flow', 1, 0, 2, 0.1), n('cutaway', 'See inside', 0.75), n('explode', 'Exploded view', 0), n('salt', 'Salt level', 0.7)] },
  { id: 'resin', name: 'Resin ion exchange', group: 'water', note: 'Simplified picture of ion exchange: not to scale, and ion counts are not chemistry.', params: [n('loaded', 'Resin loaded with hardness', 0.5), n('flow', 'Water flow', 1, 0, 2, 0.1), s('mode', 'Mode', ['service', 'regeneration'])] },
  { id: 'salt', name: 'Salt crystals', group: 'water', params: [n('dissolve', 'Dissolved', 0)] },
  { id: 'ro', name: 'RO purifier', group: 'water', note: WATER_NOTE, params: [n('flow', 'Water flow', 1, 0, 2, 0.1), n('explode', 'Exploded view', 0), n('cutaway', 'See inside', 0.6)] },
  { id: 'shower', name: 'Showerhead', group: 'water', note: WATER_NOTE, params: [n('scale', 'Limescale', 0), n('flow', 'Water flow', 1, 0, 2, 0.1)] },
  { id: 'pipe', name: 'Pipe and limescale', group: 'water', note: WATER_NOTE, params: [n('scale', 'Limescale', 0.5), n('flow', 'Water flow', 1, 0, 2, 0.1)] },
  { id: 'beforeafter', name: 'Before and after pipes', group: 'water', note: 'An illustration of buildup, not a measured result of any product.', params: [n('before', 'Buildup before', 0.75), n('after', 'Buildup after', 0.05), n('flow', 'Water flow', 1, 0, 2, 0.1)] },
  { id: 'booster', name: 'Pressure booster', group: 'product', note: WATER_NOTE, params: [n('speed', 'Pump speed', 1, 0, 3, 0.1), n('pressure', 'Gauge needle', 0.6)] },
  { id: 'filter', name: 'Sand and iron filter', group: 'water', note: WATER_NOTE, params: [n('flow', 'Water flow', 1, 0, 2, 0.1), n('cutaway', 'See inside', 0.85), n('explode', 'Exploded layers', 0)] },
  { id: 'room', name: 'Utility room', group: 'product', params: [s('fixture', 'Room', ['utility', 'bathroom'])] },
]
export const builtinDef = (id: string | undefined) => BUILTINS.find((b) => b.id === id)
