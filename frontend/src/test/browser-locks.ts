import { vi } from 'vitest'

/** Web Locks serialize requests only within the same name across tabs. */
export function mockBrowserLocks() {
  const queues = new Map<string, Promise<void>>()
  const request = vi.fn((name: string, run: () => Promise<unknown>) => {
    const result = (queues.get(name) ?? Promise.resolve()).then(run)
    queues.set(name, result.then(() => undefined, () => undefined))
    return result
  })
  vi.stubGlobal('navigator', { locks: { request } })
  return request
}
