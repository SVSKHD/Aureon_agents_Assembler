# Spasta Studio: motion graphics made of HTML

A comparison, a counter, steps or a myth and its answer, written as a page of HTML and CSS, drawn as
a video of the project. Templates come with the editor; AI agents write new ones. Code:
`app/studio/motion.py`, `app/studio/motion-runtime.js`, `app/api/v1/studio_motion.py`.

## The format

The one of HyperFrames compositions, so what agents have learned to write for it works here. None of
its code is used.

```html
<html data-composition-variables='[{"id":"title","type":"string","label":"Title","default":"Protein"}]'>
  <body>
    <div data-composition-id="main" data-width="1080" data-height="1920" data-duration="6">
      <h1 data-var="title"></h1>
      <p data-start="2" data-duration="3">Comes after two seconds</p>
```

- **Time**: CSS animations and `element.animate()` run by the video's clock; inside `data-start` they
  count from there. A timeline with `seek(seconds)` in `window.__timelines` follows too. `Date`,
  `performance.now`, `requestAnimationFrame` and `Math.random` give the same in every run. Code
  that needs more listens to the window's `seek` event.
- **Values**: `data-composition-variables` declares them. `data-var="title"` shows one, `var(--title)`
  uses one in CSS, `window.__hyperframes.getVariables()` gives all.
- **A number that runs up**: register `--n` with `@property` as an integer, put its end on the element
  (`--n: var(--share)`) and only `from { --n: 0 }` in the keyframes. A variable inside a keyframe of a
  registered property is not followed.
- **Everything is in the page.** It has no network. Pictures stand in it as `data:`. The editor's
  fonts are there: `Geist Variable`, `Montserrat Variable`, `Anton`, `Baloo Tammudu 2 Variable`,
  `Noto Sans Telugu Variable`, `Ramabhadra`. `<video>`, `<audio>` and frames do not work.
- At most 200 kB, 60 seconds, 3840 pixels. The result fills its picture; it is not transparent.

GSAP is not part of Studio (its licence excludes tools like this one). A page that brings its own
copy works; whoever adds it answers for the licence.

## From a page to a file

`POST .../motions` checks the page as text and queues a `motion` job in the `media` lane. The worker
opens it in the headless browser of the drawing engine, asks for every frame, and encodes H.264.
The file is an asset of the project with the role `scene`. Page and values stay with it
(`GET .../motions/{asset_id}`), so a wrong number is corrected by sending the same page with other
values. The same page with the same values is one file and is not drawn twice.

Only this file is drawn again. Blender scenes, footage and the other parts of the export stay.

## Trust

The page comes from people and models. It runs only

- for a limited time (120 s and 1.5 s for each frame, 45 minutes at most) and with 300 MB to write,
  because exports wait in the same lane; all frames together may have as many pixels as a minute of
  a 1080 × 1920 reel at 60 fps. A page that is too heavy or fails is refused and not tried again;
- on the server in a browser without network, profile, environment or files (docs/58), in the worker's
  container without rights;
- in the editor not at all: the preview is a frame without scripts, and Studio sets the time of its CSS
  animations from outside. A page that moves by its own code is shown there without it.

The API never runs it. The check for foreign addresses is there to tell people early, not for safety.

## Switching it on

`STUDIO_MOTION_ENABLED=true` with `STUDIO_ENGINE_DIR` (docs/58). It does not need
`STUDIO_COMPOSITOR_ENABLED`. Off: the list says `enabled: false`, and nothing new is drawn.
