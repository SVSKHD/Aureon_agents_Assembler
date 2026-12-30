/** Loads what a frame needs and remembers it. Work in flight is listed so exports can wait for it. */
import type { Asset, Project } from '../types'
import type { Resources, Sized } from './compositor'

export abstract class Loader implements Resources {
  pending = new Set<Promise<unknown>>()
  failed: string[] = []
  onChange: () => void = () => {}
  protected images = new Map<string, Sized | 'loading' | 'failed'>()
  protected constructor(private assets: () => Asset[]) {}
  asset(p: Project, id: string | undefined) { return id ? this.assets().find((x) => x.id === id && (x.brandId === p.brandId || x.brandId === 'shared')) : undefined }
  track<T>(work: Promise<T>) {
    this.pending.add(work)
    void work.catch(() => {}).finally(() => { this.pending.delete(work); this.onChange() })
    return work
  }
  image(url: string): Sized | null {
    const hit = this.images.get(url)
    if (hit) return typeof hit === 'string' ? null : hit
    this.images.set(url, 'loading')
    const img = new Image()
    img.crossOrigin = 'anonymous'
    this.track(new Promise<void>((ok) => {
      img.onload = () => { this.images.set(url, { src: img, w: img.naturalWidth || 1, h: img.naturalHeight || 1 }); ok() }
      img.onerror = () => { this.images.set(url, 'failed'); this.failed.push(url.slice(0, 80)); ok() }
      img.src = url
    }))
    // bounded: drawn-on shapes make a new data URL per frame
    if (this.images.size > 400) for (const k of this.images.keys()) { if (k.startsWith('data:')) this.images.delete(k); if (this.images.size <= 300) break }
    return null
  }
  abstract video(...args: Parameters<Resources['video']>): Sized | null
  private stage: import('./three3d').Stage3D | null = null
  private stageLoading = false
  three(...args: Parameters<Resources['three']>): ReturnType<Resources['three']> {
    if (this.stage) return this.stage.render(...args)
    if (!this.stageLoading) {
      this.stageLoading = true
      this.track(import('./three3d').then((m) => { this.stage = new m.Stage3D(this) }).catch(() => { this.failed.push('3D engine'); }))
    }
    return null
  }
}
