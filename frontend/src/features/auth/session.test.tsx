// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { routes } from '@/app/router'
import { downloadDraftCsv, workflowApi, WorkflowOperations } from '@/features/drafts'
import { apiJson } from '@/shared/api/client'
import { LocalizationProvider } from '@/shared/i18n/provider'
import en from '@/shared/i18n/messages/en.json'
import { SessionProvider, useSession } from './session'

function Owner() {
  const { user, error } = useSession()
  return <p data-testid="owner" data-guest={user && 'guest' in user && user.guest === true}>{user?.id || error || 'anonymous'}</p>
}
function Controls() {
  const { authenticated, logout } = useSession()
  return <>
    <button onClick={() => authenticated({ id: 'owner-b' })}>adopt owner B</button>
    <button onClick={() => { void logout() }}>sign out</button>
  </>
}
function renderSession() {
  return render(<SessionProvider><Owner /><Controls /></SessionProvider>)
}
function pending() {
  let resolve!: (response: Response) => void
  return { promise: new Promise<Response>(done => { resolve = done }), resolve }
}
const refused = () => Response.json({ error: 'errors.authRequired' }, { status: 401 })

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

it('ignores a refusal that started under the previous owner', async () => {
  const protectedRequest = pending()
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input)
    if (path === '/api/auth/me') return Response.json({ user: { id: 'owner-a' } })
    if (path === '/api/v2/projects') return protectedRequest.promise
    return Response.json({ ok: true })
  }))
  renderSession()
  await screen.findByText('owner-a')
  const refusal = apiJson('/api/v2/projects').catch(failure => failure)
  fireEvent.click(screen.getByRole('button', { name: 'adopt owner B' }))
  await screen.findByText('owner-b')
  protectedRequest.resolve(refused())
  await expect(refusal).resolves.toMatchObject({ status: 401 })
  expect(screen.getByTestId('owner').textContent).toBe('owner-b')
})

it('ends the session on a refusal from the current owner', async () => {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => String(input) === '/api/auth/me'
    ? Response.json({ user: { id: 'owner-a' } })
    : refused()))
  renderSession()
  await screen.findByText('owner-a')
  await expect(apiJson('/api/v2/projects')).rejects.toMatchObject({ status: 401 })
  await waitFor(() => expect(screen.getByTestId('owner').textContent).toBe('anonymous'))
})

it('coalesces simultaneous refusals and blocks protected calls until identity is confirmed', async () => {
  const confirmation = pending()
  const me = vi.fn().mockResolvedValueOnce(Response.json({ user: { id: 'A' } })).mockReturnValue(confirmation.promise)
  const protectedCall = vi.fn(async () => refused())
  vi.stubGlobal('fetch', (path: string) => path === '/api/auth/me' ? me() : protectedCall())
  renderSession()
  await screen.findByText('A')
  await act(async () => {
    await Promise.allSettled([apiJson('/api/v2/projects'), apiJson('/api/v2/profile/onboarding')])
    await expect(apiJson('/api/v2/projects')).rejects.toMatchObject({ name: 'AbortError' })
  })
  expect(protectedCall).toHaveBeenCalledTimes(2)
  expect(me).toHaveBeenCalledTimes(2)
  await act(async () => confirmation.resolve(Response.json({ user: { id: 'B' } })))
  await screen.findByText('B')
})

it('clears the identity on sign-out and ignores refusals that were already in flight', async () => {
  const protectedRequest = pending()
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input)
    if (path === '/api/auth/me') return Response.json({ user: { id: 'owner-a' } })
    if (path === '/api/v2/projects') return protectedRequest.promise
    return Response.json({ ok: true })
  })
  vi.stubGlobal('fetch', fetcher)
  renderSession()
  await screen.findByText('owner-a')
  const refusal = apiJson('/api/v2/projects').catch(failure => failure)
  fireEvent.click(screen.getByRole('button', { name: 'sign out' }))
  await waitFor(() => expect(screen.getByTestId('owner').textContent).toBe('anonymous'))
  expect(fetcher.mock.calls.filter(([input]) => String(input) === '/api/auth/logout')).toHaveLength(1)
  protectedRequest.resolve(refused())
  await expect(refusal).resolves.toMatchObject({ status: 401 })
  expect(screen.getByTestId('owner').textContent).toBe('anonymous')
})

it('DEV-1061 I10 rechecks the other tab after logout without a focus event', async () => {
  let active = true
  const me = vi.fn(() => active ? Response.json({ user: { id: 'A' } }) : refused())
  vi.stubGlobal('fetch', async (path: string) => {
    if (path === '/api/auth/me') return me()
    if (path === '/api/auth/logout') active = false
    return Response.json({ ok: true })
  })
  const first = renderHook(useSession, { wrapper: SessionProvider })
  await waitFor(() => expect(first.result.current.user?.id).toBe('A'))
  const second = renderHook(useSession, { wrapper: SessionProvider })
  await waitFor(() => expect(second.result.current.user?.id).toBe('A'))
  await act(() => first.result.current.logout())
  await waitFor(() => expect(second.result.current.user).toBeNull())
  expect(me).toHaveBeenCalledTimes(3)
})

it('does not let a stale session answer replace a newer owner', async () => {
  const me = pending()
  const fetcher = vi.fn(async (input: RequestInfo | URL) => String(input) === '/api/auth/me' ? me.promise : Response.json({ ok: true }))
  vi.stubGlobal('fetch', fetcher)
  renderSession()
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/auth/me', expect.anything()))
  fireEvent.click(screen.getByRole('button', { name: 'adopt owner B' }))
  await screen.findByText('owner-b')
  await act(async () => { me.resolve(Response.json({ user: { id: 'owner-a' } })); await Promise.resolve() })
  expect(screen.getByTestId('owner').textContent).toBe('owner-b')
})

it('does not recheck an owner mismatch while signing out', async () => {
  const logout = pending()
  const signOut = vi.fn(() => logout.promise)
  const me = vi.fn(async () => Response.json({ user: { id: 'A' } }))
  vi.stubGlobal('fetch', (path: string) => {
    if (path === '/api/auth/me') return me()
    if (path === '/api/auth/logout') return signOut()
    return Promise.resolve(refused())
  })
  renderSession()
  await screen.findByText('A')
  fireEvent.click(screen.getByRole('button', { name: 'sign out' }))
  fireEvent.click(screen.getByRole('button', { name: 'sign out' }))
  expect(signOut).toHaveBeenCalledOnce()
  await expect(apiJson('/api/v2/profile/onboarding')).rejects.toMatchObject({ status: 401 })
  fireEvent(window, new Event('focus'))
  await act(async () => logout.resolve(Response.json({ ok: true })))
  expect(me).toHaveBeenCalledOnce()
  expect(screen.getByTestId('owner').textContent).toBe('anonymous')
})

it('blocks automatic session checks as soon as sign-out fails, before React commits the error', async () => {
  const me = vi.fn(async () => Response.json({ user: { id: 'A' } }))
  vi.stubGlobal('fetch', (path: string) => path === '/api/auth/me' ? me() : Response.json({}, { status: 503 }))
  const { result } = renderHook(useSession, { wrapper: SessionProvider })
  await waitFor(() => expect(result.current.user?.id).toBe('A'))
  await act(async () => {
    await result.current.logout()
    fireEvent(window, new Event('focus'))
    fireEvent(window, new PageTransitionEvent('pageshow', { persisted: true }))
  })
  expect(me).toHaveBeenCalledOnce()
  expect(result.current.phase).toBe('logoutFailed')
})

it.each(['network', 'server'])('pins logout to the original session across a %s failure', async failure => {
  const headers = { 'X-SCG-Logout-Target': 'original' }
  const attempts: (string | null)[] = []
  let owner = 'A'
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/api/auth/me') return Response.json({ user: { id: owner } }, { headers: failure === 'network' ? headers : {} })
    attempts.push(new Headers(init?.headers).get('X-SCG-Logout-Target'))
    if (attempts.length === 1 && failure === 'server') return Response.json({ error: 'errors.requestFailed' }, { status: 503, headers })
    if (attempts.length < 3) throw new TypeError('network')
    return Response.json({ ok: true, checkSession: true })
  }))
  renderSession()
  await screen.findByText('A')
  const logout = screen.getByRole('button', { name: 'sign out' })
  fireEvent.click(logout)
  await screen.findByText('errors.logoutFailed')
  owner = 'B'
  fireEvent(window, new Event('focus'))
  await act(async () => { fireEvent.click(logout) })
  expect(screen.getByTestId('owner').textContent).toBe('errors.logoutFailed')
  fireEvent.click(logout)
  await screen.findByText('B')
  expect(attempts).toEqual([failure === 'network' ? 'original' : null, 'original', 'original'])
})

it.each(['before', 'after'])('does not reopen an unavailable session on focus %s sign-out starts', async timing => {
  const recovery = pending()
  const logout = pending()
  const me = vi.fn().mockResolvedValueOnce(Response.json({}, { status: 503 })).mockReturnValue(recovery.promise)
  vi.stubGlobal('fetch', (path: string) => path === '/api/auth/me' ? me() : logout.promise)
  renderSession()
  await screen.findByText('errors.authServiceUnavailable')
  if (timing === 'before') fireEvent(window, new Event('focus'))
  fireEvent.click(screen.getByRole('button', { name: 'sign out' }))
  if (timing === 'after') fireEvent(window, new Event('focus'))
  await act(async () => { recovery.resolve(Response.json({ user: { id: 'owner-a' } })) })
  expect(screen.queryByText('owner-a')).toBeNull()
  expect(me).toHaveBeenCalledTimes(timing === 'before' ? 2 : 1)
  await act(async () => { logout.resolve(Response.json({ ok: true })) })
  expect(screen.getByTestId('owner').textContent).toBe('anonymous')
})

it('ignores a late refusal after focus discovers another owner', async () => {
  const request = pending()
  let owner = 'owner-a'
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) =>
    String(input) === '/api/auth/me' ? Response.json({ user: { id: owner } }) : request.promise))
  renderSession()
  await screen.findByText('owner-a')
  const refusal = apiJson('/api/v2/projects').catch(failure => failure)
  owner = 'owner-b'
  fireEvent(window, new Event('focus'))
  await screen.findByText('owner-b')
  await act(async () => { request.resolve(refused()); await refusal })
  expect(screen.getByTestId('owner').textContent).toBe('owner-b')
})

it('binds requests to the displayed owner and discards late results after a switch', async () => {
  const request = pending()
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === '/api/auth/me') return Response.json({ user: { id: 'owner-a' } })
    expect(new Headers(init?.headers).get('X-SCG-Owner')).toBe('owner-a')
    return request.promise
  })
  vi.stubGlobal('fetch', fetcher)
  renderSession()
  await screen.findByText('owner-a')
  const result = apiJson('/api/v2/projects')
  fireEvent.click(screen.getByRole('button', { name: 'adopt owner B' }))
  await screen.findByText('owner-b')
  request.resolve(Response.json({ projects: [] }))
  await expect(result).rejects.toMatchObject({ name: 'AbortError' })
})

it('rechecks the session when Back restores the page from cache', async () => {
  const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ user: { id: 'owner-a' } }))
    .mockResolvedValueOnce(refused())
  vi.stubGlobal('fetch', fetcher)
  renderSession()
  await screen.findByText('owner-a')
  fireEvent(window, new PageTransitionEvent('pageshow', { persisted: true }))
  await screen.findByText('anonymous')
  expect(fetcher).toHaveBeenCalledTimes(2)
})

it.each([200, 401, 403, 503])('DEV-1061 E05 discards delayed guest work (%s) after a Portal sign-in', async status => {
  const previous = pending()
  const offscreen = pending()
  let owner = 'G1'
  let delayMe = false
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/api/auth/me') {
      if (delayMe) return offscreen.promise
      return Response.json({ user: { id: owner }, ...(owner === 'G1' ? { guest: true } : {}) })
    }
    if (new Headers(init?.headers).get('X-SCG-Owner') === 'G1') return (await previous.promise).clone()
    return Response.json({ projects: [] })
  })
  vi.stubGlobal('fetch', fetcher)
  renderSession()
  expect((await screen.findByText('G1')).dataset.guest).toBe('true')
  const commands = new WorkflowOperations(workflowApi, owner)
  const work = Promise.allSettled([
    apiJson('/api/v2/projects'),
    workflowApi('llm-operations/old'),
    workflowApi('projects/guest/history'),
    downloadDraftCsv('old', 'en', '1', () => true),
    workflowApi('drafts/old', { changes: { requestText: 'G1-private' }, expectedRevision: '1' }, 'PUT'),
    commands.run('drafts/old/analyses', { expectedRevision: '1', locale: 'en' }),
  ])
  delayMe = true
  fireEvent(window, new Event('focus'))
  // The shared cookie changed in the other tab while the last /me was pending.
  delayMe = false
  owner = 'owner-b'
  fireEvent(window, new Event('focus'))
  await screen.findByText(owner)
  await act(async () => {
    offscreen.resolve(Response.json({ user: { id: 'G1' }, guest: true }, { status }))
    previous.resolve(Response.json({ projects: [{ id: 'G1-private' }] }, { status }))
  })
  const results = await work
  expect(results.every(result => result.status === 'rejected')).toBe(true)
  expect(results[0]).toMatchObject({ reason: status === 401 ? { status } : { name: 'AbortError' } })
  expect(screen.getByTestId('owner').textContent).toBe(owner)
  expect(screen.getByTestId('owner').dataset.guest).toBe('false')
  commands.setOwner(owner)
  await expect(commands.resume('drafts/old/')).resolves.toEqual([])
  await apiJson('/api/v2/projects')
  expect(fetcher.mock.calls.filter(([, init]) => new Headers(init?.headers).get('X-SCG-Owner') === owner)
    .map(([path]) => path)).toEqual(['/api/v2/projects'])
  sessionStorage.removeItem('scg:llm-commands:G1')
})

it.each(['focus', 'pageshow', '401'])('DEV-1061 E04 closes a stale guest workspace on %s and refreshes the mode', async method => {
  document.cookie = 'locale=en; Path=/'
  let enabled = true
  let hasGuest = true
  const fetcher = vi.fn(async (path: string) => {
    if (path === '/api/auth/entry') return Response.json({ guestEnabled: enabled })
    if (path === '/api/auth/me') {
      return enabled && hasGuest ? Response.json({ user: { id: 'guest' }, guest: true }) : refused()
    }
    if (!enabled) return refused()
    return Response.json(path === '/api/v2/projects' ? { projects: [] } : { status: 'completed', step: 4 })
  })
  vi.stubGlobal('fetch', fetcher)
  const router = createMemoryRouter(routes, { initialEntries: ['/projects/new'] })
  const view = render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
  await screen.findByRole('textbox', { name: /Project name/ })
  enabled = false
  if (method === '401') await act(async () => { await expect(apiJson('/api/v2/projects')).rejects.toMatchObject({ status: 401 }) })
  else fireEvent(window, method === 'focus' ? new Event(method) : new PageTransitionEvent(method, { persisted: true }))
  await screen.findByRole('button', { name: en.auth.portalAction })
  expect(screen.queryByRole('textbox', { name: /Project name/ })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Start without registering' })).toBeNull()
  enabled = true
  hasGuest = false
  fireEvent(window, new Event('focus'))
  await screen.findByRole('button', { name: 'Start without registering' })
  expect(fetcher.mock.calls.filter(([path]) => path === '/api/auth/guest')).toHaveLength(0)
  view.unmount()
  document.cookie = 'locale=; Max-Age=0; Path=/'
})
