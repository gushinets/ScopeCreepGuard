// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { routes } from '@/app/router'
import { SessionProvider } from '@/features/auth'
import en from '@/shared/i18n/messages/en.json'
import { LocalizationProvider } from '@/shared/i18n/provider'
import { workflowFixture } from './workflow-fixture'
import { useAnalysis } from '@/features/analysis'
import { useDrafts } from '@/features/drafts'

afterEach(() => { cleanup(); localStorage.clear(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

const editorActions = {
  analyses: [en.check.checkScope, en.errors.requestFailed],
  regenerate: [en.reply.regenerate, en.reply.regenerateError],
  translate: [en.result.applyClientLanguage, en.result.clientLanguageError],
  estimate: [en.result.refreshEstimate, en.result.changeOrderError],
  agreement: [en.result.prepareAgreement, en.result.changeOrderError],
}

function EditorIdentity() {
  const { currentDraftId } = useDrafts()
  const { currentHistoryEntryId } = useAnalysis()
  return <output data-testid="identity">{currentDraftId}/{currentHistoryEntryId}</output>
}

async function openEditor(id = 'd1') {
  const router = createMemoryRouter(routes.map(route => route.children ? {
    ...route, children: route.children.map(child => child.path === '/'
      ? { ...child, element: <>{child.element}<EditorIdentity /></> } : child),
  } : route), { initialEntries: ['/?draft=' + id] })
  const view = render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
  await screen.findByDisplayValue(id === 'd1' ? 'Add a page' : 'Other draft')
  expect(screen.getByTestId('identity').textContent).toBe(id + '/')
  return { router, unmount: view.unmount }
}

function clickAction(action: string, label: string) {
  if (action !== 'analyses') {
    const name = action === 'regenerate' || action === 'translate' ? en.result.tabReply : en.result.tabAgreement
    fireEvent.click(screen.getByRole('tab', { name }))
  }
  if (action === 'translate') fireEvent.change(screen.getByLabelText(en.result.documentLanguage), { target: { value: 'en' } })
  fireEvent.click(screen.getByRole('button', { name: label }))
}

it.each([
  { status: 403, error: 'paidAccessRequired', resume: false },
  { status: 503, error: 'paidAccessUnavailable', resume: true },
  { status: 403, error: 'requestFailed', resume: true },
] as const)('shows $error and only discards a confirmed paid denial on reopen', async ({ status, error, resume }) => {
  const { fetcher, draft } = workflowFixture()
  document.cookie = 'locale=en; Path=/'
  const fallback = fetcher.getMockImplementation()!
  const keys: string[] = []
  fetcher.mockImplementation(async (input, init) => {
    if (String(input) !== '/api/v2/drafts/d1/analyses') return fallback(input, init)
    keys.push(JSON.parse(String(init?.body)).operationId)
    if (keys.length === 1) return Response.json({ error: 'errors.' + error }, { status })
    return Response.json({ applied: true, draft, analysisRun: draft.analysisRun })
  })
  const editor = await openEditor()
  clickAction('analyses', en.check.checkScope)
  expect((await screen.findByRole('alert')).textContent).toContain(en.errors[error])
  editor.unmount()
  await openEditor()
  if (!resume) {
    expect(keys).toHaveLength(1)
    clickAction('analyses', en.check.checkScope)
  }
  await waitFor(() => expect(keys).toHaveLength(2))
  expect(keys[0] === keys[1]).toBe(resume)
})

it.each(['denied', 'lost'])('shares a pending recovery with a manual check when the response is %s', async outcome => {
  const { fetcher, draft } = workflowFixture()
  document.cookie = 'locale=en; Path=/'
  const parameters = { expectedRevision: '3', locale: 'en', documentLanguage: 'es' }
  const signature = JSON.stringify(['POST', 'drafts/d1/analyses', parameters])
  const command = { ...parameters, operationId: crypto.randomUUID() }
  const ledger = 'scg:llm-commands:u1'
  sessionStorage.setItem(ledger, JSON.stringify([[signature, command]]))
  const fallback = fetcher.getMockImplementation()!
  const posts: unknown[] = []
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  fetcher.mockImplementation(async (input, init) => {
    if (String(input) !== '/api/v2/drafts/d1/analyses') return fallback(input, init)
    const first = !posts.length
    posts.push(JSON.parse(String(init?.body)))
    await pending
    if (first) {
      if (outcome === 'lost') throw new TypeError('Response lost')
      return Response.json({ error: 'errors.paidAccessRequired' }, { status: 403 })
    }
    draft.revision = '4'
    return Response.json({ applied: true, draft, analysisRun: draft.analysisRun })
  })
  const editor = await openEditor()
  expect(posts).toEqual([command])
  clickAction('analyses', en.check.checkScope)
  await screen.findByText(en.result.loading)
  await act(async () => { release() })
  expect(posts).toEqual([command])
  expect((await screen.findByRole('alert')).textContent).toContain(
    outcome === 'lost' ? en.errors.requestFailed : en.errors.paidAccessRequired,
  )
  editor.unmount()
  await openEditor()
  if (outcome === 'denied') {
    expect(posts).toEqual([command])
    clickAction('analyses', en.check.checkScope)
  }
  await waitFor(() => expect(posts).toEqual([command, command]))
  await waitFor(() => expect(sessionStorage.getItem(ledger)).toBe('[]'))
  expect(screen.queryByRole('alert')).toBeNull()
})

for (const [action, [label, failure]] of Object.entries(editorActions)) {
  it('DEV-1061 offers Portal sign-in when the guest quota blocks ' + action, async () => {
    const { fetcher, draft } = workflowFixture()
    if (action === 'agreement') draft.draftDocument.changeOrder = null
    document.cookie = 'locale=en; Path=/'
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const fallback = fetcher.getMockImplementation()!
    fetcher.mockImplementation(async (input, init) => {
      if (String(input) === '/api/auth/me') return Response.json({ user: { id: 'guest' }, guest: true })
      if (String(input) === '/api/v2/drafts/d1/' + action) return Response.json({ error: 'errors.guestQuotaExceeded' }, { status: 403 })
      return fallback(input, init)
    })
    await openEditor()
    clickAction(action, label)
    expect((await screen.findByRole('alert')).textContent).toBe(en.errors.guestQuotaExceeded)
    const main = within(screen.getByRole('main'))
    expect(main.getByRole('link', { name: en.auth.portalAction }).getAttribute('href')).toBe('/login')
    if (action !== 'analyses') expect((main.getByRole('button', { name: label }) as HTMLButtonElement).disabled).toBe(true)
  })

  it.each(['lost POST', 'unreadable storage', 'full storage'])('C01/C08 ' + action + ' recovers from %s', async fault => {
    const { fetcher, state, draft } = workflowFixture()
    if (action === 'agreement') draft.draftDocument.changeOrder = null
    document.cookie = 'locale=en; Path=/'
    window.history.replaceState({}, '', '/')
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const path = '/api/v2/drafts/d1/' + action
    const posts: Record<string, unknown>[] = []
    const stored: unknown[] = []
    const fallback = fetcher.getMockImplementation()!
    const result = () => Response.json({ draft, applied: true, analysisRun: draft.analysisRun })
    fetcher.mockImplementation(async (input, init) => {
      if (String(input) !== path) return fallback(input, init)
      const body = JSON.parse(String(init?.body))
      stored.push(JSON.parse(sessionStorage.getItem('scg:llm-commands:u1') ?? '[]'))
      posts.push(body)
      if (fault === 'lost POST' && posts.length === 1) {
        draft.revision = '4'
        throw new TypeError('First response lost')
      }
      draft.revision = '4'
      const saved = result()
      draft.revision = '5'
      draft.draftDocument.reply.text = 'Later confirmed edit'
      return saved
    })
    const editor = await openEditor()
    const run = () => clickAction(action, label)
    if (fault === 'lost POST') {
      run()
      expect((await screen.findByRole('alert')).textContent).toContain(failure)
      expect(posts).toHaveLength(1)
      editor.unmount()
      state.calls.length = 0
      const reopened = await openEditor()
      expect(posts).toHaveLength(2)
      expect(posts[1]).toEqual(posts[0])
      expect(posts[1].expectedRevision).toBe('3')
      expect(state.calls.some(call => call.method === 'GET' && call.path === '/api/v2/drafts/d1')).toBe(true)
      fireEvent.click(screen.getByRole('tab', { name: en.result.tabReply }))
      expect(screen.getByDisplayValue('Later confirmed edit')).toBeTruthy()
      reopened.unmount()
      await openEditor()
      expect(posts).toHaveLength(2)
    } else {
      const get = Storage.prototype.getItem, set = Storage.prototype.setItem
      const error = new DOMException('Unavailable', fault === 'full storage' ? 'QuotaExceededError' : 'SecurityError')
      const stub = fault === 'full storage'
        ? vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key, value) {
          if (this === sessionStorage) throw error
          set.call(this, key, value)
        })
        : vi.spyOn(Storage.prototype, 'getItem').mockImplementation(function (this: Storage, key) {
          if (this === sessionStorage) throw error
          return get.call(this, key)
        })
      run()
      expect((await screen.findByRole('alert')).textContent).toContain(failure)
      expect(screen.getByDisplayValue('Add a page')).toBeTruthy()
      expect(fetcher.mock.calls.filter(([url]) => url === path)).toHaveLength(0)
      stub.mockRestore()
      run()
      await waitFor(() => expect(posts).toHaveLength(1))
    }
    const { operationId, ...parameters } = posts[0]
    expect(operationId).toMatch(/^[a-f0-9-]{36}$/)
    expect(parameters.expectedRevision).toBe('3')
    const signature = JSON.stringify(['POST', 'drafts/d1/' + action, parameters])
    expect(stored).toEqual(posts.map(body => [[signature, body]]))
  })
}

it.each(['unreadable', '{', 'null'])('opens a saved draft and blocks durable sends when the ledger is %s', async fault => {
  const { state, draft } = workflowFixture()
  draft.draftDocument.changeOrder = null
  document.cookie = 'locale=en; Path=/'
  const ledger = 'scg:llm-commands:u1'
  if (fault === 'unreadable') {
    const get = Storage.prototype.getItem
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(function (this: Storage, key) {
      if (key === ledger) throw new DOMException('Unavailable', 'SecurityError')
      return get.call(this, key)
    })
  } else sessionStorage.setItem(ledger, fault)
  await openEditor()
  expect(screen.getByDisplayValue('My edited reply')).toBeTruthy()
  clickAction('agreement', en.result.prepareAgreement)
  expect((await screen.findByRole('alert')).textContent).toContain(en.result.changeOrderError)
  expect(state.calls.some(call => call.path.endsWith('/agreement'))).toBe(false)
  if (fault !== 'unreadable') expect(sessionStorage.getItem(ledger)).toBe(fault)
})

it.each(['alone', 'with a successful reply', 'during a manual edit'])('keeps saved data available when agreement recovery fails %s', async scenario => {
  const { fetcher, draft } = workflowFixture()
  draft.draftDocument.changeOrder = null
  document.cookie = 'locale=en; Path=/'
  const ledger = 'scg:llm-commands:u1'
  const actions = scenario === 'alone' ? ['agreement'] : ['agreement', 'regenerate']
  const parameters = { expectedRevision: draft.revision }
  sessionStorage.setItem(ledger, JSON.stringify(actions.map(action => [
    JSON.stringify(['POST', 'drafts/d1/' + action, parameters]), { ...parameters, operationId: crypto.randomUUID() },
  ])))
  const fallback = fetcher.getMockImplementation()!
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  fetcher.mockImplementation(async (input, init) => {
    if (String(input).endsWith('/agreement')) {
      if (scenario === 'alone') await pending
      return Response.json({ operationId: crypto.randomUUID(), error: 'errors.providerTransportFailed' }, { status: 502 })
    }
    if (String(input).endsWith('/regenerate')) await pending
    return fallback(input, init)
  })
  await openEditor()
  const reply = screen.getByDisplayValue('My edited reply')
  if (scenario === 'during a manual edit') fireEvent.change(reply, { target: { value: 'New local edit' } })
  await act(async () => { release() })
  await waitFor(() => expect(sessionStorage.getItem(ledger)).toBe('[]'))
  if (scenario === 'during a manual edit') expect(screen.getByDisplayValue('New local edit')).toBeTruthy()
  else expect(await screen.findByDisplayValue(scenario === 'alone' ? 'My edited reply' : 'Regenerated selected reply')).toBeTruthy()
})

it.each(['unauthorized', 'logout'])('C06 isolates an interrupted agreement after %s', async fault => {
  const { fetcher, state, draft, project } = workflowFixture()
  const agreement = draft.draftDocument.changeOrder!
  draft.draftDocument.changeOrder = null
  state.projects.push({ ...project, id: 'p2' })
  state.drafts.set('d2', { ...structuredClone(draft), id: 'd2', projectId: 'p2', requestText: 'Other draft' })
  document.cookie = 'locale=en; Path=/'
  window.history.replaceState({}, '', '/?draft=d1')
  const fallback = fetcher.getMockImplementation()!
  const path = '/api/v2/drafts/d1/agreement'
  const operationId = '11111111-1111-4111-8111-111111111111'
  const statusUrl = '/api/v2/llm-operations/' + operationId
  const posts: string[] = []
  let release!: (response: Response) => void
  const polling = new Promise<Response>(resolve => { release = resolve })
  let reads = 0
  fetcher.mockImplementation(async (input, init) => {
    if (String(input) === statusUrl) {
      reads++
      if (posts.length > 1) {
        draft.revision = '4'
        draft.draftDocument.changeOrder = agreement
        return Response.json({ status: 'succeeded', result: { draft } })
      }
      return polling
    }
    if (String(input) !== path) return fallback(input, init)
    posts.push(String(init?.body))
    if (fault === 'unauthorized' && posts.length === 1) return Response.json({ error: 'errors.authRequired' }, { status: 401 })
    return Response.json({ operationId, statusUrl, deadlineAt: new Date(Date.now() + 180000).toISOString() }, { status: 202 })
  })
  const original = await openEditor()
  clickAction('agreement', en.result.prepareAgreement)
  await waitFor(() => expect(posts).toHaveLength(1))
  if (fault === 'logout') {
    await waitFor(() => expect(reads).toBe(1))
    fireEvent.click(screen.getByRole('button', { name: en.nav.logout }))
  }
  await screen.findByRole('button', { name: en.auth.portalAction })
  original.unmount()
  state.owner = 'u2'
  const other = await openEditor()
  await act(async () => {
    const lateDraft = { ...draft, requestText: 'Late result from u1' }
    release(Response.json({ status: 'succeeded', result: { draft: lateDraft } }))
    await polling
  })
  expect(screen.getByDisplayValue(draft.requestText)).toBeTruthy()
  expect(screen.queryByDisplayValue('Late result from u1')).toBeNull()
  expect(posts).toHaveLength(1)
  expect(reads).toBe(fault === 'logout' ? 1 : 0)
  other.unmount()
  state.owner = 'u1'
  await openEditor('d2')
  expect(posts).toHaveLength(1)
  fireEvent.change(screen.getByLabelText(en.check.projectLabel), { target: { value: 'p1' } })
  await screen.findByDisplayValue('Add a page')
  await waitFor(() => expect(sessionStorage.getItem('scg:llm-commands:u1')).toBe('[]'))
  fireEvent.click(screen.getByRole('tab', { name: en.result.tabAgreement }))
  expect(await screen.findByDisplayValue(agreement.description)).toBeTruthy()
  expect(screen.queryByRole('button', { name: en.result.prepareAgreement })).toBeNull()
  expect(posts).toEqual([posts[0], posts[0]])
  expect(reads).toBe(fault === 'logout' ? 2 : 1)
})

for (const action of ['analyses', 'regenerate'] as const) {
  it.each([false, true])('C07 preserves manual text and draft identity during ' + action + ', switch draft %s', async switchDraft => {
    const { fetcher, state, project, draft } = workflowFixture()
    state.projects.push({ ...project, id: 'p2' })
    state.drafts.set('d2', { ...structuredClone(draft), id: 'd2', projectId: 'p2', requestText: 'Other draft' })
    document.cookie = 'locale=en; Path=/'
    window.history.replaceState({}, '', '/')
    const fallback = fetcher.getMockImplementation()!
    let release!: (response: Response) => void
    const delayed = new Promise<Response>(resolve => { release = resolve })
    const path = '/api/v2/drafts/d1/' + action
    let runs = 0
    fetcher.mockImplementation(async (input, init) => {
      if (String(input) !== path) return fallback(input, init)
      if (++runs === 1 && action === 'analyses') {
        draft.revision = '4'
        return Response.json({ applied: true, draft, historyEntryId: 'h1' })
      }
      return delayed
    })
    const editor = await openEditor()
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    if (action === 'analyses') {
      clickAction(action, editorActions[action][0])
      await waitFor(() => expect(screen.getByTestId('identity').textContent).toBe('d1/h1'))
    }
    clickAction(action, editorActions[action][0])
    await waitFor(() => expect(runs).toBe(action === 'analyses' ? 2 : 1))
    fireEvent.change(screen.getByDisplayValue('Add a page'), { target: { value: 'Мой текст' } })
    if (switchDraft) {
      await act(async () => editor.router.navigate('/?draft=d2'))
      await screen.findByDisplayValue('Other draft')
    }
    await act(async () => {
      release(Response.json({ applied: true, draft: { ...draft, revision: '5' }, historyEntryId: 'h2' }))
      await delayed
    })
    await waitFor(() => expect(state.drafts.get('d1')?.requestText).toBe('Мой текст'))
    expect(screen.getByDisplayValue(switchDraft ? 'Other draft' : 'Мой текст')).toBeTruthy()
    expect(screen.getByTestId('identity').textContent).toBe(switchDraft ? 'd2/' : 'd1/')
  })
}

it.each([false, true])('D05 shows a recovered, unapplied analysis in History with local edits %s', async edited => {
  const { fetcher, project, draft } = workflowFixture()
  document.cookie = 'locale=en; Path=/'
  const parameters = { expectedRevision: '2', locale: 'en' }
  const signature = JSON.stringify(['POST', 'drafts/d1/analyses', parameters])
  const ledger = 'scg:llm-commands:u1'
  sessionStorage.setItem(ledger, JSON.stringify([[signature, { ...parameters, operationId: crypto.randomUUID() }]]))
  const fallback = fetcher.getMockImplementation()!
  let release!: (response: Response) => void
  const pending = new Promise<Response>(resolve => { release = resolve })
  fetcher.mockImplementation(async (input, init) => String(input).endsWith('/analyses') ? pending : fallback(input, init))
  await openEditor()
  if (edited) fireEvent.change(screen.getByDisplayValue('Add a page'), { target: { value: 'Local edit' } })
  const entry = { id: 'h1', date: '2026-10-19', request: 'Recovered request', verdict: 'out_of_scope' as const, summary: 'Recovered check' }
  project.history.push(entry)
  await act(async () => { release(Response.json({ applied: false, draft: null, historyEntryId: entry.id, analysisRun: draft.analysisRun })) })
  expect(sessionStorage.getItem(ledger)).toBe('[]')
  expect(screen.getByDisplayValue(edited ? 'Local edit' : 'Add a page')).toBeTruthy()
  expect(screen.getByTestId('identity').textContent).toBe('d1/')
  fireEvent.click(screen.getByRole('button', { name: en.nav.history }))
  expect(await screen.findByText(entry.summary)).toBeTruthy()
})

it.each([true, false])('asks before signing out after a failed draft save (confirm %s)', async proceed => {
  const { state } = workflowFixture()
  document.cookie = 'locale=en; Path=/'
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(proceed)
  const router = createMemoryRouter(routes, { initialEntries: ['/'] })
  render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
  const request = await screen.findByDisplayValue('Add a page')
  state.failure = '/api/v2/drafts/d1'
  fireEvent.change(request, { target: { value: 'Unconfirmed edit' } })
  fireEvent.click(screen.getByRole('button', { name: en.nav.logout }))
  await waitFor(() => expect(confirm).toHaveBeenCalledOnce(), { timeout: 3500 })
  expect(confirm).toHaveBeenCalledWith(en.nav.confirmLogoutWithoutSaving)
  if (proceed) {
    await screen.findByRole('button', { name: en.auth.portalAction })
    expect(screen.queryByDisplayValue('Unconfirmed edit')).toBeNull()
  } else {
    expect(screen.getByDisplayValue('Unconfirmed edit')).toBe(request)
    expect(screen.getByRole('button', { name: en.nav.logout }).hasAttribute('disabled')).toBe(false)
  }
  expect(state.calls.filter(call => call.path === '/api/auth/logout')).toHaveLength(proceed ? 1 : 0)
})

it('closes the workspace when sign-out fails and retries sign-out without reopening it on focus', async () => {
  const { state } = workflowFixture()
  document.cookie = 'locale=en; Path=/'
  const router = createMemoryRouter(routes, { initialEntries: ['/projects/new'] })
  render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
  await screen.findByRole('textbox', { name: /Project name/ })
  state.failure = '/api/auth/logout'
  fireEvent.click(screen.getByRole('button', { name: en.nav.logout }))
  await screen.findByRole('alert')
  expect(screen.queryByRole('textbox', { name: /Project name/ })).toBeNull()
  fireEvent(window, new Event('focus'))
  expect(state.calls.filter(call => call.path === '/api/auth/me')).toHaveLength(1)
  state.failure = ''
  fireEvent.click(screen.getByRole('button', { name: en.drafts.retry }))
  await screen.findByRole('button', { name: en.auth.portalAction })
  expect(state.calls.filter(call => call.path === '/api/auth/logout')).toHaveLength(2)
})

it('retains an unsaved project form when a background session refresh returns 503', async () => {
  const fixture = workflowFixture()
  document.cookie = 'locale=en; Path=/'
  const router = createMemoryRouter(routes, { initialEntries: ['/projects/new'] })
  render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
  const name = await screen.findByRole('textbox', { name: /Project name/ })
  fireEvent.change(name, { target: { value: 'Unconfirmed project name' } })
  fixture.state.failure = '/api/auth/me'
  fireEvent(window, new Event('focus'))
  await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.errors.authServiceUnavailable))
  expect((screen.getByRole('textbox', { name: /Project name/ }) as HTMLInputElement).value).toBe('Unconfirmed project name')
})

it('keeps an unconfirmed project form when discard is cancelled and leaves after explicit discard', async () => {
  workflowFixture()
  document.cookie = 'locale=en; Path=/'
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
  const router = createMemoryRouter(routes, { initialEntries: ['/projects/new'] })
  render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
  const name = await screen.findByRole('textbox', { name: /Project name/ })
  fireEvent.change(name, { target: { value: 'Unconfirmed guarded form' } })
  fireEvent.click(screen.getByRole('button', { name: en.nav.logout }))
  await screen.findByRole('button', { name: en.nav.logout })
  expect(confirm).toHaveBeenCalledExactlyOnceWith(en.projects.confirmLeave)
  confirm.mockClear()
  fireEvent.click(screen.getByRole('button', { name: 'History' }))
  await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
  expect((screen.getByRole('textbox', { name: /Project name/ }) as HTMLInputElement).value).toBe('Unconfirmed guarded form')
  confirm.mockReturnValue(true)
  fireEvent.click(screen.getByRole('button', { name: 'History' }))
  await screen.findByRole('heading', { name: 'History' })
})
