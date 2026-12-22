import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { apiFetch, apiJson, ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { featureContext } from '@/shared/ui/feature-context'
import { withBrowserIdentity } from '@/shared/storage/browser-bootstrap'

const targetHeader = 'X-SCG-Logout-Target'
export interface AuthUser { id: string; logoutTarget?: string }

/** Retain the tab's selection even if the first logout response is lost. */
export async function sessionResponse<T extends { user: AuthUser }>(path: string, init: RequestInit): Promise<T> {
  const response = await apiFetch(path, init)
  const result: T = await response.json()
  const target = response.headers.get(targetHeader)
  if (target) result.user.logoutTarget = target
  return result
}

type SessionState = { user: AuthUser | null; loading: boolean; error: ErrorCode | ''; refresh: () => Promise<AuthUser | null>; authenticated: (user: AuthUser) => void; logout: () => Promise<void> }
export const [SessionContext, useSession] = featureContext<SessionState>('Session')

export function SessionProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<ErrorCode | ''>('')
  const pending = useRef<Promise<AuthUser | null> | null>(null)
  const signingOut = useRef(false)
  const logoutRetry = useRef<string | null>(null)
  const adopt = useCallback((identity: AuthUser | null) => {
    sessionEpoch.advance(identity?.id)
    pending.current = null
    setUser(identity)
    setError('')
    setLoading(false)
  }, [])
  const refresh = useCallback((rejectedOwner?: string) => {
    if (signingOut.current) return Promise.resolve(null)
    if (pending.current) return pending.current
    const run = sessionEpoch.current()
    const stale = () => signingOut.current || run !== sessionEpoch.current()
    const task = withBrowserIdentity(async () => {
      const result = await sessionResponse('/api/auth/me', { cache: 'no-store' })
      return result.user
    }).then(identity => {
      if (stale()) return null
      // Reopening the same rejected workspace could loop on its initial requests.
      if (identity.id === rejectedOwner) { adopt(null); return null }
      if (identity.id !== sessionEpoch.owner()) adopt(identity)
      else { setUser(identity); setError(''); setLoading(false) }
      return identity
    }).catch((failure: unknown) => {
      if (stale()) return null
      if (failure instanceof ApiClientError && failure.status === 401) adopt(null)
      else { setError(ERROR_CODES.authServiceUnavailable); setLoading(false) }
      return null
    }).finally(() => { if (pending.current === task) pending.current = null })
    pending.current = task
    return task
  }, [adopt])
  const logoutFailed = error === ERROR_CODES.logoutFailed
  useEffect(() => {
    if (logoutFailed) return
    const focus = () => { void refresh() }
    const recheck = (rejectedOwner?: string) => {
      if (signingOut.current) return
      adopt(null)
      setLoading(true)
      void refresh(rejectedOwner)
    }
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) recheck()
    }
    const expired = (event: Event) => {
      // A protected 401 may mean another tab replaced the cookie. Discard all
      // requests for the old owner, including a concurrent focus check.
      const owner = sessionEpoch.owner()
      if (owner && event instanceof CustomEvent && event.detail?.epoch === sessionEpoch.current()) recheck(owner)
    }
    focus()
    window.addEventListener('focus', focus)
    window.addEventListener('pageshow', restored)
    window.addEventListener('scg:session-expired', expired)
    return () => {
      window.removeEventListener('focus', focus)
      window.removeEventListener('pageshow', restored)
      window.removeEventListener('scg:session-expired', expired)
    }
  }, [adopt, refresh, logoutFailed])
  async function logout() {
    if (signingOut.current) return
    signingOut.current = true
    try {
      logoutRetry.current ??= user?.logoutTarget ?? null
      const target = logoutRetry.current
      await apiJson('/api/auth/logout', {
        method: 'POST',
        headers: target ? { [targetHeader]: target } : undefined,
      })
      logoutRetry.current = null
    } catch (failure) {
      // Sign-out can also start on an outage screen without a loaded user.
      if (failure instanceof ApiClientError) logoutRetry.current ??= failure.headers.get(targetHeader)
      adopt(null)
      setError(ERROR_CODES.logoutFailed)
      return
    } finally {
      signingOut.current = false
    }
    adopt(null)
  }
  return <SessionContext.Provider value={{ user, loading, error, refresh, authenticated: adopt, logout }}>{children}</SessionContext.Provider>
}
