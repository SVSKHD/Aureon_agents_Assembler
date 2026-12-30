/** Pictures go to and from the server through one file of the browser's private file area, which the server finds by its
 *  mark. As text through the debugging pipe the same picture takes about ten times as long. One question at a time. */
export class Exchange {
  private worker = new Worker(new URL('./exchange.worker.ts', import.meta.url), { type: 'module' })
  private line: Promise<unknown> = Promise.resolve()
  private ask(what: object, transfer: Transferable[] = []): Promise<ArrayBuffer> {
    const next = this.line.then(() => new Promise<ArrayBuffer>((ok, no) => {
      this.worker.onmessage = (e: MessageEvent<{ data: ArrayBuffer; error?: string }>) => (e.data.error ? no(new Error(e.data.error)) : ok(e.data.data))
      this.worker.onerror = (e) => no(new Error(e.message))
      this.worker.postMessage(what, transfer)
    }))
    this.line = next.catch(() => {})
    return next
  }
  open(mark: string, bytes: number) { return this.ask({ open: { mark, bytes } }) }
  read(at: number, bytes: number) { return this.ask({ read: { at, bytes } }) }
  /** The memory comes back with the answer. */
  write(at: number, data: ArrayBuffer) { return this.ask({ write: { at, data } }, [data]) }
}
