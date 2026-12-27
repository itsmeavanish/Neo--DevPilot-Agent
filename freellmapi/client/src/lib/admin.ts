import { MutationCache, QueryClient, useQueryClient, type QueryClient as Client } from '@tanstack/react-query'
import { getAdminKey, isLockedError, setAdminKey, toLock, type Lock } from '@/lib/api'

/**
 * The dashboard's query client. Two rules live here, once, for every page:
 *
 * - a locked answer is never retried — the Router will say it again; and
 * - a mutation refused by the gate starts every query over. The Admin key
 *   stopped working between one read and the next (rotated on the server);
 *   the reads would only notice on their next refetch, and nothing read
 *   before may stay on screen. The lock notice that takes the page's place
 *   is how the failure is shown.
 */
export function createQueryClient(): Client {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: (failureCount, error) => !isLockedError(error) && failureCount < 3 },
    },
    mutationCache: new MutationCache({
      onError: (error) => {
        if (isLockedError(error)) startQueriesOver(queryClient)
      },
    }),
  })
  return queryClient
}

/**
 * The lock among the given query results — the first whose error says the
 * Router refused — or undefined while they are fine.
 */
export function findLock(...results: { error: unknown }[]): Lock | undefined {
  for (const result of results) {
    const lock = toLock(result.error)
    if (lock) return lock
  }
  return undefined
}

/**
 * Start every query over: a page must never keep showing what it read before
 * the Admin key changed, or after the Router has refused one.
 */
export function startQueriesOver(queryClient: Client) {
  void queryClient.resetQueries()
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
 * Admin key (if any) this browser holds, then start every query over.
 */
export function useAdminAccess() {
  const queryClient = useQueryClient()

  return {
    unlock(key: string) {
      lastUnlockAttempt = key
      setAdminKey(key)
      startQueriesOver(queryClient)
    },
    lock() {
      lastUnlockAttempt = ''
      setAdminKey('')
      startQueriesOver(queryClient)
    },
    retry: () => startQueriesOver(queryClient),
  }
}
