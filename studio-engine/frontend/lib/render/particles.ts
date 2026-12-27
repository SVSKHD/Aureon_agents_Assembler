/**
 * Deterministic particle simulation. A fixed 1/30 s step from time zero, with random values taken
 * from (seed, particle number), so any time can be reached by replaying and always looks the same.
 * Water is a particle approximation here, not a fluid solver.
 */
import type { Particles } from '../types'
import { noise } from '../fx/registry'

export const STEP = 1 / 30
/** positions are in % of frame width, on both axes */
export interface P { id: number; x: number; y: number; vx: number; vy: number; age: number; life: number; size: number; mix: number; spin: number }
interface State { step: number; next: number; debt: number; list: P[] }

export const PARTICLE_DEFAULT: Particles = { preset: 'custom', shape: 'dot', seed: 1, count: 200, rate: 60, lifetime: 2, x: 50, y: 50, w: 10, h: 0, speed: 20, direction: -90, spread: 30, gravity: 0, drag: 0.2, turbulence: 0, size: 1.2, sizeVar: 0.5, colorA: '#ffffff', colorB: '#9fd3ff', opacity: 0.9, attract: 0, ax: 50, ay: 50, collide: 'none', bounce: 0.3, floor: 92, trail: 0 }
const P = (o: Partial<Particles>): Particles => ({ ...PARTICLE_DEFAULT, ...o })
export const PARTICLE_PRESETS: Record<string, { name: string; note?: string; value: Particles }> = {
  droplets: { name: 'Water droplets', value: P({ shape: 'drop', count: 90, rate: 40, lifetime: 1.8, x: 50, y: 8, w: 90, h: 4, speed: 8, direction: 90, spread: 12, gravity: 70, size: 1.6, colorA: '#cfeaff', colorB: '#4aa8ff', collide: 'floor', bounce: 0.18 }) },
  stream: { name: 'Water stream', note: 'Particle approximation, not a fluid simulation.', value: P({ shape: 'streak', count: 900, rate: 520, lifetime: 1.5, x: 50, y: 24, w: 3, h: 1, speed: 45, direction: 90, spread: 5, gravity: 90, turbulence: 4, size: 0.9, colorA: '#e6f6ff', colorB: '#3f9bff', collide: 'floor', bounce: 0.25, trail: 0.6 }) },
  rain: { name: 'Rain', value: P({ shape: 'streak', count: 500, rate: 400, lifetime: 1.4, x: 55, y: -5, w: 130, h: 2, speed: 110, direction: 100, spread: 3, size: 0.45, colorA: '#c9def5', colorB: '#8fb6e0', opacity: 0.6, trail: 1 }) },
  bubbles: { name: 'Bubbles', value: P({ shape: 'bubble', count: 60, rate: 20, lifetime: 3.5, x: 50, y: 85, w: 60, h: 4, speed: 14, direction: -90, spread: 20, gravity: -6, turbulence: 12, size: 2.4, sizeVar: 0.8 }) },
  floating: { name: 'Floating particles', value: P({ count: 80, rate: 30, lifetime: 4, x: 50, y: 50, w: 100, h: 90, speed: 3, spread: 360, turbulence: 8, size: 0.9, opacity: 0.6, colorB: '#ffd9a0' }) },
  dust: { name: 'Dust', value: P({ count: 260, rate: 90, lifetime: 4, x: 50, y: 50, w: 110, h: 110, speed: 1.5, spread: 360, turbulence: 5, size: 0.35, sizeVar: 0.9, opacity: 0.5, colorA: '#fff3dc', colorB: '#c9b89a' }) },
  smoke: { name: 'Smoke-like', note: 'Soft sprites, not a gas simulation.', value: P({ shape: 'smoke', count: 90, rate: 24, lifetime: 3.6, x: 50, y: 85, w: 10, h: 2, speed: 14, spread: 30, gravity: -4, drag: 0.3, turbulence: 14, size: 7, colorA: '#c9ced8', colorB: '#6d7482', opacity: 0.35 }) },
  sparks: { name: 'Sparks', value: P({ shape: 'spark', count: 200, rate: 110, lifetime: 0.9, x: 50, y: 60, w: 2, speed: 55, spread: 140, gravity: 90, drag: 0.8, size: 0.6, colorA: '#fff3b0', colorB: '#ff6a00', opacity: 1, trail: 0.8, collide: 'floor', bounce: 0.45 }) },
  crystals: { name: 'Falling crystals', value: P({ shape: 'crystal', count: 90, rate: 30, lifetime: 3, x: 50, y: 0, w: 70, h: 4, speed: 10, direction: 90, spread: 25, gravity: 40, size: 2.2, colorA: '#ffffff', colorB: '#cfe6ff', collide: 'floor', bounce: 0.2 }) },
  sand: { name: 'Sand', value: P({ shape: 'debris', count: 1200, rate: 600, lifetime: 2, x: 50, y: 10, w: 16, h: 2, speed: 12, direction: 90, spread: 14, gravity: 80, size: 0.55, colorA: '#e2c48d', colorB: '#9c7a45', opacity: 1, collide: 'floor', bounce: 0.05 }) },
  resin: { name: 'Resin beads', value: P({ shape: 'bead', count: 420, rate: 420, lifetime: 20, x: 50, y: 45, w: 56, h: 20, speed: 6, direction: 90, spread: 90, gravity: 60, drag: 0.6, size: 2.3, sizeVar: 0.2, colorA: '#ffb23f', colorB: '#c97400', opacity: 1, collide: 'box', bounce: 0.3, floor: 80 }) },
  debris: { name: 'Debris', value: P({ shape: 'debris', count: 120, rate: 60, lifetime: 2, x: 50, y: 55, w: 4, speed: 45, spread: 160, gravity: 80, drag: 0.4, size: 1.6, sizeVar: 0.9, colorA: '#a8a29a', colorB: '#57534e', opacity: 1, collide: 'floor', bounce: 0.3 }) },
  energy: { name: 'Energy waves', value: P({ shape: 'ring', count: 8, rate: 2.5, lifetime: 2.2, x: 50, y: 50, w: 0, speed: 0, size: 4, sizeVar: 0, colorA: '#7ef0ff', colorB: '#2f8cff', opacity: 0.9 }) },
  trails: { name: 'Particle trails', value: P({ shape: 'spark', count: 60, rate: 24, lifetime: 2.4, x: 20, y: 70, w: 4, speed: 34, direction: -35, spread: 16, attract: 60, ax: 70, ay: 30, size: 0.9, colorA: '#ffffff', colorB: '#ff7a1a', trail: 1 }) },
}
const cache = new Map<string, State[]>()
const keyOf = (c: Particles, aspect: number) => `${aspect}:${Object.values(c).join(',')}`

function advance(c: Particles, s: State, aspect: number): State {
  const t = s.step * STEP, H = 100 * aspect, list: P[] = []
  const floor = (c.floor / 100) * H, cx = c.x, cy = (c.y / 100) * H
  for (const q of s.list) {
    const age = q.age + STEP
    if (age >= q.life) continue
    let { vx, vy, x, y } = q
    vy += c.gravity * STEP
    if (c.attract) { const dx = c.ax - x, dy = (c.ay / 100) * H - y, d = Math.max(4, Math.hypot(dx, dy)); vx += (dx / d) * c.attract * STEP; vy += (dy / d) * c.attract * STEP }
    if (c.turbulence) { vx += Math.sin(y * 0.13 + t * 2.1 + q.id) * c.turbulence * STEP; vy += Math.cos(x * 0.11 + t * 1.7 + q.id * 1.3) * c.turbulence * STEP }
    const damp = Math.max(0, 1 - c.drag * STEP); vx *= damp; vy *= damp
    x += vx * STEP; y += vy * STEP
    if (c.collide === 'floor' || c.collide === 'box') { if (y > floor) { y = floor; vy = -Math.abs(vy) * c.bounce; vx *= 0.8 } }
    if (c.collide === 'box') { const half = c.w / 2 + 4; if (x < cx - half) { x = cx - half; vx = Math.abs(vx) * c.bounce } else if (x > cx + half) { x = cx + half; vx = -Math.abs(vx) * c.bounce } }
    if (c.collide === 'circle') { const dx = x - c.ax, dy = y - (c.ay / 100) * H, d = Math.hypot(dx, dy), r = 16; if (d < r && d > 0) { const nx = dx / d, ny = dy / d, dot = vx * nx + vy * ny; x = c.ax + nx * r; y = (c.ay / 100) * H + ny * r; if (dot < 0) { vx -= (1 + c.bounce) * dot * nx; vy -= (1 + c.bounce) * dot * ny } } }
    list.push({ ...q, x, y, vx, vy, age })
  }
  let debt = s.debt + c.rate * STEP, next = s.next
  while (debt >= 1) {
    debt -= 1
    const i = next++
    if (list.length >= c.count) continue
    const r = (k: number) => noise(String(c.seed), i * 8 + k)
    const dir = ((c.direction + (r(0) - 0.5) * c.spread) * Math.PI) / 180, v = c.speed * (0.7 + r(1) * 0.6)
    list.push({ id: i, x: cx + (r(2) - 0.5) * c.w, y: cy + (r(3) - 0.5) * (c.h / 100) * H, vx: Math.cos(dir) * v, vy: Math.sin(dir) * v, age: 0, life: c.lifetime * (0.75 + r(4) * 0.5), size: c.size * (1 - c.sizeVar * r(5)), mix: r(6), spin: r(7) * Math.PI * 2 })
  }
  return { step: s.step + 1, next, debt, list }
}
/** Live particles `seconds` after the layer began. Checkpoints every second make seeking cheap. */
export function particlesAt(c: Particles, seconds: number, aspect: number): P[] {
  const want = Math.max(0, Math.min(30 * 600, Math.floor(seconds / STEP + 1e-6)))
  const key = keyOf(c, aspect)
  let marks = cache.get(key)
  if (!marks) { marks = [{ step: 0, next: 0, debt: 0, list: [] }]; cache.set(key, marks); if (cache.size > 12) cache.delete(cache.keys().next().value!) }
  let s = marks[Math.min(marks.length - 1, Math.floor(want / 30))]!
  while (s.step < want) { s = advance(c, s, aspect); if (s.step % 30 === 0 && s.step / 30 === marks.length) marks.push(s) }
  return s.list
}
export const clearParticleCache = () => cache.clear()

const rgb = (h: string) => { const n = parseInt(h.slice(1), 16); return [n >> 16, (n >> 8) & 255, n & 255] as const }
export function drawParticles(g: CanvasRenderingContext2D, c: Particles, seconds: number, W: number, H: number) {
  const list = particlesAt(c, seconds, Math.round((H / W) * 1000) / 1000), k = W / 100
  const a = rgb(c.colorA), b = rgb(c.colorB)
  g.save()
  if (c.shape === 'spark' || c.shape === 'ring') g.globalCompositeOperation = 'lighter'
  for (const q of list) {
    const col = `rgb(${a.map((v, i) => Math.round(v + (b[i]! - v) * q.mix)).join(',')})`
    const life = q.age / q.life, fade = Math.min(1, q.age * 8) * Math.min(1, (1 - life) * 4)
    const x = q.x * k, y = q.y * k, r = Math.max(0.4, (q.size * k) / 2)
    g.globalAlpha = c.opacity * fade; g.fillStyle = col; g.strokeStyle = col
    if (c.trail > 0 && c.shape !== 'bead') {
      const len = c.trail * 0.06
      g.lineWidth = r * (c.shape === 'streak' ? 1.6 : 1.1); g.lineCap = 'round'
      g.beginPath(); g.moveTo(x, y); g.lineTo(x - q.vx * len * k, y - q.vy * len * k); g.stroke()
      if (c.shape === 'streak') continue
    }
    g.beginPath()
    switch (c.shape) {
      case 'drop': g.moveTo(x, y - r * 2); g.quadraticCurveTo(x + r, y - r * 0.4, x + r, y); g.arc(x, y, r, 0, Math.PI); g.quadraticCurveTo(x - r, y - r * 0.4, x, y - r * 2); g.fill(); break
      case 'bubble': g.arc(x, y, r, 0, Math.PI * 2); g.lineWidth = Math.max(1, r * 0.14); g.stroke(); g.beginPath(); g.arc(x - r * 0.35, y - r * 0.35, r * 0.2, 0, Math.PI * 2); g.fill(); break
      case 'crystal': { const th = q.spin + q.age * 1.5; for (let i = 0; i < 6; i++) { const an = th + (i * Math.PI) / 3, rr = r * (i % 2 ? 0.7 : 1.2); g[i ? 'lineTo' : 'moveTo'](x + Math.cos(an) * rr, y + Math.sin(an) * rr) } g.closePath(); g.fill(); g.lineWidth = 1; g.strokeStyle = 'rgba(90,140,200,.7)'; g.stroke(); break }
      case 'debris': { const th = q.spin + q.age * 4; g.moveTo(x + Math.cos(th) * r, y + Math.sin(th) * r); g.lineTo(x + Math.cos(th + 2.2) * r, y + Math.sin(th + 2.2) * r); g.lineTo(x + Math.cos(th + 4) * r * 0.8, y + Math.sin(th + 4) * r * 0.8); g.fill(); break }
      case 'bead': { g.arc(x, y, r, 0, Math.PI * 2); g.fill(); g.fillStyle = 'rgba(255,255,255,.55)'; g.beginPath(); g.arc(x - r * 0.3, y - r * 0.3, r * 0.28, 0, Math.PI * 2); g.fill(); break }
      case 'smoke': { const rr = r * (0.5 + life * 1.6), gr = g.createRadialGradient(x, y, 0, x, y, rr); gr.addColorStop(0, col); gr.addColorStop(1, col.replace('rgb', 'rgba').replace(')', ',0)')); g.fillStyle = gr; g.arc(x, y, rr, 0, Math.PI * 2); g.fill(); break }
      case 'ring': g.globalAlpha = c.opacity * (1 - life); g.lineWidth = Math.max(1, r * 0.25 * (1 - life)); g.arc(x, y, r + life * W * 0.45, 0, Math.PI * 2); g.stroke(); break
      default: g.arc(x, y, r, 0, Math.PI * 2); g.fill()
    }
  }
  g.restore()
}
