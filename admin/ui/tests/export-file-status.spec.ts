import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ExportFileStatus from '@/pages/accounts/ExportFileStatus.vue'

const file = { token: 'test', filename: 'backup.jsonl', count: 25, skipped: 1 }
const saved = { ...file, kind: 'desktop' as const, path: 'C:/Users/Test/Downloads/backup.jsonl', directory: 'C:/Users/Test/Downloads', size: 1024 }

describe('导出结果保留保存位置', () => {
  it('显示完整可复制路径，打开位置与重新保存按钮可达', async () => {
    const view = mount(ExportFileStatus, { props: { file, saved, saving: false, error: '' } })
    expect(view.text()).toContain(saved.path)
    expect(view.text()).toContain('25')
    const buttons = view.findAll('button')
    await buttons.find(button => button.text().includes('打开所在'))!.trigger('click')
    expect(view.emitted('reveal')).toHaveLength(1)
    await buttons.find(button => button.text().includes('复制完整'))!.trigger('click')
    expect(view.emitted('copy')).toHaveLength(1)
    view.unmount()
  })
  it('浏览器显示下载记录指引，不伪造客户端磁盘路径', () => {
    const view = mount(ExportFileStatus, { props: { file, saved: { ...saved, kind: 'browser', path: '', directory: '' }, saving: false, error: '' } })
    expect(view.text()).toContain('浏览器')
    expect(view.text()).not.toContain('C:/')
    expect(view.text()).not.toContain('打开所在文件夹')
    view.unmount()
  })
  it('取消或失败后仍可重试保存，并显示真实错误', async () => {
    const view = mount(ExportFileStatus, { props: { file, saved: null, saving: false, error: '磁盘空间不足' } })
    expect(view.text()).toContain('等待保存')
    expect(view.get('[role="alert"]').text()).toBe('磁盘空间不足')
    await view.findAll('button').find(button => button.text().includes('保存文件'))!.trigger('click')
    expect(view.emitted('save')).toHaveLength(1)
    view.unmount()
  })
})
