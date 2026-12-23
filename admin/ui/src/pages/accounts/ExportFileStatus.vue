<script setup lang="ts">
import { Btn } from '@/components'
import type { AccountExportFile } from '@/api/accounts'
import type { SavedExport } from '@/platform/exportFile'
import { useI18n } from '@/i18n'

defineProps<{ file: AccountExportFile; saved: SavedExport | null; saving: boolean; error: string }>()
defineEmits<{ save: []; reveal: []; copy: [] }>()
const { t } = useI18n()
</script>

<template>
  <section class="export-status" aria-live="polite" data-testid="export-file-status">
    <strong>{{ saving ? t('page.accounts.exportSaving') : saved ? t('page.accounts.exportFileReady') : t('page.accounts.exportAwaitingSave') }}</strong>
    <p>{{ file.count }} {{ t('page.accounts.exportRecords') }} · {{ file.filename }}<span v-if="file.skipped"> · {{ t('page.accounts.exportSkipped', { count: file.skipped }) }}</span></p>
    <template v-if="saved">
      <p v-if="saved.path" class="export-status__path" :title="saved.path">{{ saved.path }}</p>
      <p v-else>{{ t('page.accounts.exportBrowserLocation') }}</p>
      <Btn v-if="saved.kind !== 'browser'" variant="quiet" size="sm" @click="$emit('reveal')">{{ t('page.accounts.exportOpenFolder') }}</Btn>
      <Btn variant="quiet" size="sm" @click="$emit('copy')">{{ t(saved.path ? 'page.accounts.exportCopyPath' : 'page.accounts.exportCopyName') }}</Btn>
    </template>
    <p v-if="error" class="export-status__error" role="alert">{{ error }}</p>
    <Btn variant="quiet" size="sm" :loading="saving" @click="$emit('save')">{{ t(saved ? 'page.accounts.exportSaveAgain' : 'page.accounts.exportSaveFile') }}</Btn>
    <p v-if="!saved && !saving">{{ t('page.accounts.exportRetryHint') }}</p>
  </section>
</template>

<style scoped>
.export-status { padding: var(--sp-3); margin-bottom: var(--sp-3); border: 1px solid var(--border); border-radius: var(--r-ctl); background: var(--surface-2); font-size: var(--fs-small); }
.export-status p { margin: var(--sp-2) 0; color: var(--fg-muted); overflow-wrap: anywhere; }
.export-status .export-status__path { color: var(--fg); user-select: text; }
.export-status .export-status__error { color: var(--danger); }
</style>
