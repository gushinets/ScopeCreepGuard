// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'
import { CALLBACK_PATH, authorizePage, captureCallback, clearCallback, currentCallback, exchangeOnce, takeCallback, type PortalCallback } from './portal'

const opaque = (seed: string) => seed.repeat(43).slice(0, 43)
const pair = (seed: string): PortalCallback => ({ code: opaque(`c${seed}`), state: opaque(`s${seed}`) })
const defaults: Record<string, string> = { consumer_id: 'scope-creep-guard', state: opaque('s'), code_challenge: opaque('c'), code_challenge_method: 'S256' }

function authorize(overrides: Record<string, string | null> = {}, base = 'https://portal.test/ru/backend/authorize') {
  const url = new URL(base)
  const parameters = { ...defaults }
  for (const [name, value] of Object.entries(overrides)) {
    if (value === null) delete parameters[name]
    else parameters[name] = value
  }
  for (const [name, value] of Object.entries(parameters)) url.searchParams.set(name, value)
  return url.toString()
}

function entry(pathname: string, hash = '', search = '') {
  const history = { state: { usr: { retained: true } }, replaceState: vi.fn() }
  return { location: { pathname, search, hash }, history }
}

afterEach(() => { clearCallback(); window.history.replaceState(null, '', '/') })

it('accepts the Portal V2 authorize page with exactly its four parameters', () => {
  const page = authorize()
  expect(authorizePage(page)).toBe(page)
  expect(authorizePage(authorize({}, 'http://localhost:8000/en/backend/authorize'))).toContain('/en/backend/authorize?')
})

it.each([
  ['a remote page without HTTPS', authorize({}, 'http://portal.test/ru/backend/authorize')],
  ['another path', authorize({}, 'https://portal.test/authorize')],
  ['a missing parameter', authorize({ state: null })],
  ['an extra parameter', authorize({ redirect_uri: 'https://app.test/portal-session/callback' })],
  ['a repeated parameter', authorize() + '&state=' + opaque('x')],
  ['a plain challenge method', authorize({ code_challenge_method: 'plain' })],
  ['a short state', authorize({ state: 'short' })],
  ['an empty consumer', authorize({ consumer_id: '' })],
  ['embedded credentials', authorize({}, 'https://user:secret@portal.test/ru/backend/authorize')],
  ['a fragment', authorize() + '#token=secret'],
  ['a non-string value', 42],
  ['an oversized value', authorize() + '&x=' + 'y'.repeat(2049)],
])('refuses to leave for %s', (_label, value) => {
  expect(authorizePage(value)).toBeNull()
})

it('reads one code/state pair and erases the fragment before anything else', () => {
  const { location, history } = entry(CALLBACK_PATH, `#code=${opaque('c')}&state=${opaque('s')}`, '?attempt=1')
  expect(takeCallback(location, history)).toEqual({ code: opaque('c'), state: opaque('s') })
  expect(history.replaceState).toHaveBeenCalledWith(history.state, '', `${CALLBACK_PATH}?attempt=1`)
})

it.each([
  ['another path', '/login', `#code=${opaque('c')}&state=${opaque('s')}`],
  ['no fragment', CALLBACK_PATH, ''],
  ['a foreign fragment', CALLBACK_PATH, '#token=secret'],
  ['a missing state', CALLBACK_PATH, `#code=${opaque('c')}`],
  ['an extra parameter', CALLBACK_PATH, `#code=${opaque('c')}&state=${opaque('s')}&token=secret`],
  ['a repeated parameter', CALLBACK_PATH, `#code=${opaque('c')}&code=${opaque('d')}`],
  ['a short code', CALLBACK_PATH, `#code=short&state=${opaque('s')}`],
  ['a readable value', CALLBACK_PATH, `#code=${'c'.repeat(42)}+&state=${opaque('s')}`],
])('erases an unusable entry and reads nothing: %s', (_label, pathname, hash) => {
  const { location, history } = entry(pathname, hash)
  expect(takeCallback(location, history)).toBeNull()
  expect(history.replaceState).toHaveBeenCalledTimes(pathname === CALLBACK_PATH ? 1 : 0)
})

it('captures the pair once and never reads the erased fragment again', () => {
  const value = pair('capture')
  window.history.replaceState(null, '', `${CALLBACK_PATH}#code=${value.code}&state=${value.state}`)
  expect(captureCallback()).toEqual(value)
  expect(window.location.hash).toBe('')
  expect(currentCallback()).toEqual(value)
  clearCallback()
  expect(currentCallback()).toBeNull()
  expect(captureCallback()).toBeNull()
})

it('sends exactly one exchange per pair, even after a remount', async () => {
  const answer = { user: { id: 'owner' }, returnTo: '/history' }
  const send = vi.fn().mockResolvedValue(answer)
  const value = pair('once')
  const exchange = exchangeOnce(value, send)
  expect(exchangeOnce(value, send)).toBe(exchange)
  await expect(exchange).resolves.toEqual(answer)
  await expect(exchangeOnce(value, send)).resolves.toEqual(answer)
  expect(send).toHaveBeenCalledTimes(1)
})

it('never repeats a refused exchange', async () => {
  const send = vi.fn().mockRejectedValue(new Error('refused'))
  const value = pair('refused')
  await expect(exchangeOnce(value, send)).rejects.toThrow('refused')
  await expect(exchangeOnce(value, send)).rejects.toThrow('refused')
  expect(send).toHaveBeenCalledTimes(1)
})

it('exchanges a pair of a later sign-in', async () => {
  const send = vi.fn().mockResolvedValue({ user: { id: 'owner' } })
  await exchangeOnce(pair('earlier'), send)
  await exchangeOnce(pair('later'), send)
  expect(send).toHaveBeenCalledTimes(2)
})
