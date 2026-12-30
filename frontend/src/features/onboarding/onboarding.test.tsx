// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { IntlProvider } from 'use-intl'
import { sessionEpoch } from '@/shared/api/session-epoch'
import en from '@/shared/i18n/messages/en.json'
import { SessionProvider } from '@/features/auth'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { routes } from '@/app/router'
import { LocalizationProvider } from '@/shared/i18n/provider'
import { workflowFixture } from '@/test/workflow-fixture'
import { OnboardingProvider, OnboardingGuide, OnboardingSlot, SkipOnboarding, useOnboarding } from './index'
import { useEffect } from 'react'

afterEach(() => { cleanup(); document.cookie = 'locale=; Max-Age=0; Path=/'; sessionStorage.clear(); sessionEpoch.advance(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

function Actions() {
  const { send } = useOnboarding()
  return <><button data-onboarding="create-project" onClick={() => { void send('form_opened') }}>Open form</button><button onClick={() => { void send('project_saved') }}>Saved</button><SkipOnboarding /><OnboardingSlot step={0} /><textarea id="project-scope" /><OnboardingSlot step={1} /><textarea id="request-input" /><OnboardingSlot step={2} /><OnboardingGuide /></>
}
function mount() {
  return render(<IntlProvider locale="en" messages={en}><OnboardingProvider><Actions /></OnboardingProvider></IntlProvider>)
}

function ResultTabs() {
  const { setResultStep } = useOnboarding()
  useEffect(() => { setResultStep(4); return () => setResultStep(null) }, [setResultStep])
  return <>{(['scope', 'reply', 'agreement'] as const).map((tab, index) => <div key={tab}>
    <button data-onboarding={`tab-${tab}`} onClick={() => setResultStep(index + 4)}>{tab}</button><OnboardingSlot step={index + 4} />
  </div>)}<SkipOnboarding /><OnboardingGuide /></>
}
function mountResults() {
  return render(<IntlProvider locale="en" messages={en}><OnboardingProvider><ResultTabs /></OnboardingProvider></IntlProvider>)
}

function mountOwner() {
  document.cookie = 'locale=en; Path=/'
  const router = createMemoryRouter(routes, { initialEntries: ['/'] })
  return render(<LocalizationProvider><SessionProvider><RouterProvider router={router} /></SessionProvider></LocalizationProvider>)
}

it.each([true, false])('DEV-1061 E07 follows the guide in the workspace for a guest or Portal owner (%s)', async guest => {
  const { fetcher, state, draft } = workflowFixture()
  state.projects = []
  state.owner = guest ? 'G1' : 'A'
  const fallback = fetcher.getMockImplementation()!
  const events: string[] = []
  fetcher.mockImplementation(async (input, init) => {
    const path = String(input)
    if (path === '/api/auth/me') return Response.json({ user: { id: state.owner }, ...(guest ? { guest: true } : {}) })
    if (path === '/api/v2/profile/onboarding') {
      expect(new Headers(init?.headers).get('X-SCG-Owner')).toBe(state.owner)
      if (init?.method === 'POST') events.push(JSON.parse(String(init.body)).event)
      return Response.json({ status: events.length === 4 ? 'completed' : events.length ? 'in_progress' : 'not_started', step: events.length })
    }
    if (path.endsWith('/analyses')) {
      const current = state.drafts.get('d2')!
      current.revision = String(BigInt(current.revision) + 1n)
      current.analysisRun = draft.analysisRun
      current.lastAnalysisRunId = draft.lastAnalysisRunId
      return Response.json({ applied: true, draft: current, analysisRun: current.analysisRun })
    }
    return fallback(input, init)
  })
  const first = mountOwner()
  const guide = async (label: string) => {
    await waitFor(() => expect(screen.getByRole('dialog').textContent).toContain(label))
  }
  await guide(en.onboarding.step0Title)
  fireEvent.click(screen.getByRole('button', { name: en.projects.createFirst }))
  await guide(en.onboarding.step1Title)
  for (const [field, value] of Object.entries({ name: 'Website', scope: 'Five pages excluding alerts', startDate: '2026-10-01', hourlyRate: '100' })) {
    fireEvent.change(document.getElementById('project-' + field)!, { target: { value } })
  }
  fireEvent.click(screen.getByRole('button', { name: en.projects.save }))
  await guide(en.onboarding.step2Title)
  fireEvent.change(document.getElementById('request-input')!, { target: { value: 'Add email alerts' } })
  fireEvent.click(screen.getByRole('button', { name: en.check.checkScope }))
  await guide(en.onboarding.step4Title)
  fireEvent.click(screen.getByRole('tab', { name: en.result.tabReply }))
  await guide(en.onboarding.step5Title)
  fireEvent.click(screen.getByRole('tab', { name: en.result.tabAgreement }))
  await guide(en.onboarding.step6Title)
  expect(events).toEqual(['form_opened', 'project_saved', 'check_submitted'])
  fireEvent.click(screen.getByRole('button', { name: en.onboarding.done }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(events).toEqual(['form_opened', 'project_saved', 'check_submitted', 'result_viewed'])
  first.unmount()
  mountOwner()
  await screen.findByRole('button', { name: en.check.checkScope })
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('DEV-1061 E07 retains a skipped guide on reload and starts independently for the next owner', async () => {
  let owner = 'G2'
  const skipped = new Set<string>()
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/api/auth/me') return Response.json({ user: { id: owner }, ...(owner === 'G2' ? { guest: true } : {}) })
    if (path === '/api/v2/profile/onboarding') {
      const id = new Headers(init?.headers).get('X-SCG-Owner')!
      if (init?.method === 'POST' && JSON.parse(String(init.body)).event === 'skip') skipped.add(id)
      return Response.json({ status: skipped.has(id) ? 'skipped' : 'not_started', step: 0 })
    }
    return Response.json({ projects: [] })
  }))
  let app = mountOwner()
  for (owner of ['G2', 'B']) {
    if (owner === 'B') fireEvent(window, new Event('focus'))
    await screen.findByRole('dialog')
    fireEvent.click(screen.getAllByRole('button', { name: en.onboarding.skip })[0])
    await waitFor(() => expect(skipped.has(owner)).toBe(true))
    app.unmount()
    app = mountOwner()
    await screen.findByRole('button', { name: en.projects.createFirst })
    expect(screen.queryByRole('dialog')).toBeNull()
  }
})

it('explains actual tab switches with one guide and persists completion only on acknowledgement', async () => {
  let status = 'in_progress'
  const fetcher = vi.fn(async (_path, init?: RequestInit) => {
    if (init?.method === 'POST') status = 'completed'
    return Response.json({ status, step: status === 'completed' ? 4 : 3 })
  })
  vi.stubGlobal('fetch', fetcher)
  const first = mountResults()
  await screen.findByText(en.onboarding.step4Title)
  fireEvent.click(screen.getByText('reply', { selector: 'button' }))
  await screen.findByText(en.onboarding.step5Title)
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(status).toBe('in_progress')
  fireEvent.click(screen.getByText('agreement', { selector: 'button' }))
  await screen.findByText(en.onboarding.step6Title)
  expect(status).toBe('in_progress')
  fireEvent.click(screen.getByRole('button', { name: en.onboarding.done }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(fetcher).toHaveBeenCalledWith('/api/v2/profile/onboarding', expect.objectContaining({ body: JSON.stringify({ event: 'result_viewed' }) }))
  first.unmount()
  mountResults()
  await act(async () => {})
  expect(screen.queryByRole('dialog')).toBeNull()
})

it.each(['scope', 'reply', 'agreement'])('skips the result tour from %s and cannot reactivate on another tab', async tab => {
  let skipped = false
  vi.stubGlobal('fetch', vi.fn(async (_path, init?: RequestInit) => {
    if (init?.method === 'POST') skipped = true
    return Response.json({ status: skipped ? 'skipped' : 'in_progress', step: 3 })
  }))
  mountResults()
  await screen.findByRole('dialog')
  fireEvent.click(screen.getByText(tab, { selector: 'button' }))
  fireEvent.click(screen.getAllByRole('button', { name: en.onboarding.skip })[0])
  await waitFor(() => expect(skipped).toBe(true))
  fireEvent.click(screen.getByText('reply', { selector: 'button' }))
  expect(screen.queryByRole('dialog')).toBeNull()
})

it.each([0, 1, 2, 3])('dismisses immediately and saves skip at step %s', async step => {
  const fetcher = vi.fn(async (_path, init?: RequestInit) => Response.json(init?.method === 'POST' ? { status: 'skipped', step } : { status: step ? 'in_progress' : 'not_started', step }))
  vi.stubGlobal('fetch', fetcher)
  mount()
  fireEvent.click(await screen.findByText('Skip onboarding'))
  expect(screen.queryByText('Skip onboarding')).toBeNull()
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/v2/profile/onboarding', expect.objectContaining({ body: JSON.stringify({ event: 'skip' }) })))
})

it('keeps ordinary actions available when onboarding cannot load', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
  mount()
  fireEvent.click(screen.getByText('Open form'))
  expect(screen.getByText('Saved')).toBeTruthy()
  expect(screen.queryByText('Skip onboarding')).toBeNull()
})

it.each(['completed', 'skipped'])('respects persisted %s state on remount', async status => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ status, step: 4 })))
  const first = mount()
  await act(async () => {})
  first.unmount()
  mount()
  await act(async () => {})
  expect(screen.queryByText('Skip onboarding')).toBeNull()
})

it('uses one shared card across action steps, with progress inside that card', async () => {
  let step = 0
  vi.stubGlobal('fetch', vi.fn(async (_path, init?: RequestInit) => {
    if (init?.method === 'POST') step++
    return Response.json({ status: step ? 'in_progress' : 'not_started', step })
  }))
  mount()
  await screen.findByText('Step 1 of 6')
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(screen.queryByText('Getting started')).toBeNull()
  fireEvent.click(screen.getByText('Open form'))
  await screen.findByText('Step 2 of 6')
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(screen.queryByText('Create a project')).toBeNull()
  fireEvent.click(screen.getByText('Saved'))
  await screen.findByText('Step 3 of 6')
  expect(screen.getAllByRole('dialog')).toHaveLength(1)
  expect(screen.queryByRole('button', { name: 'Next' })).toBeNull()
})

it('drops both the interrupted event and queued skip when the session changes', async () => {
  const posts: [string | null, string][] = []
  sessionEpoch.advance('A')
  vi.stubGlobal('fetch', vi.fn(async (_path, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json({ status: 'not_started', step: 0 })
    posts.push([new Headers(init.headers).get('X-SCG-Owner'), JSON.parse(String(init.body)).event])
    if (posts.length === 1) return new Promise<Response>((_, reject) => {
      init.signal!.addEventListener('abort', () => reject(new DOMException('Session changed', 'AbortError')))
    })
    return Response.json({ status: 'in_progress', step: 1 })
  }))
  const first = mount()
  await screen.findByText('Skip onboarding')
  fireEvent.click(screen.getByText('Open form'))
  await waitFor(() => expect(posts).toEqual([['A', 'form_opened']]))
  fireEvent.click(screen.getByText('Skip onboarding'))
  await act(async () => { sessionEpoch.advance('B') })
  await act(async () => { window.dispatchEvent(new Event('online')) })
  expect(posts).toEqual([['A', 'form_opened']])
  first.unmount()
  mount()
  fireEvent.click(await screen.findByText('Skip onboarding'))
  await waitFor(() => expect(posts).toEqual([['A', 'form_opened'], ['B', 'skip']]))
})

it('retries a failed skip on reconnect for the same owner', async () => {
  let posts = 0
  vi.stubGlobal('fetch', vi.fn(async (_path, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json({ status: 'not_started', step: 0 })
    if (++posts === 1) throw new Error('offline')
    return Response.json({ status: 'skipped', step: 0 })
  }))
  mount()
  fireEvent.click(await screen.findByText('Skip onboarding'))
  await waitFor(() => expect(posts).toBe(1))
  await act(async () => { window.dispatchEvent(new Event('online')) })
  expect(posts).toBe(2)
})

it('does not advance after a failed state save and retries on reconnect', async () => {
  let fail = true
  vi.stubGlobal('fetch', vi.fn(async (_path, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json({ status: 'not_started', step: 0 })
    if (fail) throw new Error('offline')
    return Response.json({ status: 'in_progress', step: 1 })
  }))
  mount()
  await screen.findByText('Create a project')
  await act(async () => { fireEvent.click(screen.getByText('Open form')) })
  expect(screen.getByText('Create a project')).toBeTruthy()
  fail = false
  await act(async () => { window.dispatchEvent(new Event('online')) })
  expect(await screen.findByText('What’s included?')).toBeTruthy()
})

it('keeps the inline guide in flow after late target measurements, until the viewport changes', async () => {
  let blocked = true
  let remeasure = () => {}
  vi.stubGlobal('innerWidth', 1280)
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ status: 'not_started', step: 0 })))
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { callback(0); return 1 })
  vi.stubGlobal('cancelAnimationFrame', vi.fn())
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { remeasure = () => callback([], this as unknown as ResizeObserver) }
    observe() {}
    disconnect() {}
  })
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.dataset.onboarding === 'create-project') return new DOMRect(1050, 100, 150, 40)
    if (this.dataset.testid === 'obstacle' && blocked) return new DOMRect(770, 90, 270, 180)
    return new DOMRect()
  })
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(function (this: HTMLElement) {
    return (this.dataset.testid === 'obstacle' ? [this.getBoundingClientRect()] : []) as unknown as DOMRectList
  })
  render(<IntlProvider locale="en" messages={en}><OnboardingProvider>
    <button data-onboarding="create-project">New project</button><p data-testid="obstacle">Nearby content</p>
    <OnboardingSlot step={0} /><OnboardingGuide /><p>Project collection</p>
  </OnboardingProvider></IntlProvider>)
  const tip = await screen.findByRole('dialog')
  expect(tip.getAttribute('data-floating')).toBe('false')
  blocked = false
  await act(async () => { remeasure(); window.dispatchEvent(new Event('scroll')) })
  expect(screen.getByRole('dialog').closest('.onboarding-slot')).toBeTruthy()
  expect(screen.getByRole('dialog').getAttribute('data-floating')).toBe('false')
  await act(async () => { window.dispatchEvent(new Event('resize')) })
  expect(screen.getByRole('dialog').getAttribute('data-floating')).toBe('true')
  vi.stubGlobal('innerWidth', 1100)
  await act(async () => { window.dispatchEvent(new Event('resize')) })
  expect(screen.getByRole('dialog').getAttribute('data-floating')).toBe('false')
})

it('places the guide beside visible text without treating unused block width as an obstacle', async () => {
  vi.stubGlobal('innerWidth', 1280)
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ status: 'not_started', step: 0 })))
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.dataset.onboarding === 'create-project') return new DOMRect(1050, 100, 150, 40)
    return new DOMRect(0, 90, 1280, 180)
  })
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(function (this: HTMLElement) {
    return (this.tagName === 'H2' ? [this.getBoundingClientRect()] : []) as unknown as DOMRectList
  })
  const createRange = document.createRange.bind(document)
  vi.spyOn(document, 'createRange').mockImplementation(() => {
    const range = createRange()
    range.getClientRects = () => [new DOMRect(20, 100, 200, 24)] as unknown as DOMRectList
    return range
  })
  render(<IntlProvider locale="en" messages={en}><OnboardingProvider>
    <button data-onboarding="create-project">New project</button><OnboardingSlot step={0} /><OnboardingGuide />
    <h2>Project collection</h2>
  </OnboardingProvider></IntlProvider>)
  expect((await screen.findByRole('dialog')).getAttribute('data-floating')).toBe('true')
})
