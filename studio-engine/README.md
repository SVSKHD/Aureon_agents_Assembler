# Studio engine

The Phase 2 editor's compositor and sound mix, built as one page that `app/studio/engine.py` runs in
a headless Chromium without network. Why and how exact: `docs/58-studio-phase2.md`.

- `frontend/` is a copy of files from the editor's `src/`, **unmodified**. `SOURCES.sha256` holds
  their hashes; `tests/test_studio_engine.py` fails when one is edited. Change the editor instead, copy
  the files with its `scripts/compositor-contract.mjs --copy`, set `EDITOR` in `app/studio/engine.py`, and look at the golden files (`tests/fixtures/studio_phase2/`).
- `exchange.ts`, `exchange.worker.ts` and `cpu-canvas.ts` are ours: the file that pictures go through, and canvases
  in ordinary memory. `docs/58-studio-phase2.md`, section 6, says why.
- `main.ts` is ours: it gives the compositor its project, its files and its video frames.
- `dist/` is built (`npm ci --ignore-scripts && npm run build`) and not committed. The image target
  `studio-engine` builds it.

Use a **headless shell** (`chrome-headless-shell`, Debian's `chromium-headless-shell`), not the full Chrome: it smooths
text differently and needs a short temporary path.

What is drawn is named by a hash of the built page and the browser, so a new build draws every scene
once more and never mixes with old ones.

## Licences

| Package | Licence |
|---|---|
| three | MIT |
| idb-keyval | Apache-2.0 |
| vite (build only) | MIT |
| Geist, Geist Mono, Noto Sans Telugu, Montserrat, Baloo Tammudu 2 (`@fontsource-variable/*`), Anton, Ramabhadra (`@fontsource/*`) | SIL Open Font License 1.1 |
