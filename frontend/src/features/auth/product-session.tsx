import { apiFetch } from '@/shared/api/client'
import { useEffect } from 'react'
import { interactionObserver } from '@/features/auth/model/product-interaction'
import { useSession } from './session'

export function ProductSession() {
  const { user } = useSession()
  const userId = user?.id
  useEffect(() => {
    if (!userId) return
    const observe = interactionObserver(signal => apiFetch('/api/v2/session/interaction', {
      method: 'POST', cache: 'no-store', signal,
    }))
    const listener = (event: Event) => observe(event, document.hidden)
    const events = ['pointerdown', 'keydown', 'input', 'wheel'] as const
    for (const type of events) window.addEventListener(type, listener, { passive: true })
    return () => {
      observe.dispose()
      for (const type of events) window.removeEventListener(type, listener)
    }
  }, [userId])
  return null
}
