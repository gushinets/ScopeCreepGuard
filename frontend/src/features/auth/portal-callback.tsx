import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { useTranslations } from 'use-intl'
import { ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import { publicDestination } from '@/shared/config/navigation'
import { Button } from '@/shared/ui/button'
import { AuthShell } from './auth-shell'
import { clearCallback, currentCallback, exchangeOnce } from './portal'
import { sessionResponse, useSession, type AuthUser } from './session'

type Status = 'waiting' | 'failed' | 'invalid'

/** One same-origin exchange of the erased fragment; a failure never repeats it. */
export function PortalCallbackPage() {
  const { authenticated } = useSession()
  const navigate = useNavigate()
  const t = useTranslations()
  const [status, setStatus] = useState<Status>('waiting')
  const [error, setError] = useState<ErrorCode | ''>('')
  const action = useRef<HTMLButtonElement>(null)
  const handlers = useRef({ authenticated, navigate })
  handlers.current = { authenticated, navigate }
  useEffect(() => {
    const pair = currentCallback()
    if (!pair) {
      setStatus('invalid')
      return
    }
    let active = true
    void exchangeOnce(pair, () =>
      sessionResponse<{ user: AuthUser; returnTo: string }>('/api/auth/callback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code: pair.code, state: pair.state }),
      }),
    )
      .then((result) => {
        if (!active) return
        clearCallback()
        handlers.current.authenticated(result.user)
        handlers.current.navigate(publicDestination(result.returnTo), { replace: true })
      })
      .catch((failure: unknown) => {
        if (!active) return
        setError(failure instanceof ApiClientError ? failure.code : ERROR_CODES.requestFailed)
        setStatus('failed')
      })
    return () => {
      active = false
    }
  }, [])
  useEffect(() => {
    if (status !== 'waiting') action.current?.focus()
  }, [status])
  return (
    <AuthShell title={t(status === 'waiting' ? 'auth.callbackTitle' : 'auth.callbackFailed')}>
      {status === 'waiting' && <p role="status">{t('auth.callbackWaiting')}</p>}
      {status === 'invalid' && <p role="alert">{t('auth.callbackInvalid')}</p>}
      {status === 'failed' && <p role="alert">{t(error || ERROR_CODES.requestFailed)}</p>}
      {status !== 'waiting' && (
        <Button
          ref={action}
          type="button"
          onClick={() => {
            clearCallback()
            void navigate('/login', { replace: true, state: { fromPortalCallback: true } })
          }}
        >
          {t('auth.portalRetry')}
        </Button>
      )}
    </AuthShell>
  )
}
