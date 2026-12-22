// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { routes } from '@/app/router'
import { SessionProvider } from '@/features/auth'
import en from '@/shared/i18n/messages/en.json'
import { LocalizationProvider } from '@/shared/i18n/provider'
import { workflowFixture } from './workflow-fixture'

afterEach(() => { cleanup(); localStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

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
