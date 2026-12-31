/** Decoding, playing and mixing the sound of a project. The server mixes its exports with this file
 *  (docs/contracts/compositor.json), so nothing about uploads or this page belongs in it. */
import { expand } from './compose'
import { get as idbGet } from 'idb-keyval'
import type { Asset, Project, Clip } from './types'
import { clipStart, hasRamp, played } from './frames'
import { clipGain, propAt } from './ops'
import { fadeAt } from './fx/evaluate'

export const PEAKS_PER_SEC = 40
let ctx: AudioContext | null = null
export const audioContext = () => (ctx ??= new AudioContext())
const buffers = new Map<string, Promise<AudioBuffer | null>>()
/** files whose last download did not arrive, unlike those that have no sound */
const lost = new Set<string>()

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
  const r = await fetch(a.url)
  if (!r.ok) throw new Error(`${a.name} could not be loaded (${r.status}).`)
  return r.blob()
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
      let bytes: ArrayBuffer | undefined
      // a file that did not arrive is asked for again the next time; one that arrived without sound is remembered as that
      try { bytes = await (await assetBlob(small ? { ...a, url: small } : a))?.arrayBuffer() } catch { lost.add(key); if (buffers.get(key) === hit) buffers.delete(key); return null }
      lost.delete(key)
      return bytes ? await decode(bytes, a.durationSec) : null
    })().catch(() => null)
    buffers.set(key, hit)
    // keep memory bounded
    if (buffers.size > 12) buffers.delete(buffers.keys().next().value!)
  }
  return hit
}
/** Decoded sound of one session or brand is not kept for the next. */
export const forgetSound = () => { buffers.clear(); lost.clear() }
export function peaksOf(b: AudioBuffer): number[] {
  const d = b.getChannelData(0), per = Math.max(1, Math.floor(b.sampleRate / PEAKS_PER_SEC)), out: number[] = []
  for (let i = 0; i < d.length && out.length < 4000; i += per) {
    let m = 0
    for (let j = i; j < Math.min(d.length, i + per); j += 4) m = Math.max(m, Math.abs(d[j]!))
    out.push(Math.round(Math.min(1, m) * 100) / 100)
  }
  return out
}

interface Bus { /** the sum of all tracks, as it is exported: the equaliser of the preview comes after it */ input: AudioNode; bands: BiquadFilterNode[]; analyser: AnalyserNode }
let bus: Bus | null = null
/** Master preview bus: three-band EQ, then a level analyser. */
export function masterBus(): Bus {
  if (bus) return bus
  const ac = audioContext()
  const bands = ([['lowshelf', 160], ['peaking', 1200], ['highshelf', 5000]] as const).map(([type, f]) => { const n = ac.createBiquadFilter(); n.type = type; n.frequency.value = f; return n })
  const analyser = ac.createAnalyser(); analyser.fftSize = 512
  const input = ac.createGain()
  input.connect(bands[0]!).connect(bands[1]!).connect(bands[2]!).connect(analyser).connect(ac.destination)
  return (bus = { input, bands, analyser })
}
export const setEq = (band: number, db: number) => { masterBus().bands[band]!.gain.value = db }
/** Peak of the signal currently being played, 0..1. */
export function outputLevel() {
  if (!bus) return 0
  const d = new Float32Array(bus.analyser.fftSize); bus.analyser.getFloatTimeDomainData(d)
  return d.reduce((m, v) => Math.max(m, Math.abs(v)), 0)
}
export const audibleClips = (p: Project) => expand(p).clips.filter((c) => c.assetId && ['voiceover', 'music', 'sfx', 'video'].includes(c.track) && clipGain(p, c) > 0 && c.extend !== 'freeze')
/** `seconds` of sound read from where `place` says each timeline frame begins, in seconds of the file. The pitch follows the speed, as on tape. `to`: samples a second of the result. */
export function warp(data: Float32Array, rate: number, fps: number, from: number, seconds: number, place: (frame: number) => number, loop: boolean, to = rate): Float32Array<ArrayBuffer> {
  const out = new Float32Array(Math.max(1, Math.ceil(seconds * to - 1e-6))), n = data.length, per = to / fps, first = from * to
  let frame = Math.floor(first / per + 1e-9), a = place(frame) * rate, b = place(frame + 1) * rate
  for (let i = 0; i < out.length; i++) {
    let x = (first + i) / per - frame
    while (x >= 1) { frame++; x--; a = b; b = place(frame + 1) * rate }
    let at = a + (b - a) * x
    if (loop) at = ((at % n) + n) % n
    const j = Math.floor(at), k = at - j
    if (j < 0 || j >= n) continue
    const next = j + 1 < n ? data[j + 1]! : loop ? data[0]! : 0
    out[i] = data[j]! + (next - data[j]!) * k
  }
  return out
}
/** Sound read at another speed with its own pitch: short pieces of the file, each laid over the last where the two fit best (WSOLA).
 *  Gives the samples in order, a block at a time. `first`: the sample of the clip it begins with, `to` samples a second. All channels are cut at the same places. */
export function stretcher(channels: Float32Array[], rate: number, fps: number, first: number, place: (frame: number) => number, back: boolean, loop: boolean, to = rate): (count: number) => Float32Array<ArrayBuffer>[] {
  const H = Math.round(to * 0.02), reach = Math.round(to * 0.012), step = (back ? -1 : 1) * (rate / to), size = channels[0]!.length, K = channels.length, COARSE = 6
  const read = (d: Float32Array, at: number) => { if (loop) at = ((at % size) + size) % size; const j = Math.floor(at), k = at - j; if (j < 0 || j >= size) return 0; const a = d[j]!, b = j + 1 < size ? d[j + 1]! : loop ? d[0]! : 0; return a + (b - a) * k }
  const mono = (at: number) => { let s = 0; for (const d of channels) s += read(d, at); return s / K }
  const rise = Float32Array.from({ length: H }, (_, i) => 0.5 - 0.5 * Math.cos((Math.PI * i) / H)), want = new Float32Array(H)
  let pos = first, piece = Math.floor(first / H), middle = place((piece * H * fps) / to) * rate, next = 0
  /** Where the piece after this one is taken from: near its due place, where it goes on from this one. */
  const follow = () => {
    const due = place(((piece + 1) * H * fps) / to) * rate
    let loud = 0
    for (let i = 0; i < H; i++) { want[i] = mono(middle + step * i); loud += want[i]! * want[i]! }
    if (loud < 1e-7 * H) return due
    const fit = (o: number, by: number) => { let s = 0, e = 1e-9; for (let i = 0; i < H; i += by) { const v = mono(due + step * (o - H + i)); s += v * want[i]!; e += v * v } return s / Math.sqrt(e) }
    let best = 0, most = fit(0, COARSE)
    for (let o = -reach; o <= reach; o += COARSE) { const f = fit(o, COARSE); if (f > most) { most = f; best = o } }
    const near = best; most = -Infinity
    for (let o = near - COARSE + 1; o < near + COARSE; o++) { const f = fit(o, 2); if (f > most) { most = f; best = o } }
    return due + step * best
  }
  next = follow()
  return (count) => {
    const out = channels.map(() => new Float32Array(count))
    for (let i = 0; i < count; i++, pos++) {
      if (pos >= (piece + 1) * H) { piece++; middle = next; next = follow() }
      const x = pos - piece * H, up = rise[x]!
      for (let c = 0; c < K; c++) out[c]![i] = read(channels[c]!, middle + step * x) * (1 - up) + read(channels[c]!, next + step * (x - H)) * up
    }
    return out
  }
}
/** Whether a clip is heard at another speed with its own pitch. */
export const keepsPitch = (c: Clip) => !!c.keepPitch && (c.speed !== 1 || hasRamp(c))
/** Something that plays and can be stopped. */
export interface Playing { stop(): void; disconnect(): void }
/** Makes the sound that is due before a second of the context's clock. False when all of it is made. */
export type Fill = (until: number) => boolean
/** Seconds of bent sound made at a time: a long clip neither holds up the page nor fills the memory. */
export const BLOCK = 2
/** The same while it plays. Short, because the page stands still meanwhile; three of them lie ready. */
const LIVE = 0.5
/** Seconds in which a sound that keeps its pitch rises and falls at its ends: where a layer is cut, the two parts are not made of the same pieces and would click. */
const EDGE = 0.003
/** The sound of a clip that changes speed, keeps its pitch or runs backwards. `when`: the moment on the context's clock that plays `skip` seconds into the clip.
 *  Every block begins on a whole sample of the context and is read from the exact place of its samples, so the joints cannot be heard. */
function bent(ac: BaseAudioContext, into: AudioNode, p: Project, c: Clip, buf: AudioBuffer, when: number, skip: number, seconds: number, feed?: (fill: Fill) => void): Playing {
  const at = c.sourceIn / c.sourceFps, dir = c.reverse ? -1 : 1, place = (f: number) => at + (dir * played(c, f)) / p.fps
  const rate = ac.sampleRate, end = Math.ceil((when + seconds) * rate - 1e-6), offline = ac instanceof OfflineAudioContext, size = Math.round((offline ? BLOCK : LIVE) * rate), live = new Set<AudioBufferSourceNode>()
  const begins = Math.ceil(when * rate - 1e-6), edge = Math.round(EDGE * rate)
  let next = begins, stopped = false, timer: ReturnType<typeof setTimeout> | undefined
  const stretch = keepsPitch(c) ? stretcher(Array.from({ length: buf.numberOfChannels }, (_, i) => buf.getChannelData(i)), buf.sampleRate, p.fps, Math.max(0, Math.round((skip + next / rate - when) * rate)), place, dir < 0, c.extend === 'loop', rate) : null
  const make = () => {
    const from = next, n = Math.min(size, end - from), begin = from / rate; next += n
    const out = ac.createBuffer(buf.numberOfChannels, n, rate)
    if (stretch) stretch(n).forEach((d, i) => { for (let k = 0; k < edge; k++) for (const at of [begins + k - from, end - 1 - k - from]) if (at >= 0 && at < n) d[at]! *= (k + 0.5) / edge; out.copyToChannel(d, i) })
    else for (let i = 0; i < buf.numberOfChannels; i++) out.copyToChannel(warp(buf.getChannelData(i), buf.sampleRate, p.fps, skip + begin - when, n / rate, place, c.extend === 'loop', rate), i)
    const src = ac.createBufferSource(); src.buffer = out; src.connect(into); live.add(src)
    // the work took time: what should have sounded meanwhile is left out, so that the rest is in its place
    const late = offline || ac.currentTime <= begin ? 0 : ac.currentTime + 0.01 - begin
    src.onended = () => { live.delete(src); src.disconnect(); if (!feed && !stopped) fill(ac.currentTime + 3 * LIVE) }
    src.start(begin + late, Math.min(late, n / rate))
  }
  const fill: Fill = (until) => { while (!stopped && next < end && next / rate < until) make(); return next < end }
  if (feed) feed(fill)
  // without anyone to ask for more, a file gets everything at once
  else if (offline) fill(Infinity)
  else {
    // a sound is begun shortly before it is due, its first block alone; from then on the end of each makes the next
    const soon = when - ac.currentTime - 2 * LIVE, begin = () => { fill(when + LIVE); timer = setTimeout(() => fill(when + 3 * LIVE), 0) }
    if (soon > 0) timer = setTimeout(begin, soon * 1000); else begin()
  }
  return { stop: () => { stopped = true; clearTimeout(timer); for (const s of live) s.stop() }, disconnect: () => { for (const s of live) s.disconnect(); live.clear() } }
}
/** Place one clip on a live or offline context. `from` is the timeline second that context time t0 plays. `feed` gets the way to ask for more of a bent sound. */
export function scheduleClip(ac: BaseAudioContext, out: AudioNode, p: Project, c: Clip, buf: AudioBuffer, from: number, t0: number, feed?: (fill: Fill) => void): Playing | null {
  const start = clipStart(p, c) / p.fps, dur = c.duration / p.fps, gain = clipGain(p, c)
  // decoding may have taken a moment, so measure from the current clock
  const elapsed = from + Math.max(0, ac.currentTime - t0)
  const skip = Math.max(0, elapsed - start), left = dur - skip
  if (left <= 0) return null
  const when = Math.max(ac.currentTime, t0 + start - from)
  const bend = !!c.reverse || hasRamp(c) || keepsPitch(c)
  let offset = bend ? 0 : c.sourceIn / c.sourceFps + skip * c.speed
  if (c.extend === 'loop') offset %= buf.duration
  if (offset >= buf.duration) return null
  const src = bend ? null : ac.createBufferSource(), g = ac.createGain(), first = src ?? ac.createGain()
  if (src) { src.buffer = buf; src.playbackRate.value = c.speed; src.loop = c.extend === 'loop' }
  // the same envelope as the picture: fades carried across splits, and volume keyframes, sampled 20 times a second
  const at = (sec: number) => { const local = sec * p.fps; return Math.max(0, (c.keyframes.some((k) => k.prop === 'volume') ? clipGain(p, { ...c, volume: Number(propAt(c, 'volume', local)) }) : gain) * fadeAt(c, Math.min(c.duration - 1, local))) }
  const curve = new Float32Array(Math.max(2, Math.ceil(left * 20) + 1))
  for (let i = 0; i < curve.length; i++) curve[i] = at(skip + (left * i) / (curve.length - 1))
  g.gain.setValueCurveAtTime(curve, when, left)
  let head: AudioNode = first
  const fx = c.audioFx
  if (fx) {
    for (const [type, freq, db] of [['lowshelf', 160, fx.low], ['peaking', 1200, fx.mid], ['highshelf', 5000, fx.high]] as const) if (db) { const f = ac.createBiquadFilter(); f.type = type; f.frequency.value = freq; f.gain.value = db; head = head.connect(f) }
    if (fx.compress > 0 || fx.limit) { const d = ac.createDynamicsCompressor(); d.threshold.value = fx.limit && !fx.compress ? -3 : -12 - fx.compress * 30; d.ratio.value = fx.limit && !fx.compress ? 20 : 2 + fx.compress * 10; d.knee.value = fx.limit ? 0 : 12; d.attack.value = fx.limit ? 0.001 : 0.01; head = head.connect(d) }
  }
  head = head.connect(g)
  const pan = p.tracks.find((t) => t.id === c.trackId)?.pan
  if (pan) {
    const n = ac.createStereoPanner(); n.pan.value = pan
    // one channel is panned as two alike: otherwise it would lose 3 dB as soon as it leaves the middle
    n.channelCount = 2; n.channelCountMode = 'explicit'
    head = head.connect(n)
  }
  head.connect(out)
  if (!src) return bent(ac, first, p, c, buf, when, skip, left, feed)
  src.start(when, offset); src.stop(when + left)
  return src
}
/** The whole soundtrack rendered offline, with the same envelopes and processing as preview playback. */
export async function mixdown(p: Project, assets: Asset[], seconds: number, rate = MIX_RATE): Promise<{ buffer: AudioBuffer | null; missing: string[] }> {
  const list = audibleClips(p), missing: string[] = [], ready: [Clip, AudioBuffer][] = []
  for (const c of list) {
    const a = assets.find((x) => x.id === c.assetId && (x.brandId === p.brandId || x.brandId === 'shared'))
    const buf = a && (await audioBuffer(a))
    if (buf) ready.push([c, buf]); else if (c.track !== 'video' || !a || lost.has(mediaKey(a))) missing.push(c.name)
  }
  if (!ready.length) return { buffer: null, missing }
  const ac = new OfflineAudioContext(2, Math.max(1, Math.ceil(seconds * rate)), rate)
  // bent sound is made while the mix goes along, where the browser can wait for it (Firefox cannot)
  let fills: Fill[] = [], failed: unknown = null
  const more = (now: number) => { fills = fills.filter((f) => f(now + 2 * BLOCK)) }, waits = typeof ac.suspend === 'function'
  for (const [c, buf] of ready) scheduleClip(ac, ac.destination, p, c, buf, 0, 0, waits ? (f) => fills.push(f) : undefined)
  more(0)
  if (fills.length) for (let t = BLOCK; t < seconds; t += BLOCK) void ac.suspend(t).then(() => { try { more(t) } catch (e) { fills = []; failed = e } return ac.resume() }, () => { /* the last moment of the file: everything is made */ })
  const buffer = await ac.startRendering()
  if (failed) throw failed
  return { buffer, missing }
}
/** Schedule every audible clip from `frame`. Returns a stop function. `to`: where a clip is heard, when not directly on the master bus. */
export function playAudio(p: Project, assets: Asset[], frame: number, onMissing?: (names: string[]) => void, to?: (c: Clip) => AudioNode) {
  const ac = audioContext()
  void ac.resume()
  let stopped = false
  const nodes: Playing[] = []
  const t0 = ac.currentTime + 0.05, from = frame / p.fps
  const audible = audibleClips(p).filter((c) => clipStart(p, c) + c.duration > frame)
  void Promise.all(audible.map(async (c) => {
    const a = assets.find((x) => x.id === c.assetId && (x.brandId === p.brandId || x.brandId === 'shared'))
    const buf = a && (await audioBuffer(a, { preview: true }))
    if (!a || (!buf && (c.track !== 'video' || lost.has(mediaKey(a)) || lost.has(`${mediaKey(a)}:small`)))) return c.name
    if (!buf || stopped) return null
    const n = scheduleClip(ac, to?.(c) ?? masterBus().input, p, c, buf, from, t0)
    if (n) nodes.push(n)
    return null
  })).then((missing) => { const m = missing.filter(Boolean) as string[]; if (m.length && !stopped) onMissing?.(m) })
  return () => { stopped = true; nodes.forEach((n) => { try { n.stop() } catch { /* already stopped */ } n.disconnect() }) }
}
