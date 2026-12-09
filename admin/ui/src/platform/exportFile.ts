/**
 * 导出文件「落地 + 告知位置」的唯一出口。
 *
 * ## 为什么不能只用 `<a download>`
 *
 * 账号导出（`/api/accounts/export-async` → token → `export-download`）原来直接走
 * `download()` 触发浏览器下载：
 *   · 网页版：落在**浏览器自己的**下载目录，页面拿不到路径，用户只知道「导出完成」；
 *   · EXE（WebView2）：`blob:` 下载会被宿主静默拦掉，点了没反应；
 *   · APK（WebView）：同理会丢，而且手机上根本没有「下载目录」的概念。
 *
 * 三端表现合起来就是用户看到的那句「导出的路径没提示 / 找不到位置」。所以这里按
 * 容器分流，**每个分支都必须回一个用户能到达的位置**：
 *
 * | 容器 | 通道 | 位置从哪来 |
 * |---|---|---|
 * | APK | `window.WBMobile.saveText` → 系统文件保存器 | `lastExportPath()` |
 * | EXE / 本机服务 | `POST /api/accounts/export-save` | 后端返回绝对路径 |
 * | 远程浏览器 | `GET export-download` 浏览器下载 | 只有文件名 + 「下载目录」说明 |
 *
 * 三种结果统一成 `SavedExport`，页面只按 `kind` 决定文案和「打开位置」按钮。
 */
import { download, fetchBlob } from '@/api/http'
import {
  revealExportFile,
  saveExportFile,
  type AccountExportFile,
  type ExportSaveResult,
} from '@/api/accounts'
import { isDesktop } from './desktop'

/** 落地方式：决定「打开位置」走哪条路。 */
export type ExportSaveKind = 'android' | 'local' | 'browser'

export interface SavedExport {
  kind: ExportSaveKind
  /** 导出任务 token（重新下载 / 打开位置都要它）。 */
  token: string
  filename: string
  /** 绝对路径。浏览器下载时为空 —— 前端拿不到。 */
  path: string
  /** 所在目录（浏览器下载时为空）。 */
  directory: string
  /** 字节数；拿不到为 0。 */
  size: number
  count: number
  skipped: number
}

interface MobileSaveResult {
  ok: true
  path: string
  message: string
}

interface MobileBridge {
  saveText?: (filename: string, text: string, mime: string) => Promise<MobileSaveResult>
  lastExportPath?: () => string
  revealLastExport?: () => void
}

function mobileBridge(): MobileBridge | null {
  if (typeof window === 'undefined') return null
  const api = (window as unknown as { WBMobile?: MobileBridge }).WBMobile
  return api || null
}

/** 服务就在本机（EXE 壳 / APK 壳 / 本机 127.0.0.1 访问）——路径对用户才有意义。 */
export function isLocalShell(): boolean {
  if (isDesktop() || mobileBridge()) return true
  if (typeof location === 'undefined') return false
  const host = String(location.hostname || '').toLowerCase()
  return host === '127.0.0.1' || host === 'localhost' || host === '::1' || host === '[::1]'
}

/** 拉导出文件正文（APK 的保存器只吃文本，JSONL 本来就是文本）。 */
async function readExportText(token: string): Promise<string> {
  const { blob } = await fetchBlob('GET', '/api/accounts/export-download', { query: { token } })
  return blob.text()
}

function fromServer(payload: ExportSaveResult, file: AccountExportFile): SavedExport {
  return {
    kind: 'local',
    token: file.token,
    filename: payload.filename || file.filename,
    path: payload.path || '',
    directory: payload.directory || '',
    size: Number(payload.size) || 0,
    count: Number(payload.count) || file.count,
    skipped: Number(payload.skipped) || file.skipped,
  }
}

/**
 * 把导出文件落到用户能找得到的地方，并回传位置信息。
 *
 * 失败不抛给调用方去猜：`throwIfFailed=true`（默认）时抛原始错误，由页面用
 * `failureText()` 出「导出失败：…」；否则回传到浏览器下载这条兜底路径。
 */
export async function saveExportedFile(
  file: AccountExportFile,
  options: { directory?: string; throwIfFailed?: boolean } = {},
): Promise<SavedExport> {
  const bridge = mobileBridge()

  // APK：系统文件保存器（用户自己选位置，系统记住上次目录）。
  if (bridge?.saveText) {
    try {
      const text = await readExportText(file.token)
      const saved = await bridge.saveText(file.filename || 'miraihub-accounts.jsonl', text, 'application/x-ndjson')
      const path = saved.path || bridge.lastExportPath?.() || ''
      return {
        kind: 'android',
        token: file.token,
        filename: path ? path.split(/[\\/]/).pop() || file.filename : file.filename,
        path,
        directory: path ? path.replace(/[\\/][^\\/]*$/, '') : '',
        size: new Blob([text]).size,
        count: file.count,
        skipped: file.skipped,
      }
    } catch (error) {
      // 保存器被取消 / 超过 32MB：退回服务端落盘（手机上的本机服务同样可写下载目录）。
      if (options.throwIfFailed) throw error
      console.warn('[export] APK 保存器不可用，改用服务端落盘', error)
    }
  }

  if (isLocalShell()) {
    try {
      const payload = await saveExportFile(file.token, options.directory)
      return fromServer(payload, file)
    } catch (error) {
      // 旧后端没有 `/export-save`（404/405）：不能让「导出成功」变成一条报错，
      // 退回浏览器下载，至少把文件名说清楚。其它错误（磁盘满 / 目录不可写）
      // 照常抛给页面，那才是用户需要看到的。
      const status = (error as { status?: number }).status
      if (options.throwIfFailed || (status !== 404 && status !== 405)) throw error
      console.warn('[export] 后端不支持 export-save，退回浏览器下载', error)
    }
  }

  // 远程浏览器：拿不到真实路径，至少给出文件名，并把「下载目录」说清楚。
  const result = await download('/api/accounts/export-download', { token: file.token }, file.filename || undefined)
  return {
    kind: 'browser',
    token: file.token,
    filename: result.filename || file.filename,
    path: '',
    directory: '',
    size: result.size,
    count: file.count,
    skipped: file.skipped,
  }
}

/** 打开导出文件所在位置；返回是否真的打开了（浏览器里永远 false）。 */
export async function revealSavedExport(saved: SavedExport): Promise<boolean> {
  if (saved.kind === 'android') {
    const bridge = mobileBridge()
    if (!bridge?.revealLastExport) return false
    try {
      bridge.revealLastExport()
      return true
    } catch (error) {
      console.warn('[export] 打开位置失败', error)
      return false
    }
  }
  if (saved.kind === 'local') {
    try {
      const payload = await revealExportFile(saved.token, saved.directory || undefined)
      return Boolean(payload.opened)
    } catch (error) {
      console.warn('[export] 打开位置失败', error)
      return false
    }
  }
  return false
}

/** 把路径渲染成「…\父目录\文件名」，长路径不撑破卡片。 */
export function shortenPath(path: string, keep = 48): string {
  const text = String(path || '')
  if (text.length <= keep) return text
  const sep = text.includes('\\') ? '\\' : '/'
  const parts = text.split(/[\\/]/).filter(Boolean)
  const tail = '…' + sep + parts.slice(-2).join(sep)
  if (tail.length <= keep) return tail
  // 文件名本身太长：保留目录 + 扩展名，中间省略，用户仍然认得出在哪。
  const name = parts[parts.length - 1] || ''
  const ext = /\.[^.\\/]{1,8}$/.exec(name)?.[0] || ''
  const stem = name.slice(0, name.length - ext.length)
  const head = '…' + sep + (parts[parts.length - 2] || '') + sep
  const room = Math.max(6, keep - head.length - ext.length - 1)
  return head + stem.slice(0, room) + '…' + ext
}
