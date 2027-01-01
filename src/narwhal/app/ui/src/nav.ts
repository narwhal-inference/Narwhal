import type {Key} from 'ink';
import type {Area, State} from './protocol.js';

export type Place =
  | {page: 'home'}
  | {page: 'fleet'; fleet: string; engine?: string}
  | {page: 'area'; area: string; command?: string}
  | {page: 'find'};

export type PageProps<P extends Place['page']> = {
  place: Extract<Place, {page: P}>;
  state: State;
  areas: Area[];
  status: string;
  go: (place: Place, replace?: boolean) => void;
  back: () => void;
  run: (name: string) => void;
  say: (text: string) => void;
  memory: Record<string, unknown>;
};

export const clamp = (value: number, count: number) => Math.max(0, Math.min(Math.max(0, count - 1), value));

export function step(input: string, key: Key, page = 10): number {
  if (key.upArrow || input === 'k') return -1;
  if (key.downArrow || input === 'j') return 1;
  if (key.pageUp) return -page;
  if (key.pageDown) return page;
  if (key.home) return -1_000_000;
  if (key.end) return 1_000_000;
  return 0;
}

export type Problem = {fleet: string; engine?: string; why: string; token: string};

export function problems(state: State): Problem[] {
  return state.fleets.flatMap((fleet): Problem[] => {
    if (!fleet.reachable) {
      if (fleet.waiting) return [];
      const silent = fleet.silent_s === null ? '' : ` for ${Math.round(fleet.silent_s)} s`;
      return [{fleet: fleet.name, why: `router unreachable${silent}`, token: 'bad'}];
    }
    return fleet.engines
      .filter(engine => engine.state !== 'live' && engine.state !== 'cordoned')
      .map(engine => ({fleet: fleet.name, engine: engine.id, why: engine.state, token: engine.state === 'draining' ? 'warn' : 'bad'}));
  });
}
