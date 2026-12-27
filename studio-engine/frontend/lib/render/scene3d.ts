/** Turns a serialised Scene3D into a three.js graph and applies the values for one moment. */
import * as THREE from 'three'
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js'
import { OBJLoader } from 'three/examples/jsm/loaders/OBJLoader.js'
import { HDRLoader } from 'three/examples/jsm/loaders/HDRLoader.js'
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js'
import { Reflector } from 'three/examples/jsm/objects/Reflector.js'
import { clone as cloneSkinned } from 'three/examples/jsm/utils/SkeletonUtils.js'
import type { Clip, Object3DSpec, Project, Scene3D, Vec3 } from '../types'
import { valueAt, keysOf } from '../keyframes'
import { noise } from '../fx/registry'
import { builtinDef } from './builtins'
import type { Anchor, Built } from './builtins/types'
import { assetBlob } from '../media'
import type { Loader } from './resources'
import type { Marker3D } from './compositor'

const RAD = Math.PI / 180
export interface Graph {
  scene: THREE.Scene
  objects: Map<string, THREE.Object3D>
  lights: Map<string, THREE.Light>
  built: Map<string, Built>
  models: Map<string, { mixer: THREE.AnimationMixer; clips: THREE.AnimationClip[] }>
  dispose(): void
}
/** Model and texture bytes, fetched once. Only data: and blob: URLs may be followed from inside a model. */
function manager() {
  const m = new THREE.LoadingManager()
  m.setURLModifier((url) => (/^(data:|blob:)/.test(url) ? url : 'data:,blocked'))
  return m
}
type Model = { root: THREE.Object3D; clips: THREE.AnimationClip[] }
export class Assets3D {
  private models = new Map<string, Model | 'loading' | 'failed'>()
  private textures = new Map<string, THREE.Texture | 'loading' | 'failed'>()
  private version = 0
  constructor(private loader: Loader) {}
  get stamp() { return this.version }
  private load<T>(map: Map<string, T | 'loading' | 'failed'>, key: string, name: string, work: () => Promise<T>): T | null {
    const hit = map.get(key)
    if (hit !== undefined) return typeof hit === 'string' ? null : (hit as T)
    map.set(key, 'loading')
    this.loader.track(work().then((v) => { map.set(key, v); this.version++ }).catch(() => { map.set(key, 'failed'); this.loader.failed.push(name); this.version++ }))
    return null
  }
  model(p: Project, id: string): Model | null {
    const a = this.loader.asset(p, id)
    if (!a) return null
    return this.load(this.models, `${a.id}@${a.version}`, a.name, async () => {
      const blob = await assetBlob(a)
      if (!blob) throw new Error('no file')
      if (/\.obj$/i.test(a.name)) return { root: new OBJLoader(manager()).parse(await blob.text()), clips: [] }
      const gltf = await new GLTFLoader(manager()).parseAsync(await blob.arrayBuffer(), '')
      return { root: gltf.scene, clips: gltf.animations }
    })
  }
  texture(p: Project, id: string, color: boolean): THREE.Texture | null {
    const a = this.loader.asset(p, id)
    if (!a?.url) return null
    return this.load(this.textures, `${a.id}@${a.version}:${color}`, a.name, async () => {
      const hdr = /\.hdr$/i.test(a.name)
      const t = hdr ? await new HDRLoader().loadAsync(a.url!) : await new THREE.TextureLoader().loadAsync(a.url!)
      if (color && !hdr) t.colorSpace = THREE.SRGBColorSpace
      if (!hdr) { t.wrapS = t.wrapT = THREE.RepeatWrapping }
      return t
    })
  }
}

function geometry(kind: Object3DSpec['kind']): THREE.BufferGeometry {
  switch (kind) {
    case 'sphere': return new THREE.SphereGeometry(0.5, 64, 40)
    case 'cylinder': return new THREE.CylinderGeometry(0.5, 0.5, 1, 64)
    case 'torus': return new THREE.TorusGeometry(0.4, 0.14, 32, 80)
    case 'capsule': return new THREE.CapsuleGeometry(0.3, 0.6, 12, 32)
    case 'plane': return new THREE.PlaneGeometry(1, 1)
    case 'cone': return new THREE.ConeGeometry(0.5, 1, 64)
    default: return new THREE.BoxGeometry(1, 1, 1)
  }
}
function makeMaterial(spec: Object3DSpec, p: Project, assets: Assets3D) {
  const m = spec.material
  const mat = new THREE.MeshPhysicalMaterial({ color: m.color, metalness: m.metalness, roughness: m.roughness, transmission: m.transmission, thickness: 0.4, ior: 1.4, emissive: m.emissive, emissiveIntensity: m.emissiveIntensity, opacity: m.opacity, transparent: m.opacity < 1, side: spec.kind === 'plane' ? THREE.DoubleSide : THREE.FrontSide })
  if (m.mapAssetId) mat.map = assets.texture(p, m.mapAssetId, true)
  if (m.normalAssetId) mat.normalMap = assets.texture(p, m.normalAssetId, false)
  return mat
}
/** Scatter is seeded by the object's id, so it is the same on every machine. */
function instances(spec: Object3DSpec, mat: THREE.Material) {
  const count = spec.count ?? 200, mesh = new THREE.InstancedMesh(new THREE.SphereGeometry(0.5, 16, 12), mat, count), d = new THREE.Object3D()
  const seed = [...spec.id].reduce((a, c) => (a * 31 + c.charCodeAt(0)) % 100000, 7)
  const size = Number(spec.params?.size ?? 0.1), spread = Number(spec.params?.spread ?? 1)
  for (let i = 0; i < count; i++) {
    const r = (k: number) => noise(spec.id, seed + i * 7 + k)
    d.position.set((r(1) - 0.5) * 2 * spread, (r(2) - 0.5) * 2 * spread * 0.6, (r(3) - 0.5) * 2 * spread)
    d.scale.setScalar(size * (0.6 + r(4) * 0.8)); d.updateMatrix(); mesh.setMatrixAt(i, d.matrix)
  }
  return mesh
}
function lightOf(l: Scene3D['lights'][number], shadows: boolean): THREE.Light {
  const light = l.kind === 'ambient' ? new THREE.AmbientLight(l.color, l.intensity)
    : l.kind === 'hemisphere' ? new THREE.HemisphereLight(l.color, '#202028', l.intensity)
    : l.kind === 'directional' ? new THREE.DirectionalLight(l.color, l.intensity)
    : l.kind === 'point' ? new THREE.PointLight(l.color, l.intensity * 10)
    : new THREE.SpotLight(l.color, l.intensity * 30, 0, Math.PI / 6, 0.5)
  light.position.set(...l.position)
  if (shadows && l.shadow && (light instanceof THREE.DirectionalLight || light instanceof THREE.SpotLight || light instanceof THREE.PointLight)) {
    light.castShadow = true
    light.shadow!.mapSize.set(1024, 1024); light.shadow!.bias = -0.0004; light.shadow!.normalBias = 0.02
    if (light instanceof THREE.DirectionalLight) Object.assign(light.shadow.camera, { left: -5, right: 5, top: 5, bottom: -5 })
  }
  return light
}
function gradientSky(top: string, bottom: string) {
  const c = document.createElement('canvas'); c.width = 16; c.height = 128
  const g = c.getContext('2d')!, gr = g.createLinearGradient(0, 0, 0, 128)
  gr.addColorStop(0, top); gr.addColorStop(0.45, '#ffffff'); gr.addColorStop(1, bottom); g.fillStyle = gr; g.fillRect(0, 0, 16, 128)
  const t = new THREE.CanvasTexture(c); t.mapping = THREE.EquirectangularReflectionMapping; t.colorSpace = THREE.SRGBColorSpace
  return t
}

export function buildGraph(renderer: THREE.WebGLRenderer, spec: Scene3D, p: Project, assets: Assets3D): Graph {
  const scene = new THREE.Scene(), trash: { dispose(): void }[] = []
  const g: Graph = { scene, objects: new Map(), lights: new Map(), built: new Map(), models: new Map(), dispose: () => {
    scene.traverse((o) => { const mesh = o as THREE.Mesh; if (mesh.userData.shared) return; mesh.geometry?.dispose(); for (const m of [mesh.material].flat()) m?.dispose() })
    trash.forEach((t) => t.dispose())
  } }
  for (const s of spec.objects) {
    let object: THREE.Object3D
    if (s.kind === 'group') object = new THREE.Group()
    else if (s.kind === 'builtin') {
      const def = builtinDef(s.builtin)
      if (def) { const b = def.build(s.material); g.built.set(s.id, b); object = b.root } else object = new THREE.Group()
    } else if (s.kind === 'model') {
      object = new THREE.Group()
      const model = s.assetId ? assets.model(p, s.assetId) : null
      if (model) {
        const copy = cloneSkinned(model.root)
        // fit any model into a unit box standing on its own origin
        const box = new THREE.Box3().setFromObject(copy), size = box.getSize(new THREE.Vector3()), k = 2 / Math.max(size.x, size.y, size.z, 1e-6)
        copy.scale.multiplyScalar(k)
        const centre = box.getCenter(new THREE.Vector3())
        copy.position.set(-centre.x * k, -box.min.y * k, -centre.z * k)
        const override = s.params?.override === 'yes' ? makeMaterial(s, p, assets) : null
        copy.traverse((o) => { const mesh = o as THREE.Mesh; if (!mesh.isMesh) return; mesh.castShadow = mesh.receiveShadow = true; mesh.userData.shared = true; if (override) mesh.material = override })
        if (override) trash.push(override)
        object.add(copy)
        if (model.clips.length) g.models.set(s.id, { mixer: new THREE.AnimationMixer(copy), clips: model.clips })
      }
    } else if (s.kind === 'instances') object = instances(s, makeMaterial(s, p, assets))
    else object = new THREE.Mesh(geometry(s.kind), makeMaterial(s, p, assets))
    object.name = s.id
    if ((object as THREE.Mesh).isMesh) { object.castShadow = s.material.transmission < 0.5; object.receiveShadow = true }
    g.objects.set(s.id, object)
  }
  for (const s of spec.objects) ((s.parent && g.objects.get(s.parent)) || scene).add(g.objects.get(s.id)!)
  for (const l of spec.lights) { const light = lightOf(l, spec.shadows); g.lights.set(l.id, light); scene.add(light) }

  const env = spec.environment
  if (env.preset !== 'none') {
    const pmrem = new THREE.PMREMGenerator(renderer)
    const source = env.preset === 'hdri' ? (env.assetId ? assets.texture(p, env.assetId, true) : null) : null
    if (source) { source.mapping = THREE.EquirectangularReflectionMapping; const t = pmrem.fromEquirectangular(source); scene.environment = t.texture; trash.push(t) }
    else if (env.preset === 'studio' || env.preset === 'hdri') { const room = new RoomEnvironment(); const t = pmrem.fromScene(room, 0.04); scene.environment = t.texture; trash.push(t, room) }
    else { const sky = gradientSky(env.preset === 'warm' ? '#ffb46b' : '#6bb8ff', env.preset === 'warm' ? '#3a1d10' : '#0b1b33'); const t = pmrem.fromEquirectangular(sky); scene.environment = t.texture; trash.push(t, sky) }
    scene.environmentIntensity = env.intensity
    pmrem.dispose()
  }
  if (spec.floor !== 'none') {
    const geo = new THREE.PlaneGeometry(30, 30)
    if (spec.floor === 'reflective') {
      const mirror = new Reflector(geo.clone(), { textureWidth: 1024, textureHeight: 1024, color: 0x555a66 })
      mirror.rotation.x = -Math.PI / 2; mirror.position.y = -0.002; mirror.userData.shared = true; scene.add(mirror)
      trash.push({ dispose: () => mirror.dispose() }, mirror.geometry)
    }
    const catcher = new THREE.Mesh(geo, new THREE.ShadowMaterial({ opacity: spec.floor === 'reflective' ? 0.25 : 0.4 }))
    catcher.rotation.x = -Math.PI / 2; catcher.receiveShadow = true; catcher.userData.floor = true; scene.add(catcher)
  }
  return g
}

/** A keyframed value of "3d:<target>:<name>", or the stored value. */
export const value3d = (c: Clip, target: string, name: string, local: number, base: number) => valueAt(keysOf(c, `3d:${target}:${name}`), local, base)
export const AXES = ['x', 'y', 'z'] as const
export function transformOf(c: Clip, s: Object3DSpec, local: number) {
  const vec = (prefix: string, base: Vec3): Vec3 => [0, 1, 2].map((i) => value3d(c, s.id, `${prefix}${AXES[i]}`, local, base[i]!)) as Vec3
  const k = value3d(c, s.id, 's', local, 1)
  return { position: vec('p', s.position), rotation: vec('r', s.rotation), scale: vec('s', s.scale).map((v) => v * k) as Vec3 }
}
export function paramsOf(c: Clip, s: Object3DSpec, local: number) {
  const def = builtinDef(s.builtin)
  const out: Record<string, number | string> = { ...Object.fromEntries((def?.params ?? []).map((q) => [q.key, q.def])), ...s.params }
  for (const q of def?.params ?? []) if (q.type === 'number') out[q.key] = value3d(c, s.id, q.key, local, Number(out[q.key]))
  return out
}
export function cameraOf(c: Clip, spec: Scene3D, local: number) {
  const k = spec.camera, v = (name: string, base: number) => value3d(c, 'camera', name, local, base)
  return { type: k.type, fov: v('fov', k.fov), azimuth: v('azimuth', k.azimuth), elevation: v('elevation', k.elevation), distance: v('distance', k.distance), target: [v('tx', k.target[0]), v('ty', k.target[1]), v('tz', k.target[2])] as Vec3 }
}
export function makeCamera(v: ReturnType<typeof cameraOf>, aspect: number) {
  const half = Math.tan((v.fov * RAD) / 2) * v.distance
  const camera = v.type === 'orthographic' ? new THREE.OrthographicCamera(-half * aspect, half * aspect, half, -half, 0.05, 200) : new THREE.PerspectiveCamera(v.fov, aspect, 0.05, 200)
  const el = Math.max(-89, Math.min(89, v.elevation)) * RAD, az = v.azimuth * RAD, target = new THREE.Vector3(...v.target)
  camera.position.set(target.x + Math.sin(az) * Math.cos(el) * v.distance, target.y + Math.sin(el) * v.distance, target.z + Math.cos(az) * Math.cos(el) * v.distance)
  camera.lookAt(target); camera.updateMatrixWorld()
  return camera
}
export function applyState(g: Graph, c: Clip, spec: Scene3D, local: number, fps: number) {
  const seconds = (local + (c.lead ?? 0)) / fps, anchors: Anchor[] = []
  for (const s of spec.objects) {
    const o = g.objects.get(s.id)!
    const t = transformOf(c, s, local)
    o.position.set(...t.position); o.rotation.set(t.rotation[0] * RAD, t.rotation[1] * RAD, t.rotation[2] * RAD); o.scale.set(...t.scale); o.visible = s.visible
    const mesh = o as THREE.Mesh
    if (mesh.isMesh && mesh.material instanceof THREE.MeshPhysicalMaterial) {
      const m = mesh.material, opacity = value3d(c, s.id, 'opacity', local, s.material.opacity)
      m.opacity = opacity; if (m.transparent !== opacity < 1) { m.transparent = opacity < 1; m.needsUpdate = true }
      m.emissiveIntensity = value3d(c, s.id, 'emissive', local, s.material.emissiveIntensity)
      m.roughness = value3d(c, s.id, 'roughness', local, s.material.roughness); m.metalness = value3d(c, s.id, 'metalness', local, s.material.metalness)
    }
    const built = g.built.get(s.id)
    if (built) { const params = paramsOf(c, s, local); built.update(seconds, params); if (s.visible) anchors.push(...(built.anchors?.(params) ?? [])) }
    const model = g.models.get(s.id)
    if (model) {
      const anim = model.clips.find((a) => a.name === s.animation) ?? model.clips[0]!
      const action = model.mixer.clipAction(anim)
      if (!action.isRunning()) { model.mixer.stopAllAction(); action.play() }
      model.mixer.setTime(seconds % Math.max(anim.duration, 1e-3))
    }
  }
  for (const l of spec.lights) {
    const light = g.lights.get(l.id)!
    light.intensity = value3d(c, l.id, 'intensity', local, l.intensity) * (l.kind === 'point' ? 10 : l.kind === 'spot' ? 30 : 1)
    light.position.set(value3d(c, l.id, 'px', local, l.position[0]), value3d(c, l.id, 'py', local, l.position[1]), value3d(c, l.id, 'pz', local, l.position[2]))
  }
  g.scene.updateMatrixWorld(true)
  return anchors
}
export function project3d(anchors: Anchor[], camera: THREE.Camera, show: Scene3D['overlay']): Marker3D[] {
  const v = new THREE.Vector3()
  return anchors.filter((a) => (a.kind === 'angle' ? show.angles : show.labels)).flatMap((a) => {
    a.object.getWorldPosition(v).project(camera)
    return v.z > 1 || Math.abs(v.x) > 1 || Math.abs(v.y) > 1 ? [] : [{ kind: a.kind, text: a.text, x: (v.x + 1) / 2, y: (1 - v.y) / 2 }]
  })
}
export function makeRenderer(canvas?: HTMLCanvasElement) {
  const r = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true, preserveDrawingBuffer: true })
  r.shadowMap.enabled = true; r.shadowMap.type = THREE.PCFShadowMap; r.toneMapping = THREE.ACESFilmicToneMapping
  return r
}
/** Parts of the spec that need the graph rebuilt when they change; per-frame values are excluded. */
export const graphKey = (spec: Scene3D, stamp: number) => JSON.stringify([stamp, spec.objects.map((o) => [o.id, o.kind, o.parent, o.assetId, o.builtin, o.count, o.material, o.kind === 'instances' ? o.params : o.params?.override]), spec.lights.map((l) => [l.id, l.kind, l.color, l.shadow]), spec.environment, spec.floor, spec.shadows])
