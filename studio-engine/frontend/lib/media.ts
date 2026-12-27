/** Real local media: probing, waveforms, generated demo audio and synchronised playback. */
import { expand } from './compose'
import { get as idbGet } from 'idb-keyval'
import type { Asset, Project, Clip } from './types'
import { clipStart } from './frames'
import { clipGain, propAt } from './ops'
import { fadeAt } from './fx/evaluate'

export const PEAKS_PER_SEC = 40
let ctx: AudioContext | null = null
export const audioContext = () => (ctx ??= new AudioContext())
const buffers = new Map<string, Promise<AudioBuffer | null>>()

/** Original demo sounds, computed sample by sample. */
function synth(voice: string, seconds: number): AudioBuffer {
  const rate = 22050, n = Math.round(seconds * rate)
  const b = audioContext().createBuffer(1, n, rate), d = b.getChannelData(0)
  for (let i = 0; i < n; i++) {
    const t = i / rate
    if (voice === 'placeholder') d[i] = t % 0.4 < 0.22 ? 0.12 * Math.sin(2 * Math.PI * 320 * t) : 0 // obvious stand-in, not speech
    else if (voice === 'clank') d[i] = Math.exp(-t * 7) * 0.4 * (Math.sin(t * 2 * Math.PI * 523) + 0.6 * Math.sin(t * 2 * Math.PI * 1187) + 0.4 * Math.sin(t * 2 * Math.PI * 2093))
    else {
      const beat = t % 0.5, half = (t + 0.25) % 0.5
      const kick = Math.exp(-beat * 14) * Math.sin(2 * Math.PI * (48 + 60 * Math.exp(-beat * 30)) * beat)
      const tick = Math.exp(-half * 60) * Math.sin(i * 12.9898) * 0.18
      const bass = 0.14 * Math.sin(2 * Math.PI * [55, 55, 65.4, 49][Math.floor(t / 2) % 4]! * t) * (0.6 + 0.4 * Math.min(1, beat * 6))
      d[i] = 0.55 * kick + tick + bass
    }
  }
  return b
}
export async function assetBlob(a: Asset): Promise<Blob | undefined> {
  if (a.blobKey) return idbGet(a.blobKey)
  if (!a.url || a.url.startsWith('synth:')) return undefined
  return (await fetch(a.url)).blob()
}
export function audioBuffer(a: Asset): Promise<AudioBuffer | null> {
  const key = `${a.id}@${a.version}`
  let hit = buffers.get(key)
  if (!hit) {
    hit = (async () => {
      if (a.url?.startsWith('synth:')) return synth(a.url.slice(6), a.durationSec ?? 2)
      const blob = await assetBlob(a)
      return blob ? await audioContext().decodeAudioData(await blob.arrayBuffer()) : null
    })().catch(() => null)
    buffers.set(key, hit)
    // keep memory bounded
    if (buffers.size > 12) buffers.delete(buffers.keys().next().value!)
  }
  return hit
}
export function peaksOf(b: AudioBuffer): number[] {
  const d = b.getChannelData(0), per = Math.max(1, Math.floor(b.sampleRate / PEAKS_PER_SEC)), out: number[] = []
  for (let i = 0; i < d.length && out.length < 4000; i += per) {
    let m = 0
    for (let j = i; j < Math.min(d.length, i + per); j += 4) m = Math.max(m, Math.abs(d[j]!))
    out.push(Math.round(Math.min(1, m) * 100) / 100)
  }
  return out
}
export async function sha256(blob: Blob) {
  const h = await crypto.subtle.digest('SHA-256', await blob.arrayBuffer())
  return [...new Uint8Array(h)].map((b) => b.toString(16).padStart(2, '0')).join('')
}

export interface Probe { width?: number; height?: number; durationSec?: number; fps?: number; fpsAssumed?: boolean; thumb?: string; peaks?: number[] }
const once = (el: EventTarget, ok: string, ms = 6000) => new Promise<void>((res, rej) => {
  const t = setTimeout(() => rej(new Error('Timed out reading media')), ms)
  el.addEventListener(ok, () => { clearTimeout(t); res() }, { once: true })
  el.addEventListener('error', () => { clearTimeout(t); rej(new Error('This file could not be decoded')) }, { once: true })
})
function snapshot(src: CanvasImageSource, w: number, h: number) {
  const c = document.createElement('canvas'), k = 240 / Math.max(w, h)
  c.width = Math.max(1, Math.round(w * k)); c.height = Math.max(1, Math.round(h * k))
  c.getContext('2d')!.drawImage(src, 0, 0, c.width, c.height)
  return c.toDataURL('image/webp', 0.7)
}
/** Frame rate is not exposed by browsers; estimate it from decoded frame times. */
async function estimateFps(v: HTMLVideoElement): Promise<number | null> {
  if (!('requestVideoFrameCallback' in v)) return null
  const times: number[] = []
  v.muted = true
  await v.play().catch(() => {})
  await new Promise<void>((res) => {
    const stop = setTimeout(res, 900)
    const cb = (_: number, m: VideoFrameCallbackMetadata) => { times.push(m.mediaTime); if (times.length < 16) v.requestVideoFrameCallback(cb); else { clearTimeout(stop); res() } }
    v.requestVideoFrameCallback(cb)
  })
  v.pause()
  const gaps = times.slice(1).map((t, i) => t - times[i]!).filter((g) => g > 0.001).sort((a, b) => a - b)
  if (gaps.length < 4) return null
  const raw = 1 / gaps[Math.floor(gaps.length / 4)]!
  return [23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60].find((f) => Math.abs(f - raw) < 0.6) ?? Math.round(raw)
}
export async function probe(file: Blob): Promise<Probe> {
  const url = URL.createObjectURL(file), out: Probe = {}
  try {
    if (file.type.startsWith('image/')) {
      const img = new Image(); img.src = url; await img.decode()
      Object.assign(out, { width: img.naturalWidth, height: img.naturalHeight, thumb: snapshot(img, img.naturalWidth, img.naturalHeight) })
    } else {
      const v = document.createElement(file.type.startsWith('video/') ? 'video' : 'audio') as HTMLVideoElement
      v.preload = 'auto'; v.muted = true; v.src = url
      await once(v, 'loadedmetadata')
      // recorded WebM reports Infinity until it has been seeked to the end
      if (!Number.isFinite(v.duration)) { v.currentTime = 1e7; await once(v, 'durationchange'); v.currentTime = 0 }
      out.durationSec = Number.isFinite(v.duration) ? v.duration : undefined
      if (file.type.startsWith('video/')) {
        out.width = v.videoWidth; out.height = v.videoHeight
        const seeked = once(v, 'seeked'); v.currentTime = Math.min(0.5, (out.durationSec ?? 1) / 2); await seeked
        out.thumb = snapshot(v, v.videoWidth, v.videoHeight)
        const fps = await estimateFps(v)
        out.fps = fps ?? 30; out.fpsAssumed = !fps
      }
      v.removeAttribute('src')
      const buf = await audioContext().decodeAudioData(await file.arrayBuffer()).catch(() => null)
      if (buf) { out.peaks = peaksOf(buf); out.durationSec ??= buf.duration }
    }
  } finally { URL.revokeObjectURL(url) }
  return out
}

interface Bus { input: AudioNode; bands: BiquadFilterNode[]; analyser: AnalyserNode }
let bus: Bus | null = null
/** Master preview bus: three-band EQ, then a level analyser. */
export function masterBus(): Bus {
  if (bus) return bus
  const ac = audioContext()
  const bands = ([['lowshelf', 160], ['peaking', 1200], ['highshelf', 5000]] as const).map(([type, f]) => { const n = ac.createBiquadFilter(); n.type = type; n.frequency.value = f; return n })
  const analyser = ac.createAnalyser(); analyser.fftSize = 512
  bands[0]!.connect(bands[1]!).connect(bands[2]!).connect(analyser).connect(ac.destination)
  return (bus = { input: bands[0]!, bands, analyser })
}
export const setEq = (band: number, db: number) => { masterBus().bands[band]!.gain.value = db }
/** Peak of the signal currently being played, 0..1. */
export function outputLevel() {
  if (!bus) return 0
  const d = new Float32Array(bus.analyser.fftSize); bus.analyser.getFloatTimeDomainData(d)
  return d.reduce((m, v) => Math.max(m, Math.abs(v)), 0)
}
export const audibleClips = (p: Project) => expand(p).clips.filter((c) => c.assetId && ['voiceover', 'music', 'sfx', 'video'].includes(c.track) && clipGain(p, c) > 0 && c.extend !== 'freeze')
/** Place one clip on a live or offline context. `from` is the timeline second that context time t0 plays. */
export function scheduleClip(ac: BaseAudioContext, out: AudioNode, p: Project, c: Clip, buf: AudioBuffer, from: number, t0: number): AudioBufferSourceNode | null {
  const start = clipStart(p, c) / p.fps, dur = c.duration / p.fps, gain = clipGain(p, c)
  // decoding may have taken a moment, so measure from the current clock
  const elapsed = from + Math.max(0, ac.currentTime - t0)
  const skip = Math.max(0, elapsed - start), left = dur - skip
  if (left <= 0) return null
  const when = Math.max(ac.currentTime, t0 + start - from)
  let offset = c.sourceIn / c.sourceFps + skip * c.speed
  if (c.extend === 'loop') offset %= buf.duration
  if (offset >= buf.duration) return null
  const src = ac.createBufferSource(), g = ac.createGain()
  src.buffer = buf; src.playbackRate.value = c.speed; src.loop = c.extend === 'loop'
  // the same envelope as the picture: fades carried across splits, and volume keyframes, sampled 20 times a second
  const at = (sec: number) => { const local = sec * p.fps; return Math.max(0, (c.keyframes.some((k) => k.prop === 'volume') ? clipGain(p, { ...c, volume: Number(propAt(c, 'volume', local)) }) : gain) * fadeAt(c, Math.min(c.duration - 1, local))) }
  const curve = new Float32Array(Math.max(2, Math.ceil(left * 20) + 1))
  for (let i = 0; i < curve.length; i++) curve[i] = at(skip + (left * i) / (curve.length - 1))
  g.gain.setValueCurveAtTime(curve, when, left)
  let head: AudioNode = src
  const fx = c.audioFx
  if (fx) {
    for (const [type, freq, db] of [['lowshelf', 160, fx.low], ['peaking', 1200, fx.mid], ['highshelf', 5000, fx.high]] as const) if (db) { const f = ac.createBiquadFilter(); f.type = type; f.frequency.value = freq; f.gain.value = db; head = head.connect(f) }
    if (fx.compress > 0 || fx.limit) { const d = ac.createDynamicsCompressor(); d.threshold.value = fx.limit && !fx.compress ? -3 : -12 - fx.compress * 30; d.ratio.value = fx.limit && !fx.compress ? 20 : 2 + fx.compress * 10; d.knee.value = fx.limit ? 0 : 12; d.attack.value = fx.limit ? 0.001 : 0.01; head = head.connect(d) }
  }
  head.connect(g).connect(out)
  src.start(when, offset); src.stop(when + left)
  return src
}
/** The whole soundtrack rendered offline, with the same envelopes and processing as preview playback. */
export async function mixdown(p: Project, assets: Asset[], seconds: number, rate = 48000): Promise<{ buffer: AudioBuffer | null; missing: string[] }> {
  const list = audibleClips(p), missing: string[] = [], ready: [Clip, AudioBuffer][] = []
  for (const c of list) {
    const a = assets.find((x) => x.id === c.assetId && (x.brandId === p.brandId || x.brandId === 'shared'))
    const buf = a && (await audioBuffer(a))
    if (buf) ready.push([c, buf]); else if (c.track !== 'video') missing.push(c.name)
  }
  if (!ready.length) return { buffer: null, missing }
  const ac = new OfflineAudioContext(2, Math.max(1, Math.ceil(seconds * rate)), rate)
  for (const [c, buf] of ready) scheduleClip(ac, ac.destination, p, c, buf, 0, 0)
  return { buffer: await ac.startRendering(), missing }
}
/** Schedule every audible clip from `frame`. Returns a stop function. */
export function playAudio(p: Project, assets: Asset[], frame: number, onMissing?: (names: string[]) => void) {
  const ac = audioContext()
  void ac.resume()
  let stopped = false
  const nodes: AudioBufferSourceNode[] = []
  const t0 = ac.currentTime + 0.05, from = frame / p.fps
  const audible = audibleClips(p).filter((c) => clipStart(p, c) + c.duration > frame)
  void Promise.all(audible.map(async (c) => {
    const a = assets.find((x) => x.id === c.assetId && (x.brandId === p.brandId || x.brandId === 'shared'))
    const buf = a && (await audioBuffer(a))
    if (!a || (!buf && c.track !== 'video')) return c.name
    if (!buf || stopped) return null
    const n = scheduleClip(ac, masterBus().input, p, c, buf, from, t0)
    if (n) nodes.push(n)
    return null
  })).then((missing) => { const m = missing.filter(Boolean) as string[]; if (m.length && !stopped) onMissing?.(m) })
  return () => { stopped = true; nodes.forEach((n) => { try { n.stop() } catch { /* already stopped */ } n.disconnect() }) }
}
