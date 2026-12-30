import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { useTranslations } from 'use-intl'
import { ApiClientError } from '@/shared/api/client'
import { ERROR_CODES, type ErrorCode } from '@/shared/api/errors'
import type { components } from '@/shared/api/generated'
import { publishSession } from '@/shared/storage/browser-bootstrap'
import { Button } from '@/shared/ui/button'
import { AuthShell } from './auth-shell'
import { clearCallback, currentCallback, exchangeOnce, portalDestination } from './portal'
import { sessionResponse, useSession } from './session'

/** One same-origin exchange of the erased fragment; a failure never repeats it. */
export function PortalCallbackPage() {
  const { authenticated } = useSession()
  const navigate = useNavigate()
  const t = useTranslations()
  const [error, setError] = useState<ErrorCode | 'auth.callbackInvalid' | null>(null)
  const action = useRef<HTMLButtonElement>(null)
  const handlers = useRef({ authenticated, navigate })
  handlers.current = { authenticated, navigate }
  useEffect(() => {
    const pair = currentCallback()
    if (!pair) {
      setError('auth.callbackInvalid')
      return
    }
    let active = true
    void exchangeOnce(pair, () =>
      publishSession('portal', () => sessionResponse<components['schemas']['AuthCallbackResponse']>('/api/auth/callback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(pair),
      })),
    )
      .then((result) => {
        if (!active) return
        clearCallback()
        handlers.current.authenticated(result.user)
        handlers.current.navigate(portalDestination(result.returnTo), { replace: true })
      })
      .catch((failure: unknown) => {
        if (!active) return
        setError(failure instanceof ApiClientError ? failure.code : ERROR_CODES.requestFailed)
      })
    return () => {
      active = false
    }
  }, [])
  useEffect(() => {
    if (error) action.current?.focus()
  }, [error])
  return (
    <AuthShell title={t(error ? 'auth.callbackFailed' : 'auth.callbackTitle')}>
      {error ? <p role="alert">{t(error)}</p> : <p role="status">{t('auth.callbackWaiting')}</p>}
      {error && (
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
