# Golden files of the Phase 2 editor

Every answer here was given by the editor's own, unmodified code (the ZIP of Phase 2, SHA-256
`35d33a8c...a9af`), run in a headless browser. The tests compare Studio with them; they need neither
the editor nor a browser.

| File | What it holds |
|---|---|
| `projects.json` | the editor's demo projects of Studio's brands, with their assets' lengths |
| `golden.json` | 500 random patches with the editor's result or refusal, document and manifest checks, unfolded compositions |
| `frames.bin` | 5 frames of `demo-svskhd`, 108 x 192 RGBA, zlib |
| `claude-project.json`, `sample-project.json` | the editor's sample package and what its importer makes of it |
| `footage.json` | 60 clips with speed keys and backwards footage: places in the file, cuts and trims, made by `make/footage.ts` from the editor of the `spasta_studio` repository |
| `services.json` | the names in the editor's `services.ts` |

`docs/studio-phase2-mcp-tools.json` and two files in `app/studio/` (`effects-registry.json`,
`creative-project-v5.schema.json`) come from the same run.

## Making them again

The answers to the patches alone, for a newer editor: `make/again.py`. On 31 December 2026 it changed 26 of 500, all of them cuts
through a layer with word times: the parts keep every word since then.

Everything:

Only when the editor changes. Copy `make/main.ts`, `index.html` and `vite.config.mjs` beside a
checkout of the editor with its packages installed, build, and run `make/make.py` (its first lines
say how; `CHROME` names the browser). Look at every difference before committing it: each is a change of
the contract.
