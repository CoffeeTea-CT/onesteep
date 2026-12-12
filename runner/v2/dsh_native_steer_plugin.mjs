import { randomUUID } from 'node:crypto'
import net from 'node:net'

export const name = 'steep-native-steer'
export const inject = ['agents']

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i
const MAX_FRAME = 256 * 1024
const MAX_PENDING = 256

export function apply(ctx, config) {
  if (typeof config?.socketPath !== 'string' || typeof config?.token !== 'string') {
    throw new Error('Steep native steer requires a private socket and token')
  }

  const socket = net.createConnection(config.socketPath)
  socket.setEncoding('utf8')
  const byMessage = new Map()
  const byRequest = new Map()
  let bound = null
  let active = null
  let promptTurn = null
  let buffer = ''
  let connected = false
  let closed = false

  function send(message) {
    if (!connected || closed || !socket.writable) return false
    try {
      return socket.write(`${JSON.stringify(message)}\n`)
    } catch {
      return false
    }
  }

  function boundaryFor(agent) {
    if (!agent || ctx.agents.get(agent.session.id) !== agent || agent.status !== 'running' ||
        typeof ctx.agents.turnBoundaryOf !== 'function') return null
    const boundary = ctx.agents.turnBoundaryOf(agent.session)
    if (boundary?.openTurnStartSeq == null || !Number.isInteger(boundary.lastTurn) || boundary.lastTurn < 1) return null
    if (promptTurn !== null && boundary.openTurnStartSeq !== promptTurn) return null
    return {
      session_id: agent.session.id,
      run_id: bound?.run_id,
      turn_id: String(boundary.openTurnStartSeq),
      turn_start_seq: boundary.openTurnStartSeq,
      native_turn: boundary.lastTurn,
    }
  }

  function setActive(next) {
    if (!bound) return
    if (next && (next.session_id !== bound.session_id || next.run_id !== bound.run_id)) next = null
    if (next && promptTurn === null) promptTurn = next.turn_start_seq
    if (active?.turn_id === next?.turn_id) return
    active = next
    if (active) send({ type: 'active', session_id: active.session_id,
      run_id: active.run_id, turn_id: active.turn_id })
    else send({ type: 'inactive', session_id: bound.session_id })
  }

  function refresh() {
    setActive(boundaryFor(bound?.agent))
  }

  function requestRecord(messageId) {
    return byMessage.get(messageId)
  }

  function finish(record, state) {
    if (!record || !['accepted', 'rejected'].includes(state) || record.state !== 'unconfirmed') return
    record.state = state
    byMessage.delete(record.message_id)
    send({ type: 'steer_status', request_id: record.request_id, state,
      session_id: record.session_id, turn_id: record.turn_id })
  }

  function exactText(message) {
    if (!Array.isArray(message?.content)) return ''
    return message.content.filter(block => block?.type === 'text' && typeof block.text === 'string')
      .map(block => block.text).join('\n')
  }

  ctx.on('agent/status', ({ agent }) => {
    if (agent === bound?.agent) refresh()
  })

  ctx.on('agent/turn-stopping', ({ agent }) => {
    if (agent === bound?.agent) setActive(null)
  })

  ctx.on('agent/disposed', ({ agent }) => {
    if (agent === bound?.agent) setActive(null)
  })

  ctx.on('agent/inbox/discarded', ({ agent, message }) => {
    if (agent === bound?.agent) finish(requestRecord(message?.id), 'rejected')
  })

  ctx.on('session/event', (session, event) => {
    if (session !== bound?.agent.session) return
    if (event?.type === 'turn/start') {
      refresh()
      return
    }
    if (event?.type === 'turn/end') {
      setActive(null)
      return
    }
    if (event?.type !== 'user/message') return

    const data = event.data ?? {}
    const message = data.message ?? data
    const record = requestRecord(message?.id)
    if (!record || message.role !== 'user'
        || message.source?.kind !== 'user' || exactText(message) !== record.text) return
    const boundary = ctx.agents.turnBoundaryOf(session)
    if (boundary?.openTurnStartSeq !== record.turn_start_seq
        || boundary?.lastTurn !== record.native_turn || active?.turn_id !== record.turn_id) return
    finish(record, 'accepted')
  })

  function handleCommand(message) {
    if (message?.type === 'bind') {
      const sessionId = message.session_id
      const runId = message.run_id
      const agent = typeof sessionId === 'string' ? ctx.agents.get(sessionId) : undefined
      const ok = Boolean(agent && agent.session.id === sessionId
        && typeof runId === 'string' && runId.length <= 128
        && (!bound || (bound.agent === agent && bound.run_id === runId)))
      if (ok) {
        bound = { agent, session_id: sessionId, run_id: runId }
        refresh()
      }
      send({ type: 'bound', command_id: message.command_id, ok,
        session_id: ok ? sessionId : undefined })
      return
    }

    if (message?.type !== 'steer') return
    const { request_id: requestId, session_id: sessionId, run_id: runId,
      turn_id: turnId, text } = message
    if (!bound || !active || sessionId !== bound.session_id || runId !== bound.run_id
        || runId !== active.run_id || turnId !== active.turn_id || !UUID.test(requestId ?? '')
        || typeof text !== 'string' || !text.trim() || [...text].length > 25_000) {
      send({ type: 'steer_result', request_id: requestId, state: 'rejected' })
      return
    }

    const fingerprint = JSON.stringify([sessionId, runId, turnId, text])
    const previous = byRequest.get(requestId)
    if (previous) {
      send({ type: 'steer_result', request_id: requestId,
        state: previous.fingerprint === fingerprint ? previous.state : 'rejected' })
      return
    }
    if (byRequest.size >= MAX_PENDING) {
      for (const [key, value] of byRequest) {
        if (value.state !== 'unconfirmed') byRequest.delete(key)
        if (byRequest.size < MAX_PENDING) break
      }
    }
    if (byRequest.size >= MAX_PENDING) {
      send({ type: 'steer_result', request_id: requestId, state: 'rejected' })
      return
    }

    const messageId = randomUUID()
    const userMessage = Object.freeze({
      id: messageId,
      role: 'user',
      content: Object.freeze([Object.freeze({ type: 'text', text })]),
      source: Object.freeze({ kind: 'user' }),
    })
    const record = {
      request_id: requestId,
      message_id: messageId,
      session_id: sessionId,
      run_id: runId,
      turn_id: turnId,
      turn_start_seq: Number(turnId),
      native_turn: ctx.agents.turnBoundaryOf(bound.agent.session).lastTurn,
      text,
      fingerprint,
      state: 'unconfirmed',
    }
    byRequest.set(requestId, record)
    byMessage.set(messageId, record)
    try {
      if (ctx.agents.get(sessionId) !== bound.agent || boundaryFor(bound.agent)?.turn_id !== turnId) {
        throw new Error('active DSH turn changed before steer')
      }
      bound.agent.steer(userMessage)
      send({ type: 'steer_result', request_id: requestId, state: 'unconfirmed' })
    } catch {
      byMessage.delete(messageId)
      record.state = 'rejected'
      send({ type: 'steer_result', request_id: requestId, state: 'rejected' })
    }
  }

  socket.on('connect', () => {
    socket.write(`${JSON.stringify({ type: 'hello', token: config.token })}\n`)
  })

  socket.on('data', chunk => {
    buffer += chunk
    if (buffer.length > MAX_FRAME) {
      socket.destroy()
      return
    }
    let newline
    while ((newline = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, newline)
      buffer = buffer.slice(newline + 1)
      let message
      try { message = JSON.parse(line) } catch { continue }
      if (message?.type === 'hello_ack') {
        connected = message.ok === true
        if (!connected) socket.destroy()
        continue
      }
      if (connected) handleCommand(message)
    }
  })

  socket.on('error', () => { connected = false })
  socket.on('close', () => {
    connected = false
    closed = true
    setActive(null)
  })

  ctx.effect(() => () => {
    closed = true
    connected = false
    socket.destroy()
    for (const record of byMessage.values()) record.state = 'unconfirmed'
    byMessage.clear()
  })
}
