import * as THREE from 'three'
import { noise } from '../../fx/registry'

export const mat = (color: string, o: Partial<THREE.MeshPhysicalMaterialParameters> = {}) => new THREE.MeshPhysicalMaterial({ color, roughness: 0.4, metalness: 0.1, ...o })
export const glass = (color = '#bfe2ff', opacity = 0.28) => mat(color, { transparent: true, opacity, roughness: 0.08, metalness: 0, depthWrite: false })
export function mesh(geo: THREE.BufferGeometry, material: THREE.Material, pos: [number, number, number] = [0, 0, 0], parent?: THREE.Object3D) {
  const m = new THREE.Mesh(geo, material)
  m.position.set(...pos); m.castShadow = !material.transparent; m.receiveShadow = true
  parent?.add(m)
  return m
}
export const cyl = (r: number, h: number, seg = 48, open = false) => new THREE.CylinderGeometry(r, r, h, seg, 1, open)
export const sphere = (r: number, seg = 32) => new THREE.SphereGeometry(r, seg, Math.max(8, seg / 2))
export const box = (w: number, h: number, d: number) => new THREE.BoxGeometry(w, h, d)
export const tube = (pts: [number, number, number][], r: number) => { const curve = new THREE.CatmullRomCurve3(pts.map((p) => new THREE.Vector3(...p)), false, 'catmullrom', 0.1); return { curve, geo: new THREE.TubeGeometry(curve, 64, r, 16) } }
export const rand = (seed: string, i: number) => noise(seed, i)
export const clamp01 = (v: number) => Math.max(0, Math.min(1, v))

/** Dots moving along a path. Position depends only on time, so any frame can be drawn on its own. */
export function flow(parent: THREE.Object3D, curve: THREE.Curve<THREE.Vector3>, count: number, radius: number, jitter: number, color: string, seed: string) {
  const m = new THREE.InstancedMesh(sphere(radius, 10), mat(color, { emissive: color, emissiveIntensity: 0.55, roughness: 0.2 }), count), d = new THREE.Object3D(), v = new THREE.Vector3()
  m.frustumCulled = false; parent.add(m)
  return {
    mesh: m,
    /** `travel` is distance moved in path lengths; `spread` scales the sideways scatter */
    set(travel: number, spread = 1, visible = 1) {
      for (let i = 0; i < count; i++) {
        const t = (((i / count + travel) % 1) + 1) % 1
        curve.getPointAt(t, v)
        d.position.set(v.x + (rand(seed, i * 3) - 0.5) * jitter * spread, v.y + (rand(seed, i * 3 + 1) - 0.5) * jitter * spread, v.z + (rand(seed, i * 3 + 2) - 0.5) * jitter * spread)
        d.scale.setScalar(i / count < visible ? 0.7 + rand(seed, i + 999) * 0.6 : 0); d.updateMatrix(); m.setMatrixAt(i, d.matrix)
      }
      m.instanceMatrix.needsUpdate = true
    },
  }
}
