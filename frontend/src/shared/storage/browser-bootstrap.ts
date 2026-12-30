type BrowserLocks = { request<T>(name: string, run: () => Promise<T>): Promise<T> }

/** Finish the browser-wide cookie handshake before another tab hydrates. */
export function withBrowserIdentity<T>(load: () => Promise<T>,
  locks: BrowserLocks | undefined = typeof navigator === 'undefined' ? undefined : navigator.locks,
): Promise<T> {
  return locks ? locks.request('scg-browser-identity', load) : load()
}

// An IndexedDB version upgrade waits for every older connection to close, even in other tabs.
// Keep only the connection open during the request. No session data is written.
function publicationLock(version?: number): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open('scg-session-publication', version)
    let acquired = false
    open.onupgradeneeded = () => { acquired = true }
    open.onerror = () => {
      if (open.error?.name === 'VersionError') resolve(publicationLock())
      else reject(open.error)
    }
    open.onsuccess = () => {
      const db = open.result
      if (acquired) resolve(db)
      else {
        db.close()
        resolve(publicationLock(db.version + 1))
      }
    }
  })
}

export class SessionLockUnavailable extends Error {}

export async function publishSession<T>(kind: 'guest' | 'portal', send: () => Promise<T>): Promise<T> {
  if (navigator.locks) return withBrowserIdentity(send)
  let lock: IDBDatabase
  try { lock = await publicationLock() }
  catch (error) {
    // When storage is blocked only Portal may set a session cookie.
    if (kind === 'guest') throw new SessionLockUnavailable('Guest access unavailable', { cause: error })
    return send()
  }
  try { return await send() }
  finally { lock.close() }
}
