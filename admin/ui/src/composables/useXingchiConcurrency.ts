import { defineComponent, h, onActivated, onBeforeUnmount, onDeactivated, ref, watch, type Ref } from 'vue'
import { NInputNumber, useDialog } from 'naive-ui'
import { applyXingchiAccountConcurrency, concurrencyApplyText, concurrencyReceiptText, concurrencyView,
  getXingchiConcurrency, parseConcurrencyInput, saveXingchiBaseConcurrency, type XingchiConcurrencyField } from '@/api/xingchi'
import { isAbortError } from '@/api/http'
import type { Translate } from '@/i18n'
import { failureText } from '@/utils/error'

interface ConcurrencyToast {
  success(text: string): unknown
  warning(text: string): unknown
  error(text: string): unknown
}

/** Settings have their own request lifetime, independent from account/reward/job loading. */
export function useXingchiConcurrency(enabled: Readonly<Ref<boolean>>, scope: Readonly<Ref<string>>, t: Translate, toast: ConcurrencyToast) {
  const dialog = useDialog()
  const busy = ref(false)
  let active = true
  let controller: AbortController | null = null
  let dismissInput: (() => void) | null = null

  function input(title: string, message: string, initialValue: number): Promise<number | null> {
    return new Promise((resolve) => {
      const value = ref<number | null>(initialValue)
      const invalid = ref(false)
      let settled = false
      const finish = (result: number | null) => {
        if (settled) return
        settled = true
        dismissInput = null
        resolve(result)
      }
      const submit = () => {
        const parsed = parseConcurrencyInput(String(value.value ?? ''))
        if (parsed === null) { invalid.value = true; return false }
        finish(parsed)
        return true
      }
      const Body = defineComponent({
        setup: () => () => h('div', null, [
          h('p', { style: 'white-space: pre-line; margin: 0 0 16px' }, message),
          h(NInputNumber, {
            value: value.value, min: 1, max: 50, step: 1, precision: 0,
            'aria-label': title, status: invalid.value ? 'error' : undefined,
            'onUpdate:value': (next: number | null) => { value.value = next; invalid.value = false },
            onKeyup: (event: KeyboardEvent) => {
              if (event.key === 'Enter' && !event.isComposing && submit()) instance.destroy()
            },
          }),
          invalid.value ? h('p', { role: 'alert', style: 'color: var(--danger); margin: 8px 0 0' },
            t('page.accounts.concurrencyBadValue')) : null,
        ]),
      })
      const instance = dialog.create({
        title, content: () => h(Body),
        positiveText: t('common.confirm'), negativeText: t('common.cancel'),
        style: { width: 'min(560px, calc(100vw - 32px))' },
        onPositiveClick: submit,
        onNegativeClick: () => finish(null), onClose: () => finish(null),
        onMaskClick: () => finish(null), onEsc: () => finish(null),
        onAfterLeave: () => finish(null),
      })
      dismissInput = () => { finish(null); instance.destroy() }
    })
  }

  function cancel(): void {
    controller?.abort()
    controller = null
    dismissInput?.()
    busy.value = false
  }

  async function edit(field: XingchiConcurrencyField): Promise<void> {
    if (!enabled.value || !active || busy.value) return
    const current = new AbortController(), currentScope = scope.value
    controller = current
    busy.value = true
    const isCurrent = () => controller === current && active && enabled.value && scope.value === currentScope
    const isBase = field === 'base_inflight'
    const label = t(isBase ? 'page.accounts.baseConcurrencySetting' : 'page.accounts.concurrencySetting')
    try {
      const receipt = await getXingchiConcurrency(current.signal)
      if (!isCurrent()) return
      const view = concurrencyView(receipt, field)
      const value = await input(label, t(isBase ? 'page.accounts.baseConcurrencyPrompt' : 'page.accounts.concurrencyPrompt', {
        receipt: concurrencyReceiptText(receipt, field, t),
        rule: t('page.accounts.concurrencyRule'),
      }), view.configured ?? view.reported ?? (isBase ? 4 : 10))
      if (value === null || !isCurrent()) return
      const result = await (isBase ? saveXingchiBaseConcurrency : applyXingchiAccountConcurrency)(value, current.signal)
      if (!isCurrent()) return
      if (result?.ok !== true) throw new Error(t('page.accounts.concurrencyUnconfirmed'))
      const saved = concurrencyView(result, field)
      const text = t('page.accounts.concurrencySaved', { label,
        receipt: concurrencyReceiptText(result, field, t),
        applied: concurrencyApplyText(result, field, t),
      })
      const complete = saved.configured !== null && saved.effective !== null
        && saved.configured === saved.effective && saved.environment.length === 0
        && saved.clearedOverrides !== null && saved.appliedToAll === !isBase
        && (!isBase || saved.clearedOverrides === 0)
      if (complete) toast.success(text)
      else toast.warning(text)
    } catch (error) {
      if (isCurrent() && !isAbortError(error)) toast.error(failureText(label, error))
    } finally {
      if (controller === current) { controller = null; busy.value = false }
    }
  }

  watch(() => [enabled.value, scope.value] as const, cancel, { flush: 'sync' })
  onDeactivated(() => { active = false; cancel() })
  onActivated(() => { active = true })
  onBeforeUnmount(() => { active = false; cancel() })
  return { busy, edit, cancel }
}
