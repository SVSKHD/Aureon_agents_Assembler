/** Renders 3D layers for the compositor: one WebGL context, one cached graph per layer. */
import type { Clip, Project } from '../types'
import type { Loader } from './resources'
import type { Marker3D } from './compositor'
import { Assets3D, applyState, buildGraph, cameraOf, graphKey, makeCamera, makeRenderer, project3d, type Graph } from './scene3d'

const MAX_GRAPHS = 8
export class Stage3D {
  private renderer = makeRenderer()
  private assets: Assets3D
  private graphs = new Map<string, { key: string; graph: Graph; out: HTMLCanvasElement }>()
  constructor(loader: Loader) { this.assets = new Assets3D(loader) }
  render(p: Project, c: Clip, local: number, w: number, h: number): { canvas: HTMLCanvasElement; markers: Marker3D[] } {
    const spec = c.scene3d!, id = `${p.id}:${c.id}`
    let entry = this.graphs.get(id)
    const key = graphKey(spec, this.assets.stamp)
    if (!entry || entry.key !== key) {
      entry?.graph.dispose()
      entry = { key, graph: buildGraph(this.renderer, spec, p, this.assets), out: entry?.out ?? document.createElement('canvas') }
      this.graphs.delete(id); this.graphs.set(id, entry)
      if (this.graphs.size > MAX_GRAPHS) { const first = this.graphs.keys().next().value!; this.graphs.get(first)!.graph.dispose(); this.graphs.delete(first) }
    }
    const anchors = applyState(entry.graph, c, spec, local, p.fps)
    const cam = cameraOf(c, spec, local), camera = makeCamera(cam, w / h)
    this.renderer.setSize(w, h, false)
    this.renderer.toneMappingExposure = spec.exposure
    this.renderer.render(entry.graph.scene, camera)
    const out = entry.out
    if (out.width !== w || out.height !== h) { out.width = w; out.height = h }
    const g = out.getContext('2d')!
    g.clearRect(0, 0, w, h); g.drawImage(this.renderer.domElement, 0, 0)
    return { canvas: out, markers: project3d(anchors, camera, spec.overlay) }
  }
}
