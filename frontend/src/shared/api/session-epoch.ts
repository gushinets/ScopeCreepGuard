/** Owner epoch: a refusal that belongs to an earlier owner never ends the current session. */
let epoch = 0
let owner: string | undefined
let requests = new AbortController()

export const sessionEpoch = {
  current: () => epoch,
  owner: () => owner,
  signal: () => requests.signal,
  advance: (id?: string) => {
    requests.abort()
    requests = new AbortController()
    owner = id
    epoch += 1
    return epoch
  },
}
