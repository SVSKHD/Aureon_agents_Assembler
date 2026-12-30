/** How the incoming scene (and, during an overlap, the outgoing one) look at progress e. */
import type { Transition, TransitionType } from '../types'
import { noise, type ClipShape } from './registry'

/** Offsets are fractions of the frame; blur is for a 400 px wide frame. */
export interface LayerStyle { opacity?: number; x?: number; y?: number; scale?: number; clip?: ClipShape; blur?: number; hue?: number; saturate?: number; additive?: boolean; dir?: { x: number; y: number }; radial?: number }
export interface TransitionLook {
  incoming: LayerStyle; outgoing: LayerStyle | null
  overlay?: { color: string; opacity: number; x: number }
  /** both frames are mixed by a GPU shader instead */
  shader?: { kind: 'camera3d' | 'liquid' | 'particles'; progress: number; dir: number }
}
export const TRANSITION_INFO: Record<TransitionType, { name: string; overlaps: boolean; note?: string }> = {
  cut: { name: 'Cut', overlaps: false }, fade: { name: 'Fade from background', overlaps: false }, crossfade: { name: 'Crossfade', overlaps: true }, dissolve: { name: 'Dissolve', overlaps: true },
  slide: { name: 'Slide over', overlaps: true }, push: { name: 'Push', overlaps: true }, wipe: { name: 'Wipe', overlaps: true }, zoom: { name: 'Zoom', overlaps: true }, blur: { name: 'Blur', overlaps: true },
  flash: { name: 'Light flash', overlaps: true }, glitch: { name: 'Glitch', overlaps: true }, directional: { name: 'Directional reveal', overlaps: true }, shape: { name: 'Circle mask reveal', overlaps: true }, brand: { name: 'Brand wipe', overlaps: true },
  whip: { name: 'Whip pan', overlaps: true }, dirblur: { name: 'Directional blur', overlaps: true }, pushpull: { name: 'Smooth push and pull', overlaps: true },
  camera3d: { name: '3D camera turn', overlaps: true }, liquid: { name: 'Liquid distortion', overlaps: true }, particles: { name: 'Particle dissolve', overlaps: true },
}
const smooth = (t: number) => t * t * (3 - 2 * t)
/** `frame` is frames since the incoming scene began; progress reaches 1 on the last transition frame. */
export function transitionAt(t: Transition, frame: number): TransitionLook | null {
  if (t.type === 'cut' || frame >= t.frames || t.frames < 1) return null
  const e = (frame + 1) / (t.frames + 1), dir = t.direction ?? 'left', over = TRANSITION_INFO[t.type].overlaps
  const look: TransitionLook = { incoming: {}, outgoing: over ? {} : null }
  const out = look.outgoing!, inn = look.incoming
  const horizontal = dir === 'left' || dir === 'right', sign = dir === 'left' || dir === 'up' ? 1 : -1
  const move = (v: number): LayerStyle => (horizontal ? { x: v * sign } : { y: v * sign })
  const reveal = (r: number): ClipShape => ({ kind: 'inset', t: dir === 'up' ? r : 0, r: dir === 'right' ? r : 0, b: dir === 'down' ? r : 0, l: dir === 'left' ? r : 0 })
  switch (t.type) {
    case 'fade': case 'dissolve': inn.opacity = e; break
    case 'crossfade': inn.opacity = e; out.opacity = 1 - e; inn.additive = true; break
    case 'slide': Object.assign(inn, move(1 - e)); break
    case 'push': Object.assign(inn, move(1 - e)); Object.assign(out, move(-e)); break
    case 'wipe': inn.clip = { kind: 'inset', t: 0, b: 0, l: 0, r: 1 - e }; break
    case 'directional': inn.clip = reveal(1 - e); break
    case 'zoom': inn.opacity = e; inn.scale = 1.3 - 0.3 * e; out.scale = 1 + 0.3 * e; break
    case 'blur': inn.opacity = e; inn.blur = (1 - e) * 16; out.blur = e * 16; break
    case 'flash': inn.opacity = e < 0.5 ? 0 : 1; look.overlay = { color: t.color ?? '#ffffff', opacity: 1 - Math.abs(e - 0.5) * 2, x: 0 }; break
    case 'glitch': { const j = (noise('glitch', frame) - 0.5) * 0.08 * (1 - e); inn.opacity = noise('gate', frame) < e ? 1 : 0; inn.x = j; inn.hue = j * 3000; inn.saturate = 1 + (1 - e) * 2; out.x = -j; break }
    case 'shape': inn.clip = { kind: 'circle', r: e * 0.75 }; break
    case 'brand': inn.opacity = e < 0.5 ? 0 : 1; look.overlay = { color: t.color ?? '#ff7a1a', opacity: 1, x: e * 2 - 1 }; break
    case 'whip': case 'dirblur': {
      const s = smooth(e), speed = Math.sin(e * Math.PI), blur = speed * (t.type === 'whip' ? 40 : 30)
      inn.dir = out.dir = horizontal ? { x: blur, y: 0 } : { x: 0, y: blur }
      if (t.type === 'whip') { Object.assign(inn, move(1 - s)); Object.assign(out, move(-s)) } else inn.opacity = s
      break
    }
    case 'pushpull': { const s = smooth(e); inn.opacity = s; inn.scale = 0.7 + 0.3 * s; out.scale = 1 + 0.9 * s; inn.radial = (1 - s) * 0.18; out.radial = s * 0.18; break }
    case 'camera3d': case 'liquid': case 'particles': look.shader = { kind: t.type, progress: smooth(e), dir: sign }; break
  }
  return look
}
