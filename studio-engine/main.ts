/**
 * The editor's own compositor on the server. frontend/ holds the Phase 2 source, unmodified: this
 * file only gives it its project, its files and its video frames (app/studio/engine.py answers).
 */
import './cpu-canvas'
import '@fontsource-variable/geist'
import '@fontsource-variable/geist-mono'
import '@fontsource-variable/noto-sans-telugu'
import '@fontsource-variable/montserrat'
import '@fontsource-variable/baloo-tammudu-2'
import '@fontsource/anton/400.css'
import '@fontsource/ramabhadra/400.css'
import { expand } from './frontend/lib/compose'
import { sourceTime } from './frontend/lib/frames'
import { mixdown } from './frontend/lib/sound'
import { fontSpecs, renderFrame, type Sized } from './frontend/lib/render/compositor'
import { Loader } from './frontend/lib/render/resources'
import type { Asset, Clip, Project } from './frontend/lib/types'
import { Exchange } from './exchange'

const at = (...parts: unknown[]) => `/${parts.map((x) => encodeURIComponent(String(x))).join('/')}`
const base64 = (raw: ArrayBufferLike) => {
  const all = new Uint8Array(raw) as Uint8Array & { toBase64?(): string }
  if (all.toBase64) return all.toBase64()
  let out = ''
  for (let i = 0; i < all.length; i += 0x8000) out += String.fromCharCode(...all.subarray(i, i + 0x8000))
  return btoa(out)
}

/** The file for pictures, with the place of the finished one; without it they travel as text. */
let shared: { file: Exchange; out: number } | null = null
/** Every picture arrives at the same place, so the next is asked for when this one has been taken. */
let line: Promise<unknown> = Promise.resolve()
const one = <T>(f: () => Promise<T>): Promise<T> => { const next = line.then(f); line = next.catch(() => {}); return next }

class Files extends Loader {
  private shown = new Map<string, Sized & { time: number }>()
  constructor(list: Asset[]) { super(() => list) }
  /** FFmpeg decodes: a frame is asked for by the second that the editor would seek to. */
  video(p: Project, c: Clip, a: Asset, local: number): Sized | null {
    const time = Math.max(0, sourceTime(p, c, local, a.durationSec))
    const have = this.shown.get(c.id)
    if (have?.time === time) return have
    this.track((async () => {
      const w = a.width!, h = a.height!, raw = await one(async () => {
        const r = await fetch(at('frame', c.id, a.id, time))
        if (!r.ok) return null
        return new Uint8ClampedArray(await (shared ? shared.file.read(0, w * h * 4) : r.arrayBuffer()))
      })
      if (!raw) { this.failed.push(a.id); return }
      const canvas = have ? (have.src as HTMLCanvasElement) : Object.assign(document.createElement('canvas'), { width: w, height: h })
      canvas.getContext('2d')!.putImageData(new ImageData(raw, w, h), 0, 0)
      this.shown.set(c.id, { src: canvas, w, h, time })
    })())
    return null
  }
}

let project: Project, assets: Asset[], files: Files, pen: CanvasRenderingContext2D, sound: Float32Array
let last: Uint32Array | null = null, offer: typeof shared = null

const engine = {
  /** Opens the shared file: first room for a video's picture, then for the finished one. The server has to find it before it is used. */
  async exchange(mark: string, room: number, picture: number) { const file = new Exchange(); await file.open(mark, room + picture); return (offer = { file, out: room }) && true },
  /** The server has found the file. */
  async share() { shared = offer },
  async load(p: Project, list: Asset[]) {
    project = p; assets = list; last = null; files = new Files(list)
    pen = Object.assign(document.createElement('canvas'), { width: p.width, height: p.height }).getContext('2d', { willReadFrequently: true })!
    const all = expand(p), words = all.clips.map((c) => `${c.text ?? ''}${(c.words ?? []).map((w) => w.t).join('')}`).join('')
    await Promise.all(fontSpecs(all).map((f) => document.fonts.load(f, `Aaఅ${words}`)))
    await document.fonts.ready
  },
  /** One finished frame as RGBA (true: it is in the shared file), or null when it equals the frame asked for before.
   *  It is drawn again until everything it needs has loaded. */
  async frame(n: number) {
    for (let i = 0; i < 12; i++) {
      renderFrame(pen, project, n, files)
      if (files.failed.length) throw new Error(`A file could not be read: ${files.failed[0]}`)
      if (!files.pending.size) {
        const now = new Uint32Array(pen.getImageData(0, 0, project.width, project.height).data.buffer), was = last
        last = now
        if (was && now.every((x, k) => x === was[k])) return null
        if (!shared) return base64(now.buffer)
        last = new Uint32Array(await shared.file.write(shared.out, now.buffer))
        return true
      }
      await Promise.allSettled([...files.pending])
    }
    throw new Error('A file needed by this frame did not finish loading.')
  },
  /** Mixes the whole soundtrack; the samples are fetched piece by piece. */
  async mix(seconds: number) {
    const { buffer, missing } = await mixdown(project, assets, seconds)
    if (missing.length || !buffer) throw new Error(`A sound could not be read: ${missing[0] ?? 'all'}`)
    const left = buffer.getChannelData(0), right = buffer.getChannelData(1)
    sound = new Float32Array(left.length * 2)
    for (let i = 0; i < left.length; i++) { sound[2 * i] = left[i]!; sound[2 * i + 1] = right[i]! }
    return left.length
  },
  samples: (from: number, to: number) => base64(sound.slice(from * 2, to * 2).buffer),
}
Object.assign(window, { engine })
