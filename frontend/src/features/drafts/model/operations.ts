import { tabStorage } from '@/shared/storage/browser'
import { ERROR_CODES } from '@/shared/api/errors'
import { WorkflowApiError } from './workflow-client'

/** Keeps an uncertain request's key and parameters together until acknowledgement. */
export class WorkflowOperations {
  private pending = new Map<string, Record<string, unknown>>()

  constructor(private send: (path: string, body: Record<string, unknown>, method: string) => Promise<unknown>, private owner = '') {}
  setOwner(owner: string) { if (owner !== this.owner) { this.pending.clear(); this.owner = owner } }
  private storageKey() { return this.owner ? `scg:llm-commands:${this.owner}` : null }
  private durable(path: string) { return /^drafts\/[a-z0-9-]+\/(analyses|regenerate|translate|estimate|agreement)$/i.test(path) }
  private load(key: string) {
    try {
      const entries = JSON.parse(tabStorage.get(key) ?? '[]')
      if (!Array.isArray(entries)) throw new Error('Invalid command ledger')
      return new Map<string, Record<string, unknown>>(entries)
    } catch { throw new WorkflowApiError(ERROR_CODES.requestFailed, 0) }
  }
  private acknowledge(key: string | null, signature: string, operationId: unknown) {
    if (key && key !== this.storageKey()) return
    try {
      const entries = key ? this.load(key) : this.pending
      if (entries.get(signature)?.operationId !== operationId) return
      entries.delete(signature)
      if (key) tabStorage.set(key, JSON.stringify([...entries]))
    } catch {
      // Keep the confirmed server outcome. A later replay can retrieve it again.
      console.warn('Workflow command acknowledgement could not be removed from tab storage')
    }
  }
  async resume<T>(prefix: string): Promise<T[]> {
    const key = this.storageKey()
    if (!key) return []
    const results = await Promise.allSettled([...this.load(key)].map(async ([signature, body]) => {
      const [method, path] = JSON.parse(signature)
      return method === 'POST' && typeof path === 'string' && this.durable(path) &&
        path.startsWith(prefix) && typeof body?.operationId === 'string'
        ? [await this.dispatch<T>(path, body, method, key, signature)] : []
    }))
    return results.flatMap(result => result.status === 'fulfilled' ? result.value : [])
  }

  async run<T>(path: string, parameters: Record<string, unknown>, method = 'POST'): Promise<T> {
    const signature = JSON.stringify([method, path, parameters])
    const key = method === 'POST' && this.durable(path) ? this.storageKey() : null
    const entries = key ? this.load(key) : this.pending
    let body = entries.get(signature)
    if (!body) {
      body = { ...structuredClone(parameters), operationId: crypto.randomUUID() }
      entries.set(signature, body)
      if (key) {
        try { tabStorage.set(key, JSON.stringify([...entries])) }
        catch { throw new WorkflowApiError(ERROR_CODES.requestFailed, 0) }
      }
    }
    return this.dispatch<T>(path, body, method, key, signature)
  }

  private async dispatch<T>(path: string, body: Record<string, unknown>, method: string, key: string | null, signature: string): Promise<T> {
    try {
      const result = await this.send(path, structuredClone(body), method)
      this.acknowledge(key, signature, body.operationId)
      return result as T
    } catch (error) {
      const { status, terminal, code } = error as Partial<WorkflowApiError>
      const denied = status === 403 && code === ERROR_CODES.paidAccessRequired
      if (terminal || denied || status && status >= 400 && status < 500 && ![401, 403, 408, 429].includes(status)) {
        this.acknowledge(key, signature, body.operationId)
      }
      throw error
    }
  }
}
