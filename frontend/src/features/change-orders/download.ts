import type { EditableDraft } from '@/shared/api/documents'
import { apiFetch, ApiClientError } from '@/shared/api/client'
import { ERROR_CODES } from '@/shared/api/errors'
import { sessionEpoch } from '@/shared/api/session-epoch'

export async function downloadChangeOrder(input: {
  draft: EditableDraft; projectId: string; draftId?: string | null; savedUnchanged?: boolean; persistentWorkflow?: boolean
}, signal?: AbortSignal): Promise<{ blob: Blob; filename: string }> {
  const session = sessionEpoch.requestSignal()
  const response = input.draftId && input.savedUnchanged
    ? await apiFetch(`/api/drafts/${encodeURIComponent(input.draftId)}/pdf`, { cache: 'no-store', signal })
    : await apiFetch(input.persistentWorkflow ? '/api/v2/change-orders/pdf' : '/api/change-orders/pdf', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
      body: JSON.stringify({ projectId: input.projectId, ...(input.draftId ? { draftId: input.draftId } : {}), changeOrder: input.draft }),
    })
  if (response.headers.get('content-type')?.split(';')[0] !== 'application/pdf') {
    throw new ApiClientError(ERROR_CODES.pdfExportFailed, response.status)
  }
  const match = /filename="(change-order-[a-zA-Z0-9-]+\.pdf)"/.exec(response.headers.get('content-disposition') ?? '')
  const blob = await response.blob()
  session.throwIfAborted()
  return { blob, filename: match?.[1] ?? 'change-order.pdf' }
}
