import { test } from 'node:test'
import assert from 'node:assert/strict'
import { JSDOM } from 'jsdom'
import { createServer } from 'vite'

test('reopening a pending interview can return a clarification and accept a new answer', async () => {
  const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost/' })
  const previous = { window: globalThis.window, document: globalThis.document, fetch: globalThis.fetch }
  Object.assign(globalThis, { window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true })
  dom.window.HTMLElement.prototype.scrollIntoView = () => {}
  const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false }, appType: 'custom' })
  const { createElement: h, act } = await import('react')
  const { createRoot } = await import('react-dom/client')
  const { MemoryRouter, Routes, Route } = await import('react-router-dom')
  const { SessionZeroPage } = await server.ssrLoadModule('/src/pages/SessionZeroPage.tsx')
  const root = createRoot(document.getElementById('root'))
  const question = 'Где физически находится груз?'
  const correction = 'В архиве. Курьер за него отвечает, но не носит с собой.'
  const initial = { role: 'user', content: 'Начинаем с этим грузом.' }
  const messages = [initial, { role: 'assistant', content: question }]
  const state = { messages, draft: { world: {}, character: {} }, pending_user_message: null }
  const json = data => new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })
  let retries = 0
  const submitted = []
  globalThis.fetch = async (url, options) => {
    const path = new URL(String(url), 'http://localhost').pathname
    if (path.endsWith('/retry')) {
      retries++
      return json({ completed: false, summary: '', state })
    }
    if (path.endsWith('/answer')) {
      submitted.push(JSON.parse(options.body).message)
      return json({ completed: false, summary: '', state: { ...state,
        messages: [...messages, { role: 'user', content: correction }] } })
    }
    if (path.endsWith('/interview')) return json({ status: 'in_progress', summary: '',
      state: { ...state, messages: [initial], pending_user_message: initial.content } })
    if (path.endsWith('/session-zero')) return json({ status: 'in_progress' })
    if (path === '/api/campaigns/c') return json({ id: 'c', name: 'Тест' })
    throw Error('Unexpected request: ' + path)
  }
  try {
    await act(async () => root.render(h(MemoryRouter, { initialEntries: ['/c'],
      future: { v7_startTransition: true, v7_relativeSplatPath: true } },
    h(Routes, null, h(Route, { path: '/:campaignId', element: h(SessionZeroPage) })))))
    assert.equal(retries, 1)
    assert.ok(document.querySelector('.session-zero-transcript').textContent.includes(question))
    const field = document.querySelector('.session-zero-composer textarea')
    assert.ok(field && !field.disabled, 'the retry-only gate must release the ordinary composer')
    await act(async () => {
      Object.getOwnPropertyDescriptor(dom.window.HTMLTextAreaElement.prototype, 'value').set.call(field, correction)
      field.dispatchEvent(new dom.window.Event('input', { bubbles: true }))
    })
    await act(async () => field.form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
    assert.deepEqual(submitted, [correction])
    assert.equal(retries, 1)
  } finally {
    await act(async () => root.unmount())
    await server.close()
    dom.window.close()
    Object.assign(globalThis, previous)
    delete globalThis.IS_REACT_ACT_ENVIRONMENT
  }
})
