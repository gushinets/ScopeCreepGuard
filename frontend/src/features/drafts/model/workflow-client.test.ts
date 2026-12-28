// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'
import { ERROR_CODES } from '@/shared/api/errors'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { WorkflowApiError, workflowApi } from '@/features/drafts/model/workflow-client'
import { WorkflowOperations } from '@/features/drafts/model/operations'

afterEach(() => { sessionStorage.clear(); vi.useRealTimers(); vi.unstubAllGlobals() })

it.each([401, 503])('preserves HTTP %s when a gateway returns a non-JSON error body', async status => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('Gateway error', { status })))
  try {
    await expect(workflowApi('drafts/d1', { patch: { 'reply.text': 'kept' } }, 'PUT')).rejects.toMatchObject({ code: ERROR_CODES.requestFailed, status })
  } finally { vi.unstubAllGlobals() }
})

const operationId = '11111111-1111-4111-8111-111111111111'
const pending = () => ({ operationId, statusUrl: `/api/v2/llm-operations/${operationId}`, deadlineAt: new Date(Date.now() + 180000).toISOString() })

it.each(['analyses', 'regenerate', 'translate', 'estimate', 'agreement'].flatMap(action =>
  [false, true].map(timeout => ({ action, timeout }))))('C02 recovers $action after interrupted polling, deadline $timeout', async ({ action, timeout }) => {
  vi.useFakeTimers()
  const resource = pending()
  if (timeout) resource.deadlineAt = new Date(Date.now() - 4000).toISOString()
  const result = { draft: { id: 'd1' } }
  const provider = vi.fn()
    .mockResolvedValueOnce(Response.json(resource, { status: 202 }))
    .mockResolvedValueOnce(Response.json({ status: 'running' }))
  if (timeout) provider.mockResolvedValueOnce(Response.json({ status: 'running' }))
  else provider.mockRejectedValueOnce(new Error('offline'))
  provider.mockResolvedValueOnce(Response.json(result))
  vi.stubGlobal('fetch', provider)
  const commands = new WorkflowOperations(workflowApi, 'owner')
  const parameters = {
    expectedRevision: '3',
    ...(action === 'analyses' ? { locale: 'en' } : {}),
    ...(action === 'translate' ? { language: 'es' } : {}),
  }
  const failed = expect(commands.run(`drafts/d1/${action}`, parameters)).rejects.toMatchObject({ status: 0 })
  await vi.runAllTimersAsync()
  await failed
  await expect(new WorkflowOperations(workflowApi, 'owner').resume('drafts/d1/')).resolves.toEqual([result])
  expect(provider.mock.calls.slice(1, -1).map(([url]) => url)).toEqual([resource.statusUrl, resource.statusUrl])
  expect(provider.mock.lastCall?.[1].body).toBe(provider.mock.calls[0][1].body)
})

it.each([{ statusUrl: 'https://other.test/x' }, { deadlineAt: 'invalid' }])('C09 refuses an invalid operation status target %j and preserves its command', async invalid => {
  const provider = vi.fn()
    .mockResolvedValueOnce(Response.json({ ...pending(), ...invalid }, { status: 202 }))
    .mockResolvedValueOnce(Response.json({ draft: { id: 'd1' } }))
  vi.stubGlobal('fetch', provider)
  const commands = new WorkflowOperations(workflowApi, 'owner')
  await expect(commands.run('drafts/d1/agreement', { expectedRevision: '3' }))
    .rejects.toMatchObject({ status: 0, code: ERROR_CODES.requestFailed })
  expect(provider).toHaveBeenCalledTimes(1)
  await new WorkflowOperations(workflowApi, 'owner').resume('drafts/d1/')
  expect(provider).toHaveBeenCalledTimes(2)
  expect(provider.mock.calls[1][1].body).toBe(provider.mock.calls[0][1].body)
})

it('polls read-only status after 202 and returns the existing successful envelope', async () => {
  vi.useFakeTimers()
  let gets = 0
  const provider = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') return Response.json(pending(), { status: 202 })
    return Response.json(++gets === 1 ? { status: 'running', result: null, error: null } : { status: 'succeeded', result: { draft: { id: 'd1' } }, error: null })
  })
  vi.stubGlobal('fetch', provider)
  const result = workflowApi('drafts/d1/regenerate', { operationId })
  await vi.runAllTimersAsync()
  await expect(result).resolves.toEqual({ draft: { id: 'd1' } })
  expect(provider.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
  expect(gets).toBe(2)
  vi.useRealTimers(); vi.unstubAllGlobals()
})

it('does not resume a pending operation with another owner’s session', async () => {
  vi.useFakeTimers()
  const provider = vi.fn().mockResolvedValueOnce(Response.json(pending(), { status: 202 }))
    .mockResolvedValueOnce(Response.json({ status: 'running' }))
    .mockResolvedValueOnce(Response.json({ status: 'succeeded', result: {} }))
  vi.stubGlobal('fetch', provider)
  try {
    sessionEpoch.advance('a')
    const result = workflowApi('drafts/d1/regenerate', { operationId })
    await vi.advanceTimersByTimeAsync(0)
    expect(provider).toHaveBeenCalledTimes(2)
    sessionEpoch.advance('b')
    const rejected = expect(result).rejects.toMatchObject({ name: 'AbortError' })
    await vi.runAllTimersAsync()
    await rejected
    expect(provider).toHaveBeenCalledTimes(2)
  } finally { sessionEpoch.advance(); vi.useRealTimers(); vi.unstubAllGlobals() }
})

it('marks exhausted validation as terminal without presenting partial output', async () => {
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => Response.json(init?.method === 'POST' ? pending() : { status: 'failed', result: null, error: { code: ERROR_CODES.semanticAttemptsExhausted, status: 502 } }, { status: init?.method === 'POST' ? 202 : 200 })))
  await expect(workflowApi('drafts/d1/translate', { operationId })).rejects.toEqual(new WorkflowApiError(ERROR_CODES.semanticAttemptsExhausted, 502, true))
  vi.unstubAllGlobals()
})

it('C04 clears a stored agreement when polling confirms a terminal failure', async () => {
  const provider = vi.fn()
    .mockResolvedValueOnce(Response.json(pending(), { status: 202 }))
    .mockResolvedValueOnce(Response.json({ status: 'failed', error: { code: ERROR_CODES.semanticAttemptsExhausted, status: 502 } }))
    .mockResolvedValueOnce(Response.json({ draft: { id: 'd1' } }))
  vi.stubGlobal('fetch', provider)
  const path = 'drafts/d1/agreement'
  const parameters = { expectedRevision: '3' }
  await expect(new WorkflowOperations(workflowApi, 'owner').run(path, parameters))
    .rejects.toMatchObject({ status: 502, terminal: true })
  const reopened = new WorkflowOperations(workflowApi, 'owner')
  expect(await reopened.resume('drafts/d1/')).toEqual([])
  await reopened.run(path, parameters)
  expect(JSON.parse(provider.mock.calls[2][1].body).operationId)
    .not.toBe(JSON.parse(provider.mock.calls[0][1].body).operationId)
})

it('preserves the Draft document-size error returned by the workflow API', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json(
    { error: ERROR_CODES.documentTooLarge },
    { status: 413 },
  )))

  await expect(workflowApi('drafts/d1', { changes: {} }, 'PUT')).rejects.toMatchObject({ code: ERROR_CODES.documentTooLarge, status: 413 })
  vi.unstubAllGlobals()
})
