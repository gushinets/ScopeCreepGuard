// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { workflowApi } from '@/features/drafts/model/workflow-client'
import { WorkflowOperations } from '@/features/drafts/model/operations'

afterEach(() => { sessionEpoch.advance(); sessionStorage.clear(); vi.unstubAllGlobals() })

it('C03 keeps duplicate intent and separately restores changed inputs', async () => {
  const send = vi.fn().mockRejectedValue(new Error('offline'))
  const commands = new WorkflowOperations(send, 'owner')
  const parameters = { expectedRevision: '3', language: 'es' }
  const path = 'drafts/d1/translate'
  const first = commands.run(path, parameters)
  const duplicate = commands.run(path, parameters)
  parameters.language = 'ru'
  const second = commands.run(path, parameters)
  const outcomes = await Promise.allSettled([first, duplicate, second])
  expect(outcomes.map(outcome => outcome.status)).toEqual(['rejected', 'rejected', 'rejected'])
  expect(send).toHaveBeenCalledTimes(2)
  const [, original] = send.mock.calls[0]
  expect(original.language).toBe('es')
  expect(send.mock.calls[1][1].language).toBe('ru')
  expect(send.mock.calls[1][1].operationId).not.toBe(original.operationId)
  const recover = vi.fn(async () => ({}))
  await new WorkflowOperations(recover, 'owner').resume('drafts/d1/')
  expect(recover.mock.calls).toEqual(send.mock.calls)
})

it.each([false, true])('C05 preserves the replacement after late completion, failed %s', async failed => {
  let resolve!: (value: unknown) => void
  let reject!: (error: Error) => void
  const late = new Promise((ok, fail) => { resolve = ok; reject = fail })
  const send = vi.fn()
    .mockReturnValueOnce(late)
    .mockResolvedValueOnce({})
    .mockRejectedValueOnce(new Error('offline'))
  const path = 'drafts/d1/analyses'
  const parameters = { expectedRevision: '3', locale: 'en' }
  const commands = new WorkflowOperations(send, 'owner')
  sessionEpoch.advance('owner')
  const old = Promise.allSettled([commands.run(path, parameters)])
  sessionEpoch.advance('owner')
  await commands.run(path, parameters)
  await expect(commands.run(path, parameters)).rejects.toThrow('offline')
  if (failed) reject(Object.assign(new Error('failed'), { terminal: true }))
  else resolve({})
  await old
  send.mockRejectedValueOnce(new Error('offline'))
  await expect(commands.run(path, parameters)).rejects.toThrow('offline')
  expect(send.mock.calls[3]).toEqual(send.mock.calls[2])
  const recover = vi.fn(async () => ({}))
  await new WorkflowOperations(recover, 'owner').resume('drafts/d1/')
  expect(send.mock.calls[0]).toEqual(send.mock.calls[1])
  expect(send.mock.calls[2][1].operationId).not.toBe(send.mock.calls[0][1].operationId)
  expect(recover.mock.calls).toEqual([send.mock.calls[2]])
})

it.each([
  { first: 'denied', retry: 'none', recover: false },
  { first: 'denied', retry: 'lost', recover: true },
  { first: 'lost', retry: 'denied', recover: true },
  { first: 'denied', retry: 'denied', recover: false },
])('reconciles overlapping sign-ins with a late $first response and a $retry retry', async ({ first, retry, recover }) => {
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  const answer = (outcome: string) => {
    if (outcome === 'lost') throw new Error('Response lost')
    return Response.json({ error: 'errors.paidAccessRequired' }, { status: 403 })
  }
  const provider = vi.fn()
    .mockImplementationOnce(async () => { await pending; return answer(first) })
    .mockImplementationOnce(async () => answer(retry))
    .mockResolvedValueOnce(Response.json({ applied: true }))
  vi.stubGlobal('fetch', provider)
  sessionEpoch.advance('owner')
  const commands = new WorkflowOperations(workflowApi, 'owner')
  const original = commands.run('drafts/d1/analyses', { expectedRevision: '3' })
  sessionEpoch.advance('owner')
  if (retry !== 'none') expect(await commands.resume('drafts/d1/')).toEqual([])
  release()
  await expect(original).rejects.toMatchObject({ status: first === 'lost' ? 0 : 403 })
  const reopened = new WorkflowOperations(workflowApi, 'owner')
  expect(await reopened.resume('drafts/d1/')).toEqual(recover ? [{ applied: true }] : [])
  const bodies = provider.mock.calls.map(([, init]) => init.body)
  expect(bodies).toHaveLength(retry === 'none' ? 1 : recover ? 3 : 2)
  expect(new Set(bodies).size).toBe(1)
})

it('keeps the original key when both recovery and a manual retry are denied after a page reload', async () => {
  let disconnect!: () => void
  const pending = new Promise<Response>((_, reject) => { disconnect = () => reject(new Error('Response lost')) })
  const denied = () => Response.json({ error: 'errors.paidAccessRequired' }, { status: 403 })
  const provider = vi.fn()
    .mockReturnValueOnce(pending)
    .mockResolvedValueOnce(denied())
    .mockResolvedValueOnce(denied())
    .mockResolvedValueOnce(Response.json({ applied: true }))
  vi.stubGlobal('fetch', provider)
  const path = 'drafts/d1/analyses'
  const parameters = { expectedRevision: '3', locale: 'en' }
  const original = new WorkflowOperations(workflowApi, 'owner').run(path, parameters)

  // A reload drops the in-flight requests but keeps the tab's command ledger.
  vi.resetModules()
  const { WorkflowOperations: Reloaded } = await import('./operations')
  const reopened = new Reloaded(workflowApi, 'owner')
  expect(await reopened.resume('drafts/d1/')).toEqual([])
  disconnect()
  await expect(original).rejects.toMatchObject({ status: 0 })
  expect(await reopened.resume('drafts/d1/')).toEqual([])
  expect(provider).toHaveBeenCalledTimes(2)
  await expect(reopened.run(path, parameters)).rejects.toMatchObject({ status: 403 })
  await expect(reopened.run(path, parameters)).resolves.toEqual({ applied: true })
  expect(await reopened.resume('drafts/d1/')).toEqual([])
  expect(provider).toHaveBeenCalledTimes(4)
  expect(new Set(provider.mock.calls.map(([, init]) => init.body)).size).toBe(1)
})

it('stops recovering a saved command when the server confirms a draft conflict', async () => {
  const provider = vi.fn()
    .mockRejectedValueOnce(new Error('Response lost'))
    .mockResolvedValueOnce(Response.json({ error: 'errors.draftConflict' }, { status: 409 }))
  vi.stubGlobal('fetch', provider)
  const commands = new WorkflowOperations(workflowApi, 'owner')
  await expect(commands.run('drafts/d1/analyses', { expectedRevision: '3' })).rejects.toMatchObject({ status: 0 })
  expect(await commands.resume('drafts/d1/')).toEqual([])
  expect(await commands.resume('drafts/d1/')).toEqual([])
  expect(provider).toHaveBeenCalledTimes(2)
})

it.each([401, 403, 408, 429, 503, 200, 502])('C04 handles acknowledgement status %s through a reload', async status => {
  const body: Record<string, unknown> = { expectedRevision: '3' }
  const path = 'drafts/d1/agreement'
  const response = status === 502 ? { operationId: crypto.randomUUID(), error: 'errors.providerTransportFailed' } : {}
  const provider = vi.fn()
    .mockResolvedValueOnce(Response.json(response, { status }))
    .mockResolvedValueOnce(Response.json({}))
  vi.stubGlobal('fetch', provider)
  const sent = new WorkflowOperations(workflowApi, 'owner').run(path, body)
  if (status === 200) await expect(sent).resolves.toEqual({})
  else await expect(sent).rejects.toMatchObject({ status, terminal: status === 502 })
  await new WorkflowOperations(workflowApi, 'owner').run(path, body)
  const [first, second] = provider.mock.calls.map(([, init]) => JSON.parse(init.body).operationId)
  expect(second === first).toBe(![200, 502].includes(status))
  expect(await new WorkflowOperations(workflowApi, 'owner').resume('drafts/d1/')).toEqual([])
})

it('retains the uncertain command through session expiry and reauthentication', async () => {
  const bodies: Array<Record<string, unknown>> = []
  let status = 0
  const operations = new WorkflowOperations(async (_path, body) => {
    bodies.push(body)
    if (status !== 200) throw Object.assign(new Error('unconfirmed'), { status })
    return { ok: true }
  })
  await expect(operations.run('drafts/d1/analyses', { expectedRevision: '3' })).rejects.toThrow()
  status = 401
  await expect(operations.run('drafts/d1/analyses', { expectedRevision: '3' })).rejects.toThrow()
  status = 200
  await operations.run('drafts/d1/analyses', { expectedRevision: '3' })
  expect(bodies[2]).toEqual(bodies[0])
})

it('retries uncertain actions with frozen parameters and starts a new operation for changed inputs', async () => {
  const sent: Array<Record<string, unknown>> = []
  let offline = true
  const operations = new WorkflowOperations(async (_path, body) => {
    sent.push(body)
    if (offline) throw new Error('offline')
    return { ok: true }
  })
  await expect(operations.run('regenerate', { expectedRevision: '2' })).rejects.toThrow('offline')
  offline = false
  await operations.run('regenerate', { expectedRevision: '2' })
  expect(sent[1]).toEqual(sent[0])
  await operations.run('regenerate', { expectedRevision: '3' })
  expect(sent[2].operationId).not.toBe(sent[0].operationId)
})

it('retains a command through reload and isolates recovery by owner', async () => {
  const first: Array<Record<string, unknown>> = []
  const initial = new WorkflowOperations(async (_path, body) => { first.push(body); throw new Error('offline') }, 'owner-a')
  await expect(initial.run('drafts/d1/analyses', { expectedRevision: '3', locale: 'ru' })).rejects.toThrow()
  const retried: Array<Record<string, unknown>> = []
  const reloaded = new WorkflowOperations(async (_path, body) => { retried.push(body); return { applied: true } }, 'owner-a')
  await reloaded.resume('drafts/d1/')
  expect(retried).toEqual(first)
  const other = new WorkflowOperations(async () => { throw new Error('must not send') }, 'owner-b')
  expect(await other.resume('drafts/d1/')).toEqual([])
  vi.unstubAllGlobals()
})
