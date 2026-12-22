import { useEffect, useRef, useState } from 'react'
import { useLocation, useSearchParams } from 'react-router'
import { useTranslations } from 'use-intl'
import { apiJson, ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import { publicDestination } from '@/shared/config/navigation'
import { Button } from '@/shared/ui/button'
import { AuthShell } from './auth-shell'
import { authorizePage } from './portal'

type Status = 'idle' | 'waiting' | 'failed'

const leaveForPortal = (url: string) => {
  window.location.assign(url)
}

/** The single keyboard-accessible entry: one same-origin start request, then the Portal. */
export function PortalSignIn({ leave = leaveForPortal }: { leave?: (url: string) => void }) {
  const { state: navigationState } = useLocation()
  const [params] = useSearchParams()
  const t = useTranslations()
  const [status, setStatus] = useState<Status>('idle')
  const [error, setError] = useState<ErrorCode | ''>('')
  const action = useRef<HTMLButtonElement>(null)
  const returnTo = publicDestination(params.get('returnTo'))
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
      const { authorizeUrl } = await apiJson<{ authorizeUrl: string }>('/api/auth/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ returnTo }),
      })
      const target = authorizePage(authorizeUrl)
      if (!target) throw new ApiClientError(ERROR_CODES.requestFailed, 0)
      leave(target)
    } catch (failure) {
      setError(failure instanceof ApiClientError ? failure.code : ERROR_CODES.requestFailed)
      setStatus('failed')
    }
  }
  return (
    <AuthShell title={t('auth.portalTitle')}>
      <p>{t('auth.portalDescription')}</p>
      {status === 'waiting' && <p role="status">{t('auth.portalWaiting')}</p>}
      {status === 'failed' && <p role="alert">{t(error || ERROR_CODES.requestFailed)}</p>}
      <Button ref={action} type="button" onClick={() => { void start() }} disabled={status === 'waiting'}>
        {t(status === 'failed' ? 'auth.portalRetry' : 'auth.portalAction')}
      </Button>
    </AuthShell>
  )
}
