import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { apiJson, ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { featureContext } from '@/shared/ui/feature-context'
import { withBrowserIdentity } from '@/shared/storage/browser-bootstrap'

export interface AuthUser { id: string }
type SessionState = { user: AuthUser | null; loading: boolean; error: ErrorCode | ''; refresh: () => Promise<AuthUser | null>; authenticated: (user: AuthUser) => void; logout: () => Promise<void> }
export const [SessionContext, useSession] = featureContext<SessionState>('Session')

export function SessionProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<ErrorCode | ''>('')
  const pending = useRef<Promise<AuthUser | null> | null>(null)
  const signingOut = useRef(false)
  const adopt = useCallback((identity: AuthUser | null) => {
    sessionEpoch.advance(identity?.id)
    pending.current = null
    setUser(identity)
    setError('')
    setLoading(false)
  }, [])
  const refresh = useCallback(() => {
    if (signingOut.current) return Promise.resolve(null)
    if (pending.current) return pending.current
    const run = sessionEpoch.current()
    const stale = () => signingOut.current || run !== sessionEpoch.current()
    const task = withBrowserIdentity(async () => {
      const result = await apiJson<{ user: AuthUser }>('/api/auth/me', { cache: 'no-store' })
      return result.user
    }).then(identity => {
      if (stale()) return null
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
    const restored = (event: PageTransitionEvent) => {
      if (!event.persisted) return
      adopt(null)
      setLoading(true)
      void refresh()
    }
    const expired = (event: Event) => {
      if (event instanceof CustomEvent && event.detail?.epoch === sessionEpoch.current()) adopt(null)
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
    signingOut.current = true
    try {
      await apiJson('/api/auth/logout', { method: 'POST' })
    } catch {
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
