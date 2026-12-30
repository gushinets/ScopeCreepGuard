import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router'
import { useTranslations } from 'use-intl'
import { apiJson, ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import type { components } from '@/shared/api/generated'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { publishSession, SessionLockUnavailable } from '@/shared/storage/browser-bootstrap'
import { Button } from '@/shared/ui/button'
import { AuthShell } from './auth-shell'
import { authorizePage, entryPage, portalDestination } from './portal'
import { sessionResponse, useSession, type AuthUser } from './session'

type Status = 'idle' | 'waiting' | 'failed'
type Entry = 'checking' | 'enabled' | 'disabled' | 'unavailable'

const leaveForPortal = (url: string) => {
  window.location.assign(url)
}

/** The API enables guest entry after the session check. */
export function PortalSignIn({ leave = leaveForPortal }: { leave?: (url: string) => void }) {
  const { state: navigationState } = useLocation()
  const { user, phase, authenticated } = useSession()
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const t = useTranslations()
  const [status, setStatus] = useState<Status>('idle')
  const [error, setError] = useState<ErrorCode | ''>('')
  const [entry, setEntry] = useState<Entry>('checking')
  const [startingGuest, setStartingGuest] = useState(false)
  const [guestError, setGuestError] = useState<ErrorCode | ''>('')
  const action = useRef<HTMLButtonElement>(null)
  const guestRequest = useRef<AbortController | null>(null)
  const startingPortal = useRef(false)
  const returnTo = portalDestination(params.get('returnTo'))
  useEffect(() => {
    if (status === 'failed' || (status === 'idle' && navigationState?.fromPortalCallback)) {
      action.current?.focus()
    }
  }, [navigationState, status])
  useEffect(() => {
    if (user || phase === 'checking') return
    let request: AbortController | undefined
    const listeners = new AbortController()
    function check() {
      request?.abort()
      const current = new AbortController()
      request = current
      setEntry('checking')
      void apiJson<components['schemas']['AuthModeResponse']>('/api/auth/entry', {
        cache: 'no-store', signal: current.signal,
      }).then(mode => {
        if (!current.signal.aborted) {
          setEntry(mode?.guestEnabled === true ? 'enabled' : mode?.guestEnabled === false ? 'disabled' : 'unavailable')
        }
      }).catch(() => {
        if (!current.signal.aborted) setEntry('unavailable')
      })
    }
    check()
    window.addEventListener('focus', check, { signal: listeners.signal })
    window.addEventListener('pageshow', check, { signal: listeners.signal })
    return () => { request?.abort(); listeners.abort() }
  }, [phase, user])
  useEffect(() => () => guestRequest.current?.abort(), [])
  async function start() {
    if (startingPortal.current || guestRequest.current) return
    startingPortal.current = true
    setStatus('waiting')
    setError('')
    setGuestError('')
    try {
      const answer = await apiJson<components['schemas']['AuthStartResponse']>('/api/auth/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ returnTo }),
      })
      // The API moves a foreign entry host to the callback origin before it creates an attempt.
      if (Object.keys(answer).length !== 1) throw new ApiClientError(ERROR_CODES.requestFailed, 0)
      const target = 'startUrl' in answer ? entryPage(answer.startUrl) : authorizePage(answer.authorizeUrl)
      if (!target) throw new ApiClientError(ERROR_CODES.requestFailed, 0)
      leave(target)
    } catch (failure) {
      startingPortal.current = false
      setError(failure instanceof ApiClientError ? failure.code : ERROR_CODES.requestFailed)
      setStatus('failed')
    }
  }
  async function startGuest() {
    if (entry !== 'enabled' || user || startingPortal.current || guestRequest.current) return
    const request = new AbortController()
    guestRequest.current = request
    const epoch = sessionEpoch.current()
    setStartingGuest(true)
    setGuestError('')
    setStatus('idle')
    try {
      const response = await publishSession('guest', () => sessionResponse<{ user: AuthUser } | components['schemas']['AuthEntryResponse']>('/api/auth/guest', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', signal: request.signal,
      }))
      if (request.signal.aborted) return
      if ('startUrl' in response) {
        if (epoch !== sessionEpoch.current()) return
        if (Object.keys(response).length !== 1) throw new ApiClientError(ERROR_CODES.requestFailed, 0)
        const url = entryPage(response.startUrl)
        if (!url) throw new ApiClientError(ERROR_CODES.requestFailed, 0)
        const target = new URL(url)
        target.searchParams.set('returnTo', returnTo)
        leave(target.toString())
        return
      }
      const { user: selected } = response
      if (epoch === sessionEpoch.current()) authenticated(selected)
      else if (!selected.logoutTarget || selected.id !== sessionEpoch.owner() || selected.logoutTarget !== sessionEpoch.target()) return
      void navigate(returnTo, { replace: true })
    } catch (failure) {
      if (request.signal.aborted || epoch !== sessionEpoch.current()) return
      if (failure instanceof SessionLockUnavailable) {
        setEntry('unavailable')
        return
      }
      const code = failure instanceof ApiClientError ? failure.code : ERROR_CODES.requestFailed
      if (code === ERROR_CODES.guestDisabled) setEntry('disabled')
      setGuestError(code)
    } finally {
      guestRequest.current = null
      if (!request.signal.aborted) setStartingGuest(false)
    }
  }
  return (
    <AuthShell title={t(phase === 'signedOut' ? 'auth.signedOut' : 'auth.portalTitle')}>
      <p>{t('auth.portalDescription')}</p>
      {status === 'waiting' && <p role="status">{t('auth.portalWaiting')}</p>}
      {status === 'failed' && <p role="alert">{t(error || ERROR_CODES.requestFailed)}</p>}
      {startingGuest && <p role="status">{t('auth.guestStarting')}</p>}
      {guestError && <p role="alert">{t(guestError)}</p>}
      <Button ref={action} type="button" onClick={() => { void start() }} disabled={status === 'waiting' || startingGuest}>
        {t(status === 'failed' ? 'auth.portalRetry' : 'auth.portalAction')}
      </Button>
      {!user && status === 'idle' && !startingGuest && entry === 'checking' &&
        <p role="status" aria-label={t('auth.entryChecking')}>{t('auth.entryChecking')}</p>}
      {!user && status === 'idle' && entry === 'unavailable' &&
        <p aria-live="polite">{t('auth.entryUnavailable')}</p>}
      {!user && entry === 'enabled' && <Button type="button" variant="outline" focusableWhenDisabled
        onClick={() => { void startGuest() }} disabled={status === 'waiting' || startingGuest}>
        {t('auth.guestAction')}
      </Button>}
    </AuthShell>
  )
}
