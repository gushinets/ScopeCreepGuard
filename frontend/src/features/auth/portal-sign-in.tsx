import { useEffect, useRef, useState } from 'react'
import { useLocation, useSearchParams } from 'react-router'
import { useTranslations } from 'use-intl'
import { apiJson, ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import type { components } from '@/shared/api/generated'
import { publicDestination } from '@/shared/config/navigation'
import { Button } from '@/shared/ui/button'
import { AuthShell } from './auth-shell'
import { authorizePage, entryPage } from './portal'
import { useSession } from './session'

type Status = 'idle' | 'waiting' | 'failed'

const leaveForPortal = (url: string) => {
  window.location.assign(url)
}

/** The single keyboard-accessible entry: one same-origin start request, then the Portal. */
export function PortalSignIn({ leave = leaveForPortal }: { leave?: (url: string) => void }) {
  const { state: navigationState } = useLocation()
  const { phase } = useSession()
  const [params] = useSearchParams()
  const t = useTranslations()
  const [status, setStatus] = useState<Status>('idle')
  const [error, setError] = useState<ErrorCode | ''>('')
  const action = useRef<HTMLButtonElement>(null)
  const [returnTo] = publicDestination(params.get('returnTo')).split('#', 1)
  useEffect(() => {
    if (status === 'failed' || (status === 'idle' && navigationState?.fromPortalCallback)) {
      action.current?.focus()
    }
  }, [navigationState, status])
  async function start() {
    if (status === 'waiting') return
    setStatus('waiting')
    setError('')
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
      setError(failure instanceof ApiClientError ? failure.code : ERROR_CODES.requestFailed)
      setStatus('failed')
    }
  }
  return (
    <AuthShell title={t(phase === 'signedOut' ? 'auth.signedOut' : 'auth.portalTitle')}>
      <p>{t('auth.portalDescription')}</p>
      {status === 'waiting' && <p role="status">{t('auth.portalWaiting')}</p>}
      {status === 'failed' && <p role="alert">{t(error || ERROR_CODES.requestFailed)}</p>}
      <Button ref={action} type="button" onClick={() => { void start() }} disabled={status === 'waiting'}>
        {t(status === 'failed' ? 'auth.portalRetry' : 'auth.portalAction')}
      </Button>
    </AuthShell>
  )
}
