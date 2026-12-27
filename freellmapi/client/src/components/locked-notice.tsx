import { useState } from 'react'
import type { Lock } from '@/lib/api'
import { unlockAttemptWasRejected } from '@/lib/admin'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'

/**
 * What an admin page shows instead of its content while the Router refuses
 * the Admin key — an explanation and the way back in, never a raw error or
 * a list that merely looks empty.
 *
 * `not_configured`: no Admin key is set on this Router, so no key can work
 * here — say what the server said, and offer to look again.
 * `key_refused`: a key is configured; ask for it.
 */
export function LockedNotice({
  lock,
  onUnlock,
  onRetry,
}: {
  lock: Lock
  onUnlock: (key: string) => void
  onRetry: () => void
}) {
  const [input, setInput] = useState('')
  const rejected = unlockAttemptWasRejected()

  function unlock(event: React.FormEvent) {
    event.preventDefault()
    const key = input.trim()
    if (!key) return
    setInput('')
    onUnlock(key)
  }

  return (
    <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-5 text-sm">
      <p className="font-medium">Admin key required</p>
      {lock.reason === 'not_configured' ? (
        <>
          <p className="text-muted-foreground mt-1">{lock.message}</p>
          <Button variant="outline" size="sm" className="mt-3" onClick={onRetry}>
            Check again
          </Button>
        </>
      ) : (
        <>
          <p className="text-muted-foreground mt-1">
            This dashboard is the Router&apos;s admin API. Enter the Admin key — the value of{' '}
            <code className="font-mono">FREELLM_ADMIN_KEY</code> on this Router — to manage provider
            keys, the fallback chain and analytics.
          </p>
          <form onSubmit={unlock} className="mt-3 flex gap-2">
            <Input
              type="password"
              placeholder="Admin key (FREELLM_ADMIN_KEY)"
              aria-label="Admin key"
              value={input}
              onChange={e => setInput(e.target.value)}
              autoComplete="off"
            />
            <Button type="submit" variant="outline" size="sm" disabled={!input.trim()}>
              Unlock
            </Button>
          </form>
          {rejected && (
            <p className="text-destructive mt-2">
              That key was rejected. It must match{' '}
              <code className="font-mono">FREELLM_ADMIN_KEY</code> exactly.
            </p>
          )}
        </>
      )}
    </div>
  )
}
