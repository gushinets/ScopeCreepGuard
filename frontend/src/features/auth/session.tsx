import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { apiFetch, apiJson, ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import type { components } from '@/shared/api/generated'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { featureContext } from '@/shared/ui/feature-context'
import { withBrowserIdentity } from '@/shared/storage/browser-bootstrap'

const targetHeader = 'X-SCG-Logout-Target'
export type AuthUser = components['schemas']['UserResponse'] & { logoutTarget?: string; guest?: true }

/** Retain the tab's selection even if the first logout response is lost. */
export async function sessionResponse<T extends { user: AuthUser } | { startUrl: string }>(path: string, init: RequestInit): Promise<T> {
  const response = await apiFetch(path, init)
  const result: T = await response.json()
  if ('startUrl' in result) return result
  const target = response.headers.get(targetHeader)
  if (target) result.user.logoutTarget = target
  if ('guest' in result && result.guest === true) result.user.guest = true
  return result
}

type SessionState = Session & {
  error: ErrorCode | ''
  refresh: () => Promise<AuthUser | null>
  authenticated: (user: AuthUser) => void
  logout: () => Promise<void>
}
export const [SessionContext, useSession] = featureContext<SessionState>('Session')

type Session =
  | { phase: 'ready'; user: AuthUser | null }
  | { phase: 'signedOut'; user: null; check?: 'pending' | 'failed' }
  | { phase: 'checking' | 'unavailable' | 'suspended'; user: AuthUser | null; target?: string }
  | { phase: 'logoutFailed'; user: null; target?: string }

function logoutTarget(state: Session) {
  return state.user?.logoutTarget ?? ('target' in state ? state.target : undefined)
}

function checkingSession(previous: Session, phase: 'checking' | 'unavailable' | 'suspended', target?: string): Session {
  if (previous.phase === 'signedOut') {
    return { ...previous, check: phase === 'checking' ? 'pending' : 'failed' }
  }
  return { phase, user: previous.user, target: logoutTarget(previous) ?? target }
}

export function SessionProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<Session>({ phase: 'checking', user: null })
  const { phase } = state
  const logoutFailed = phase === 'logoutFailed'
  const error = logoutFailed ? (state.target ? ERROR_CODES.logoutFailed : ERROR_CODES.logoutUnconfirmed)
    : phase === 'unavailable' || phase === 'suspended' ? ERROR_CODES.authServiceUnavailable : ''
  const pending = useRef<{ task: Promise<AuthUser | null>; controller: AbortController } | null>(null)
  const signingOut = useRef(false)
  const sessionEvents = useRef<AbortController | null>(null)
  const changes = useRef<BroadcastChannel | null>(null)
  const rejected = useRef(false)
  const replace = useCallback((next: Session) => {
    // A second anonymous /me can finish while guest entry is in flight.
    if (next.phase !== 'ready' || next.user || sessionEpoch.owner() || sessionEpoch.requestSignal().aborted) {
      sessionEpoch.advance(next.user?.id, next.user?.logoutTarget)
    }
    pending.current?.controller.abort()
    pending.current = null
    rejected.current = false
    // A guest response confirms the exit. Only a verified new identity supersedes it.
    setState(previous => previous.phase === 'signedOut' && next.phase === 'ready' && !next.user
      ? { phase: 'signedOut', user: null } : next)
  }, [])
  const adopt = useCallback((identity: AuthUser | null, sameSession = false) => {
    const next = { phase: 'ready', user: identity } as const
    if (sameSession && !sessionEpoch.requestSignal().aborted) setState(next)
    else replace(next)
  }, [replace])
  const refresh = useCallback((recheck = false) => {
    if (signingOut.current) return Promise.resolve(null)
    if (pending.current && !recheck) return pending.current.task
    // A check started before the tab regained focus may still describe the old cookie.
    pending.current?.controller.abort()
    const controller = new AbortController()
    const run = sessionEpoch.current()
    const stale = () => controller.signal.aborted || signingOut.current || run !== sessionEpoch.current()
    const task = withBrowserIdentity(async (): Promise<AuthUser> => {
      const result = await sessionResponse<components['schemas']['AuthResponse']>('/api/auth/me', { cache: 'no-store', signal: controller.signal })
      return result.user
    }).then(identity => {
      if (stale()) return null
      // Reopening the rejected sign-in can loop. A new sign-in can have the same owner.
      const sameOwner = identity.id === sessionEpoch.owner()
      const sameSession = sameOwner && identity.logoutTarget === sessionEpoch.target()
      if (rejected.current && sameOwner && (!identity.logoutTarget || sameSession)) {
        adopt(null)
        return null
      }
      adopt(identity, sameSession)
      return identity
    }).catch((failure: unknown) => {
      if (stale()) return null
      if (failure instanceof ApiClientError && failure.status === 401) adopt(null)
      else {
        const target = failure instanceof ApiClientError ? failure.headers.get(targetHeader) ?? undefined : undefined
        // A different cookie proves the sign-in changed even if Portal cannot name its owner yet.
        const current = sessionEpoch.target()
        if (target && current && target !== current) sessionEpoch.suspend()
        const phase = sessionEpoch.requestSignal().aborted ? 'suspended' : 'unavailable'
        setState(previous => checkingSession(previous, phase, target))
      }
      return null
    }).finally(() => { if (pending.current?.task === task) pending.current = null })
    pending.current = { task, controller }
    return task
  }, [adopt])
  useEffect(() => {
    try { changes.current = new BroadcastChannel('scg-session') }
    catch { return } // Focus and pageshow still revalidate when channels are unavailable.
    return () => { changes.current?.close(); changes.current = null }
  }, [])
  useEffect(() => { void refresh() }, [refresh])
  useEffect(() => {
    if (logoutFailed) return
    const focus = () => { void refresh(true) }
    const recheck = (refused = false) => {
      if (signingOut.current) return
      rejected.current ||= refused
      sessionEpoch.suspend()
      setState(previous => checkingSession(previous, 'checking'))
      void refresh(true)
    }
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) recheck()
    }
    const expired = (event: Event) => {
      if (sessionEpoch.owner() && event instanceof CustomEvent && event.detail?.epoch === sessionEpoch.current()) {
        recheck(true)
      }
    }
    const controller = new AbortController()
    sessionEvents.current = controller
    const { signal } = controller
    // The other tab only invalidates our view. Only /me can identify the new owner.
    if (changes.current) changes.current.onmessage = () => {
      if (!signal.aborted) recheck()
    }
    window.addEventListener('focus', focus, { signal })
    window.addEventListener('pageshow', restored, { signal })
    window.addEventListener('scg:session-expired', expired, { signal })
    return () => controller.abort()
  }, [refresh, logoutFailed])
  function authenticated(user: AuthUser) {
    adopt(user)
    changes.current?.postMessage(null)
  }
  async function logout() {
    if (signingOut.current || phase === 'signedOut') return
    const target = logoutTarget(state)
    if (logoutFailed && !target) {
      await refresh()
      return
    }
    signingOut.current = true
    try {
      const answer = await apiJson<components['schemas']['AuthLogoutResponse']>('/api/auth/logout', {
        method: 'POST',
        headers: target ? { [targetHeader]: target } : undefined,
      })
      if (answer?.ok !== true) throw new ApiClientError(ERROR_CODES.requestFailed, 0)
      changes.current?.postMessage(null)
      if (answer.checkSession !== true) return replace({ phase: 'signedOut', user: null })
      replace({ phase: 'signedOut', user: null, check: 'pending' })
    } catch (failure) {
      const response = failure instanceof ApiClientError ? failure : null
      if (response?.status !== 400 && response?.status !== 401) {
        // Focus can return before React cleans up the previous session's listeners.
        sessionEvents.current?.abort()
        return replace({ phase: 'logoutFailed', user: null, target: target ?? response?.headers.get(targetHeader) ?? undefined })
      }
      replace({ phase: 'checking', user: null })
    } finally {
      signingOut.current = false
    }
    await refresh()
  }
  return <SessionContext.Provider value={{ ...state, error, refresh, authenticated, logout }}>{children}</SessionContext.Provider>
}
