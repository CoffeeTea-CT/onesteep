import assert from 'node:assert/strict'
import { realpathSync } from 'node:fs'
import test from 'node:test'
import { rename } from '../runner/v2/dsh_rename_plugin.mjs'

function fixture() {
  const header = { id: 'fixture', cwd: realpathSync('.'), createdAt: 10 }
  const events = [{ type: 'user/message', seq: 0, data: { content: '保留原话' } }]
  const config = { id: header.id, cwd: header.cwd, title: '手动标题', expected: null }
  const calls = []
  let saved
  const handle = {
    id: header.id, header, inheritedEventCount: 0,
    async read() { return { events: [...events] } },
    async append(rows) { calls.push('append'); events.push(...rows) },
    async flush() { calls.push('flush') },
    async close() { calls.push('close') },
  }
  const data = {
    async open(id, options) {
      assert.equal(id, header.id)
      assert.deepEqual(options, { mode: 'read' })
      const seq = events.length
      const value = events.findLast(row => row.type === 'session/title')?.data.title ?? null
      return { header, inheritedEventCount: 0, seq, persistedEventCount: seq,
        getState: () => ({ value, meta: { registered: true, seq: seq - 1 } }) }
    },
  }
  const cache = {
    async write(session) {
      const view = session.readonlyView()
      calls.push('write')
      saved = { title: { val: view.getState('title').value, seq: view.seq - 1 } }
    },
    checkpointRowsFor() { return saved },
  }
  const ctx = {
    sessionProjectionCache: cache,
    get: name => name === 'sessionData' ? data : undefined,
    sessionPersistence: { async open(id, access) {
      assert.equal(id, header.id)
      assert.equal(access, 'write')
      return handle
    } },
  }
  return { ctx, data, cache, events, config, calls, handle }
}

test('旧版 DSH 继续使用原生冷快照，重复保存只刷新标题', async () => {
  const { ctx, config, events, calls } = fixture()
  delete ctx.get
  ctx.sessionProjectionCache = { coldSnapshot(header, cut, rows) {
    calls.push('snapshot')
    assert.equal(cut, 0)
    assert.deepEqual(rows, events)
    return { values: { title: rows.at(-1).data.title } }
  } }
  for (let i = 0; i < 2; i++) assert.deepEqual(await rename(ctx, config), { id: config.id, title: config.title })
  assert.deepEqual(calls, ['append', 'flush', 'snapshot', 'close', 'snapshot', 'close'])
})

test('新版 DSH 先持久化再保存原生列表，标题写入后重试不重复追加', async () => {
  const { ctx, config, events, cache, calls } = fixture()
  const write = cache.write
  cache.write = async () => { throw new Error('模拟投影不可写') }
  assert.deepEqual(await rename(ctx, config), { error: 'projection' })
  cache.write = write
  assert.deepEqual(await rename(ctx, config), { id: config.id, title: config.title })
  assert.deepEqual(calls, ['append', 'flush', 'close', 'write', 'close'])
  assert.deepEqual(events.map(row => row.type), ['user/message', 'session/title'])
  assert.equal(events[1].data.source.kind, 'user')
  assert.equal(events[1].seq, 1)
})

test('接口不完整、会话身份变化或读取到临时补齐的轮次时不写入', async () => {
  for (const fault of ['unsupported', 'identity', 'incomplete', 'conflict']) {
    const { ctx, config, events, data, cache, handle, calls } = fixture()
    if (fault === 'unsupported') delete cache.checkpointRowsFor
    if (fault === 'identity') handle.header.origin = 'subagent'
    if (fault === 'incomplete') {
      const open = data.open
      data.open = async (...args) => ({ ...await open(...args), seq: events.length + 1 })
    }
    if (fault === 'conflict') events.push({ type: 'session/title', data: { title: '另一个窗口' } })
    assert.deepEqual(await rename(ctx, config), { error: fault })
    assert.deepEqual(calls, fault === 'unsupported' ? [] : ['close'])
  }
})

test('原生列表仍在旧序号时不能仅凭同名回执报告成功', async () => {
  const { ctx, config, cache } = fixture()
  cache.checkpointRowsFor = () => ({ title: { val: config.title, seq: 0 } })
  assert.deepEqual(await rename(ctx, config), { error: 'projection' })
})
