/** Reads and writes the one file that this page shares with the server (exchange.ts). Only a worker may do so without waiting. */
let file: { read(b: ArrayBuffer, o: { at: number }): number; write(b: ArrayBuffer | Uint8Array, o: { at: number }): number; truncate(n: number): void }
self.onmessage = async (e: MessageEvent<{ open?: { mark: string; bytes: number }; read?: { at: number; bytes: number }; write?: { at: number; data: ArrayBuffer } }>) => {
  const { open, read, write } = e.data
  try {
    if (open) {
      const dir = await navigator.storage.getDirectory(), f = await dir.getFileHandle('frames', { create: true })
      file = await (f as unknown as { createSyncAccessHandle(): Promise<typeof file> }).createSyncAccessHandle()
      file.truncate(open.bytes); file.write(new TextEncoder().encode(open.mark), { at: 0 })
      self.postMessage({ done: true })
    } else if (read) {
      const data = new ArrayBuffer(read.bytes)
      if (file.read(data, { at: read.at }) !== read.bytes) throw new Error('The picture is not complete.')
      self.postMessage({ data }, { transfer: [data] })
    } else if (write) {
      if (file.write(write.data, { at: write.at }) !== write.data.byteLength) throw new Error('The picture could not be written.')
      self.postMessage({ data: write.data }, { transfer: [write.data] })
    }
  } catch (x) { self.postMessage({ error: String(x) }) }
}
