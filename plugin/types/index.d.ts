export type SwitchProfileTurn = string

declare module 'claude-code' {
  interface PluginState {
    'switch-profile': { turn: SwitchProfileTurn }
  }
}
