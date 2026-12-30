// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { routes } from '@/app/router'
import { SessionProvider } from '@/features/auth'
import { LocalizationProvider } from '@/shared/i18n/provider'
import en from '@/shared/i18n/messages/en.json'
import { workflowFixture } from './workflow-fixture'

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
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.cookie = 'locale=; Max-Age=0; Path=/' })

const target = 'X-SCG-Logout-Target'
const identity = (id: string, session: string) => Response.json({ user: { id } }, { headers: { [target]: session } })
const outage = (session?: string) => Response.json({ error: 'errors.portalUnavailable' }, {
  status: 503, headers: session ? { [target]: session } : {},
})
const expired = () => Response.json({ error: 'errors.requestBodyInvalid' }, { status: 400 })
const workspace = (path: string) => path === '/api/v2/projects'
  ? Response.json({ projects: [] })
  : Response.json({ status: 'completed', step: 4 })
const button = (name: string) => screen.findByRole('button', { name })

it.each(['/projects/new?src=test#private', '/register'])('DEV-1061 E02 shows Portal when guests are disabled at %s', async entry => {
  const api = vi.fn((path: string, _init?: RequestInit) => path === '/api/auth/entry'
    ? Response.json({ guestEnabled: false }) : guest(path))
  const router = renderAt(entry, api)
  fireEvent.click(await button(en.auth.portalAction))
  const [, request] = api.mock.calls.find(([path]) => path === '/api/auth/start')!
  expect(JSON.parse(String(request?.body))).toEqual({ returnTo: entry === '/register' ? '/' : '/projects/new?src=test' })
  expect(router.state.location.pathname).toBe(entry === '/register' ? '/register' : '/login')
  expect(screen.queryByRole('button', { name: 'Start without registering' })).toBeNull()
})

it.each([true, false])('DEV-1061 E02 restores a guest or Portal workspace (%s)', async isGuest => {
  const api = vi.fn((path: string) => {
    if (path === '/api/auth/entry') return Response.json({ guestEnabled: true })
    if (path === '/api/auth/me') {
      return Response.json({ user: { id: 'existing' }, ...(isGuest ? { guest: true } : {}) })
    }
    if (path.startsWith('/api/v2/drafts?')) return Response.json({
      drafts: [{ id: 'saved', projectName: 'G1', requestPreview: 'Saved guest draft' }], total: 1, hasDrafts: true,
    })
    return workspace(path)
  })
  const router = renderAt(isGuest ? '/drafts' : '/login?returnTo=/projects/new', api)
  if (isGuest) await screen.findByText('Saved guest draft')
  else await screen.findByRole('textbox', { name: /Project name/ })
  expect(router.state.location.pathname).toBe(isGuest ? '/drafts' : '/projects/new')
  expect(screen.queryByRole('link', { name: en.auth.portalAction }) !== null).toBe(isGuest)
  expect(api.mock.calls.some(([path]) => path === '/api/auth/guest')).toBe(false)
})

it('DEV-1061 E06 preserves the owner and offers Portal on a guest quota refusal', async () => {
  let expired = false
  const command = '/api/v2/drafts/d1/analyses'
  const { fetcher } = workflowFixture()
  const api = vi.fn((path: string, init?: RequestInit) => {
    if (path === '/api/auth/me') return expired ? guest(path) : Response.json({ user: { id: 'G1' }, guest: true })
    if (path === '/api/auth/entry') return Response.json({ guestEnabled: true })
    if (path === command) return expired
      ? Response.json({ error: 'errors.authRequired' }, { status: 401 })
      : Response.json({ error: 'errors.guestQuotaExceeded' }, { status: 403 })
    return fetcher(path, init)
  })
  const router = renderAt('/', api)
  fireEvent.click(await button(en.check.checkScope))
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.guestQuotaExceeded)
  expect(new Headers(api.mock.calls.find(([path]) => path === command)?.[1]?.headers).get('X-SCG-Owner')).toBe('G1')
  expect(router.state.location.pathname).toBe('/')
  expect(within(screen.getByRole('main')).getByRole('link', { name: en.auth.portalAction }).getAttribute('href')).toBe('/login')
  expect(JSON.parse(sessionStorage.getItem('scg:llm-commands:G1') ?? '[]')).toEqual([])
  expired = true
  fireEvent.click(await button(en.check.checkScope))
  await button(en.auth.portalAction)
  expect(router.state.location.pathname).toBe('/login')
  expect(screen.queryByDisplayValue('Add a page')).toBeNull()
  expect(screen.queryByRole('link', { name: en.auth.portalAction })).toBeNull()
  expect(api.mock.calls.filter(([path]) => path === command)).toHaveLength(2)
  expect(api.mock.calls.filter(([path]) => path === '/api/auth/guest')).toHaveLength(0)
  sessionStorage.removeItem('scg:llm-commands:G1')
})

it.each(['A2', 'B', 'guest', 'outage'])('rechecks after losing an unbound exit before %s', async next => {
  let checks = 0
  const exits: (string | null)[] = []
  renderAt('/projects', (path, init) => {
    if (path === '/api/auth/me') {
      if (++checks === 1 || next === 'outage') return outage()
      return next === 'guest' ? guest(path) : identity(next[0], next)
    }
    if (path === '/api/auth/logout') {
      exits.push(new Headers(init?.headers).get(target))
      throw new TypeError('no response')
    }
    return workspace(path)
  })
  fireEvent.click(await button(en.nav.logout))
  await waitFor(() => expect(screen.queryByRole('button', { name: en.nav.logout })).toBeNull())
  fireEvent(window, new Event('focus'))
  expect(checks).toBe(1)
  fireEvent.click(await button(en.drafts.retry))
  await waitFor(() => expect(checks).toBe(2))
  expect(exits).toEqual([null])
  if (next === 'guest') await button(en.auth.portalAction)
  else if (next === 'outage') await button(en.drafts.retry)
  else {
    fireEvent.click(await button(en.nav.logout))
    await waitFor(() => expect(exits).toEqual([null, next]))
  }
})

it.each([false, true])('keeps the outage selector across a lost sign-out with lost focus response %s', async loseFocus => {
  const exits: (string | null)[] = []
  let checks = 0
  renderAt('/projects', (path, init) => {
    if (path === '/api/auth/me') {
      if (exits.length > 1) return identity('B', 'B1')
      if (++checks > 1) throw new TypeError('no response')
      return outage('A1')
    }
    if (path === '/api/auth/logout') {
      exits.push(new Headers(init?.headers).get(target))
      if (exits.length === 1) throw new TypeError('no response')
      return expired()
    }
    return workspace(path)
  })
  await button(en.nav.logout)
  if (loseFocus) await act(async () => { fireEvent(window, new Event('focus')) })
  expect(checks).toBe(loseFocus ? 2 : 1)
  fireEvent.click(await button(en.nav.logout))
  await waitFor(() => expect(screen.queryByRole('button', { name: en.nav.logout })).toBeNull())
  fireEvent.click(await button(en.drafts.retry))
  await waitFor(() => expect(exits).toEqual(['A1', 'A1']))
  await button(en.nav.logout)
})

it('drops the previous workspace destination on explicit logout', async () => {
  const router = renderAt('/projects?draftPage=2', path => {
    if (path === '/api/auth/me') return identity('A', 'A1')
    if (path === '/api/auth/logout') return Response.json({ ok: true })
    return workspace(path)
  })
  fireEvent.click(await button(en.nav.logout))
  await button(en.auth.portalAction)
  expect(router.state.location.pathname + router.state.location.search).toBe('/login')
})

it.each([false, undefined])('confirms a retried logout without another cookie (checkSession %s)', async checkSession => {
  let checks = 0, exits = 0
  const router = renderAt('/projects?draftPage=2', path => {
    if (path === '/api/auth/me') return ++checks === 1 ? identity('A', 'A1') : outage()
    if (path === '/api/auth/logout') return ++exits === 1 ? outage('A1') : Response.json({ ok: true, checkSession })
    return workspace(path)
  })
  fireEvent.click(await button(en.nav.logout))
  fireEvent.click(await button(en.drafts.retry))
  await button(en.auth.portalAction)
  expect(router.state.location.pathname + router.state.location.search).toBe('/login')
  expect(checks).toBe(1)
  expect(exits).toBe(2)
  expect(screen.getByRole('heading', { name: en.auth.signedOut })).toBeTruthy()
  expect(screen.queryByRole('alert')).toBeNull()
  await act(async () => { fireEvent(window, new Event('focus')) })
  expect(checks).toBe(2)
  expect(screen.queryByRole('button', { name: en.nav.logout })).toBeNull()
  expect(screen.queryByText(en.auth.sessionUnavailable)).toBeNull()
})

it.each(['A2', 'B1', 'guest', 'gateway'])('keeps a confirmed exit separate from an unavailable replacement %s', async next => {
  let checks = 0
  const exits: (string | null)[] = []
  const router = renderAt('/projects', (path, init) => {
    if (path === '/api/auth/me') {
      if (++checks === 1) return identity('A', 'A1')
      if (checks < 5) return outage(next === 'gateway' || next === 'guest' ? undefined : next)
      if (next === 'guest') return guest(path)
      return next === 'A2' ? identity('A', 'A2') : identity('B', 'B1')
    }
    if (path === '/api/auth/logout') {
      exits.push(new Headers(init?.headers).get(target))
      return exits.length === 1 ? outage('A1') : Response.json({ ok: true, checkSession: true })
    }
    return workspace(path)
  })
  fireEvent.click(await button(en.nav.logout))
  fireEvent.click(await button(en.drafts.retry))
  await waitFor(() => expect(checks).toBe(2))
  await button(en.drafts.retry)
  for (const event of [new Event('focus'), new PageTransitionEvent('pageshow', { persisted: true })]) {
    expect(screen.queryByRole('button', { name: en.nav.logout })).toBeNull()
    expect(screen.queryByText(en.auth.sessionUnavailable)).toBeNull()
    expect(screen.getByRole('heading', { name: en.auth.signedOut })).toBeTruthy()
    expect(screen.getByRole('alert').textContent).toBe(en.auth.replacementUnavailable)
    await act(async () => { fireEvent(window, event) })
  }
  expect(checks).toBe(4)
  expect(screen.queryByRole('button', { name: en.nav.logout })).toBeNull()
  fireEvent.click(await button(en.drafts.retry))
  if (next === 'guest') {
    await button(en.auth.portalAction)
    expect(screen.getByRole('heading', { name: en.auth.signedOut })).toBeTruthy()
    expect(router.state.location.pathname + router.state.location.search).toBe('/login')
  } else await button(en.nav.logout)
  expect(checks).toBe(5)
  expect(exits).toEqual(['A1', 'A1'])
})

it('finishes loading the workspace if a repeat sign-in interrupts the first read', async () => {
  let checks = 0, reads = 0
  renderAt('/projects/new', path => {
    if (path === '/api/auth/me') return identity('A', ++checks === 1 ? 'A1' : 'A2')
    if (path === '/api/v2/projects' && ++reads === 1) return Response.json({}, { status: 401 })
    return workspace(path)
  })
  await screen.findByRole('textbox', { name: /Project name/ })
  expect(reads).toBe(2)
  expect(checks).toBe(2)
})

it.each(['A', 'B', 'guest'])('hides edits during an unavailable recheck and recovers for %s', async next => {
  let checks = 0
  let refuse!: () => void
  const old = new Promise<Response>(resolve => { refuse = () => resolve(Response.json({}, { status: 401 })) })
  renderAt('/projects/new', (path, init) => {
    if (path === '/api/auth/me') {
      if (++checks === 1) return identity('A', 'A1')
      if (checks === 2) return outage('A2')
      return next === 'guest' ? guest(path) : identity(next, next + '2')
    }
    if (path === '/api/v2/profile/onboarding' && !init?.method && checks === 1) return old
    return workspace(path)
  })
  const input = await screen.findByRole('textbox', { name: /Project name/ })
  fireEvent.change(input, { target: { value: 'Private edit' } })
  await act(async () => refuse())
  const retry = await button(en.drafts.retry)
  expect(screen.queryByRole('textbox', { name: /Project name/ })).toBeNull()
  const discard = vi.spyOn(window, 'confirm').mockReturnValue(false)
  fireEvent.click(await button(en.nav.logout))
  expect(discard).toHaveBeenCalledOnce()
  fireEvent.click(retry)
  if (next === 'guest') await button(en.auth.portalAction)
  else await screen.findByRole('textbox', { name: /Project name/ })
  expect(screen.queryByDisplayValue('Private edit')).toBe(next === 'A' ? input : null)
  expect(checks).toBe(3)
})

it.each(['A1', 'A2', 'B1'])('uses the cookie selector to protect an editor during a focus outage for %s', async next => {
  let checks = 0
  renderAt('/projects/new', path => {
    if (path !== '/api/auth/me') return workspace(path)
    if (++checks === 1) return identity('A', 'A1')
    if (checks === 2) return outage(next)
    return identity(next[0], next)
  })
  const input = await screen.findByRole('textbox', { name: /Project name/ })
  fireEvent.change(input, { target: { value: 'Private edit' } })
  await act(async () => { fireEvent(window, new Event('focus')) })
  const retry = await button(en.drafts.retry)
  expect(screen.queryByRole('textbox', { name: /Project name/ })).toBe(next === 'A1' ? input : null)
  fireEvent.click(retry)
  await screen.findByRole('textbox', { name: /Project name/ })
  expect(screen.queryByDisplayValue('Private edit')).toBe(next === 'B1' ? null : input)
})

it.each(['guest', 'B', 'outage', 'lost body', 'invalid confirmation'])('leaves a terminal logout refusal for %s', async next => {
  let checks = 0
  const retry = next === 'lost body' || next === 'invalid confirmation'
  const exits: (string | null)[] = []
  renderAt('/projects', (path, init) => {
    if (path === '/api/auth/me') {
      if (++checks === 1) return identity('A', 'A1')
      if (next === 'outage') return outage()
      return next === 'B' ? identity('B', 'B1') : guest(path)
    }
    if (path === '/api/auth/logout') {
      exits.push(new Headers(init?.headers).get(target))
      if (retry && exits.length === 1) return next === 'lost body' ? new Response('') : Response.json({ ok: false })
      return expired()
    }
    return workspace(path)
  })
  fireEvent.click(await button(en.nav.logout))
  if (retry) fireEvent.click(await button(en.drafts.retry))
  await waitFor(() => expect(checks).toBe(2))
  if (next === 'outage') expect((await screen.findByRole('alert')).textContent).toBe(en.errors.authServiceUnavailable)
  else await button(next === 'B' ? en.nav.logout : en.auth.portalAction)
  expect(exits).toEqual(retry ? ['A1', 'A1'] : ['A1'])
})

it.each(['before', 'after'])('retains a dirty form when A1 refuses %s focus confirms A2', async order => {
  let releaseOld!: () => void, releaseFocus!: () => void, releaseCheck!: () => void
  const old = new Promise<Response>(resolve => { releaseOld = () => resolve(Response.json({}, { status: 401 })) })
  const focus = new Promise<Response>(resolve => { releaseFocus = () => resolve(identity('A', 'A2')) })
  const fresh = new Promise<Response>(resolve => { releaseCheck = () => resolve(identity('A', 'A2')) })
  let checks = 0, onboarding = 0
  const exits: (string | null)[] = []
  const router = renderAt('/projects/new', (path, init) => {
    if (path === '/api/auth/me') {
      checks++
      if (checks === 1) return identity('A', 'A1')
      return checks === 2 ? focus : fresh
    }
    if (path === '/api/v2/profile/onboarding' && !init?.method && ++onboarding === 1) return old
    if (path === '/api/auth/logout') {
      exits.push(new Headers(init?.headers).get(target))
      return Response.json({ ok: true })
    }
    return workspace(path)
  })
  const input = await screen.findByRole('textbox', { name: /Project name/ })
  fireEvent.change(input, { target: { value: 'Unsaved name' } })
  fireEvent(window, new Event('focus'))
  await waitFor(() => expect(checks).toBe(2))
  if (order === 'before') {
    await act(async () => releaseOld())
    await waitFor(() => expect(checks).toBe(3))
    expect(screen.queryByRole('textbox', { name: /Project name/ })).toBeNull()
    await act(async () => { releaseFocus(); releaseCheck() })
  } else {
    await act(async () => releaseFocus())
    await act(async () => releaseOld())
    expect(checks).toBe(2)
  }
  expect(router.state.location.pathname).toBe('/projects/new')
  expect(screen.getByRole('textbox', { name: /Project name/ })).toBe(input)
  expect(screen.getByDisplayValue('Unsaved name')).toBe(input)
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  fireEvent.click(await button(en.nav.logout))
  await waitFor(() => expect(exits).toEqual(['A2']))
})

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

it('DEV-1061 E06 never offers guest actions while the session cannot be loaded', async () => {
  let available = false
  let release!: () => void
  const recovery = new Promise<Response>(resolve => { release = () => resolve(guest('/api/auth/me')) })
  const api = vi.fn((path: string) => path === '/api/auth/me'
    ? (available ? recovery : Response.json({ error: 'errors.requestFailed' }, { status: 503 }))
    : path === '/api/auth/entry' ? Response.json({ guestEnabled: true }) : guest(path))
  const router = renderAt('/', api)
  expect((await screen.findByRole('alert')).textContent).toBe(en.errors.authServiceUnavailable)
  expect(screen.queryByRole('button', { name: en.auth.portalAction })).toBeNull()
  expect(screen.queryByRole('button', { name: en.auth.guestAction })).toBeNull()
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
  await button(en.auth.guestAction)
  expect(api.mock.calls.some(([path]) => path === '/api/auth/guest')).toBe(false)
  expect(router.state.location.pathname).toBe('/login')
})

it('DEV-1061 E06 retries the failed guest logout without automatically starting another guest', async () => {
  let exits = 0
  const api = vi.fn((path: string) => {
    if (path === '/api/auth/me') return Response.json({ user: { id: 'G1' }, guest: true }, { headers: { [target]: 'G1' } })
    if (path === '/api/auth/logout') return ++exits === 1 ? outage('G1') : Response.json({ ok: true })
    if (path === '/api/auth/entry') return Response.json({ guestEnabled: true })
    return workspace(path)
  })
  renderAt('/projects', api)
  fireEvent.click(await button(en.nav.logout))
  fireEvent.click(await button(en.drafts.retry))
  await button(en.auth.guestAction)
  expect(exits).toBe(2)
  expect(api.mock.calls.some(([path]) => path === '/api/auth/guest')).toBe(false)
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
