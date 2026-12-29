import { test } from 'node:test'
import assert from 'node:assert/strict'
import { generationPreview } from '../src/pages/generationPreview.ts'

const running = {
  campaign_id: 'c', id: 'run', user_turn_id: 'u', status: 'running',
  provisional_outcome: ['Дверь открыта.'], provisional_text: 'На пороге темно.',
}
const done = {
  ...running, status: 'completed', assistant_turn_id: 'answer',
  provisional_text: null, provisional_outcome: null,
}
const answer = { id: 'answer', role: 'assistant', parent_turn_id: 'u', campaign_id: 'c' }

test('completion retains the visible sentence until the exact published reply arrives', () => {
  const shown = generationPreview('c', running, null, [])
  assert.equal(shown.provisional_text, running.provisional_text)
  const waiting = generationPreview('c', done, shown, [{ ...answer, id: 'previous' }])
  assert.equal(waiting.provisional_text, running.provisional_text)
  assert.deepEqual(waiting.provisional_outcome, running.provisional_outcome)
  assert.equal(generationPreview('c', done, waiting, [answer]), null)
  assert.equal(generationPreview('c', done, null, []), null)
})

test('regressing polls cannot revoke a prefix or hide an earlier typed result', () => {
  const start = { ...running, provisional_text: null }
  const next = generationPreview('c', { ...running, provisional_outcome: null }, start, [])
  assert.deepEqual(next.provisional_outcome, start.provisional_outcome)
  assert.equal(generationPreview('c', start, next, []).provisional_text, running.provisional_text)
  const extended = { ...running, provisional_text: running.provisional_text + ' Скрипнули доски.' }
  assert.equal(generationPreview('c', extended, next, []).provisional_text, extended.provisional_text)
})

test('failure, cancellation, undo, a different run or another campaign clear the preview', () => {
  for (const status of ['failed', 'cancelled', 'undone']) {
    assert.equal(generationPreview('c', { ...done, status }, running, []), null)
  }
  assert.equal(generationPreview('c', null, running, []), null)
  assert.equal(generationPreview('c', { ...done, id: 'retry' }, running, []), null)
  assert.equal(generationPreview('other', done, running, []), null)
  assert.equal(generationPreview('c', { ...done, user_turn_id: 'different' }, running, []), null)
})
