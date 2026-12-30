// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { MemoryRouter, Route, Routes } from 'react-router'
import { PublicAuthLayout } from '@/app/layout'
import { mockBrowserLocks } from '@/test/browser-locks'
import { LocalizationProvider } from '@/shared/i18n/provider'
import en from '@/shared/i18n/messages/en.json'
import { CALLBACK_PATH, captureCallback, clearCallback, currentCallback, type PortalCallback } from './portal'
import { PortalCallbackPage } from './portal-callback'
import { PortalSignIn } from './portal-sign-in'
import { SessionProvider, useSession } from './session'

const opaque = (seed: string) => seed.repeat(43).slice(0, 43)
const pair = (seed: string): PortalCallback => ({ code: opaque(`c${seed}`), state: opaque(`s${seed}`) })
const AUTHORIZE = `https://portal.test/ru/backend/authorize?consumer_id=scope-creep-guard&state=${opaque('s')}&code_challenge=${opaque('c')}&code_challenge_method=S256`

type Handler = (path: string, init?: RequestInit) => Response | Promise<Response>
const anonymous: Handler = path => path === '/api/auth/me'
  ? Response.json({ error: 'errors.authRequired' }, { status: 401 })
  : Response.json({ error: 'errors.requestFailed' }, { status: 500 })

function serve(handler: Handler) {
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => handler(String(input), init))
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

/** Read and erase the callback fragment exactly as the application entry point does. */
function seed(value: PortalCallback | null) {
  window.history.replaceState(null, '', value ? `${CALLBACK_PATH}#code=${value.code}&state=${value.state}` : CALLBACK_PATH)
  return captureCallback()
}

function Owner() { const { user } = useSession(); return <p data-testid="owner">{user?.id ?? 'anonymous'}</p> }

function renderCallback() {
  return render(
    <LocalizationProvider>
      <SessionProvider>
        <Owner />
        <MemoryRouter initialEntries={[CALLBACK_PATH]}>
          <Routes>
            <Route path={CALLBACK_PATH} element={<PortalCallbackPage />} />
            <Route path="/login" element={<p>sign-in page</p>} />
            <Route path="/history" element={<p>history page</p>} />
            <Route path="/" element={<p>workspace home</p>} />
          </Routes>
        </MemoryRouter>
      </SessionProvider>
    </LocalizationProvider>,
  )
}

/** The real guard and sign-in page behind the callback's retry action. */
function renderRoutes(leave: (url: string) => void, entry = CALLBACK_PATH) {
  return render(
    <LocalizationProvider>
      <SessionProvider>
        <Owner />
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route path={CALLBACK_PATH} element={<PortalCallbackPage />} />
            <Route element={<PublicAuthLayout />}>
              <Route path="/login" element={<PortalSignIn leave={leave} />} />
              <Route path="/register" element={<PortalSignIn leave={leave} />} />
            </Route>
            <Route path="/" element={<p>workspace home</p>} />
          </Routes>
        </MemoryRouter>
      </SessionProvider>
    </LocalizationProvider>,
  )
}

const exchanged = (fetcher: ReturnType<typeof serve>) => fetcher.mock.calls.filter(([input]) => String(input) === '/api/auth/callback')
const started = (fetcher: ReturnType<typeof serve>) => fetcher.mock.calls.filter(([input]) => String(input) === '/api/auth/start')

beforeEach(() => { document.cookie = 'locale=en; Path=/' })
afterEach(() => {
  cleanup(); clearCallback(); vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
  document.cookie = 'locale=; Max-Age=0; Path=/'
})

it.each(['/login', '/register'])('DEV-1061 E03 lets an active guest open %s for Portal', async path => {
  const fetcher = serve(url => {
    if (url === '/api/auth/me') return Response.json({ user: { id: 'guest' }, guest: true })
    if (url === '/api/auth/start') return Response.json({ authorizeUrl: AUTHORIZE })
    return anonymous(url)
  })
  const leave = vi.fn()
  renderRoutes(leave, path)
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  await waitFor(() => expect(leave).toHaveBeenCalledWith(AUTHORIZE))
  expect(screen.getByTestId('owner').textContent).toBe('guest')
  expect(fetcher.mock.calls.some(([url]) => url === '/api/auth/guest')).toBe(false)
})

it.each([200, 401])('DEV-1061 E03 switches from a guest only on a successful callback (%s)', async status => {
  seed(pair('guest'))
  let guest = true
  const fetcher = serve(path => {
    if (path === '/api/auth/me') return Response.json({ user: { id: guest ? 'guest' : 'A' }, ...(guest ? { guest: true } : {}) })
    if (path === '/api/auth/callback') {
      if (status === 401) return Response.json({ error: 'errors.portalLoginInvalid' }, { status })
      guest = false
      return Response.json({ user: { id: 'A' }, returnTo: '/' })
    }
    return anonymous(path)
  })
  renderRoutes(vi.fn())
  if (status === 401) {
    fireEvent.click(await screen.findByRole('button', { name: en.auth.portalRetry }))
    await screen.findByRole('button', { name: en.auth.portalAction })
    expect(screen.getByTestId('owner').textContent).toBe('guest')
  } else {
    await screen.findByText('workspace home')
    expect(screen.getByTestId('owner').textContent).toBe('A')
  }
  expect(exchanged(fetcher)).toHaveLength(1)
  expect(fetcher.mock.calls.some(([path]) => path === '/api/auth/guest')).toBe(false)
})

it('exchanges the erased pair once and resumes the saved destination', async () => {
  const value = pair('journey')
  expect(seed(value)).toEqual(value)
  expect(window.location.hash).toBe('')
  const fetcher = serve(path => path === '/api/auth/callback'
    ? Response.json({ user: { id: 'owner' }, returnTo: '/history' })
    : anonymous(path))
  renderCallback()
  await screen.findByText('history page')
  expect(screen.getByTestId('owner').textContent).toBe('owner')
  expect(exchanged(fetcher)).toHaveLength(1)
  const [, init] = exchanged(fetcher)[0]
  expect(init?.method).toBe('POST')
  expect(init?.credentials).toBe('same-origin')
  expect(JSON.parse(String(init?.body))).toEqual({ code: value.code, state: value.state })
  expect(fetcher.mock.calls.every(([input]) => String(input).startsWith('/api/'))).toBe(true)
  expect(currentCallback()).toBeNull()
})

it('offers a new sign-in instead of exchanging when the fragment is gone', async () => {
  expect(seed(null)).toBeNull()
  const fetcher = serve(anonymous)
  renderCallback()
  expect((await screen.findByRole('alert')).textContent).toBe(en.auth.callbackInvalid)
  expect(exchanged(fetcher)).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: en.auth.portalRetry }))
  await screen.findByText('sign-in page')
  expect(exchanged(fetcher)).toHaveLength(0)
})

it('never repeats a refused exchange and offers a new sign-in', async () => {
  seed(pair('refused'))
  const fetcher = serve(path => path === '/api/auth/callback'
    ? Response.json({ error: 'errors.portalLoginInvalid' }, { status: 401 })
    : anonymous(path))
  const first = renderCallback()
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.portalLoginInvalid)
  first.unmount()
  renderCallback()
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.portalLoginInvalid)
  expect(exchanged(fetcher)).toHaveLength(1)
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: en.auth.portalRetry })))
  fireEvent.click(screen.getByRole('button', { name: en.auth.portalRetry }))
  await screen.findByText('sign-in page')
  expect(exchanged(fetcher)).toHaveLength(1)
})

it('keeps a signed-in owner and offers a new sign-in when the Portal is unavailable', async () => {
  seed(pair('outage'))
  const fetcher = serve(path => path === '/api/auth/callback'
    ? Response.json({ error: 'errors.portalUnavailable' }, { status: 503, headers: { 'Retry-After': '30' } })
    : Response.json({ user: { id: 'owner-a' } }))
  renderCallback()
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.portalUnavailable)
  expect(screen.getByTestId('owner').textContent).toBe('owner-a')
  expect(screen.queryByText('workspace home')).toBeNull()
  expect(exchanged(fetcher)).toHaveLength(1)
  expect(screen.getByRole('button', { name: en.auth.portalRetry })).toBeTruthy()
})

it('starts a fresh sign-in when a signed-in owner retries a failed callback', async () => {
  seed(pair('retry'))
  const fetcher = serve(path => path === '/api/auth/callback'
    ? Response.json({ error: 'errors.portalLoginInvalid' }, { status: 401 })
    : path === '/api/auth/start' ? Response.json({ authorizeUrl: AUTHORIZE }) : Response.json({ user: { id: 'owner-a' } }))
  const leave = vi.fn()
  renderRoutes(leave)
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.portalLoginInvalid)
  fireEvent.click(screen.getByRole('button', { name: en.auth.portalRetry }))
  const action = await screen.findByRole('button', { name: en.auth.portalAction })
  expect(screen.queryByText('workspace home')).toBeNull()
  fireEvent.click(action)
  await waitFor(() => expect(leave).toHaveBeenCalledTimes(1))
  expect(leave.mock.calls[0][0]).toContain('/ru/backend/authorize?')
  expect(started(fetcher)).toHaveLength(1)
  // The spent pair is never replayed: only the new attempt reaches the Portal.
  expect(exchanged(fetcher)).toHaveLength(1)
})

it('returns a signed-in owner to the workspace from the sign-in page', async () => {
  serve(() => Response.json({ user: { id: 'owner-a' } }))
  renderRoutes(vi.fn(), '/login')
  await screen.findByText('workspace home')
})

it.each(['https://evil.test/steal', '//evil.test/steal', '/history?token=secret'])('resumes only an application destination: %s', async destination => {
  seed(pair('destination'))
  serve(path => path === '/api/auth/callback'
    ? Response.json({ user: { id: 'owner' }, returnTo: destination })
    : anonymous(path))
  renderCallback()
  await screen.findByText('workspace home')
})

it('ignores an answer that arrives after the visitor left the callback page', async () => {
  seed(pair('late'))
  let release!: (response: Response) => void
  serve(path => path === '/api/auth/callback'
    ? new Promise<Response>(resolve => { release = resolve })
    : anonymous(path))
  const view = renderCallback()
  await waitFor(() => expect(release).toBeTypeOf('function'))
  view.unmount()
  await act(async () => { release(Response.json({ user: { id: 'owner' }, returnTo: '/history' })); await Promise.resolve() })
  expect(screen.queryByText('history page')).toBeNull()
})

it.each(['guest', 'callback'])('serializes cookie writes when %s starts first in another tab', async first => {
  const request = mockBrowserLocks()
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  const writes: string[] = []
  serve(async path => {
    if (path === '/api/auth/entry') return Response.json({ guestEnabled: true })
    if (path === '/api/auth/guest' || path === '/api/auth/callback') {
      writes.push(path)
      if (writes.length === 1) await pending
      return Response.json({ user: { id: 'portal' }, returnTo: '/history' })
    }
    return anonymous(path)
  })
  renderRoutes(vi.fn(), '/login')
  const guest = await screen.findByRole('button', { name: en.auth.guestAction })
  const startGuest = () => fireEvent.click(guest)
  const callback = () => { seed(pair('race')); renderCallback() }
  const [start, other] = first === 'guest' ? [startGuest, callback] : [callback, startGuest]
  start()
  await waitFor(() => expect(writes).toEqual(['/api/auth/' + first]))
  await act(async () => { other() })
  expect(request).toHaveBeenCalledTimes(4)
  expect(writes).toHaveLength(1)
  release()
  await waitFor(() => expect(writes).toHaveLength(2))
  await screen.findByText('history page')
})

it.each(['broadcast', 'focus'])('DEV-1061 E05 invalidates a delayed guest read in another tab on %s', async via => {
  mockBrowserLocks()
  if (via === 'focus') vi.stubGlobal('BroadcastChannel', undefined)
  const guest = () => Response.json({ user: { id: 'G1' }, guest: true })
  let signedIn = false
  let delay = false
  let release!: () => void
  let guestRead: AbortSignal | undefined
  const fetcher = serve((path, init) => {
    if (path === '/api/auth/me') {
      if (signedIn) return Response.json({ user: { id: 'A' } })
      if (delay) {
        guestRead = init?.signal ?? undefined
        return new Promise(resolve => { release = () => resolve(guest()) })
      }
      return guest()
    }
    if (path === '/api/auth/callback') {
      signedIn = true
      return Response.json({ user: { id: 'A' }, returnTo: '/history' })
    }
    return anonymous(path)
  })
  renderRoutes(vi.fn(), '/login')
  await screen.findByText('G1')
  delay = true
  fireEvent(window, new Event('focus'))
  await waitFor(() => expect(release).toBeTypeOf('function'))
  seed(pair('delayed'))
  renderCallback()
  try {
    await screen.findByText('history page')
    expect(screen.getByText('A')).toBeTruthy()
    if (via === 'focus') fireEvent(window, new Event('focus'))
    await waitFor(() => expect(guestRead?.aborted).toBe(true))
  } finally {
    await act(async () => release())
  }
  await waitFor(() => expect(screen.getAllByText('A')).toHaveLength(2))
  expect(screen.queryByText('G1')).toBeNull()
  expect(exchanged(fetcher)).toHaveLength(1)
})
