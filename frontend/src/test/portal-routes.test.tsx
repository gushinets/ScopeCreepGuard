// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { routes } from '@/app/router'
import { SessionProvider } from '@/features/auth'
import { LocalizationProvider } from '@/shared/i18n/provider'
import en from '@/shared/i18n/messages/en.json'

type Handler = (path: string, init?: RequestInit) => Response | Promise<Response>
const guest: Handler = path => path === '/api/auth/me'
  ? Response.json({ error: 'errors.authRequired' }, { status: 401 })
  : Response.json({ error: 'errors.requestFailed' }, { status: 500 })

function renderAt(entry: string, handler: Handler = guest) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => handler(String(input), init)))
  const router = createMemoryRouter(routes, { initialEntries: [entry] })
  render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
  return router
}

beforeEach(() => { document.cookie = 'locale=en; Path=/' })
afterEach(() => { cleanup(); vi.unstubAllGlobals(); document.cookie = 'locale=; Max-Age=0; Path=/' })

it.each(['/forgot-password', '/reset-password', '/verify-email', '/confirm-email'])('leads a removed account link to Portal sign-in without its fragment: %s', async path => {
  const router = renderAt(`${path}#userId=10000000-0000-4000-8000-000000000001&token=secret-token`)
  await screen.findByRole('button', { name: en.auth.portalAction })
  expect(router.state.location.pathname).toBe('/login')
  expect(router.state.location.hash).toBe('')
  expect(document.body.textContent).not.toContain('secret-token')
})

it('keeps the protected route and query without copying fragments to the login URL', async () => {
  const router = renderAt('/drafts?draftPage=2#list')
  await screen.findByRole('button', { name: en.auth.portalAction })
  expect(router.state.location.pathname).toBe('/login')
  expect(new URLSearchParams(router.state.location.search).get('returnTo')).toBe('/drafts?draftPage=2')
})

it.each(['onboarding first', 'me first', 'expired'])('rechecks the shared session on focus (%s)', async order => {
  const identity = (id: string) => Response.json({ user: { id } })
  const refused = () => Response.json({ error: 'errors.authRequired' }, { status: 401 })
  let releaseMe!: () => void, releaseOnboarding!: () => void
  const me = new Promise<Response>(resolve => { releaseMe = () => resolve(identity('B')) })
  const onboarding = new Promise<Response>(resolve => { releaseOnboarding = () => resolve(refused()) })
  const projects: string[] = []
  let checks = 0, switched = false, stale = false
  const router = renderAt('/projects', (path, init) => {
    const owner = new Headers(init?.headers).get('X-SCG-Owner')
    if (path === '/api/auth/me') {
      if (!switched) return identity('A')
      if (++checks === 1) return me
      return order === 'expired' ? refused() : identity('B')
    }
    if (path === '/api/v2/profile/onboarding') {
      if (switched && owner === 'A') { stale = true; return onboarding }
      return Response.json({ status: 'completed', step: 4 })
    }
    if (path === '/api/v2/projects') {
      projects.push(owner ?? '')
      return Response.json({ projects: [] })
    }
    return new Response(null, { status: 204 })
  })
  await screen.findByRole('button', { name: en.nav.logout })
  switched = true
  fireEvent(window, new Event('focus'))
  await waitFor(() => { expect(checks).toBe(1); expect(stale).toBe(true) })
  if (order === 'me first') {
    await act(async () => releaseMe())
    await waitFor(() => expect(projects).toContain('B'))
    await act(async () => releaseOnboarding())
    expect(checks).toBe(1)
  } else {
    await act(async () => releaseOnboarding())
    await act(async () => releaseMe())
    await waitFor(() => expect(checks).toBe(2))
  }
  if (order === 'expired') {
    await screen.findByRole('button', { name: en.auth.portalAction })
    expect(projects).toEqual(['A'])
  } else {
    await waitFor(() => expect(projects).toEqual(['A', 'B']))
    expect(router.state.location.pathname).toBe('/projects')
  }
})

it('offers the single Portal action on /register without a local form', async () => {
  renderAt('/register')
  await screen.findByRole('button', { name: en.auth.portalAction })
  expect(screen.getAllByRole('button', { name: en.auth.portalAction })).toHaveLength(1)
  expect(screen.queryByLabelText(/email/i)).toBeNull()
  expect(document.querySelector('input[type="password"]')).toBeNull()
})

it('keeps the callback page reachable for a signed-in owner', async () => {
  renderAt('/portal-session/callback', path => path === '/api/auth/me' ? Response.json({ user: { id: 'owner-a' } }) : guest(path))
  expect((await screen.findByRole('alert')).textContent).toBe(en.auth.callbackInvalid)
  expect(screen.queryByRole('button', { name: en.nav.logout })).toBeNull()
  expect(screen.getByRole('button', { name: en.auth.portalRetry })).toBeTruthy()
})

it('returns keyboard focus to the sign-in action after leaving a failed callback', async () => {
  renderAt('/portal-session/callback')
  const retry = await screen.findByRole('button', { name: en.auth.portalRetry })
  expect(screen.getByRole('heading', { name: en.auth.callbackFailed })).toBeTruthy()
  await waitFor(() => expect(document.activeElement).toBe(retry))
  fireEvent.click(retry)
  const signIn = await screen.findByRole('button', { name: en.auth.portalAction })
  await waitFor(() => expect(document.activeElement).toBe(signIn))
})

it('never offers guest actions while the session cannot be loaded', async () => {
  let available = false
  let release!: () => void
  const recovery = new Promise<Response>(resolve => { release = () => resolve(guest('/api/auth/me')) })
  const router = renderAt('/', path => path === '/api/auth/me'
    ? (available ? recovery : Response.json({ error: 'errors.requestFailed' }, { status: 503 }))
    : guest(path))
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.authServiceUnavailable)
  expect(screen.queryByRole('button', { name: en.auth.portalAction })).toBeNull()
  expect(router.state.location.pathname).toBe('/')
  available = true
  const retry = screen.getByRole('button', { name: en.drafts.retry })
  retry.focus()
  fireEvent.click(retry)
  expect((await screen.findByRole('status')).textContent).toBe(en.auth.sessionChecking)
  expect(retry.getAttribute('aria-disabled')).toBe('true')
  expect(document.activeElement).toBe(retry)
  release()
  await screen.findByRole('button', { name: en.auth.portalAction })
  expect(router.state.location.pathname).toBe('/login')
})

it('signs out an existing session after reloading during a Portal outage', async () => {
  let outage = true
  let signedIn = true
  let sessionChecks = 0
  const router = renderAt('/', path => {
    if (path === '/api/auth/logout') {
      expect(outage).toBe(true)
      signedIn = false
      return Response.json({ ok: true })
    }
    if (path === '/api/auth/me') {
      sessionChecks++
      if (signedIn) return outage
        ? Response.json({ error: 'errors.portalUnavailable' }, { status: 503 })
        : Response.json({ user: { id: 'previous-owner' } })
    }
    return guest(path)
  })

  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.authServiceUnavailable)
  expect(screen.getByRole('button', { name: en.drafts.retry })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: en.nav.logout }))
  await screen.findByRole('button', { name: en.auth.portalAction })
  expect(signedIn).toBe(false)
  expect(router.state.location.pathname).toBe('/login')

  outage = false
  await act(async () => { fireEvent(window, new Event('focus')) })
  expect(sessionChecks).toBe(2)
  expect(screen.getByRole('button', { name: en.auth.portalAction })).toBeTruthy()
  expect(router.state.location.pathname).toBe('/login')
})
