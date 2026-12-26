// Runs course-pack JavaScript / TypeScript exercises for scripts/validate_learning_packs.py, with
// the same console.log formatting as the app's sandbox (strings as is, other values as JSON).
// stdin: {"jobs": [{"id", "kind": "output"|"tests", "code", "tests"?, "ts"?}]}; stdout: results.
// TypeScript: node:module stripTypeScriptTypes (Node >= 22.13), erasable syntax only.
import { stripTypeScriptTypes } from 'node:module'
const input = JSON.parse(await new Promise((r) => { let s = ''; process.stdin.on('data', (c) => (s += c)); process.stdin.on('end', () => r(s)) }))
function fmt(v) {
  if (typeof v === 'string') return v
  if (v === undefined) return 'undefined'
  if (typeof v === 'function') return '[Function]'
  try { const s = JSON.stringify(v); return s === undefined ? String(v) : s } catch { return String(v) }
}
const out = {}
for (const job of input.jobs) {
  const lines = []
  const con = { log: (...a) => lines.push(a.map(fmt).join(' ')) }
  con.info = con.warn = con.error = con.log
  const tests = job.tests || []
  const r = {}
  try {
    const code = job.ts ? stripTypeScriptTypes(job.code, { mode: 'strip' }) : job.code
    const body = code + '\n;return [' + tests.map((t) => `(function () { try { return !!(${job.ts ? stripTypeScriptTypes(t, { mode: 'strip' }) : t}) } catch (e) { return false } })()`).join(',') + ']'
    const passed = new Function('console', body)(con)
    if (tests.length) r.passed = passed
  } catch (e) {
    r.error = (e && e.name ? e.name + ': ' : '') + (e && e.message ? e.message : String(e))
    if (tests.length) r.passed = tests.map(() => false)
  }
  await new Promise((res) => setTimeout(res, 250))
  r.output = lines.join('\n')
  out[job.id] = r
}
process.stdout.write(JSON.stringify(out))
