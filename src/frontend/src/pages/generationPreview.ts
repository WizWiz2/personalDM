import type { GenerationRun } from '../api/turnRuntime'
import type { Turn } from '../api/types'

export function generationPreview(
  campaignId: string,
  current: GenerationRun | null,
  previous: GenerationRun | null,
  history: Turn[],
): GenerationRun | null {
  if (!current || current.campaign_id !== campaignId) return null
  const prior = previous?.campaign_id === campaignId && previous.id === current.id
    && previous.user_turn_id === current.user_turn_id ? previous : null
  if (current.status === 'completed') {
    if (!prior?.provisional_text && !prior?.provisional_outcome?.length) return null
    // /latest drops its preview before the history request has returned.
    const published = history.some(turn => turn.campaign_id === campaignId
      && (current.assistant_turn_id ? turn.id === current.assistant_turn_id
        : turn.parent_turn_id === current.user_turn_id
          && (turn.role === 'assistant' || turn.role === 'meta_assistant')))
    return published ? null : prior
  }
  if (current.status !== 'running') return null
  if (!prior) return current
  // Slower polls may arrive after a longer validated prefix.
  const text = prior.provisional_text?.startsWith(current.provisional_text ?? '')
    ? prior.provisional_text : current.provisional_text
  const outcome = current.provisional_outcome?.length ? current.provisional_outcome : prior.provisional_outcome
  return { ...current, provisional_text: text, provisional_outcome: outcome }
}
