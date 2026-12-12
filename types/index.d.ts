export type SlotLive = {
  id: number
  isProcessing: boolean
  /** Context size of the slot (n_ctx). */
  ctx: number
  /** Prompt tokens in the current request. */
  promptTotal: number
  /** Prompt tokens read so far (includes cache hits). */
  promptDone: number
  /** Output tokens generated so far. */
  decoded: number
  /** Output tokens per second over the last poll. */
  outRate: number
  /** Prompt tokens per second over the last poll. */
  promptRate: number
}

export type Snapshot = {
  /** False when llama-server could not be reached. */
  isUp: boolean
  error: string | null
  at: number
  slots: SlotLive[]
}

declare module 'claude-code' {
  interface PluginState {
    'qwen-tokens': { snap: Shaped<Snapshot | null>; isBandHidden: boolean }
  }
}
