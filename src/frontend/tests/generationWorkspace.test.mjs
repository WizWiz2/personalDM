import { test } from 'node:test'
import assert from 'node:assert/strict'
import { JSDOM } from 'jsdom'
import { createServer } from 'vite'

const running = {
  campaign_id: 'c', id: 'run', user_turn_id: 'u', status: 'running',
  provisional_outcome: ['Дверь открыта.'], provisional_text: 'На пороге темно.',
}
const done = {
  ...running, status: 'completed', assistant_turn_id: 'answer',
  provisional_text: null, provisional_outcome: null,
}
const user = { id: 'u', role: 'user', content: 'Открываю дверь.', campaign_id: 'c' }
const answer = {
  id: 'answer', role: 'assistant', parent_turn_id: 'u', campaign_id: 'c',
  content: running.provisional_text + ' Скрипнули доски.',
}
const campaign = { id: 'c', name: 'Тест', current_scene_id: null, player_character_id: null }
const next = {
  ...running, id: 'next', user_turn_id: 'next-user',
  provisional_text: 'Зажёгся фонарь.', provisional_outcome: [],
}

function deferred() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

test('workspace retains exact visible prose through completion and ignores obsolete network responses', async () => {
  const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost/' })
  const previous = { window: globalThis.window, document: globalThis.document, fetch: globalThis.fetch }
  Object.assign(globalThis, {
    window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true,
  })
  dom.window.HTMLElement.prototype.scrollIntoView = () => {}
  dom.window.HTMLCanvasElement.prototype.getContext = () => null
  // Drive the real polling callback explicitly, rather than racing wall-clock intervals.
  const polls = new Map()
  let timerId = 0
  dom.window.setInterval = callback => {
    polls.set(++timerId, callback)
    return timerId
  }
  dom.window.clearInterval = id => polls.delete(id)
  const server = await createServer({ server: { middlewareMode: true }, appType: 'custom' })
  const { createElement: h, act } = await import('react')
  const { createRoot } = await import('react-dom/client')
  const { MemoryRouter, Routes, Route } = await import('react-router-dom')
  const { CampaignWorkspace, useCampaignWorkspace } = await server.ssrLoadModule('/src/components/CampaignWorkspace.tsx')
  const { PlayPage } = await server.ssrLoadModule('/src/pages/PlayPage.tsx')
  let workspace
  function PlayHarness() {
    workspace = useCampaignWorkspace()
    return h(PlayPage)
  }
  let latest = running
  let history = [user]
  let historyRead = null
  const queuedLatest = []
  const json = data => new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })
  globalThis.fetch = async url => {
    const path = new URL(String(url), 'http://localhost').pathname
    if (path === '/api/campaigns/c') return json(campaign)
    if (path.endsWith('/generation/latest')) {
      const pending = queuedLatest.shift()
      return json(pending ? await pending.promise : latest)
    }
    if (path.endsWith('/session-zero')) return json({ status: 'completed' })
    if (path.endsWith('/game-master')) return json({ resolved: null })
    if (path.endsWith('/turns')) return json(historyRead ? await historyRead.promise : history)
    if (path.includes('/turns/usage/')) return json({ complete: true, event_count: 0 })
    if (path === '/api/runtime/providers') return json({
      text: { mode: 'local', model: 'test', chatgpt: { connected: false }, status: { ready: true } },
    })
    throw new Error('Unexpected test request: ' + path)
  }
  const root = createRoot(dom.window.document.getElementById('root'))
  const refresh = async () => {
    const read = deferred()
    queuedLatest.push(read)
    let pending
    await act(async () => { pending = workspace.refreshGeneration() })
    return { pending, ...read }
  }
  const preview = () => document.querySelector('.thinking-turn .turn-provisional')?.textContent ?? null
  const published = () => [...document.querySelectorAll('.timeline article.dm:not(.thinking-turn) > div:not(.turn-label)')]
    .map(element => element.textContent)
  try {
    await act(async () => {
      root.render(h(MemoryRouter, { initialEntries: ['/campaign/c/play'], future: { v7_startTransition: true, v7_relativeSplatPath: true } },
        h(Routes, null, h(Route, { path: '/campaign/:campaignId', element: h(CampaignWorkspace) },
          h(Route, { path: 'play', element: h(PlayHarness) })))))
    })
    assert.equal(preview(), running.provisional_text)
    assert.equal(document.querySelector('.thinking-turn .turn-outcome-preview')?.textContent, running.provisional_outcome[0])

    // A slow read starts before completion but returns afterwards.
    const stale = await refresh()
    const terminal = await refresh()
    latest = done
    historyRead = deferred()
    await act(async () => { terminal.resolve(done); await terminal.pending })
    assert.equal(preview(), running.provisional_text)
    assert.deepEqual(published(), [])
    history = [user, answer]
    await act(async () => { historyRead.resolve(history); historyRead = null })
    assert.equal(preview(), null)
    assert.deepEqual(published(), [answer.content])

    await act(async () => { stale.resolve(running); await stale.pending })
    assert.equal(workspace.generation.status, 'completed')
    assert.equal(preview(), null)
    assert.deepEqual(published(), [answer.content])

    // An in-flight read of the previous turn cannot displace a newly accepted turn.
    const previousRun = await refresh()
    latest = next
    await act(async () => workspace.trackGeneration(next))
    assert.equal(preview(), next.provisional_text)
    await act(async () => { previousRun.resolve(done); await previousRun.pending })
    assert.equal(workspace.generation.id, next.id)
    assert.equal(preview(), next.provisional_text)

    // The background poll and explicit read share the same sequencing boundary.
    const pollReply = deferred()
    queuedLatest.push(pollReply)
    assert.equal(polls.size, 1)
    await act(async () => { [...polls.values()][0]() })
    const update = await refresh()
    const extended = { ...next, provisional_text: next.provisional_text + ' Темнота отступила.' }
    await act(async () => { update.resolve(extended); await update.pending })
    await act(async () => { pollReply.resolve(next) })
    assert.equal(workspace.generation.provisional_text, extended.provisional_text)
    assert.equal(preview(), extended.provisional_text)
  } finally {
    await act(async () => root.unmount())
    await server.close()
    dom.window.close()
    Object.assign(globalThis, previous)
    delete globalThis.IS_REACT_ACT_ENVIRONMENT
  }
})
