/**
 * 导出落地链路 → 灵动岛动作 的回归。
 *
 * 对应线上反馈：「EXE/APK 里导出账号后不知道文件在哪」「点灵动岛/底部通知跳不过去」
 * 「成功的提示是红的」。这里钉住纯逻辑与交互契约；颜色由 JobProgress 的
 * 类名（is-done / is-failed）决定，另见 coverage 里的断言。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'

vi.mock('@/api/http', () => ({
  fetchBlob: vi.fn(),
  download: vi.fn(),
}))

import { download, fetchBlob } from '@/api/http'
import * as accountsApi from '@/api/accounts'
import { exportFileOf } from '@/api/accounts'
import DynamicIsland from '@/components/feedback/DynamicIsland.vue'
import { createIslandQueue } from '@/components/feedback/islandQueue'
import { isLocalShell, revealSavedExport, saveExportedFile, shortenPath } from '@/platform/exportFile'

describe('exportFileOf', () => {
  it('从任务快照里取 token / 文件名 / 条数', () => {
    const snapshot = {
      job_id: 'j1',
      status: 'finished',
      result: { file_token: 'tk', filename: 'a.jsonl', count: 2, skipped: 0 },
    } as never
    expect(exportFileOf(snapshot)).toEqual({ token: 'tk', filename: 'a.jsonl', count: 2, skipped: 0 })
  })

  it('没有 token 时返回 null（不能弹「已保存」这种假消息）', () => {
    expect(exportFileOf({ job_id: 'j1', status: 'finished', result: {} } as never)).toBeNull()
  })
})

describe('shortenPath', () => {
  it('短路径原样返回', () => {
    expect(shortenPath('C:\\Temp\\a.jsonl', 60)).toBe('C:\\Temp\\a.jsonl')
  })

  it('长路径保留父目录与扩展名，总长不超预算', () => {
    const long = 'C:\\Users\\Administrator\\Downloads\\miraihub-accounts-backup-all-20261203-1637.jsonl'
    const out = shortenPath(long, 40)
    expect(out.startsWith('…')).toBe(true)
    expect(out).toContain('Downloads')
    expect(out.endsWith('.jsonl')).toBe(true)
    expect(out.length).toBeLessThanOrEqual(40)
  })
})

describe('saveExportedFile', () => {
  const file = { token: 'tk', filename: 'miraihub-accounts.jsonl', count: 3, skipped: 1 }

  beforeEach(() => {
    vi.spyOn(accountsApi, 'saveExportFile').mockResolvedValue({
      ok: true,
      path: 'C:\\Users\\me\\Downloads\\miraihub-accounts.jsonl',
      directory: 'C:\\Users\\me\\Downloads',
      filename: 'miraihub-accounts.jsonl',
      size: 128,
      count: 3,
      skipped: 1,
      source: 'server',
    })
    vi.mocked(download).mockResolvedValue({ filename: 'miraihub-accounts.jsonl', size: 128 })
    vi.mocked(fetchBlob).mockResolvedValue({ blob: new Blob(['{"a":1}\n']), filename: 'x' })
  })

  afterEach(() => {
    delete (window as unknown as { WBMobile?: unknown }).WBMobile
    vi.restoreAllMocks()
    vi.clearAllMocks()
  })

  it('本机服务/EXE：返回服务端落盘的绝对路径，不触发浏览器下载', async () => {
    expect(isLocalShell()).toBe(true) // jsdom 的 localhost 就是「本机」
    const saved = await saveExportedFile(file)
    expect(saved.kind).toBe('local')
    expect(saved.path).toContain('Downloads')
    expect(saved.count).toBe(3)
    expect(download).not.toHaveBeenCalled()
  })

  it('APK：走原生保存器并带回系统给出的路径', async () => {
    const saveText = vi.fn().mockResolvedValue({ ok: true, path: '/storage/emulated/0/Download/a.jsonl', message: '' })
    ;(window as unknown as { WBMobile?: unknown }).WBMobile = { saveText }
    const saved = await saveExportedFile(file)
    expect(saveText).toHaveBeenCalled()
    expect(saved.kind).toBe('android')
    expect(saved.path).toBe('/storage/emulated/0/Download/a.jsonl')
    expect(saved.size).toBeGreaterThan(0)
  })

  it('APK 取消保存时停止，不把凭证静默保存到其它目录', async () => {
    ;(window as unknown as { WBMobile?: unknown }).WBMobile = {
      saveText: vi.fn().mockRejectedValue(new Error('cancelled')),
    }
    await expect(saveExportedFile(file)).rejects.toMatchObject({ name: 'ExportCancelled' })
    expect(accountsApi.saveExportFile).not.toHaveBeenCalled()
    expect(download).not.toHaveBeenCalled()
  })

  it('后端还没有 export-save（404/405）时退回浏览器下载，而不是报「导出失败」', async () => {
    vi.mocked(accountsApi.saveExportFile).mockRejectedValueOnce(Object.assign(new Error('Not Found'), { status: 404 }))
    const saved = await saveExportedFile(file)
    expect(saved.kind).toBe('browser')
    expect(saved.filename).toBe('miraihub-accounts.jsonl')
    expect(download).toHaveBeenCalled()
  })

  it('服务端真失败（磁盘/权限）照常抛出，不掩盖问题', async () => {
    vi.mocked(accountsApi.saveExportFile).mockRejectedValueOnce(Object.assign(new Error('目录不可写'), { status: 400 }))
    await expect(saveExportedFile(file)).rejects.toThrow('目录不可写')
  })
})

describe('桌面原生保存', () => {
  afterEach(() => { delete (window as unknown as { pywebview?: unknown }).pywebview; vi.clearAllMocks() })
  it('原生保存回传真实路径，打开位置使用同一条路径', async () => {
    const save = vi.fn().mockResolvedValue({ ok: true, path: 'C:/Backup/a.jsonl', directory: 'C:/Backup', filename: 'a.jsonl', size: 100 })
    const reveal = vi.fn().mockResolvedValue({ opened: true })
    ;(window as unknown as { pywebview?: unknown }).pywebview = { api: { save_account_export: save, reveal_export: reveal } }
    const saved = await saveExportedFile({ token: 'tk', filename: 'a.jsonl', count: 2, skipped: 0 })
    expect(saved.kind).toBe('desktop')
    expect(saved.path).toBe('C:/Backup/a.jsonl')
    expect(save).toHaveBeenCalledWith('tk', 'a.jsonl')
    expect(await revealSavedExport(saved)).toBe(true)
    expect(reveal).toHaveBeenCalledWith('C:/Backup/a.jsonl')
    expect(download).not.toHaveBeenCalled()
  })
  it('取消原生保存后不继续浏览器下载', async () => {
    ;(window as unknown as { pywebview?: unknown }).pywebview = { api: { save_account_export: vi.fn().mockResolvedValue({ ok: false, cancelled: true }) } }
    await expect(saveExportedFile({ token: 'tk', filename: 'a.jsonl', count: 2, skipped: 0 })).rejects.toMatchObject({ name: 'ExportCancelled' })
    expect(download).not.toHaveBeenCalled()
  })
})

describe('revealSavedExport', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.clearAllMocks()
  })

  it('本机走 export-reveal，并把 opened 透传出来', async () => {
    vi.spyOn(accountsApi, 'revealExportFile').mockResolvedValue({
      ok: true,
      opened: true,
      path: 'C:\\a\\b.jsonl',
      directory: 'C:\\a',
      filename: 'b.jsonl',
      size: 1,
    })
    const opened = await revealSavedExport({
      kind: 'local',
      token: 'tk',
      filename: 'b.jsonl',
      path: 'C:\\a\\b.jsonl',
      directory: 'C:\\a',
      size: 1,
      count: 1,
      skipped: 0,
    })
    expect(opened).toBe(true)
  })

  it('浏览器下载拿不到路径 → 返回 false，由页面降级成复制路径', async () => {
    const opened = await revealSavedExport({
      kind: 'browser',
      token: 'tk',
      filename: 'b.jsonl',
      path: '',
      directory: '',
      size: 1,
      count: 1,
      skipped: 0,
    })
    expect(opened).toBe(false)
  })
})

describe('灵动岛通知动作', () => {
  it('带 action 的通知在岛上渲染按钮，点一下就执行并收起', async () => {
    const queue = createIslandQueue()
    const run = vi.fn()
    const wrapper = mount(DynamicIsland, { props: { queue, persistent: true }, attachTo: document.body })
    queue.api.success('已导出 2 条 · 已保存到 Downloads', { action: { label: '查看', run } })
    await nextTick()
    const button = document.querySelector<HTMLButtonElement>('.island-action')
    expect(button?.textContent).toContain('查看')
    button!.click()
    expect(run).toHaveBeenCalledTimes(1)
    expect(queue.current.value).toBeNull()
    wrapper.unmount()
    queue.dispose()
  })

  it('同文案合并时保留最新一次的动作（第二次导出指向新文件）', () => {
    const queue = createIslandQueue()
    const first = vi.fn()
    const second = vi.fn()
    queue.api.success('导出完成', { action: { label: '查看', run: first } })
    queue.api.success('导出完成', { action: { label: '查看', run: second } })
    expect(queue.current.value?.count).toBe(2)
    queue.current.value?.action?.run()
    expect(second).toHaveBeenCalled()
    expect(first).not.toHaveBeenCalled()
    queue.dispose()
  })
})
