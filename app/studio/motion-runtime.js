/* Runs a motion graphic (HTML, CSS and JavaScript in the HyperFrames composition format) by the clock of whoever
 * shows it: every moment can be asked for in any order and always looks the same. It is put in front of the page's
 * own code. Studio's preview (src/lib/graphics/preview.ts) sets the same moments from outside, without scripts. */
(() => {
  'use strict'
  const values = window.__values || {}, EPOCH = Date.UTC(2027, 0, 1), RealDate = Date
  const nextFrame = window.requestAnimationFrame.bind(window)
  let now = 0, asked = 0, waiting = new Map(), seed = 0x2f6e2b1
  // --- time and chance belong to the frame -----------------------------------------------------------------
  window.requestAnimationFrame = (f) => { waiting.set(++asked, f); return asked }
  window.cancelAnimationFrame = (id) => { waiting.delete(id) }
  performance.now = () => now
  class FrameDate extends RealDate { constructor(...a) { if (a.length) super(...a); else super(EPOCH + now) } static now() { return EPOCH + now } }
  window.Date = FrameDate
  Math.random = () => { seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296 }
  // --- values ----------------------------------------------------------------------------------------------
  const declared = () => { try { const d = JSON.parse(document.documentElement.getAttribute('data-composition-variables') || '[]'); return Array.isArray(d) ? d : [] } catch { return [] } }
  const all = () => ({ ...Object.fromEntries(declared().map((v) => [v.id, v.default])), ...values })
  window.__hyperframes = { ...window.__hyperframes, getVariables: all }
  window.__timelines = window.__timelines || {}
  /** Text, colours and numbers need no script: `data-var="title"` and `var(--accent)`. */
  const bind = () => {
    const v = all()
    for (const [k, x] of Object.entries(v)) if (['string', 'number'].includes(typeof x) && /^[A-Za-z][\w-]*$/.test(k)) document.documentElement.style.setProperty(`--${k}`, String(x))
    for (const el of document.querySelectorAll('[data-var]')) { const x = v[el.dataset.var]; if (x !== undefined && typeof x !== 'object') el.textContent = String(x) }
  }
  // --- a moment --------------------------------------------------------------------------------------------
  const known = new Map(), num = (el, k, or) => { const n = parseFloat(el.getAttribute(k)); return Number.isFinite(n) ? n : or }
  /** When the part begins that an element belongs to: its animations count from there. */
  const begins = (el) => { const part = el && el.closest ? el.closest('[data-start]') : null; return part ? num(part, 'data-start', 0) + begins(part.parentElement) : 0 }
  const moment = (t) => {
    for (const el of document.querySelectorAll('[data-start]')) {
      const a = begins(el), long = num(el, 'data-duration', Infinity)
      if (!el.hasAttribute('data-composition-id')) el.style.visibility = t >= a - 1e-6 && t < a + long - 1e-6 ? 'inherit' : 'hidden'
    }
    for (const line of Object.values(window.__timelines)) if (line && typeof line.seek === 'function') { if (typeof line.pause === 'function') line.pause(); line.seek(t, false) }
    for (const a of document.getAnimations()) if (!known.has(a)) known.set(a, begins(a.effect && a.effect.target))
    for (const [a, from] of known) { try { a.pause(); a.currentTime = (t - from) * 1000 } catch { known.delete(a) } }
    window.dispatchEvent(new CustomEvent('seek', { detail: { time: t } }))
  }
  const seek = async (t) => {
    now = Math.max(0, t) * 1000
    const due = waiting; waiting = new Map(); for (const f of due.values()) f(now)
    moment(Math.max(0, t))
    await new Promise((done) => nextFrame(() => done()))
  }
  let ready = false
  const start = async () => {
    bind()
    const root = document.querySelector('[data-composition-id]')
    if (!root) throw new Error('No element has data-composition-id.')
    // a font that is only used later must be there before the first picture
    await Promise.all([...document.fonts].map((f) => f.load().catch(() => 0))); await document.fonts.ready
    await Promise.all([...document.images].map((i) => i.decode().catch(() => 0)))
    await seek(0); ready = true
  }
  window.motion = { seek, get ready() { return ready }, size: () => { const r = document.querySelector('[data-composition-id]'); return { width: num(r, 'data-width', null), height: num(r, 'data-height', null), seconds: num(r, 'data-duration', null) } }, variables: declared }
  const begin = () => start().catch((e) => { setTimeout(() => { throw e }) })
  if (document.readyState === 'complete') void begin(); else window.addEventListener('load', () => void begin(), { once: true })
})()
