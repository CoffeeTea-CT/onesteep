import { realpathSync, writeFileSync } from 'node:fs'

export function apply(ctx, config) {
  void rename(ctx, config).then(
    result => writeFileSync(config.receipt, JSON.stringify(result), { flag: 'wx' }),
    error => writeFileSync(config.receipt, JSON.stringify({
      error: error?.name === 'SessionAlreadyOwnedError' ? 'in_use' : 'failed',
    }), { flag: 'wx' }),
  )
}

export async function rename(ctx, config) {
  const cache = ctx.sessionProjectionCache
  const legacy = typeof cache.coldSnapshot === 'function'
  const data = legacy ? null : ctx.get?.('sessionData')
  if (!legacy && (typeof data?.open !== 'function' || typeof cache.write !== 'function' ||
      typeof cache.checkpointRowsFor !== 'function')) return { error: 'unsupported' }
  const handle = await ctx.sessionPersistence.open(config.id, 'write')
  try {
    const header = handle.header
    if (handle.id !== config.id || header.id !== config.id || header.origin === 'subagent' ||
        header.delegationDepth || realpathSync(header.cwd) !== config.cwd) return { error: 'identity' }
    const { events } = await handle.read()
    const previous = events.findLast(event => event.type === 'session/title')
    // 取到原生写锁后再比一次，防止另一窗口在启动 SDK 期间已提交改名。
    if ('expected' in config && (previous?.data.title ?? null) !== config.expected &&
        previous?.data.title !== config.title) return { error: 'conflict' }

    // 新 SDK 的写模式会修复中断轮次，恢复会话还会追加恢复标记。仅打开只读视图，
    // 排除内存中临时补齐的事件，避免把未落盘的状态写入原生列表。
    async function readView(count) {
      const view = await data.open(config.id, { mode: 'read' })
      if (view.header.id !== header.id || view.header.cwd !== header.cwd ||
          view.header.createdAt !== header.createdAt || view.inheritedEventCount !== handle.inheritedEventCount ||
          view.persistedEventCount !== count || view.seq !== count) return null
      return view
    }
    let view = legacy ? null : await readView(events.length)
    if (!legacy && !view) return { error: 'incomplete' }
    if (!legacy && !view.getState?.('title')?.meta?.registered) return { error: 'unsupported' }
    let committed = events
    if (previous?.data.title !== config.title || previous.data.source?.kind !== 'user') {
      const row = {
        type: 'session/title', seq: events.length, time: Date.now(),
        data: { title: config.title, messageSeqs: [], source: { kind: 'user' } },
      }
      await handle.append([row])
      await handle.flush()
      committed = [...events, row]
      view = null
    }
    try {
      if (legacy) {
        const projection = await cache.coldSnapshot(header, handle.inheritedEventCount, committed)
        return { id: config.id, title: projection?.values?.title }
      }
      view ??= await readView(committed.length)
      const title = view?.getState('title')
      if (title?.value !== config.title || title.meta.error || title.meta.seq !== committed.length - 1)
        return { error: 'projection' }
      // 用已落盘的只读数据提供检查点所需的会话接口，不创建 Agent 或进入会话。
      await cache.write({ id: config.id, header, inheritedEventCount: handle.inheritedEventCount,
                          readonlyView: () => view })
      const saved = cache.checkpointRowsFor(view)?.title
      if (saved?.val !== config.title || saved.seq !== title.meta.seq) return { error: 'projection' }
      return { id: config.id, title: saved.val }
    } catch {
      return { error: 'projection' }
    }
  } finally {
    await handle.close()
  }
}
