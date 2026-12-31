export const SCHEMA_VERSION = 5
export const TRACKS = ['video','image','text','subtitle','voiceover','music','sfx','logo','overlay','animation','transition','shape','adjustment','mask','model3d'] as const
export type TrackType = (typeof TRACKS)[number]
export const AUDIO_TRACKS: TrackType[] = ['voiceover', 'music', 'sfx']
export type Aspect = '9:16' | '1:1' | '4:5' | '16:9'
export interface Transform { x: number; y: number; scale: number; rotation: number; opacity: number; scaleX?: number; scaleY?: number; anchorX?: number; anchorY?: number }
/** Fonts of text layers. Georgia belongs to the computer, so the server cannot draw it. */
export const FONTS = ['Geist', 'Geist Mono', 'Montserrat', 'Anton', 'Baloo Tammudu 2', 'Ramabhadra', 'Georgia'] as const
export type Font = (typeof FONTS)[number]
/** Made in one weight only: a browser would smear a bolder one out of it. */
export const ONE_WEIGHT: readonly Font[] = ['Anton', 'Ramabhadra']
export interface TextStyle { font: Font; size: number; color: string; weight: number; align: 'left' | 'center' | 'right' }
export const EASINGS = ['linear', 'in', 'out', 'inout', 'hold', 'bezier', 'spring', 'bounce', 'elastic', 'back'] as const
export type Easing = (typeof EASINGS)[number]
/**
 * `frame` is clip-local. It may lie outside the clip (negative, or past the end): splitting and
 * trimming keep those keys so the curve inside the piece is exactly what it was.
 * `prop` is a transform name, 'volume', or 'fx:<instanceId>:<param>'.
 */
export interface Keyframe { frame: number; prop: string; value: number | string; easing?: Easing; bezier?: [number, number, number, number] }
export interface Crop { l: number; t: number; r: number; b: number }
export interface Adjust { brightness: number; contrast: number; saturation: number; blur: number }
export interface Track { id: string; type: TrackType; name: string; locked: boolean; hidden: boolean; muted: boolean; solo: boolean; volume: number
  /** -1 left, 0 middle, 1 right */
  pan?: number }
export interface Fx { iid: string; id: string; v: number; on: boolean; params: Record<string, number | string | boolean> }
export const SHAPES = ['rect', 'circle', 'line', 'arrow', 'polygon', 'highlight', 'outline', 'callout', 'progress', 'gauge', 'chart', 'lowerthird', 'comparison', 'code'] as const
export type ShapeKind = (typeof SHAPES)[number]
export interface Shape { kind: ShapeKind; fill: string; stroke: string; strokeWidth: number; w: number; h: number; sides?: number; value?: number; data?: string; label?: string; draw?: number }
export interface AudioFx { low: number; mid: number; high: number; compress: number; limit: boolean }
export interface Word { t: string; from: number; to: number }
export interface Marker { id: string; frame: number; name: string; kind: 'marker' | 'section' | 'beat' }
export type BlendMode = 'normal' | 'multiply' | 'screen' | 'overlay' | 'soft-light' | 'lighten' | 'darken' | 'difference'
export interface Clip {
  id: string; sceneId: string | null; track: TrackType; trackId: string; name: string
  /** timeline frames, relative to the scene start; absolute when sceneId is null */
  start: number; duration: number
  /** first source frame used, counted at sourceFps */
  sourceIn: number; sourceFps: number
  /** how to fill time beyond the source: none is an error, loop repeats, freeze holds */
  /** past the source end: loop, or hold the last frame. 'freeze' is a single still frame for the whole clip. */
  extend: 'none' | 'loop' | 'hold' | 'freeze'
  assetId?: string; text?: string; style?: TextStyle; transform: Transform
  volume: number; speed: number; fadeIn: number; fadeOut: number
  /** the footage or sound runs backwards; sourceIn is then the end it starts from, exclusive */
  reverse?: boolean
  /** faster or slower without sounding higher or lower */
  keepPitch?: boolean
  /** the file this sound is a treated copy of */
  soundFrom?: string
  keyframes: Keyframe[]; effect?: 'none' | 'mono' | 'warm' | 'cool'; locked: boolean; hidden: boolean
  fit?: 'contain' | 'cover'; crop?: Crop; mask?: 'none' | 'circle' | 'rounded'; adjust?: Adjust; groupId?: string
  effects?: Fx[]; shape?: Shape; blend?: BlendMode; audioFx?: AudioFx; words?: Word[]
  /** transform is relative to this layer: (50, 50) sits on the parent's position */
  parentId?: string
  /** how the keyframed animation repeats over the clip */
  playback?: Playback
  motionPath?: MotionPath
  /** 0 ignores the scene camera, 1 follows it, above 1 moves more (nearer) */
  depth?: number
  particles?: Particles
  scene3d?: Scene3D
  /** frames of this clip's animation that now live in another piece, before and after it */
  lead?: number; trail?: number
  /** this layer plays a reusable composition; the layer's transform applies to everything inside */
  comp?: string
}
export const TRANSITIONS = ['cut', 'fade', 'crossfade', 'dissolve', 'slide', 'push', 'wipe', 'zoom', 'blur', 'flash', 'glitch', 'directional', 'shape', 'brand', 'whip', 'dirblur', 'camera3d', 'pushpull', 'liquid', 'particles'] as const
export type TransitionType = (typeof TRANSITIONS)[number]
export interface Transition { type: TransitionType; frames: number; direction?: 'left' | 'right' | 'up' | 'down'; color?: string }
/** Keyframed virtual camera for the whole scene. Props: camX, camY (% of frame), zoom, roll (degrees). */
export interface Camera { keyframes: Keyframe[] }
export const SCENE_ROLES = ['Hook', 'Rehook', 'Data', 'Explanation', 'Demonstration', 'Comparison', 'Payoff', 'CTA', 'Custom'] as const
export type SceneRole = (typeof SCENE_ROLES)[number]
export interface Source { claim: string; url: string }
/** Story information about a scene. None of it changes the picture, so none of it is hashed. */
export interface SceneMeta {
  role?: SceneRole; script?: string; sources?: Source[]; camera?: string; animation?: string; branding?: string
  narrationAssetId?: string; visualAssetId?: string
  approval?: { status: 'approved' | 'rejected'; hash: string; at: string }
  locked?: boolean
}
export interface Scene { id: string; name: string; duration: number; background: string; transition: Transition; camera?: Camera; meta?: SceneMeta }
export interface Composition { id: string; name: string; duration: number; clips: Clip[] }
export interface SourceFile { path: string; bytes: number; sha256?: string; blobKey?: string; ref?: string }
/** Where an imported or generated project came from, and what its video looked like on arrival. */
export interface Origin {
  kind: 'mp4' | 'package' | 'generated'; importedAt: string; language?: string
  originalVideoId?: string; contentKey: string; ownHashes?: Record<string, string>; sceneHashes: Record<string, string>
  manifestVersion?: number; sources: SourceFile[]; warnings: string[]; flattened: boolean; mock?: boolean
}
export interface Playback { mode: 'once' | 'loop' | 'pingpong' | 'reverse' }
export interface MotionPath { points: { x: number; y: number }[]; from: number; to: number; easing: Easing; orient: boolean }

export const PARTICLE_SHAPES = ['dot', 'drop', 'streak', 'bubble', 'crystal', 'spark', 'smoke', 'bead', 'debris', 'ring'] as const
export interface Particles {
  preset: string; shape: (typeof PARTICLE_SHAPES)[number]; seed: number
  /** most alive at once, and new ones per second */
  count: number; rate: number; lifetime: number
  /** emitter centre and size, % of frame */
  x: number; y: number; w: number; h: number
  /** % of frame width per second; direction in degrees, 0 = right, 90 = down */
  speed: number; direction: number; spread: number
  gravity: number; drag: number; turbulence: number
  size: number; sizeVar: number; colorA: string; colorB: string; opacity: number
  /** pull (positive) or push (negative) towards a point */
  attract: number; ax: number; ay: number
  collide: 'none' | 'floor' | 'box' | 'circle'; bounce: number; floor: number
  trail: number
}

export const PRIMITIVES = ['box', 'sphere', 'cylinder', 'torus', 'capsule', 'plane', 'cone', 'group', 'model', 'builtin', 'instances'] as const
export type Vec3 = [number, number, number]
export interface Material3D {
  color: string; metalness: number; roughness: number; opacity: number; transmission: number
  emissive: string; emissiveIntensity: number
  mapAssetId?: string; normalAssetId?: string
}
export interface Object3DSpec {
  id: string; name: string; kind: (typeof PRIMITIVES)[number]; parent?: string; visible: boolean
  position: Vec3; rotation: Vec3; scale: Vec3; material: Material3D
  assetId?: string; builtin?: string
  /** 0..1 for exploded views, deposits, activation and similar builtin parameters */
  params?: Record<string, number | string>
  count?: number
  /** skeletal clip of an imported model */
  animation?: string
}
export interface Light3D { id: string; kind: 'ambient' | 'directional' | 'point' | 'spot' | 'hemisphere'; color: string; intensity: number; position: Vec3; shadow: boolean }
export interface Camera3D { type: 'perspective' | 'orthographic'; fov: number; azimuth: number; elevation: number; distance: number; target: Vec3 }
export interface Scene3D {
  objects: Object3DSpec[]; lights: Light3D[]; camera: Camera3D
  environment: { preset: 'none' | 'studio' | 'warm' | 'cool' | 'hdri'; intensity: number; assetId?: string }
  shadows: boolean; floor: 'none' | 'shadow' | 'reflective'; exposure: number
  overlay: { angles: boolean; labels: boolean }
}
export interface Lut { id: string; name: string; size: number; data: string }
export interface Licensing { assetId: string; license: string; attribution: string }
export interface Version { id: string; label: string; createdAt: string; snapshot: string }
export interface Project {
  schema: number; id: string; brandId: string; name: string; kind: 'video' | 'image' | 'audio'
  /** increases on every committed change, including undo and redo */
  revision: number
  fps: number; width: number; height: number; aspect: Aspect
  brief: string; caption: string
  scenes: Scene[]; tracks: Track[]; clips: Clip[]
  renderDependencies: string[]; licensing: Licensing[]; versions: Version[]
  /** sceneId -> content hash at last (simulated) render */
  rendered: Record<string, string>
  updatedAt: string
  archived?: boolean; category?: string
  markers?: Marker[]
  luts?: Lut[]
  /** track id -> gain when the track is not muted */
  templateId?: string
  hashtags?: string; coverAssetId?: string; compositions?: Composition[]; origin?: Origin
}
export type AssetKind = 'logo'|'image'|'video'|'stock'|'voiceover'|'music'|'sfx'|'font'|'model3d'|'animation'|'exercise'|'template'|'export'
export interface Asset {
  id: string; brandId: string | 'shared'; name: string; kind: AssetKind; folder: string; tags: string[]
  url?: string; blobKey?: string; bytes: number; license: string; attribution: string; version: number; cached: boolean; createdAt: string
  mime?: string; width?: number; height?: number; durationSec?: number; favorite?: boolean; proxyKey?: string; proxyUrl?: string; fps?: number; fpsAssumed?: boolean
  /** SHA-256 of the file, used for duplicate detection and render cache identity */
  contentHash?: string; peaks?: number[]; thumb?: string; collections?: string[]; archived?: boolean
  previous?: { version: number; blobKey?: string; bytes: number; contentHash?: string; at: string }[]
}
