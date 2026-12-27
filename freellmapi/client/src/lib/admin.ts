import { useQueryClient } from '@tanstack/react-query'
import { getAdminKey, isLockedError, setAdminKey } from '@/lib/api'

/**
 * The error that locked the page, if one did: the first locked error among
 * the given query results, or undefined while they are fine.
 */
export function lockedError(...results: { error: unknown }[]): unknown | undefined {
  return results.map(result => result.error).find(isLockedError)
}

// The last key submitted from an Unlock form in this page session. It lives
// here, not in the form's component state: submitting a key makes every page
// refetch, which unmounts and remounts the lock notice, and the form's own
// state would not survive that.
let lastUnlockAttempt = ''

/**
 * True while the Router is still refusing the key that was just submitted
 * (an accepted key has refetched the page out of its locked state).
 */
export function unlockAttemptWasRejected(): boolean {
  return lastUnlockAttempt !== '' && getAdminKey() === lastUnlockAttempt
}

/**
 * Unlock, Lock and "try again" all come down to the same thing: change which
 * Admin key (if any) this browser holds, then start every query over. A page
 * must never keep showing what it read before the key changed.
 */
export function useAdminAccess() {
  const queryClient = useQueryClient()
  const startOver = () => { void queryClient.resetQueries() }

  return {
    unlock(key: string) {
      lastUnlockAttempt = key
      setAdminKey(key)
      startOver()
    },
    lock() {
      lastUnlockAttempt = ''
      setAdminKey('')
      startOver()
    },
    retry: startOver,
  }
}
