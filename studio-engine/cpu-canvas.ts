/** This machine has no video card. A canvas that asks for one is drawn by a slow stand-in and copied back for every
 *  frame that is read, so all of them are kept in ordinary memory. Imported before anything makes a canvas. */
for (const kind of [HTMLCanvasElement, OffscreenCanvas]) {
  const own = kind.prototype.getContext as (type: string, o?: object) => unknown
  kind.prototype.getContext = function (this: HTMLCanvasElement & OffscreenCanvas, type: string, o?: object) {
    return own.call(this, type, type === '2d' ? { ...o, willReadFrequently: true } : o)
  } as never
}
export {}
