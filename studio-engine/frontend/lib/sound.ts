/** Decoding, playing and mixing the sound of a project. The server mixes its exports with this file
 *  (docs/contracts/compositor.json), so nothing about uploads or this page belongs in it. */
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
/** Exact length of a WAV file in seconds, from its header. Null for anything else. */
export function wavSeconds(bytes: ArrayBuffer): number | null {
  const v = new DataView(bytes), tag = (o: number) => (o + 4 <= v.byteLength ? String.fromCharCode(v.getUint8(o), v.getUint8(o + 1), v.getUint8(o + 2), v.getUint8(o + 3)) : '')
  if (tag(0) !== 'RIFF' || tag(8) !== 'WAVE') return null
  let rate = 0, align = 0
  for (let o = 12; o + 8 <= v.byteLength; ) {
    const size = v.getUint32(o + 4, true)
    if (tag(o) === 'fmt ' && o + 22 <= v.byteLength) { rate = v.getUint32(o + 12, true); align = v.getUint16(o + 20, true) }
    if (tag(o) === 'data') return rate && align ? Math.floor(Math.min(size, v.byteLength - o - 8) / align) / rate : null
    o += 8 + size + (size % 2)
  }
  return null
}
/** Samples a decoded sound must have. Changing the rate can lose the last one, and a loop would then come early on every pass. */
export const wholeLength = (length: number, rate: number, seconds: number | null | undefined) => (seconds && Math.round(seconds * rate) === length + 1 ? length + 1 : length)
/** Everything is decoded at the rate of the final mix, whatever the sound device of this computer runs at. */
const MIX_RATE = 48000
async function decode(bytes: ArrayBuffer, seconds?: number): Promise<AudioBuffer> {
  const exact = wavSeconds(bytes) ?? seconds
  const buf = await new OfflineAudioContext(1, 1, MIX_RATE).decodeAudioData(bytes)
  const n = wholeLength(buf.length, buf.sampleRate, exact)
  if (n === buf.length) return buf
  const out = new AudioBuffer({ length: n, numberOfChannels: buf.numberOfChannels, sampleRate: buf.sampleRate })
  for (let c = 0; c < buf.numberOfChannels; c++) { const d = out.getChannelData(c), from = buf.getChannelData(c); d.set(from); d[n - 1] = from[buf.length - 1] ?? 0 }
  return out
}
/** Ids are only unique inside a project, so the content names a decoded file when it is known. */
export const mediaKey = (a: Asset) => `${a.brandId}/${a.contentHash ?? a.id}@${a.version}`
/** `preview`: the sound of a video's small copy will do, and spares the download of the original. */
export function audioBuffer(a: Asset, { preview = false } = {}): Promise<AudioBuffer | null> {
  const small = preview && a.proxyUrl && !a.blobKey && !a.url?.startsWith('blob:') ? a.proxyUrl : undefined, key = `${mediaKey(a)}${small ? ':small' : ''}`
  let hit = buffers.get(key)
  if (!hit) {
    hit = (async () => {
      if (a.url?.startsWith('synth:')) return synth(a.url.slice(6), a.durationSec ?? 2)
      const blob = await assetBlob(small ? { ...a, url: small } : a)
      return blob ? await decode(await blob.arrayBuffer(), a.durationSec) : null
    })().catch(() => null)
    buffers.set(key, hit)
    // keep memory bounded
    if (buffers.size > 12) buffers.delete(buffers.keys().next().value!)
  }
  return hit
}
/** Decoded sound of one session or brand is not kept for the next. */
export const forgetSound = () => buffers.clear()
export function peaksOf(b: AudioBuffer): number[] {
  const d = b.getChannelData(0), per = Math.max(1, Math.floor(b.sampleRate / PEAKS_PER_SEC)), out: number[] = []
  for (let i = 0; i < d.length && out.length < 4000; i += per) {
    let m = 0
    for (let j = i; j < Math.min(d.length, i + per); j += 4) m = Math.max(m, Math.abs(d[j]!))
    out.push(Math.round(Math.min(1, m) * 100) / 100)
  }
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
export async function mixdown(p: Project, assets: Asset[], seconds: number, rate = MIX_RATE): Promise<{ buffer: AudioBuffer | null; missing: string[] }> {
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
    const buf = a && (await audioBuffer(a, { preview: true }))
    if (!a || (!buf && c.track !== 'video')) return c.name
    if (!buf || stopped) return null
    const n = scheduleClip(ac, masterBus().input, p, c, buf, from, t0)
    if (n) nodes.push(n)
    return null
  })).then((missing) => { const m = missing.filter(Boolean) as string[]; if (m.length && !stopped) onMissing?.(m) })
  return () => { stopped = true; nodes.forEach((n) => { try { n.stop() } catch { /* already stopped */ } n.disconnect() }) }
}
