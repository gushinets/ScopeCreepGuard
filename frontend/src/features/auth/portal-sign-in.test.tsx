// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { MemoryRouter, Route, Routes } from 'react-router'
import { LocalizationProvider } from '@/shared/i18n/provider'
import en from '@/shared/i18n/messages/en.json'
import { PortalSignIn } from './portal-sign-in'
import { SessionProvider } from './session'

const opaque = (seed: string) => seed.repeat(43).slice(0, 43)
const AUTHORIZE = `https://portal.test/ru/backend/authorize?consumer_id=scope-creep-guard&state=${opaque('s')}&code_challenge=${opaque('c')}&code_challenge_method=S256`

type Handler = (path: string, init?: RequestInit) => Response | Promise<Response>
const guest: Handler = path => path === '/api/auth/me'
  ? Response.json({ error: 'errors.authRequired' }, { status: 401 })
  : Response.json({ error: 'errors.requestFailed' }, { status: 500 })

function serve(handler: Handler) {
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => handler(String(input), init))
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

function renderSignIn(entry = '/login') {
  const leave = vi.fn()
  render(<LocalizationProvider><SessionProvider><MemoryRouter initialEntries={[entry]}><Routes><Route path="/login" element={<PortalSignIn leave={leave} />} /><Route path="/history" element={<p>history page</p>} /></Routes></MemoryRouter></SessionProvider></LocalizationProvider>)
  return leave
}

const started = (fetcher: ReturnType<typeof serve>) => fetcher.mock.calls.filter(([input]) => String(input) === '/api/auth/start')

beforeEach(() => { document.cookie = 'locale=en; Path=/' })
afterEach(() => { cleanup(); vi.unstubAllGlobals(); document.cookie = 'locale=; Max-Age=0; Path=/' })

it.each([true, false, 'false', 'unavailable', 'offline'])('DEV-1061 E01 uses only a positive mode response (%s)', async mode => {
  let release!: (response: Response) => void
  let disconnect!: () => void
  const entry = new Promise<Response>((resolve, reject) => {
    release = resolve
    disconnect = () => reject(new TypeError('offline'))
  })
  const fetcher = serve(path => {
    if (path === '/api/auth/entry') return entry
    if (path === '/api/auth/guest') return new Promise<Response>(() => {})
    return guest(path)
  })
  const start = () => screen.queryByRole('button', { name: 'Start without registering' })
  const requests = () => fetcher.mock.calls.filter(([path]) => path === '/api/auth/guest')
  renderSignIn()
  await screen.findByRole('status', { name: 'Checking sign-in options' })
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/auth/entry', expect.anything()))
  expect(start()).toBeNull()
  expect(requests()).toHaveLength(0)
  await act(async () => {
    if (mode === 'offline') disconnect()
    else if (mode === 'unavailable') release(Response.json({}, { status: 503 }))
    else release(Response.json({ guestEnabled: mode }))
  })
  if (mode === true) {
    const action = await screen.findByRole('button', { name: 'Start without registering' })
    expect(requests()).toHaveLength(0)
    vi.stubGlobal('navigator', { locks: { request: (_name: string, send: () => Promise<unknown>) => send() } })
    fireEvent.click(action)
    fireEvent.click(action)
    expect(requests()).toHaveLength(1)
  } else {
    expect(start()).toBeNull()
    expect(requests()).toHaveLength(0)
    await screen.findByRole('button', { name: en.auth.portalAction })
  }
})

it('asks its own API for the Portal page and leaves the application for it', async () => {
  const fetcher = serve(path => path === '/api/auth/start' ? Response.json({ authorizeUrl: AUTHORIZE }) : guest(path))
  const leave = renderSignIn('/login?returnTo=/history')
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  await waitFor(() => expect(leave).toHaveBeenCalledTimes(1))
  expect(leave.mock.calls[0][0]).toContain('/ru/backend/authorize?')
  expect(started(fetcher)).toHaveLength(1)
  const [, init] = started(fetcher)[0]
  expect(init?.method).toBe('POST')
  expect(init?.credentials).toBe('same-origin')
  expect(JSON.parse(String(init?.body))).toEqual({ returnTo: '/history' })
  expect(fetcher.mock.calls.every(([input]) => String(input).startsWith('/api/'))).toBe(true)
})

it('waits for the start answer without sending a second request', async () => {
  let release!: (response: Response) => void
  const fetcher = serve(path => path === '/api/auth/start' ? new Promise<Response>(resolve => { release = resolve }) : guest(path))
  const leave = renderSignIn()
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  expect((await screen.findByRole('status')).textContent).toBe(en.auth.portalWaiting)
  const waiting = screen.getByRole('button', { name: en.auth.portalAction }) as HTMLButtonElement
  expect(waiting.disabled).toBe(true)
  fireEvent.click(waiting)
  expect(started(fetcher)).toHaveLength(1)
  release(Response.json({ authorizeUrl: AUTHORIZE }))
  await waitFor(() => expect(leave).toHaveBeenCalledTimes(1))
})

it('DEV-1061 E06 keeps the visitor here, explains a Portal outage and returns focus to the action', async () => {
  let attempt = 0
  const fetcher = serve(path => path === '/api/auth/start'
    ? (++attempt === 1
      ? Response.json({ error: 'errors.portalUnavailable' }, { status: 503, headers: { 'Retry-After': '30' } })
      : Response.json({ authorizeUrl: AUTHORIZE }))
    : path === '/api/auth/entry' ? Response.json({ guestEnabled: true }) : guest(path))
  const leave = renderSignIn()
  await screen.findByRole('button', { name: en.auth.guestAction })
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.portalUnavailable)
  const retry = screen.getByRole('button', { name: en.auth.portalRetry })
  await waitFor(() => expect(document.activeElement).toBe(retry))
  expect(leave).not.toHaveBeenCalled()
  fireEvent.click(retry)
  await waitFor(() => expect(leave).toHaveBeenCalledTimes(1))
  expect(started(fetcher)).toHaveLength(2)
  expect(fetcher.mock.calls.some(([path]) => path === '/api/auth/guest')).toBe(false)
})

it.each([
  ['an insecure page', `http://portal.test/ru/backend/authorize?consumer_id=scope-creep-guard&state=${opaque('s')}&code_challenge=${opaque('c')}&code_challenge_method=S256`],
  ['another path', `https://portal.test/authorize?consumer_id=scope-creep-guard&state=${opaque('s')}&code_challenge=${opaque('c')}&code_challenge_method=S256`],
])('refuses to leave for %s', async (_label, authorizeUrl) => {
  serve(path => path === '/api/auth/start' ? Response.json({ authorizeUrl }) : guest(path))
  const leave = renderSignIn()
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.requestFailed)
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: en.auth.portalRetry })))
  expect(leave).not.toHaveBeenCalled()
})

it('moves to the callback origin sign-in page when the API asks for it', async () => {
  const fetcher = serve(path => path === '/api/auth/start'
    ? Response.json({ startUrl: 'http://localhost:3000/login?returnTo=%2Fhistory' })
    : guest(path))
  const leave = renderSignIn('/login?returnTo=/history')
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  await waitFor(() => expect(leave).toHaveBeenCalledTimes(1))
  expect(leave.mock.calls[0][0]).toBe('http://localhost:3000/login?returnTo=%2Fhistory')
  expect(started(fetcher)).toHaveLength(1)
})

it.each([
  ['a script', 'javascript:alert(1)'],
  ['another page', 'https://app.test/projects'],
  ['credentials', 'https://user:secret@app.test/login'],
])('refuses to leave for %s as the entry page', async (_label, startUrl) => {
  serve(path => path === '/api/auth/start' ? Response.json({ startUrl }) : guest(path))
  const leave = renderSignIn()
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.requestFailed)
  expect(leave).not.toHaveBeenCalled()
})

it('refuses an ambiguous start response without leaving', async () => {
  serve(path => path === '/api/auth/start'
    ? Response.json({ startUrl: 'https://app.test/login?returnTo=%2F', authorizeUrl: AUTHORIZE })
    : guest(path))
  const leave = renderSignIn()
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.requestFailed)
  expect(leave).not.toHaveBeenCalled()
})

it('reports a transport failure without leaving', async () => {
  serve(path => path === '/api/auth/start' ? Promise.reject(new TypeError('offline')) : guest(path))
  const leave = renderSignIn()
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.requestFailed)
  expect(leave).not.toHaveBeenCalled()
})

it.each([
  ['https://evil.test/steal', '/'],
  ['//evil.test/steal', '/'],
  ['/projects?token=secret', '/'],
  ['/drafts?%74oken=secret', '/'],
  ['/drafts?draftPage=2\t', '/'],
  ['/drafts?draftPage=2#list', '/drafts?draftPage=2'],
  ['/drafts?filter=a%23b#list', '/drafts?filter=a%23b'],
])('sends only an application path and query as returnTo: %s', async (value, expected) => {
  const fetcher = serve(path => path === '/api/auth/start' ? Response.json({ authorizeUrl: AUTHORIZE }) : guest(path))
  const leave = renderSignIn(`/login?returnTo=${encodeURIComponent(value)}`)
  fireEvent.click(await screen.findByRole('button', { name: en.auth.portalAction }))
  await waitFor(() => expect(leave).toHaveBeenCalledTimes(1))
  expect(JSON.parse(String(started(fetcher)[0][1]?.body))).toEqual({ returnTo: expected })
})

function browserLocks() {
  let queue = Promise.resolve()
  const request = vi.fn((_name: string, run: () => Promise<unknown>) => {
    const result = queue.then(run)
    queue = result.then(() => undefined, () => undefined)
    return result
  })
  vi.stubGlobal('navigator', { locks: { request } })
  return request
}

const guestResponse = (target: string) => Response.json({ user: { id: 'guest' }, guest: true },
  { headers: { 'X-SCG-Logout-Target': target } })

it('keeps guest navigation after a preceding anonymous focus check releases the lock', async () => {
  const request = browserLocks()
  let release!: () => void
  let checks = 0
  const fetcher = serve(path => {
    if (path === '/api/auth/entry') return Response.json({ guestEnabled: true })
    if (path === '/api/auth/guest') return guestResponse('selected')
    if (path === '/api/auth/me' && ++checks === 2) return new Promise(resolve => { release = () => resolve(guest(path)) })
    return guest(path)
  })
  renderSignIn('/login?returnTo=/history')
  await screen.findByRole('button', { name: en.auth.guestAction })
  fireEvent.focus(window)
  fireEvent.click(await screen.findByRole('button', { name: en.auth.guestAction }))
  expect(request).toHaveBeenCalledTimes(3)
  expect(fetcher.mock.calls.some(([path]) => path === '/api/auth/guest')).toBe(false)
  release()
  await screen.findByText('history page')
})

it.each(['selected', 'replacement'])('only follows the same guest after focus adopted the %s session', async target => {
  const close = vi.fn()
  vi.stubGlobal('indexedDB', { open: () => {
    const request = { result: { close }, onupgradeneeded: vi.fn(), onsuccess: vi.fn() }
    queueMicrotask(() => { request.onupgradeneeded(); request.onsuccess() })
    return request
  } })
  let release!: () => void
  const json = vi.fn(() => new Promise(resolve => { release = () => resolve({ user: { id: 'guest' }, guest: true }) }))
  serve(path => {
    if (path === '/api/auth/entry') return Response.json({ guestEnabled: true })
    if (path === '/api/auth/guest') return Object.assign(guestResponse('selected'), { json })
    if (path === '/api/auth/me' && json.mock.calls.length) return guestResponse(target)
    return guest(path)
  })
  renderSignIn('/login?returnTo=/history')
  fireEvent.click(await screen.findByRole('button', { name: en.auth.guestAction }))
  await waitFor(() => expect(json).toHaveBeenCalled())
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  expect(screen.queryByRole('button', { name: en.auth.guestAction })).toBeNull()
  expect(close).not.toHaveBeenCalled()
  await act(async () => release())
  expect(close).toHaveBeenCalledTimes(1)
  expect(!!screen.queryByText('history page')).toBe(target === 'selected')
})

it('moves guest entry to the callback origin with the requested destination', async () => {
  browserLocks()
  serve(path => path === '/api/auth/entry' ? Response.json({ guestEnabled: true })
    : path === '/api/auth/guest' ? Response.json({ startUrl: 'http://localhost:3000/login' }) : guest(path))
  const leave = renderSignIn('/login?returnTo=/history')
  fireEvent.click(await screen.findByRole('button', { name: en.auth.guestAction }))
  await waitFor(() => expect(leave).toHaveBeenCalledWith('http://localhost:3000/login?returnTo=%2Fhistory'))
})

it('keeps Portal available when the browser cannot coordinate guest cookies', async () => {
  vi.stubGlobal('indexedDB', undefined)
  const fetcher = serve(path => path === '/api/auth/entry' ? Response.json({ guestEnabled: true }) : guest(path))
  renderSignIn()
  fireEvent.click(await screen.findByRole('button', { name: en.auth.guestAction }))
  await screen.findByText(en.auth.entryUnavailable)
  expect(fetcher.mock.calls.some(([path]) => path === '/api/auth/guest')).toBe(false)
  expect((screen.getByRole('button', { name: en.auth.portalAction }) as HTMLButtonElement).disabled).toBe(false)
})
