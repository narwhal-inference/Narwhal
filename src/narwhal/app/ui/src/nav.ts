import type {Key} from 'ink';
import {createContext, useContext, useLayoutEffect} from 'react';
import type {Area, State, ToolResult, TunnelItem, View} from './protocol.js';

export type Place =
  | {page: 'home'}
  | {page: 'fleet'; fleet: string; name: string; engine?: string}
  | {page: 'area'; area: string; command?: string}
  | {page: 'find'}
  | {page: 'add'}
  | {page: 'tools'; fleet?: string};

export type DensityMode = 'auto' | 'compact' | 'comfortable';

export const isCompact = (mode: DensityMode, columns: number, rows: number): boolean =>
  mode === 'compact' || (mode === 'auto' && (rows <= 26 || columns < 96));

export type ActOptions = {entry?: string; allow_outage?: boolean};

export type PageProps<P extends Place['page']> = {
  place: Extract<Place, {page: P}>;
  state: State;
  areas: Area[];
  version: string;
  status: string;
  density: DensityMode;
  toggleDensity: () => void;
  go: (place: Place, replace?: boolean) => void;
  back: () => void;
  run: (name: string, fleet?: string) => void;
  view: View | null;
  look: (fleet: string, engine: string, name: string) => void;
  save: (name: string, location: string) => void;
  refused: string;
  act: (action: string, fleet: string, engine: string, options?: ActOptions) => void;
  tool: (name: string, params: Record<string, unknown>, fleet?: string) => void;
  shell: (params: Record<string, unknown>, fleet?: string) => void;
  toolResult: ToolResult | null;
  tunnels: TunnelItem[];
  say: (text: string) => void;
  memory: Record<string, unknown>;
};

export type Press = (input: string, key: Key) => void;
export const Pressed = createContext<{current: Press}>({current: () => {}});

export function usePress(press: Press) {
  const page = useContext(Pressed);
  useLayoutEffect(() => {
    page.current = press;
  });
}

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

export type Choice = {at: number; id: string; move: (by: number) => void; select: (id: string) => void};

export function choice(memory: Record<string, unknown>, slot: string, ids: string[], first = ''): Choice {
  const held = (memory[slot] ??= {id: first, at: 0}) as {id: string; at: number};
  const found = ids.indexOf(held.id);
  const at = found < 0 ? clamp(held.at, ids.length) : found;
  const keep = (index: number) => {
    if (ids.length > 0) Object.assign(held, {id: ids[index], at: index});
  };
  keep(at);
  return {
    at,
    id: ids[at] ?? '',
    move: by => keep(clamp(at + by, ids.length)),
    select: target => {
      const idx = ids.indexOf(target);
      if (idx >= 0) keep(idx);
    },
  };
}

export type Problem = {fleet: string; name: string; engine?: string; why: string; token: string};

export function problems(state: State): Problem[] {
  return state.fleets.flatMap((fleet): Problem[] => {
    const at = {fleet: fleet.location, name: fleet.name};
    if (!fleet.reachable) {
      if (fleet.waiting || fleet.trouble === 'stopped') return [];
      const silent = fleet.silent_s === null ? '' : ` for ${Math.round(fleet.silent_s)} s`;
      return [{...at, why: `${fleet.trouble}${silent}`, token: 'bad'}];
    }
    return fleet.engines
      .filter(engine => engine.state !== 'live' && engine.state !== 'cordoned')
      .map(engine => ({...at, engine: engine.id, why: engine.state, token: engine.state === 'draining' ? 'warn' : 'bad'}));
  });
}
