// The editor's answer to the patches of golden.json, without a browser. From a checkout of the editor:
//   node .../make/patches.mjs < in.json > out.json      (make/again.py does both sides)
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
const { createServer } = await import(pathToFileURL(createRequire(`${process.cwd()}/`).resolve('vite')))
const { projects, assets, rows } = JSON.parse(readFileSync(0, 'utf8'))
const vite = await createServer({ server: { middlewareMode: true, watch: null, hmr: false }, appType: 'custom', logLevel: 'error' })
try {
  const { applyPatchSet, impact } = await vite.ssrLoadModule('/src/lib/patch.ts')
  const find = (id) => assets.find((a) => a.id === id), info = (id) => { const a = find(id); return a && { durationSec: a.durationSec, kind: a.kind, brandId: a.brandId } }
  process.stdout.write(JSON.stringify(rows.map(({ project, patches, scope }) => {
    const p = projects[project]
    try {
      const ok = applyPatchSet(p, { projectId: p.id, baseRevision: p.revision, scope, patches, estimatedTokens: 0, note: '' }, info), r = impact(p, ok, find)
      return { ok, modified: r.modified.map((s) => s.id), sound: r.audioRemix }
    } catch (e) { return { error: e.message } }
  })))
} finally { await vite.close() }
