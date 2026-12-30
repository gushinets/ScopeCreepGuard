import { ERROR_CODES, isErrorCode, type ErrorCode } from '@/shared/api/errors'
import { sessionEpoch } from '@/shared/api/session-epoch'

export class ApiClientError extends Error {
  constructor(public readonly code: ErrorCode, public readonly status: number,
    public readonly terminal = false, public readonly fields?: Record<string, string>,
    public readonly headers = new Headers()) {
    super(code)
  }
}

/** One request to the public same-origin API. Callers retain workflow ownership. */
export async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  if (!path.startsWith('/api/') || /[\\\r\n]/.test(path) ||
    !new URL(path, 'https://same-origin.test').pathname.startsWith('/api/')) {
    throw new ApiClientError(ERROR_CODES.requestFailed, 0)
  }
  // Capture the particular sign-in, even when its replacement has the same owner.
  const epoch = sessionEpoch.current()
  const workspace = sessionEpoch.signal()
  const protectedRequest = !path.startsWith('/api/auth/') && path !== '/api/locale'
  const owner = sessionEpoch.owner()
  if (protectedRequest && owner) {
    const headers = new Headers(init?.headers)
    headers.set('X-SCG-Owner', owner)
    // Fetch resolves before downloads finish. Cancel body reads on owner changes too.
    const session = sessionEpoch.requestSignal()
    session.throwIfAborted()
    const signal = init?.signal ? AbortSignal.any([init.signal, session]) : session
    init = { ...init, headers, signal }
  }
  const response = await fetch(path, { ...init, credentials: 'same-origin' })
  if (protectedRequest && response.ok && epoch !== sessionEpoch.current()) {
    throw new DOMException('Session changed', 'AbortError')
  }
  if (response.status === 401 && protectedRequest && epoch === sessionEpoch.current() && typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('scg:session-expired', { detail: { epoch } }))
  }
  if (!response.ok) {
    let code: ErrorCode = ERROR_CODES.requestFailed
    let terminal = false
    let fields: Record<string, string> | undefined
    try {
      const body: unknown = await response.json()
      if (body && typeof body === 'object' && 'error' in body &&
        typeof body.error === 'string' && isErrorCode(body.error)) code = body.error
      if (body && typeof body === 'object') {
        terminal = (response.status === 403 && code === ERROR_CODES.guestQuotaExceeded) ||
          ('operationId' in body && typeof body.operationId === 'string')
        if ('fields' in body && body.fields && typeof body.fields === 'object' && !Array.isArray(body.fields)) {
          fields = Object.fromEntries(Object.entries(body.fields).filter((entry): entry is [string, string] => typeof entry[1] === 'string'))
        }
      }
    } catch { /* Gateway responses can be HTML or empty. */ }
    // A repeat sign-in by the same owner can still settle an earlier command.
    if (protectedRequest && response.status !== 401) workspace.throwIfAborted()
    throw new ApiClientError(code, response.status, terminal, fields, response.headers)
  }
  return response
}

export async function apiJson<T = unknown>(path: string, init?: RequestInit): Promise<T> {
  const response = await apiFetch(path, init)
  try { return await response.json() as T }
  catch { throw new ApiClientError(ERROR_CODES.requestFailed, response.status) }
}
