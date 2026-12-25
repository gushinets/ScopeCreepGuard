/** Portal delegation entry and callback; the browser never keeps a fragment or a token. */

import type { components } from '@/shared/api/generated'
import { publicDestination } from '@/shared/config/navigation'

export const CALLBACK_PATH = '/portal-session/callback'
const OPAQUE = /^[A-Za-z0-9_-]{43}$/
const AUTHORIZE_PARAMETERS = ['consumer_id', 'state', 'code_challenge', 'code_challenge_method'] as const
const LOOPBACK = new Set(['localhost', '127.0.0.1', '[::1]'])

export interface PortalCallback {
  code: string
  state: string
}

export function portalDestination(value: string | null) {
  return publicDestination(value).split('#', 1)[0]
}

function signInUrl(value: unknown): URL | null {
  if (typeof value !== 'string' || value.length > 2048) return null
  let url: URL
  try {
    url = new URL(value)
  } catch {
    return null
  }
  const local = LOOPBACK.has(url.hostname)
  if ((url.protocol !== 'https:' && !(url.protocol === 'http:' && local)) || url.username || url.password || url.hash) return null
  return url
}

export function authorizePage(value: unknown): string | null {
  const url = signInUrl(value)
  if (!url?.pathname.endsWith('/backend/authorize')) return null
  const names = [...url.searchParams.keys()]
  if (names.length !== AUTHORIZE_PARAMETERS.length || new Set(names).size !== names.length) return null
  if (!AUTHORIZE_PARAMETERS.every((name) => url.searchParams.has(name))) return null
  if (url.searchParams.get('code_challenge_method') !== 'S256') return null
  if (!url.searchParams.get('consumer_id')) return null
  if (!OPAQUE.test(url.searchParams.get('state') ?? '') || !OPAQUE.test(url.searchParams.get('code_challenge') ?? '')) return null
  return url.toString()
}

export function entryPage(value: unknown): string | null {
  const url = signInUrl(value)
  return url?.pathname === '/login' ? url.toString() : null
}

/** Read exactly one code/state pair from the callback fragment and erase it at once. */
export function takeCallback(
  location: Pick<Location, 'pathname' | 'search' | 'hash'> = window.location,
  history: Pick<History, 'state' | 'replaceState'> = window.history,
): PortalCallback | null {
  const { pathname, search, hash } = location
  if (pathname !== CALLBACK_PATH) return null
  const fragment = hash.replace(/^#/, '')
  // The fragment is erased before anything else runs, including when it is invalid.
  history.replaceState(history.state, '', `${pathname}${search}`)
  if (!fragment) return null
  const parameters = new URLSearchParams(fragment)
  const names = [...parameters.keys()]
  if (names.length !== 2 || new Set(names).size !== 2) return null
  const code = parameters.get('code') ?? ''
  const state = parameters.get('state') ?? ''
  if (!OPAQUE.test(code) || !OPAQUE.test(state)) return null
  return { code, state }
}

let captured: PortalCallback | null | undefined
type CallbackResponse = components['schemas']['AuthCallbackResponse']
let exchange: { key: string; result: Promise<CallbackResponse> } | null = null

/** Read and erase the callback fragment once, before the router or any request starts. */
export function captureCallback(): PortalCallback | null {
  if (captured === undefined) captured = takeCallback()
  return captured
}

export function currentCallback(): PortalCallback | null {
  return captured ?? null
}

/** Forget the captured pair; the fragment is already erased, so a later entry reads nothing. */
export function clearCallback(): void {
  captured = undefined
  exchange = null
}

/** Exactly one exchange per pair, even across remounts; a reload has no pair left. */
export function exchangeOnce(pair: PortalCallback, send: () => Promise<CallbackResponse>) {
  const key = `${pair.state}.${pair.code}`
  if (exchange?.key === key) return exchange.result
  exchange = { key, result: send() }
  return exchange.result
}
