// Reference harness: calls the unmodified Phase 2 source and nothing of its own decides a result.
import '@fontsource-variable/geist'
import '@fontsource-variable/geist-mono'
import '@fontsource-variable/noto-sans-telugu'
import { useApp } from '@phase2/src/store/app'
import { demoProjects, DEMO_ASSETS } from '@phase2/src/data/demos'
import { SEED_ASSETS, SEED_PROJECTS } from '@phase2/src/data/seed'
import { checkPackage, filesFromZip, manifestText, parseManifest } from '@phase2/src/lib/claude/manifest'
import { importPackage } from '@phase2/src/features/claude/importer'
import { parseProject, checkProject, projectSchema } from '@phase2/src/lib/schema'
import { applyPatch, impact, applyPatchSet } from '@phase2/src/lib/patch'
import { expand, precompose, insertComposition } from '@phase2/src/lib/compose'
import { lockViolations } from '@phase2/src/lib/locks'
import { renderStill } from '@phase2/src/features/export/still'
import { ExportResources } from '@phase2/src/features/export/export-resources'
import { drawSettled, loadFonts } from '@phase2/src/features/export/still'
import { mixdown } from '@phase2/src/lib/media'
import { MCP_CONTRACTS, MCP_TOOL_NAMES, jsonSchemaOf } from '@phase2/src/lib/mcp'
import { SERVICES } from '@phase2/src/lib/gateway/services'
import { EFFECTS } from '@phase2/src/lib/fx/registry'
import { z } from 'zod'

let seed = 1
Math.random = () => { seed = (seed * 48271) % 2147483647; return seed / 2147483647 }
const bytes = (b64: string) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0))
const b64 = (u: Uint8Array) => { let s = ''; for (let i = 0; i < u.length; i += 32768) s += String.fromCharCode(...u.subarray(i, i + 32768)); return btoa(s) }
const lookup = (id: string) => useApp.getState().assets.find((a) => a.id === id)
const info = (id: string) => { const a = lookup(id); return a && { durationSec: a.durationSec, kind: a.kind, brandId: a.brandId } }
const tryIt = (f: () => unknown) => { try { return { ok: f() } } catch (e) { return { error: (e as Error).message } } }
const plain = <T,>(x: T): T => JSON.parse(JSON.stringify(x))
const api = {
  seed(n: number) { seed = n },
  setAssets(list: any[]) { useApp.setState({ assets: list }) },
  data: () => plain({ projects: [...demoProjects(), ...SEED_PROJECTS], assets: [...SEED_ASSETS, ...DEMO_ASSETS], tools: MCP_TOOL_NAMES, contracts: MCP_TOOL_NAMES.map((n) => { const c = MCP_CONTRACTS[n]; return { name: n, summary: c.summary, access: c.access, execution: c.execution, capability: c.capability, errors: c.errors, ...jsonSchemaOf(n) } }), schema: z.toJSONSchema(projectSchema, { unrepresentable: 'any' }), services: SERVICES, effects: EFFECTS }),
  async sample(zip: string, brand: string, edit?: any) {
    useApp.setState({ brandId: brand, assets: [] })
    const files = filesFromZip(bytes(zip))
    let text = await manifestText(files)
    if (edit) text = JSON.stringify({ ...JSON.parse(text), ...edit })
    const check = checkPackage(files, parseManifest(text))
    const id = await importPackage(check, files)
    const s = useApp.getState()
    return plain({ project: s.projects[id]!.present, assets: s.assets, warnings: check.warnings, files: check.files })
  },
  manifest: (text: string) => tryIt(() => plain(parseManifest(text))),
  check: (p: any, assets: any[] | null) => tryIt(() => { const q = parseProject(p); checkProject(q, assets as any); return true }),
  parse: (p: any) => tryIt(() => plain(parseProject(p))),
  expand: (p: any) => plain(expand(p)),
  precompose: (p: any, ids: string[], name: string, id: string) => plain(precompose(p, ids, name, id)),
  instance: (p: any, comp: string, scene: string) => plain(insertComposition(p, comp, scene)),
  patch: (p: any, x: any) => tryIt(() => plain(applyPatch(p, x, info as any))),
  patchSet: (p: any, x: any) => tryIt(() => plain(applyPatchSet(p, x, info as any))),
  locks: (a: any, b: any) => lockViolations(a, b),
  impact: (a: any, b: any) => { const r = impact(a, b, lookup as any); return { modified: r.modified.map((s) => s.id), cached: r.cached.map((s) => s.id), audioRemix: r.audioRemix } },
  async frames(p: any, frames: number[], w: number, h: number) {
    const res = new ExportResources(), out: string[] = []
    await loadFonts(p)
    const c = document.createElement('canvas'); c.width = w; c.height = h
    const g = c.getContext('2d', { willReadFrequently: true })!
    for (const f of frames) { await drawSettled(g, p, f, res); out.push(b64(new Uint8Array(g.getImageData(0, 0, w, h).data.buffer))) }
    return { frames: out, failed: res.failed }
  },
  async sound(p: any, seconds: number) {
    const r = await mixdown(p, useApp.getState().assets, seconds)
    if (!r.buffer) return { missing: r.missing }
    const l = r.buffer.getChannelData(0), q = r.buffer.getChannelData(1), o = new Float32Array(l.length * 2)
    l.forEach((v, i) => { o[2 * i] = v; o[2 * i + 1] = q[i]! })
    return { missing: r.missing, pcm: b64(new Uint8Array(o.buffer)) }
  },
}
;(window as any).ref = api
void renderStill
;(window as any).ready = true
