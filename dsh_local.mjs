// Disposable DSH provider for the synthetic check. Only the model's two
// validated mailbox calls are exposed to the agent loop. No HTTP transport.
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

export const name = 'mail-fixture'
export const inject = ['llm']
export function apply(ctx) {
  const model = {
    provider: 'local-fixture', id: 'mail-test', name: 'On-device mailbox test',
    inputModalities: ['text'], context: { contextWindow: 131072 }
  }
  ctx.llm.registerAdapter([model.provider], {
    providerInfo: id => ({ id, name: id }),
    providerRetryPolicy: () => undefined,
    imageRequestPricing: () => undefined,
    imageRequestTarget: (_, __, i) => ({width: i.width, height: i.height, maxBytes: i.bytes}),
    listModels: async () => [model],
    resolveModel: async () => model,
    prepareCall: async () => ({model, stream: nextStep})
  })
}

const inbox = 'mcp__agent_mail__inbox'
const reply = 'mcp__agent_mail__reply'

function checked(ok) {
  if (!ok) throw new Error('Unexpected local mail check step')
}

function decision(prompt) {
  const executable = fileURLToPath(new URL('./model', import.meta.url))
  const result = execFileSync(executable, [], {
    input: prompt, encoding: 'utf8', timeout: 30000, maxBuffer: 8192
  })
  return JSON.parse(result)
}

function selectBlock(opts) {
  // DSH may append a runtime-context message with role=user after the task.
  const task = opts.messages.filter(m => m.role === 'user')
    .flatMap(m => m.content)
    .find(b => b.type === 'text' && b.text.startsWith('Task: Read your mail'))?.text
  checked(task && task.length < 256)
  const results = opts.messages.filter(m => m.role === 'tool')
  const calls = opts.messages.filter(m => m.role === 'assistant')
    .flatMap(m => m.content.filter(b => b.type === 'tool-call'))
  checked(calls.length === results.length && results.length <= 2)
  const resultText = results.map((result, i) => {
    checked(!result.isError && result.toolCallId === calls[i].id)
    checked(calls[i].name === [inbox, reply][i])
    return result.content.filter(b => b.type === 'text').map(b => b.text).join('\n')
  })

  // Never request a second delivery, even if another inference would retry it.
  if (results.length === 2) {
    return {type: 'text', text: 'Receipt submitted.'}
  }
  const name = results.length === 0 ? inbox : reply
  checked(opts.tools.some(tool => tool.name === name))
  let note
  if (name === reply) {
    const box = JSON.parse(resultText[0])
    checked(box.room === 'demo' && box.role === 'reader' && box.access === 'reply-only')
    checked(box.messages.length === 1)
    note = box.messages[0]
    checked(note.source === 'sender' && note.reply_to === null)
    checked(note.to.length === 1 && note.to[0] === 'reader')
    checked(/^Receipt code: [A-Z]{3}[0-9]{3}$/.test(note.text))
  }
  const context = results.length === 0 ? 'No tool result yet.' : 'Inbox result: ' + resultText[0]
  const next = decision(task + ' ' + context)
  checked(next.action === (name === inbox ? 'inbox' : 'reply'))
  const args = {}
  if (name === reply) {
    checked(Number.isSafeInteger(next.message_id) && next.message_id > 0)
    checked(next.message_id === note.id && typeof next.text === 'string')
    checked('Receipt code: ' + next.text === note.text)
    Object.assign(args, {message_id: next.message_id, text: next.text, key: 'receipt'})
  }
  return {type: 'tool-call', id: 'check-' + next.action, name, arguments: JSON.stringify(args)}
}

async function* nextStep(opts) {
  const block = selectBlock(opts)
  const tool = block.type === 'tool-call'
  yield {type: 'block-start', index: 0, blockType: block.type}
  if (tool) {
    yield {type: 'tool-call-delta', index: 0, id: block.id, name: block.name, argumentsDelta: block.arguments}
  } else {
    yield {type: 'text-delta', index: 0, text: block.text}
  }
  yield {type: 'block-end', index: 0, block}
  yield {type: 'finish', reason: {kind: tool ? 'tool-calls' : 'stop'}}
}
