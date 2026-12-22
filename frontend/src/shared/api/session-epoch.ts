/** A repeat sign-in replaces the requests, while the same owner's workspace survives. */
let epoch = 0
let owner: string | undefined
let target: string | undefined
let workspace = new AbortController()
let requests = new AbortController()

function suspend() {
  epoch += 1
  requests.abort()
}

export const sessionEpoch = {
  current: () => epoch,
  owner: () => owner,
  target: () => target,
  signal: () => workspace.signal,
  requestSignal: () => requests.signal,
  suspend,
  advance: (id?: string, selector?: string) => {
    suspend()
    if (!id || id !== owner) {
      workspace.abort()
      workspace = new AbortController()
    }
    requests = new AbortController()
    owner = id
    target = selector
    return epoch
  },
}
