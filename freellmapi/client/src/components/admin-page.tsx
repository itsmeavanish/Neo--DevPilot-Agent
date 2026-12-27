import type { ReactNode } from 'react'
import type { Lock } from '@/lib/api'
import { PageHeader } from '@/components/page-header'
import { LockedNotice } from '@/components/locked-notice'
import { useAdminAccess } from '@/lib/admin'

/**
 * The frame every admin page renders into: its header, then either the page's
 * content or — while the Router refuses the Admin key — the lock notice in
 * that place. A page passes `lock` from `findLock(...)` over its queries;
 * while it is set, nothing of the page is rendered, not even what was read
 * before the key stopped working.
 */
export function AdminPage({
  title,
  description,
  actions,
  lock,
  children,
}: {
  title: string
  description?: string
  actions?: ReactNode
  lock: Lock | undefined
  children: ReactNode
}) {
  const admin = useAdminAccess()

  return (
    <div>
      <PageHeader title={title} description={description} actions={lock ? undefined : actions} />
      {lock ? (
        <LockedNotice lock={lock} onUnlock={admin.unlock} onRetry={admin.retry} />
      ) : (
        children
      )}
    </div>
  )
}
