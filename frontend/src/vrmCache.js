let cachedVrmPromise = null
let lastProgress = 0
const progressListeners = new Set()

function notifyProgress(pct) {
  lastProgress = pct
  for (const fn of progressListeners) {
    fn(pct)
  }
}

export function fetchVrmBuffer(onProgress) {
  if (onProgress) {
    if (lastProgress > 0) onProgress(lastProgress)
    progressListeners.add(onProgress)
  }

  if (!cachedVrmPromise) {
    cachedVrmPromise = (async () => {
      const response = await fetch('/model.vrm')
      if (!response.ok) throw new Error(`HTTP ${response.status}`)

      const total = Number(response.headers.get('Content-Length') || 0)
      if (!response.body || !total) {
        const buf = await response.arrayBuffer()
        notifyProgress(100)
        return buf
      }

      const reader = response.body.getReader()
      const chunks = []
      let received = 0
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        chunks.push(value)
        received += value.byteLength
        notifyProgress(Math.min(99, Math.round((received / total) * 100)))
      }

      const merged = new Uint8Array(received)
      let offset = 0
      for (const chunk of chunks) {
        merged.set(chunk, offset)
        offset += chunk.byteLength
      }
      notifyProgress(100)
      return merged.buffer
    })().catch((err) => {
      cachedVrmPromise = null
      lastProgress = 0
      throw err
    })
  }

  return {
    promise: cachedVrmPromise,
    unsubscribe: () => {
      if (onProgress) progressListeners.delete(onProgress)
    },
  }
}
