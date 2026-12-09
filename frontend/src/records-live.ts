// SSE（服务器发送事件）只接收已落库日志。浏览器负责断线重连，并在网络恢复时主动重建连接。
export function connectRecords<T>(department: string, receive: (data: T, frame: string) => void, failed: () => void) {
  const query = new URLSearchParams(department ? { department } : {})
  const url = `/api/records/stream?${query}`
  let closed = false
  let source: EventSource

  const attach = (instance: EventSource) => {
    instance.onmessage = event => {
      if (closed || instance !== source) return
      let data: T
      try {
        data = JSON.parse(event.data) as T
      } catch {
        failed()
        return
      }
      receive(data, event.data)
    }
    instance.onerror = () => {
      if (closed || instance !== source) return
      failed()
    }
  }

  source = new EventSource(url)
  attach(source)

  const onOnline = () => {
    if (closed || source.readyState === 1) return
    source.close()
    source = new EventSource(url)
    attach(source)
  }
  const hasOnlineListener = typeof window !== 'undefined' && typeof window.addEventListener === 'function'
  if (hasOnlineListener) window.addEventListener('online', onOnline)

  return () => {
    closed = true
    if (hasOnlineListener) window.removeEventListener('online', onOnline)
    source.close()
  }
}
