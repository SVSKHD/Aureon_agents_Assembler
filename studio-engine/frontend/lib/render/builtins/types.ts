import type * as THREE from 'three'
import type { Material3D } from '../../types'

export interface BuiltinParam { key: string; label: string; type: 'number' | 'select' | 'color'; def: number | string; min?: number; max?: number; step?: number; options?: string[]; animate?: boolean }
export interface Anchor { kind: 'angle' | 'label'; object: THREE.Object3D; text: string }
export interface Built {
  root: THREE.Group
  /** must be a pure function of time and parameters */
  update(seconds: number, p: Record<string, number | string>): void
  anchors?(p: Record<string, number | string>): Anchor[]
}
export interface BuiltinDef { id: string; name: string; group: 'fitness' | 'water' | 'product'; note?: string; params: BuiltinParam[]; build(material: Material3D): Built }
