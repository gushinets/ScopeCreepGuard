import { expect, it, vi } from 'vitest'
import { ERROR_CODES } from '@/shared/api/errors'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { WorkflowApiError, workflowApi } from '@/features/drafts/model/workflow-client'

it.each([401, 503])('preserves HTTP %s when a gateway returns a non-JSON error body', async status => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('Gateway error', { status })))
  try {
    await expect(workflowApi('drafts/d1', { patch: { 'reply.text': 'kept' } }, 'PUT')).rejects.toMatchObject({ code: ERROR_CODES.requestFailed, status })
  } finally { vi.unstubAllGlobals() }
})

const operationId = '11111111-1111-4111-8111-111111111111'
const pending = () => ({ operationId, statusUrl: `/api/v2/llm-operations/${operationId}`, deadlineAt: new Date(Date.now() + 180000).toISOString() })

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

it('preserves the Draft document-size error returned by the workflow API', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json(
    { error: ERROR_CODES.documentTooLarge },
    { status: 413 },
  )))

  await expect(workflowApi('drafts/d1', { changes: {} }, 'PUT')).rejects.toMatchObject({ code: ERROR_CODES.documentTooLarge, status: 413 })
  vi.unstubAllGlobals()
})
