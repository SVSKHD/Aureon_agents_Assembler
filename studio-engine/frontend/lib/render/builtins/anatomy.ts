/** A jointed schematic mannequin with muscle shapes. Poses are computed from time, never played. */
import * as THREE from 'three'
import type { Built, Anchor } from './types'
import { mat, mesh, sphere, cyl, box, clamp01 } from './kit'
import { MUSCLES } from './list'

type Muscle = (typeof MUSCLES)[number]
/** General strength-training reference. Shown to the user with a verify-before-publishing note. */
export const EMPHASIS: Record<string, { primary: Muscle[]; secondary: Muscle[] }> = {
  squat: { primary: ['quads', 'glutes'], secondary: ['hamstrings', 'lower back', 'abs'] },
  deadlift: { primary: ['glutes', 'hamstrings', 'lower back'], secondary: ['quads', 'trapezius', 'forearms'] },
  'biceps curl': { primary: ['biceps'], secondary: ['forearms'] },
  'overhead press': { primary: ['front delts', 'side delts', 'triceps'], secondary: ['trapezius', 'abs'] },
}
export interface Pose { hip: number; knee: number; spine: number; shoulder: number; elbow: number; valgus: number; abduct: number }
/** Joint angles for a rep position d (0 = start of the movement, 1 = furthest point). */
export function poseAt(exercise: string, fault: boolean, d: number, p: Record<string, number | string>): Pose {
  const z: Pose = { hip: 0, knee: 0, spine: 0, shoulder: 0, elbow: 0, valgus: 0, abduct: 6 }
  if (exercise === 'squat') return { ...z, hip: 100 * d, knee: 112 * d, spine: 6 * d, shoulder: -30, elbow: 140, abduct: 35, valgus: fault ? 14 * d : 0 }
  if (exercise === 'deadlift') return { ...z, hip: 92 * d, knee: 52 * d, spine: fault ? 46 * d : 2 * d, shoulder: (92 * d + (fault ? 46 : 2) * d) * 0.93 }
  if (exercise === 'biceps curl') return { ...z, spine: fault ? -18 * d : 0, hip: fault ? -10 * d : 0, shoulder: fault ? 30 * d : 2, elbow: 8 + 132 * d }
  if (exercise === 'overhead press') return { ...z, spine: fault ? -24 * d : -2 * d, shoulder: 25 + 150 * d, elbow: 140 * (1 - d) + 5, abduct: 16 }
  if (exercise === 'custom pose') return { ...z, hip: Number(p.hip), knee: Number(p.knee), spine: Number(p.spine), shoulder: Number(p.shoulder), elbow: Number(p.elbow) }
  return z
}
const RAD = Math.PI / 180
const THIGH = 0.82, SHIN = 0.8, FOOT = 0.09, UPPER = 0.58, FORE = 0.52

export function anatomy(): Built {
  const root = new THREE.Group()
  const skin = mat('#aab4c4', { transparent: true, opacity: 0.55, roughness: 0.5, depthWrite: false })
  const muscles = new Map<Muscle, THREE.MeshPhysicalMaterial>(MUSCLES.map((m) => [m, mat('#8d5358', { roughness: 0.55, emissive: '#000000' })]))
  const labelAt = new Map<Muscle, THREE.Object3D>()
  const group = (parent: THREE.Object3D, x: number, y: number, z = 0) => { const g = new THREE.Group(); g.position.set(x, y, z); parent.add(g); return g }
  const capsule = (parent: THREE.Object3D, r: number, len: number, y: number) => mesh(new THREE.CapsuleGeometry(r, len, 10, 24), skin, [0, y, 0], parent)
  const muscle = (name: Muscle, parent: THREE.Object3D, size: [number, number, number], pos: [number, number, number], tilt = 0) => {
    const m = mesh(sphere(1, 28), muscles.get(name)!, pos, parent)
    m.scale.set(...size); m.rotation.z = tilt
    if (!labelAt.has(name)) labelAt.set(name, m)
    return m
  }
  const hips = group(root, 0, FOOT + THIGH + SHIN)
  mesh(new THREE.CapsuleGeometry(0.17, 0.22, 10, 24), skin, [0, 0.02, 0], hips).rotation.z = Math.PI / 2
  // the spine bends at two points so rounding can be seen
  const lumbar = group(hips, 0, 0.08), thorax = group(lumbar, 0, 0.34)
  capsule(lumbar, 0.19, 0.22, 0.18)
  capsule(thorax, 0.25, 0.3, 0.24)
  muscle('abs', lumbar, [0.12, 0.22, 0.06], [0, 0.2, 0.16])
  muscle('lower back', lumbar, [0.07, 0.2, 0.06], [0.08, 0.18, -0.16]); muscle('lower back', lumbar, [0.07, 0.2, 0.06], [-0.08, 0.18, -0.16])
  for (const sx of [1, -1]) {
    muscle('chest', thorax, [0.15, 0.11, 0.07], [0.12 * sx, 0.33, 0.21], 0.15 * sx)
    muscle('lats', thorax, [0.1, 0.24, 0.06], [0.16 * sx, 0.14, -0.19], -0.3 * sx)
    muscle('trapezius', thorax, [0.16, 0.09, 0.06], [0.11 * sx, 0.47, -0.18], -0.35 * sx)
    muscle('glutes', hips, [0.13, 0.13, 0.11], [0.12 * sx, -0.03, -0.13])
  }
  const neck = group(thorax, 0, 0.56)
  mesh(cyl(0.075, 0.14, 24), skin, [0, 0.04, 0], neck)
  mesh(sphere(0.17), skin, [0, 0.26, 0.02], neck)
  const legs = [1, -1].map((sx) => {
    const hip = group(hips, 0.15 * sx, -0.02), knee = group(hip, 0, -THIGH), ankle = group(knee, 0, -SHIN)
    capsule(hip, 0.115, THIGH - 0.16, -THIGH / 2); capsule(knee, 0.082, SHIN - 0.14, -SHIN / 2)
    mesh(sphere(0.085), skin, [0, 0, 0], knee)
    mesh(box(0.15, 0.09, 0.32), skin, [0, -0.045, 0.08], ankle)
    muscle('quads', hip, [0.1, 0.32, 0.075], [0.015 * sx, -0.4, 0.075])
    muscle('hamstrings', hip, [0.085, 0.3, 0.065], [0, -0.43, -0.075])
    muscle('calves', knee, [0.07, 0.2, 0.065], [0, -0.24, -0.055])
    return { hip, knee, ankle, sx }
  })
  const arms = [1, -1].map((sx) => {
    const shoulder = group(thorax, 0.34 * sx, 0.42), elbow = group(shoulder, 0, -UPPER), hand = group(elbow, 0, -FORE)
    capsule(shoulder, 0.075, UPPER - 0.1, -UPPER / 2); capsule(elbow, 0.058, FORE - 0.1, -FORE / 2)
    mesh(sphere(0.065), skin, [0, -0.03, 0], hand)
    muscle('side delts', shoulder, [0.09, 0.13, 0.09], [0.035 * sx, -0.06, 0])
    muscle('front delts', shoulder, [0.065, 0.11, 0.06], [0, -0.07, 0.065])
    muscle('biceps', shoulder, [0.06, 0.17, 0.055], [0, -0.32, 0.05])
    muscle('triceps', shoulder, [0.06, 0.19, 0.055], [0, -0.3, -0.05])
    muscle('forearms', elbow, [0.055, 0.17, 0.055], [0, -0.17, 0])
    return { shoulder, elbow, hand, sx }
  })
  const iron = mat('#22262e', { metalness: 0.8, roughness: 0.35 }), steel = mat('#c4ccd8', { metalness: 1, roughness: 0.25 })
  const barbell = group(root, 0, 0), bells = [group(root, 0, 0), group(root, 0, 0)]
  mesh(cyl(0.022, 1.9, 24), steel, [0, 0, 0], barbell).rotation.z = Math.PI / 2
  for (const x of [-0.85, 0.85]) mesh(cyl(0.3, 0.09), iron, [x, 0, 0], barbell).rotation.z = Math.PI / 2
  for (const b of bells) { mesh(cyl(0.02, 0.22, 16), steel, [0, 0, 0], b).rotation.z = Math.PI / 2; for (const x of [-0.12, 0.12]) mesh(cyl(0.085, 0.06), iron, [x, 0, 0], b).rotation.z = Math.PI / 2 }

  let pose = poseAt('standing', false, 0, {})
  const chosen = (p: Record<string, number | string>, role: 'primary' | 'secondary'): Muscle[] => {
    const v = String(p[role])
    return v === 'from exercise' ? (EMPHASIS[String(p.exercise)]?.[role] ?? []) : v === 'none' ? [] : [v as Muscle]
  }
  return {
    root,
    update(seconds, p) {
      const exercise = String(p.exercise), period = Math.max(0.5, Number(p.period))
      const phase = (((seconds / period) % 1) + 1) % 1, d = 0.5 - 0.5 * Math.cos(phase * Math.PI * 2)
      pose = poseAt(exercise, p.form === 'common fault', d, p)
      // thigh angle keeps the torso lean at the hip flexion, and the feet stay planted
      const shinLean = pose.knee * 0.3, thigh = exercise === 'custom pose' ? pose.hip * 0.8 : pose.knee - shinLean
      const t = -thigh * RAD, k = pose.knee * RAD
      hips.position.set(0, FOOT + THIGH * Math.cos(t) + SHIN * Math.cos(t + k), THIGH * Math.sin(t) + SHIN * Math.sin(t + k))
      const lean = pose.hip - thigh
      hips.rotation.x = lean * RAD
      lumbar.rotation.x = pose.spine * 0.55 * RAD; thorax.rotation.x = pose.spine * 0.45 * RAD
      neck.rotation.x = -(lean + pose.spine) * 0.45 * RAD
      for (const l of legs) {
        l.hip.rotation.set(t - hips.rotation.x, 0, (0.035 - pose.valgus * RAD * 0.5) * l.sx)
        l.knee.rotation.set(k, 0, pose.valgus * RAD * 0.9 * l.sx)
        l.ankle.rotation.set(-(t + k), 0, -(0.035 + pose.valgus * RAD * 0.4) * l.sx)
      }
      for (const a of arms) { a.shoulder.rotation.set(-pose.shoulder * RAD, 0, pose.abduct * RAD * a.sx); a.elbow.rotation.set(-pose.elbow * RAD, 0, 0) }
      skin.opacity = clamp01(Number(p.skin)); skin.depthWrite = skin.opacity > 0.95
      // harder on the way up (towards the finish of the lift)
      const lifting = exercise === 'squat' || exercise === 'deadlift' ? phase > 0.5 : phase <= 0.5
      const effort = 0.45 + 0.55 * (lifting ? Math.abs(Math.sin(phase * Math.PI * 2)) : 0.15)
      const primary = chosen(p, 'primary'), secondary = chosen(p, 'secondary'), glow = Number(p.glow)
      for (const [name, m] of muscles) {
        const level = primary.includes(name) ? 1 : secondary.includes(name) ? 0.42 : 0
        m.color.set(level === 1 ? '#ff3b30' : level ? '#ff9f43' : '#8d5358'); m.emissive.set(level === 1 ? '#ff2a12' : level ? '#c96a00' : '#000000'); m.emissiveIntensity = level * glow * effort
      }
      root.updateMatrixWorld(true)
      const hands = arms.map((a) => root.worldToLocal(a.hand.getWorldPosition(new THREE.Vector3())))
      const weights = p.barbell !== 'hidden'
      barbell.visible = weights && ['squat', 'deadlift', 'overhead press'].includes(exercise)
      for (const [i, b] of bells.entries()) { b.visible = weights && exercise === 'biceps curl'; b.position.copy(hands[i]!) }
      if (exercise === 'squat') barbell.position.copy(root.worldToLocal(thorax.localToWorld(new THREE.Vector3(0, 0.47, -0.25))))
      else barbell.position.copy(hands[0]!).add(hands[1]!).multiplyScalar(0.5)
    },
    anchors(p) {
      const out: Anchor[] = []
      const angle = (object: THREE.Object3D, name: string, flexion: number) => out.push({ kind: 'angle', object, text: `${name} ${Math.round(180 - Math.abs(flexion))}°` })
      const exercise = String(p.exercise)
      if (exercise === 'squat' || exercise === 'deadlift' || exercise === 'custom pose') { angle(legs[0]!.knee, 'Knee', pose.knee); angle(legs[1]!.hip, 'Hip', pose.hip) }
      if (exercise === 'biceps curl' || exercise === 'overhead press' || exercise === 'custom pose') angle(arms[0]!.elbow, 'Elbow', pose.elbow)
      for (const [role, list] of [['primary', chosen(p, 'primary')], ['secondary', chosen(p, 'secondary')]] as const) { const name = list[0], o = name && labelAt.get(name); if (o) out.push({ kind: 'label', object: o, text: `${name[0]!.toUpperCase()}${name.slice(1)} (${role})` }) }
      return out
    },
  }
}
