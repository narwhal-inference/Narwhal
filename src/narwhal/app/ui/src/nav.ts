import type {Key} from 'ink';
import {createContext, useContext, useLayoutEffect} from 'react';
import type {
  AppDefaults,
  Area,
  AskDone,
  DemoStatus,
  DeployProgress,
  DeployResult,
  JobItem,
  JournalResult,
  Link,
  SettingsState,
  State,
  ToolResult,
  TunnelItem,
  View,
} from './protocol.js';

export type Place =
  | {page: 'home'}
  | {page: 'fleet'; fleet: string; name: string; engine?: string; tab?: number; action?: string; command?: string}
  | {page: 'area'; area: string; command?: string}
  | {page: 'find'}
  | {page: 'add'; command?: string}
  | {page: 'tools'; fleet?: string; section?: string; command?: string}
  | {page: 'deploy'; target?: 'local' | 'ssh' | 'kubernetes'; section?: 'setup' | 'stages' | 'ops' | 'endpoint'; command?: string}
  | {
      page: 'ask';
      fleet?: string;
      mode?: 'chat' | 'demo';
      maxTokens?: number;
      demoSeconds?: number;
      demoConcurrency?: number;
      autoStartDemo?: boolean;
      endpointFleets?: string[];
      command?: string;
    }
  | {page: 'requests'; fleet?: string; filter?: 'recent' | 'slow' | 'failed' | 'retried' | 'summary'; command?: string}
  | {page: 'measure'; form?: string; preset?: Record<string, string>; command?: string}
  | {page: 'diagnose'; form?: string; preset?: Record<string, string>; command?: string}
  | {page: 'settings'}
  | {page: 'help'};

export type DensityMode = 'auto' | 'compact' | 'comfortable';

export const isCompact = (mode: DensityMode, columns: number, rows: number): boolean =>
  mode === 'compact' || (mode === 'auto' && (rows <= 26 || columns < 96));

export type ActOptions = {entry?: string; allow_outage?: boolean};

export type ChatTurn = {
  id: string;
  prompt: string;
  reasoning: string;
  reply: string;
  streaming: boolean;
  cancelled: boolean;
  error: string;
  done: AskDone | null;
};

export type PageProps<P extends Place['page']> = {
  place: Extract<Place, {page: P}>;
  state: State;
  areas: Area[];
  version: string;
  status: string;
  density: DensityMode;
  toggleDensity: () => void;
  defaults: AppDefaults;
  settings: SettingsState;
  saveSettings: (params: Record<string, unknown>) => void;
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
  deployResult: DeployResult | null;
  deployProgress: DeployProgress | null;
  chatTurns: ChatTurn[];
  sendAsk: (fleet: string, prompt: string, maxTokens: number) => void;
  cancelAsk: () => void;
  clearChat: () => void;
  demoStatus: DemoStatus | null;
  journalResult: JournalResult | null;
  jobs: JobItem[];
  startJob: (form: string, params: Record<string, unknown>, fleet?: string) => void;
  cancelJob: (id: string) => void;
  link: Link;
  say: (text: string) => void;
  memory: Record<string, unknown>;
};

export function resolveCommandPlace(raw: Record<string, unknown> | undefined, state: State, commandName = ''): Place {
  const page = String(raw?.['page'] ?? '');
  const chosenFleet = state.fleets[0];
  if (page === 'fleet') {
    if (!chosenFleet) return {page: 'home'};
    return {
      page: 'fleet',
      fleet: chosenFleet.location,
      name: chosenFleet.name,
      ...(typeof raw?.['tab'] === 'number' ? {tab: raw['tab']} : {}),
      ...(typeof raw?.['action'] === 'string' ? {action: raw['action']} : {}),
      ...(commandName ? {command: commandName} : {}),
    };
  }
  if (page === 'deploy') {
    const sec = raw?.['section'];
    const section = sec === 'stages' || sec === 'ops' || sec === 'endpoint' ? sec : 'setup';
    const tgt = raw?.['target'];
    const target = tgt === 'local' || tgt === 'ssh' || tgt === 'kubernetes' ? tgt : undefined;
    return {page: 'deploy', section, ...(target ? {target} : {}), ...(commandName ? {command: commandName} : {})};
  }
  if (page === 'ask') {
    const mode = raw?.['mode'] === 'demo' ? 'demo' : 'chat';
    return {
      page: 'ask',
      mode,
      ...(chosenFleet ? {fleet: chosenFleet.location} : {}),
      ...(commandName ? {command: commandName} : {}),
    };
  }
  if (page === 'requests') {
    const flt = raw?.['filter'];
    const filter =
      flt === 'slow' || flt === 'failed' || flt === 'retried' || flt === 'summary' ? flt : 'recent';
    return {
      page: 'requests',
      filter,
      ...(chosenFleet ? {fleet: chosenFleet.location} : {}),
      ...(commandName ? {command: commandName} : {}),
    };
  }
  if (page === 'measure') {
    return {
      page: 'measure',
      form: typeof raw?.['form'] === 'string' ? raw['form'] : 'what-if',
      ...(commandName ? {command: commandName} : {}),
    };
  }
  if (page === 'diagnose') {
    return {
      page: 'diagnose',
      form: typeof raw?.['form'] === 'string' ? raw['form'] : 'doctor',
      ...(commandName ? {command: commandName} : {}),
    };
  }
  if (page === 'tools') {
    return {
      page: 'tools',
      ...(typeof raw?.['section'] === 'string' ? {section: raw['section']} : {}),
      ...(chosenFleet ? {fleet: chosenFleet.location} : {}),
      ...(commandName ? {command: commandName} : {}),
    };
  }
  if (page === 'add') return {page: 'add', ...(commandName ? {command: commandName} : {})};
  if (page === 'settings') return {page: 'settings'};
  if (page === 'help') return {page: 'help'};
  return {page: 'home'};
}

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
