/** Aquakart product schematics. Original shapes, not copies of any product or video. */
import * as THREE from 'three'
import type { Built, Anchor } from './types'
import { mat, glass, mesh, cyl, sphere, box, tube, flow, rand, clamp01 } from './kit'

type P = Record<string, number | string>
const N = (p: P, k: string) => Number(p[k])
const WATER = '#4fc3ff', HARD = '#ffb35c', BRINE = '#e9fbff'
const pvc = () => mat('#d9e1ea', { roughness: 0.35 }), blue = () => mat('#1668d6', { roughness: 0.3, metalness: 0.2 }), dark = () => mat('#1d2533', { roughness: 0.45 })
function beads(parent: THREE.Object3D, count: number, radius: number, height: number, size: number, color: string, seed: string, y0 = 0) {
  const m = new THREE.InstancedMesh(sphere(size, 10), mat('#ffffff', { roughness: 0.25 }), count), d = new THREE.Object3D(), c = new THREE.Color(color)
  for (let i = 0; i < count; i++) {
    const a = rand(seed, i * 3) * Math.PI * 2, r = Math.sqrt(rand(seed, i * 3 + 1)) * radius
    d.position.set(Math.cos(a) * r, y0 + rand(seed, i * 3 + 2) * height, Math.sin(a) * r); d.updateMatrix(); m.setMatrixAt(i, d.matrix); m.setColorAt(i, c)
  }
  parent.add(m)
  return m
}
function crystals(parent: THREE.Object3D, count: number, radius: number, seed: string) {
  const list = Array.from({ length: count }, (_, i) => {
    const a = rand(seed, i) * Math.PI * 2, level = i / count, r = Math.sqrt(rand(seed, i + 500)) * radius
    const c = mesh(box(0.1, 0.1, 0.1), mat('#f2f8ff', { roughness: 0.15, transparent: true, opacity: 0.92 }), [Math.cos(a) * r, level * 0.8, Math.sin(a) * r], parent)
    c.rotation.set(rand(seed, i + 1) * 3, rand(seed, i + 2) * 3, rand(seed, i + 3) * 3); c.castShadow = true
    return { c, level, size: 0.7 + rand(seed, i + 9) * 0.8 }
  })
  /** fill 0..1 keeps the lower part of the pile */
  return (fill: number, shrink = 1) => list.forEach(({ c, level, size }) => { c.visible = level < fill; c.scale.setScalar(size * shrink) })
}
const anchor = (object: THREE.Object3D, text: string): Anchor => ({ kind: 'label', object, text })
const spot = (parent: THREE.Object3D, x: number, y: number, z: number) => { const o = new THREE.Object3D(); o.position.set(x, y, z); parent.add(o); return o }

export function softener(): Built {
  const root = new THREE.Group()
  const column = new THREE.Group(), head = new THREE.Group(), brine = new THREE.Group(); root.add(column, head, brine)
  column.position.x = -0.55; head.position.x = -0.55; brine.position.x = 0.85
  const shell = glass('#9fd0ff', 0.3)
  mesh(cyl(0.5, 2.2, 56, true), shell, [0, 1.25, 0], column); mesh(sphere(0.5), shell, [0, 2.35, 0], column).scale.y = 0.45
  mesh(cyl(0.52, 0.18), blue(), [0, 0.09, 0], column)
  const resin = beads(column, 900, 0.44, 1.45, 0.045, '#d9962f', 'resin', 0.24)
  mesh(cyl(0.035, 2.1, 16), pvc(), [0, 1.3, 0], column)
  mesh(box(0.62, 0.34, 0.5), dark(), [0, 2.72, 0], head); mesh(box(0.34, 0.16, 0.04), mat('#62f0ff', { emissive: '#2bd8ff', emissiveIntensity: 0.9 }), [0, 2.74, 0.27], head)
  mesh(cyl(0.55, 1.5, 48, true), glass('#dfe9f5', 0.24), [0, 0.75, 0], brine); mesh(cyl(0.57, 0.1), dark(), [0, 1.55, 0], brine); mesh(cyl(0.55, 0.06), dark(), [0, 0.03, 0], brine)
  const salt = crystals(brine, 150, 0.45, 'salt'), water = mesh(cyl(0.53, 0.35, 48), glass(WATER, 0.35), [0, 0.22, 0], brine)
  const inlet = tube([[-2.1, 2.75, 0], [-1.3, 2.75, 0], [-0.86, 2.75, 0]], 0.08), outlet = tube([[-0.24, 2.75, 0], [0.3, 2.75, -0.45], [2, 2.75, -0.45]], 0.08), line = tube([[0.85, 0.4, 0], [0.85, 1.9, 0], [0.3, 2.5, 0], [-0.3, 2.66, 0]], 0.035)
  for (const t of [inlet, outlet, line]) mesh(t.geo, glass('#cfe6ff', 0.3), [0, 0, 0], root)
  const inFlow = flow(root, inlet.curve, 26, 0.038, 0.07, HARD, 'in'), outFlow = flow(root, outlet.curve, 36, 0.038, 0.07, WATER, 'out'), brineFlow = flow(root, line.curve, 30, 0.026, 0.02, BRINE, 'brine')
  const down = flow(column, new THREE.LineCurve3(new THREE.Vector3(0, 2.25, 0), new THREE.Vector3(0, 0.25, 0)), 90, 0.028, 0.75, WATER, 'down')
  const tags = [spot(root, -1.7, 2.45, 0), spot(column, 0.45, 0.9, 0.2), spot(head, 0, 2.95, 0.2), spot(brine, 0.4, 0.5, 0.35)]
  const colour = new THREE.Color()
  return {
    root,
    update(t, p) {
      const regen = p.mode === 'regeneration', f = N(p, 'flow'), e = N(p, 'explode')
      shell.opacity = 1 - clamp01(N(p, 'cutaway')) * 0.82
      head.position.y = e * 0.9; column.position.x = -0.55 - e * 0.45; brine.position.x = 0.85 + e * 0.45; resin.position.x = e * 0.02
      inFlow.mesh.visible = outFlow.mesh.visible = !regen; brineFlow.mesh.visible = regen
      inFlow.set(t * 0.5 * f); outFlow.set(t * 0.5 * f); brineFlow.set(t * 0.4 * f)
      down.set(t * 0.28 * f * (regen ? -0.6 : 1))
      salt(clamp01(N(p, 'salt'))); water.visible = N(p, 'salt') > 0
      // beads tint darker as they are recharged in brine
      colour.set(regen ? '#f0c56a' : '#d9962f'); for (let i = 0; i < resin.count; i++) resin.setColorAt(i, colour); resin.instanceColor!.needsUpdate = true
    },
    anchors: (p) => [anchor(tags[0]!, p.mode === 'regeneration' ? 'Inlet (paused)' : 'Hard water in'), anchor(tags[1]!, 'Resin bed'), anchor(tags[2]!, 'Control valve'), anchor(tags[3]!, 'Brine tank')],
  }
}
export function resin(): Built {
  const root = new THREE.Group()
  const centres = Array.from({ length: 7 }, (_, i) => new THREE.Vector3(i ? Math.cos((i / 6) * Math.PI * 2) * 1.05 : 0, 1.3 + (i ? Math.sin((i / 6) * Math.PI * 2) * 1.05 : 0), 0))
  for (const c of centres) mesh(sphere(0.48, 40), mat('#e0a03a', { roughness: 0.18, transparent: true, opacity: 0.72 }), [c.x, c.y, c.z], root)
  const sites = Array.from({ length: 84 }, (_, i) => { const c = centres[i % 7]!, v = new THREE.Vector3(rand('site', i) - 0.5, rand('site', i + 100) - 0.5, rand('site', i + 200) * 0.6 + 0.15).normalize().multiplyScalar(0.52).add(c); return { v, order: rand('order', i) } })
  const bound = sites.map((s) => mesh(sphere(0.07, 12), mat(HARD, { emissive: HARD, emissiveIntensity: 0.5 }), [s.v.x, s.v.y, s.v.z], root))
  const free = sites.map((s) => mesh(sphere(0.055, 12), mat('#eef6ff', { emissive: '#9ad8ff', emissiveIntensity: 0.35 }), [s.v.x, s.v.y, s.v.z], root))
  const stream = flow(root, new THREE.LineCurve3(new THREE.Vector3(0, 3.4, 0.45), new THREE.Vector3(0, -0.8, 0.45)), 70, 0.035, 2.6, WATER, 'rs')
  const tags = [spot(root, 1.05, 2.2, 0.5), spot(root, -1.1, 0.7, 0.5)]
  return {
    root,
    update(t, p) {
      const loaded = clamp01(N(p, 'loaded')), regen = p.mode === 'regeneration'
      sites.forEach((s, i) => {
        const on = s.order < loaded
        bound[i]!.visible = on; free[i]!.visible = !on
        // unoccupied sites hold sodium, shown drifting slightly
        free[i]!.position.copy(s.v).addScaledVector(s.v.clone().sub(centres[i % 7]!), 0.05 + 0.05 * Math.sin(t * 2 + i))
      })
      stream.set(t * 0.22 * N(p, 'flow') * (regen ? -1 : 1))
      ;(stream.mesh.material as THREE.MeshPhysicalMaterial).color.set(regen ? BRINE : WATER)
    },
    anchors: (p) => [anchor(tags[0]!, p.mode === 'regeneration' ? 'Brine releases hardness' : 'Hardness ions bind'), anchor(tags[1]!, 'Resin bead')],
  }
}
export function salt(): Built {
  const root = new THREE.Group()
  const pile = crystals(root, 260, 0.9, 'pile')
  root.children.forEach((c) => { const k = 1 - c.position.y / 1.1; c.position.x *= k + 0.15; c.position.z *= k + 0.15 })
  return { root, update(_t, p) { const d = clamp01(N(p, 'dissolve')); pile(1 - d, 1.6 * (1 - d * 0.45)) } }
}
export function ro(): Built {
  const root = new THREE.Group()
  mesh(box(3.2, 0.12, 0.8), dark(), [0, 2.35, -0.1], root)
  const shell = glass('#bfe2ff', 0.35)
  const stages = ['Sediment', 'Carbon', 'RO membrane', 'Post-carbon'].map((name, i) => {
    const g = new THREE.Group(); g.position.set(-1.2 + i * 0.8, 0, 0); root.add(g)
    mesh(cyl(0.26, 1.3, 40, true), shell, [0, 1.55, 0], g); mesh(cyl(0.29, 0.22), pvc(), [0, 2.24, 0], g); mesh(cyl(0.28, 0.12), blue(), [0, 0.88, 0], g)
    const core = mesh(cyl(0.16, 1.1, 32), mat(['#efe7da', '#2b2f36', '#7fd3ff', '#3a4048'][i]!, { roughness: 0.8 }), [0, 1.55, 0], g)
    return { g, core, tag: spot(g, 0, i % 2 ? 0.55 : 2.75, 0.3), name }
  })
  const path = tube([[-2, 2.55, 0.25], [-1.2, 2.45, 0.25], [-1.2, 0.95, 0.25], [-0.4, 0.95, 0.25], [-0.4, 2.45, 0.25], [0.4, 2.45, 0.25], [0.4, 0.95, 0.25], [1.2, 0.95, 0.25], [1.2, 2.45, 0.25], [2, 2.55, 0.25]], 0.04)
  mesh(path.geo, glass('#cfe6ff', 0.25), [0, 0, 0], root)
  const dirty = flow(root, path.curve, 60, 0.035, 0.03, WATER, 'ro')
  return {
    root,
    update(t, p) {
      const e = N(p, 'explode'); shell.opacity = 1 - clamp01(N(p, 'cutaway')) * 0.8
      stages.forEach((s, i) => { s.g.position.x = (-1.2 + i * 0.8) * (1 + e * 0.35); s.core.position.y = 1.55 - e * (i % 2 ? 1.0 : 0.7) })
      dirty.set(t * 0.12 * N(p, 'flow')); dirty.mesh.visible = e < 0.05 && N(p, 'flow') > 0
    },
    anchors: () => stages.map((s) => anchor(s.tag, s.name)),
  }
}
export function shower(): Built {
  const root = new THREE.Group(), chrome = mat('#e4e9f0', { metalness: 1, roughness: 0.16 })
  mesh(tube([[-1.5, 2.2, 0], [-1.5, 3.1, 0], [-0.8, 3.3, 0], [0, 3.1, 0], [0, 2.85, 0]], 0.09).geo, chrome, [0, 0, 0], root)
  mesh(cyl(0.85, 0.16, 64), chrome, [0, 2.75, 0], root)
  const holes = Array.from({ length: 37 }, (_, i) => { const r = Math.sqrt((i + 0.5) / 37) * 0.72, a = i * 2.39996; return new THREE.Vector3(Math.cos(a) * r, 2.66, Math.sin(a) * r) })
  const rings = holes.map((h) => mesh(sphere(0.045, 12), dark(), [h.x, h.y, h.z], root))
  const crust = holes.map((h, i) => { const m = mesh(sphere(0.07, 10), mat('#e8dcc0', { roughness: 0.95 }), [h.x, h.y - 0.01, h.z], root); m.userData.k = rand('crust', i); return m })
  const PER = 9, drops = new THREE.InstancedMesh(sphere(0.028, 8), mat(WATER, { emissive: WATER, emissiveIntensity: 0.4, transparent: true, opacity: 0.85 }), holes.length * PER), d = new THREE.Object3D()
  drops.frustumCulled = false; root.add(drops)
  const tag = spot(root, 0.8, 2.75, 0.3)
  return {
    root,
    update(t, p) {
      const scale = clamp01(N(p, 'scale')), f = N(p, 'flow')
      holes.forEach((h, i) => {
        const blocked = rand('crust', i) < scale * 0.85
        crust[i]!.visible = scale > 0.02 && (blocked || rand('crust', i + 7) < scale); crust[i]!.scale.setScalar(0.5 + scale * 0.7); rings[i]!.visible = !blocked
        for (let k = 0; k < PER; k++) {
          const u = (((k / PER + t * 1.3 * f + rand('drop', i)) % 1) + 1) % 1, splay = 1 + u * 0.35 + scale * u * (rand('drop', i + 40) - 0.5) * 1.6
          d.position.set(h.x * splay, h.y - u * u * 2.5, h.z * splay); d.scale.set(blocked || f <= 0 ? 0 : 1, blocked || f <= 0 ? 0 : 1 + u * 2.4, blocked || f <= 0 ? 0 : 1); d.updateMatrix(); drops.setMatrixAt(i * PER + k, d.matrix)
        }
      })
      drops.instanceMatrix.needsUpdate = true
    },
    anchors: (p) => [anchor(tag, N(p, 'scale') > 0.15 ? 'Limescale on nozzles' : 'Clear nozzles')],
  }
}
/** A cut-open pipe: deposit narrows the bore and the flow with it. */
function pipeSection(seed: string, y: number) {
  const g = new THREE.Group(); g.position.y = y
  const half = (r: number, m: THREE.Material) => { const x = mesh(new THREE.CylinderGeometry(r, r, 3.4, 48, 1, true, Math.PI / 2, Math.PI), m, [0, 0, 0], g); x.rotation.z = Math.PI / 2; return x }
  half(0.55, mat('#8b97a8', { metalness: 0.7, roughness: 0.4, side: THREE.DoubleSide }))
  const bumps = Array.from({ length: 420 }, (_, i) => {
    const a = Math.PI * (0.05 + rand(seed, i) * 1.9), x = (rand(seed, i + 1000) - 0.5) * 3.3
    const m = mesh(sphere(0.09, 8), mat('#e3d5b2', { roughness: 0.95 }), [x, Math.cos(a) * 0.5, Math.sin(a) * 0.5], g)
    m.visible = Math.sin(a) < 0.25
    return { m, a, x, k: 0.5 + rand(seed, i + 2000) }
  })
  const water = flow(g, new THREE.LineCurve3(new THREE.Vector3(-1.9, 0, 0), new THREE.Vector3(1.9, 0, 0)), 110, 0.032, 1, WATER, `${seed}w`)
  return {
    g,
    set(t: number, scale: number, f: number) {
      for (const b of bumps) { const r = 0.53 - scale * 0.2 * b.k; b.m.position.set(b.x, Math.cos(b.a) * r, Math.sin(b.a) * r); b.m.scale.setScalar(Math.max(0.001, scale * 1.7 * b.k)) }
      const bore = Math.max(0.15, 1 - scale * 0.75)
      water.set(t * 0.35 * f * bore, 0.62 * bore, 0.35 + 0.65 * bore)
    },
  }
}
export function pipe(): Built {
  const root = new THREE.Group(), s = pipeSection('pipe', 1.2); root.add(s.g)
  const tag = spot(root, 0.6, 1.65, 0)
  return { root, update: (t, p) => s.set(t, clamp01(N(p, 'scale')), N(p, 'flow')), anchors: (p) => [anchor(tag, N(p, 'scale') > 0.15 ? 'Limescale buildup' : 'Clear bore')] }
}
export function beforeafter(): Built {
  const root = new THREE.Group(), a = pipeSection('before', 2.1), b = pipeSection('after', 0.6); root.add(a.g, b.g)
  const tags = [spot(a.g, -1.3, 0.55, 0), spot(b.g, -1.3, 0.55, 0)]
  return { root, update(t, p) { a.set(t, clamp01(N(p, 'before')), N(p, 'flow')); b.set(t, clamp01(N(p, 'after')), N(p, 'flow')) }, anchors: () => [anchor(tags[0]!, 'Before'), anchor(tags[1]!, 'After')] }
}
export function booster(): Built {
  const root = new THREE.Group()
  mesh(box(2.2, 0.14, 1), dark(), [0, 0.07, 0], root)
  const motor = mesh(cyl(0.45, 1.1), blue(), [-0.35, 0.65, 0], root); motor.rotation.z = Math.PI / 2
  for (let i = 0; i < 9; i++) mesh(new THREE.TorusGeometry(0.47, 0.018, 10, 48), dark(), [-0.8 + i * 0.11, 0.65, 0], root).rotation.y = Math.PI / 2
  mesh(cyl(0.5, 0.36), glass('#bfe2ff', 0.3), [0.45, 0.65, 0], root).rotation.z = Math.PI / 2
  const impeller = new THREE.Group(); impeller.position.set(0.45, 0.65, 0); root.add(impeller)
  for (let i = 0; i < 6; i++) { const a = (i / 6) * Math.PI * 2, v = mesh(box(0.06, 0.34, 0.07), mat('#e8c25a', { metalness: 0.9, roughness: 0.3 }), [0, Math.cos(a) * 0.2, Math.sin(a) * 0.2], impeller); v.rotation.x = a + 0.5 }
  const inlet = tube([[1.9, 0.65, 0], [1.2, 0.65, 0], [0.65, 0.65, 0]], 0.11), outlet = tube([[0.45, 1.1, 0], [0.45, 1.8, 0], [1.1, 2, 0], [1.9, 2, 0]], 0.1)
  for (const t of [inlet, outlet]) mesh(t.geo, glass('#cfe6ff', 0.3), [0, 0, 0], root)
  const a = flow(root, inlet.curve, 20, 0.045, 0.08, WATER, 'bi'), b = flow(root, outlet.curve, 34, 0.045, 0.08, WATER, 'bo')
  const face = mesh(cyl(0.3, 0.07), mat('#f5f8fc', { roughness: 0.5 }), [-0.35, 1.45, 0.05], root); face.rotation.x = Math.PI / 2
  const needle = new THREE.Group(); needle.position.set(-0.35, 1.45, 0.11); root.add(needle); mesh(box(0.025, 0.24, 0.02), mat('#e5312b'), [0, 0.1, 0], needle)
  const tags = [spot(root, -0.35, 1.75, 0.1), spot(root, 0.45, 0.65, 0.5)]
  return {
    root,
    update(t, p) { const v = N(p, 'speed'); impeller.rotation.x = t * v * 9; a.set(t * 0.55 * v); b.set(t * 0.55 * v); needle.rotation.z = (0.5 - clamp01(N(p, 'pressure'))) * 4.4 },
    anchors: () => [anchor(tags[0]!, 'Pressure gauge'), anchor(tags[1]!, 'Impeller')],
  }
}
export function filter(): Built {
  const root = new THREE.Group(), shell = glass('#a9d6ff', 0.3)
  mesh(cyl(0.75, 2.6, 64, true), shell, [0, 1.45, 0], root); mesh(cyl(0.8, 0.15), blue(), [0, 0.07, 0], root)
  const cap = mesh(cyl(0.3, 0.3), dark(), [0, 2.9, 0], root)
  const layers = ([['Gravel', '#8c8579', 0.075, 0.45], ['Coarse sand', '#c9a86a', 0.05, 0.45], ['Fine sand', '#e2cf9a', 0.035, 0.45], ['Iron removal media', '#7b4a32', 0.045, 0.5]] as const).map(([name, color, size, h], i) => {
    const g = new THREE.Group(); root.add(g)
    beads(g, Math.round(14 / size / size / 6), 0.69, h, size, color, `layer${i}`)
    return { g, name, y: 0.2 + i * 0.47, tag: spot(g, i % 2 ? -0.75 : 0.75, h / 2, 0.2) }
  })
  const water = flow(root, new THREE.LineCurve3(new THREE.Vector3(0, 2.75, 0), new THREE.Vector3(0, 0.2, 0)), 140, 0.026, 1.25, WATER, 'fw')
  return {
    root,
    update(t, p) {
      const e = clamp01(N(p, 'explode')); shell.opacity = 1 - clamp01(N(p, 'cutaway')) * 0.82
      layers.forEach((l, i) => (l.g.position.y = l.y + e * i * 0.55)); cap.position.y = 2.9 + e * 1.8
      water.set(t * 0.2 * N(p, 'flow')); water.mesh.visible = N(p, 'flow') > 0 && e < 0.05
    },
    anchors: () => layers.map((l) => anchor(l.tag, l.name)),
  }
}
export function room(): Built {
  const root = new THREE.Group(), wall = mat('#cdd6e2', { roughness: 0.9 }), tile = mat('#8fa3bd', { roughness: 0.35 })
  mesh(box(6, 4, 0.1), wall, [0, 2, -1.8], root); mesh(box(0.1, 4, 3.6), wall, [-3, 2, 0], root)
  for (let x = 0; x < 10; x++) for (let z = 0; z < 6; z++) mesh(box(0.57, 0.05, 0.57), tile, [-2.7 + x * 0.6, -0.03, -1.5 + z * 0.6], root)
  const utility = new THREE.Group(), bath = new THREE.Group(); root.add(utility, bath)
  mesh(cyl(0.38, 1.9), blue(), [-1.4, 0.95, -1.2], utility); mesh(box(0.5, 0.28, 0.45), dark(), [-1.4, 2.05, -1.2], utility); mesh(cyl(0.42, 1), pvc(), [-0.4, 0.5, -1.2], utility)
  mesh(tube([[-3, 2.3, -1.7], [-1.9, 2.3, -1.7], [-1.4, 2.1, -1.35]], 0.06).geo, pvc(), [0, 0, 0], utility); mesh(tube([[-1.2, 2.1, -1.3], [-0.4, 2.7, -1.7], [2.8, 2.7, -1.7]], 0.06).geo, pvc(), [0, 0, 0], utility)
  mesh(box(1.2, 0.2, 0.7), mat('#f4f7fb', { roughness: 0.15 }), [-0.9, 1.15, -1.4], bath); mesh(cyl(0.09, 1.1), pvc(), [-0.9, 0.55, -1.4], bath)
  mesh(tube([[1.6, 0.9, -1.75], [1.6, 2.9, -1.75], [1.6, 3, -1.2]], 0.05).geo, mat('#e4e9f0', { metalness: 1, roughness: 0.18 }), [0, 0, 0], bath); mesh(cyl(0.34, 0.08), mat('#e4e9f0', { metalness: 1, roughness: 0.18 }), [1.6, 2.95, -1.1], bath)
  mesh(box(1.7, 0.1, 1.6), mat('#f4f7fb', { roughness: 0.2 }), [1.7, 0.05, -0.9], bath); mesh(box(0.05, 2.4, 1.6), glass('#cfe6ff', 0.2), [0.8, 1.3, -0.9], bath)
  return { root, update(_t, p) { utility.visible = p.fixture === 'utility'; bath.visible = !utility.visible } }
}
