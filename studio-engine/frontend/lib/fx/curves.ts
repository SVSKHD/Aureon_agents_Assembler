/** Tone curves. The points travel as text, "input,output input,output", from 0 to 255; the line between them never overshoots. */
export type CurvePoint = [number, number]
export const CURVE_POINTS = 16
export const FLAT_CURVE = '0,0 255,255'
/** The points of a curve, in order. Text that is no curve is the straight line. */
export function readCurve(text: string): CurvePoint[] {
  const at = new Map<number, number>()
  for (const part of text.trim().split(/\s+/).slice(0, CURVE_POINTS)) {
    const m = /^(\d{1,3}),(\d{1,3})$/.exec(part)
    if (m) at.set(Math.min(255, Number(m[1])), Math.min(255, Number(m[2])))
  }
  const list = [...at.entries()].sort((a, b) => a[0] - b[0])
  return list.length > 1 ? list : [[0, 0], [255, 255]]
}
export const writeCurve = (points: CurvePoint[]) => [...points].sort((a, b) => a[0] - b[0]).map((p) => `${Math.round(p[0])},${Math.round(p[1])}`).join(' ')
export const isFlat = (text: string) => readCurve(text).every(([x, y]) => x === y) && readCurve(text)[0]![0] === 0 && readCurve(text).at(-1)![0] === 255
/** Output (0..255, not rounded) at 256 inputs: a monotone cubic through the points, level outside them. */
export function curveValues(points: CurvePoint[]): Float64Array {
  const n = points.length, out = new Float64Array(256), step = points.slice(1).map((p, i) => (p[1] - points[i]![1]) / (p[0] - points[i]![0]))
  const slope = points.map((_, i) => {
    const a = step[i - 1], b = step[i]
    if (a === undefined || b === undefined) return a ?? b ?? 0
    return a * b <= 0 ? 0 : (2 * a * b) / (a + b) // the harmonic mean keeps every stretch within its two ends
  })
  let k = 0
  for (let x = 0; x < 256; x++) {
    if (x <= points[0]![0]) { out[x] = points[0]![1]; continue }
    if (x >= points[n - 1]![0]) { out[x] = points[n - 1]![1]; continue }
    while (x > points[k + 1]![0]) k++
    const [x0, y0] = points[k]!, [x1, y1] = points[k + 1]!, w = x1 - x0, t = (x - x0) / w, s = 1 - t
    out[x] = y0 * s * s * (1 + 2 * t) + y1 * t * t * (3 - 2 * t) + w * t * s * (slope[k]! * s - slope[k + 1]! * t)
  }
  return out
}
export interface CurveTable { key: string; data: Uint8Array<ArrayBuffer> }
const tables = new Map<string, CurveTable>()
/** Red, green and blue after the common curve, and brightness in the fourth place. Null when nothing would change. */
export function curveTable(master: string, red: string, green: string, blue: string, luma: string): CurveTable | null {
  const all = [red, green, blue, luma]
  if (isFlat(master) && all.every(isFlat)) return null
  const key = [master, ...all].join('|')
  let hit = tables.get(key)
  if (!hit) {
    const base = curveValues(readCurve(master)), own = all.map((x) => curveValues(readCurve(x))), data = new Uint8Array(1024)
    const read = (c: Float64Array, x: number) => { const i = Math.min(254, Math.floor(x)); return c[i]! + (c[i + 1]! - c[i]!) * (x - i) }
    for (let i = 0; i < 256; i++) { for (let c = 0; c < 3; c++) data[i * 4 + c] = Math.round(read(own[c]!, base[i]!)); data[i * 4 + 3] = Math.round(own[3]![i]!) }
    hit = { key, data }
    tables.set(key, hit)
    if (tables.size > 60) tables.delete(tables.keys().next().value!)
  }
  return hit
}
