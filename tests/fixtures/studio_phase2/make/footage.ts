/** Writes footage.json: what the editor's own frames.ts and ops.ts say about random clips with speed keys and backwards footage.
 *  In the editor's repository: npx esbuild <this file> --bundle --platform=node --alias:editor=./src/lib --outfile=/tmp/f.mjs --format=esm && node /tmp/f.mjs > footage.json */
import { played, sourceSpan, sourceTime } from 'editor/frames'
import { insertFrames, maxSourceDuration, removeFrameRange, replaceSource, roomBefore, splitClip, trimClip } from 'editor/ops'
import type { Clip, Project } from 'editor/types'
let seed = 20261230
const random = () => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648 }
const pick = <T,>(a: T[]) => a[Math.floor(random() * a.length)]!, int = (a: number, b: number) => a + Math.floor(random() * (b - a + 1)), EASE = ['linear', 'hold', 'in', 'out', 'inout', 'spring', 'bounce', 'elastic', 'back', 'bezier'] as const
const cases = Array.from({ length: Number(process.argv[2] ?? 60) }, () => {
  const fps = pick([24, 25, 30, 60]), sourceFps = pick([24, 25, 29.97, 30, 60]), duration = int(2, 240), seconds = int(1000, 20000) / 1000
  const keys = random() < 0.8 ? Array.from({ length: int(1, 5) }, () => ({ prop: 'speed', frame: int(-40, duration + 40), value: int(250, 4000) / 1000, easing: pick([...EASE]), ...(random() < 0.3 ? { bezier: [0.4, 0, 0.2, 1] } : {}) })) : []
  const clip = { id: 'c', name: 'c', sceneId: 's', start: 60, duration, assetId: 'a', track: 'video', trackId: 'video', sourceFps, sourceIn: Math.round(random() * seconds * sourceFps * 1000) / 1000, speed: int(25, 400) / 100, extend: pick(['none', 'none', 'hold', 'loop'] as const), keyframes: keys, volume: 1, fadeIn: 0, fadeOut: 0, transform: { x: 50, y: 50, scale: 1, rotation: 0, opacity: 1 }, locked: false, hidden: false, ...(random() < 0.4 ? { reverse: true } : {}) } as unknown as Clip
  const p = { fps, scenes: [{ id: 's', duration: 1000 }], clips: [clip], tracks: [{ id: 'video', type: 'video', name: 'v', locked: false, hidden: false }] } as unknown as Project, info = () => ({ durationSec: seconds })
  const at = int(1, duration - 1), delta = int(-60, duration - 1), other = random() < 0.2 ? undefined : int(1000, 20000) / 1000, slim = (c: Clip) => ({ start: c.start, duration: c.duration, sourceIn: c.sourceIn, keyframes: c.keyframes })
  return { fps, seconds, clip, at, played: played(clip, at), back: played(clip, -at), span: sourceSpan(p, clip, duration), left: maxSourceDuration(p, clip, info), before: roomBefore(p, clip, info), still: insertFrames(p, 60 + at, 5, { mode: 'freeze' }, info).clips.find((c) => c.extend === 'freeze')!.sourceIn, other, replaced: (({ sourceIn, extend }) => ({ sourceIn, extend }))(replaceSource(p, 'c', 'b', other ? () => ({ durationSec: other }) : undefined, fps).clips[0]!),
    split: splitClip(p, 'c', 60 + at, info).clips.map(slim), cut: removeFrameRange(p, 60 + at, 61 + at, info).clips.map(slim), delta, trim: slim(trimClip(p, 'c', 'start', delta, info).clips[0]!) }
})
console.log(JSON.stringify(cases))
