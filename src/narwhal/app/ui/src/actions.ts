import type {Engine} from './protocol.js';

export type Action = {key: string; verb: string; now: string; past: string; asks: string; removes?: boolean};
export const ACTIONS: Record<string, Action> = {
  drain: {key: 'd', verb: 'Drain', now: 'Draining', past: 'is drained', asks: 'It finishes its requests and takes no new ones.', removes: true},
  restart: {key: 'r', verb: 'Restart', now: 'Restarting', past: 'restarted', asks: 'It finishes its requests first, and serves none until it is ready again.', removes: true},
  cordon: {key: 'c', verb: 'Cordon', now: 'Cordoning', past: 'is cordoned', asks: 'It stops, and its checkpoint stays in host memory.', removes: true},
  readmit: {key: 'e', verb: 'Readmit', now: 'Readmitting', past: 'is back in the fleet', asks: 'It takes requests again when its checks pass.'},
  restore: {key: 'o', verb: 'Restore', now: 'Restoring', past: 'is restored', asks: 'It starts from host memory and takes requests again.'},
};
const ALLOWED: Record<string, string[]> = {
  live: ['drain', 'restart', 'cordon'],
  draining: ['readmit', 'restart'],
  ejected: ['restart', 'readmit'],
  quarantined: ['restart', 'readmit'],
  cordoned: ['restore'],
};
export const allowed = (engine: Engine): string[] => ALLOWED[engine.state] ?? [];
