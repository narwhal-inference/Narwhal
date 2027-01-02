import {useWindowSize} from 'ink';
import {useEffect, useState} from 'react';
import {
  ACTIONS,
  allowedEngineActions,
  allowedRouterActions,
  confirmLines,
  FLEET_ACTIONS,
  FLEET_TARGET,
  type PendingConfirm,
} from '../actions.js';
import {attention, type Body, condition, figures, pillsOf, span, stack, TABS, tabs, totals} from '../bands.js';
import {renderCharts} from '../charts.js';
import {
  across,
  against,
  ascii,
  bars,
  bodyRoom,
  type Cell,
  clip,
  extent,
  Frame,
  gauge,
  glyph,
  hints,
  history,
  plain,
  type Row,
  rate,
  s,
  seconds,
  slice,
  table,
  wrap,
} from '../draw.js';
import {choice, clamp, isCompact, type PageProps, problems, step, usePress} from '../nav.js';
import type {Engine, Fleet as FleetState, RouterItem, TimelineEvent, View} from '../protocol.js';

const VIEWS = ['', 'explain', 'logs', 'journal', '', 'charts', 'events', '', 'details'] as const;
const ASK_TAB = 4;
const CHARTS_TAB = 5;
const EVENTS_TAB = 6;
const TOOLS_TAB = 7;
const DETAILS_TAB = 8;
const CYCLE_TABS = [0, 1, 2, 3, 5, 6] as const;
const REFRESH_MS = 2000;
const NAME = 32;
const USUAL_SLOTS = 8;

const SORT_MODES = ['engine', 'state', 'requests', 'role'] as const;
type SortMode = (typeof SORT_MODES)[number];

const STATE_RANK: Record<string, number> = {
  ejected: 0,
  quarantined: 1,
  draining: 2,
  removed: 3,
  cordoned: 4,
  live: 5,
};
const ROLE_RANK: Record<string, number> = {
  prefill: 0,
  decode: 1,
  standby: 2,
  '-': 3,
};

const tone = (state: string) =>
  ({live: 'ok', ready: 'ok', shadowing: 'info', draining: 'warn', cordoned: 'info', removed: 'warn'})[state] ?? 'bad';
const running = (fleet: FleetState) => fleet.engines.reduce((sum, engine) => sum + engine.requests, 0);

function sortEngines(engines: Engine[], mode: SortMode): Engine[] {
  if (mode === 'engine') return engines;
  return engines
    .map((item, idx) => ({item, idx}))
    .sort((a, b) => {
      if (mode === 'state') {
        const diff = (STATE_RANK[a.item.state] ?? 9) - (STATE_RANK[b.item.state] ?? 9);
        return diff !== 0 ? diff : a.idx - b.idx;
      }
      if (mode === 'requests') {
        const diff = b.item.requests - a.item.requests;
        return diff !== 0 ? diff : a.idx - b.idx;
      }
      const diff = (ROLE_RANK[a.item.role] ?? 9) - (ROLE_RANK[b.item.role] ?? 9);
      return diff !== 0 ? diff : a.idx - b.idx;
    })
    .map(entry => entry.item);
}

type TableTarget =
  | {kind: 'engine'; id: string; engine: Engine}
  | {kind: 'router'; id: string; router: RouterItem};

function buildTargets(fleet: FleetState | undefined, sortedEngines: Engine[]): TableTarget[] {
  const engineTargets: TableTarget[] = sortedEngines.map(engine => ({kind: 'engine', id: engine.id, engine}));
  if (!fleet || !fleet.reachable || sortedEngines.length === 0) return engineTargets;
  const routers: RouterItem[] =
    fleet.routers && fleet.routers.length > 0
      ? fleet.routers
      : [
          {
            id: 'router',
            role: fleet.lease?.role ?? 'primary',
            address: fleet.address,
            state: 'ready',
            epoch: fleet.lease?.epoch ?? null,
          },
        ];
  return [...engineTargets, ...routers.map((router): TableTarget => ({kind: 'router', id: router.id, router}))];
}

function engineRow(engine: Engine, on: boolean, most: number): Cell[] {
  const idle = engine.state === 'cordoned' || engine.state === 'removed';
  return [
    [s(on ? glyph.cursor() : '  ', 'info'), s(engine.id, on ? 'strong' : '')],
    [s(engine.role, idle ? 'info' : engine.role === 'prefill' || engine.role === 'decode' ? engine.role : 'muted')],
    idle ? [s('-', 'muted')] : gauge(engine.requests, most, engine.role),
    [s(engine.state, tone(engine.state))],
    history(engine.roles, engine.states),
  ];
}

function routerRow(router: RouterItem, on: boolean): Cell[] {
  const epochNote = router.epoch !== null ? `lease epoch ${router.epoch}` : router.address;
  return [
    [s(on ? glyph.cursor() : '  ', 'info'), s(router.id, on ? 'strong' : 'info')],
    [s(router.role, 'info')],
    [s('-', 'muted')],
    [s(router.state, tone(router.state))],
    size => [s(clip(epochNote, Math.max(0, size)), 'muted')],
  ];
}

function targetBody(
  fleet: FleetState,
  targets: TableTarget[],
  at: number,
  width: number,
  compact: boolean,
  sortMode: SortMode,
  scroll?: {from?: number},
): Body {
  const most = Math.max(fleet.slots ?? USUAL_SLOTS, ...fleet.engines.map(engine => engine.requests));
  const firstHeader = sortMode === 'engine' ? 'engine' : `engine (${sortMode})`;
  return {
    columns: [
      {name: firstHeader},
      {name: 'role'},
      {name: 'requests'},
      {name: 'state'},
      {flex: true, name: size => (size > 15 ? `role, ${span(size, fleet.step_s)}` : 'role')},
    ],
    count: targets.length,
    at,
    row: index => {
      const item = targets[index]!;
      return item.kind === 'engine' ? engineRow(item.engine, index === at, most) : routerRow(item.router, index === at);
    },
    noun: 'targets',
    figures: figures(fleet, '', width, compact),
    totals: totals(fleet, width, compact),
    scroll,
  };
}

function fleetRow(fleet: FleetState, on: boolean, wide: boolean): Cell[] {
  const up = fleet.reachable ? fleet.figures : null;
  const none: Row = [s('-', 'muted')];
  const ttft = up?.ttft_s.p95 ?? null;
  const slo = fleet.slo?.ttft_s ?? null;
  const breach = plain() && ttft !== null && slo !== null && slo > 0 && ttft > slo;
  const busy = running(fleet);
  const load = (fleet.slots ?? USUAL_SLOTS) * Math.max(1, fleet.engines.length);
  return [
    [s(on ? glyph.cursor() : '  ', 'info'), s(clip(fleet.name, NAME), on ? 'strong' : fleet.reachable ? '' : 'muted')],
    up ? pillsOf([fleet], true) : none,
    ...(wide ? [up ? gauge(busy, load, 'info') : none] : []),
    condition(fleet),
    up ? [s(rate(up.requests_per_second.value))] : none,
    up ? [s(`${seconds(ttft)}${breach ? '!' : ''}`, against(ttft, slo))] : none,
    size => bars(fleet.figures?.output_tokens_per_second.series ?? [], fleet.reachable ? 'decode' : 'muted')(size)[0]!,
  ];
}

function about(fleet: FleetState): Row {
  const lease = fleet.lease?.role
    ? [s(`   ${fleet.lease.role} router`), s(fleet.lease.epoch === null ? '' : `   lease epoch ${fleet.lease.epoch}`)]
    : [];
  if (fleet.trouble === 'stopped') return [s(`   ${fleet.error}`, 'muted')];
  if (!fleet.reachable && !fleet.waiting) {
    return [s(fleet.silent_s === null ? '   ' : `   for ${Math.round(fleet.silent_s)} s   `, 'bad'), s(fleet.error, 'muted')];
  }
  return [...lease, s(fleet.controller ? `   controller ${fleet.controller}` : '', 'muted')];
}

function looked(view: View | null, fleet: FleetState | undefined, engine: string, name: string): Row[] {
  if (!fleet || !view || view.fleet !== fleet.location || view.engine !== engine || view.name !== name) {
    return [[s('Loading', 'muted')]];
  }
  return view.rows.map(row => row.map(([text, token]) => s(text, token)));
}

function formatAge(ageS: number): string {
  if (ageS < 60) return `${Math.max(0, Math.round(ageS))}s ago`;
  const mins = Math.floor(ageS / 60);
  const secs = Math.round(ageS % 60);
  return secs > 0 ? `${mins}m ${secs}s ago` : `${mins}m ago`;
}

const EVENT_LABELS: Record<string, [label: string, token: string]> = {
  role_switch: ['role switch', 'info'],
  ejection: ['ejection', 'bad'],
  drain: ['drain', 'warn'],
  takeover: ['takeover', 'warn'],
};

function collectEvents(fleets: FleetState[]): TimelineEvent[] {
  const gathered: TimelineEvent[] = [];
  for (const fleet of fleets) {
    if (fleet.events !== undefined) {
      gathered.push(...fleet.events);
    } else {
      for (const flip of fleet.recent ?? []) {
        gathered.push({
          fleet: fleet.name,
          kind: 'role_switch',
          engine: flip.engine,
          detail: `switched to ${flip.to}`,
          age_s: flip.age_s ?? 0,
        });
      }
      for (const eng of fleet.engines) {
        if (eng.state === 'ejected' || eng.state === 'quarantined') {
          gathered.push({fleet: fleet.name, kind: 'ejection', engine: eng.id, detail: eng.state, age_s: 0});
        } else if (eng.state === 'draining' || eng.state === 'cordoned') {
          gathered.push({fleet: fleet.name, kind: 'drain', engine: eng.id, detail: eng.state, age_s: 0});
        }
      }
    }
  }
  return gathered.sort((a, b) => a.age_s - b.age_s);
}

function renderEvents(fleets: FleetState[], width: number, compact: boolean): Row[] {
  const events = collectEvents(fleets);
  if (events.length === 0) {
    return [[s('No role switches, ejections, drains, or takeovers recorded in the rolling window.', 'muted')]];
  }
  return table(
    [
      {name: 'fleet'},
      {name: 'event'},
      {name: 'engine'},
      {name: 'age', right: true},
      {flex: true, name: 'detail'},
    ],
    events.map((ev): Cell[] => {
      const [label, tok] = EVENT_LABELS[ev.kind] ?? [ev.kind, ''];
      return [
        [s(clip(ev.fleet, 20), 'strong')],
        [s(label, tok)],
        [s(ev.engine, '')],
        [s(formatAge(ev.age_s), 'muted')],
        size => [s(clip(ev.detail, Math.max(0, size)), '')],
      ];
    }),
    width,
    compact,
  );
}

type Scroll = {tab: number; up: number};

function useTabs(
  {
    memory,
    view,
    look,
    go,
    say,
  }: Pick<PageProps<'home'>, 'memory' | 'view' | 'look' | 'go' | 'say'>,
  fleet: FleetState | undefined,
   allFleets: FleetState[],
  engine: string,
  width: number,
  room: number,
  compact: boolean,
) {
  const held = (memory['tab'] ??= {tab: 0, up: 0}) as Scroll;
  const name = VIEWS[held.tab] ?? '';
  const remoteView = name === 'explain' || name === 'logs' || name === 'journal' || name === 'details';
  const location = fleet?.location ?? '';
  useEffect(() => {
    if (!remoteView || !location) return;
    look(location, engine, name);
    const timer = setInterval(() => look(location, engine, name), REFRESH_MS);
    return () => clearInterval(timer);
  }, [remoteView, name, location, engine, look]);

  let rows: Row[] = [];
  if (name === 'charts') {
    rows = renderCharts(fleet, width, room, compact, ascii());
  } else if (name === 'events') {
    rows = renderEvents(allFleets, width, compact);
  } else if (remoteView) {
    rows = looked(view, fleet, engine, name);
  }

  const topDown = name === 'explain' || name === 'details' || name === 'charts' || name === 'events';
  const fixed = (name === 'journal' || (name === 'events' && !compact)) && rows.length > 1 ? 1 : 0;
  const count = rows.length - fixed;
  const size = name === 'charts' ? Math.max(1, room) : Math.max(1, room - fixed - (count > room - fixed ? 1 : 0));
  const last = Math.max(0, count - size);
  held.up = Math.min(held.up, last);
  const from = topDown ? held.up : last - held.up;
  const body =
    name === 'charts'
      ? rows.slice(0, room)
      : [
          ...rows.slice(0, fixed),
          ...rows.slice(fixed + from, fixed + from + size),
          ...(count > size ? [extent(from, size, count, 'lines')] : []),
        ];

  const open = (tab: number) => {
    if (tab === ASK_TAB) {
      if (fleet?.reachable) go({page: 'ask', ...(location ? {fleet: location} : {})});
      else say('The fleet does not answer');
    } else if (tab === TOOLS_TAB) {
      go({page: 'tools', ...(location ? {fleet: location} : {})});
    } else {
      Object.assign(held, {tab, up: 0});
    }
  };
  const cycle = (reverse: boolean) => {
    const idx = CYCLE_TABS.indexOf(held.tab as (typeof CYCLE_TABS)[number]);
    const current = idx < 0 ? 0 : idx;
    const nextIdx = (current + (reverse ? CYCLE_TABS.length - 1 : 1)) % CYCLE_TABS.length;
    open(CYCLE_TABS[nextIdx]!);
  };
  const scroll = (by: number) => {
    if (name === 'charts') return;
    held.up = clamp(held.up + (topDown ? by : -by), last + 1);
  };
  return {at: held.tab === DETAILS_TAB ? 0 : held.tab, name, body, open, cycle, scroll, size};
}

const tabKey = (input: string) => (/^[1-8]$/.test(input) ? Number(input) - 1 : -1);
const lookingKeys = (): [string, string][] => [
  ['1-8', 'views'],
  [glyph.up(), 'scroll'],
  ['[ ]', 'previous, next'],
  ['v', 'density'],
  ['esc', 'back'],
  ['/', 'find'],
  ['q', 'quit'],
];

export function Home(props: PageProps<'home'>) {
  const {state, status, density, toggleDensity, go, memory} = props;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const {fleets} = state;
  const wrong = problems(state);
  const chosen = choice(memory, 'home:fleets', fleets.map(one => one.location));
  const scrollSlot = (memory['home:scroll'] ??= {}) as {from?: number};
  const fleet = fleets[chosen.at]!;
  const up = fleets.filter(one => one.reachable);
  const models = [...new Set(up.map(one => one.model).filter(Boolean))];
  const window = fleet.window_s ? `  win ${Math.round(fleet.window_s)}s` : '';
  const reached: Row = [
    s(`${up.length} of ${fleets.length} ${fleets.length === 1 ? 'fleet' : 'fleets'} reachable`, 'info'),
    s('  '),
    ...pillsOf(up),
  ];
  const top = (at: number) => [
    [
      s('Narwhal  ', 'brand'),
      s(width >= 110 && models.length === 1 ? `${models[0]}  ` : '', 'strong'),
      ...reached,
      s(width >= 110 ? window : '', 'muted'),
      ...attention(wrong),
    ],
    tabs(at, width),
  ];
  const room = bodyRoom(rows, top(0).length, compact);
  const shown = useTabs(props, fleet, fleets, '', width, room, compact);
  usePress((input, key) => {
    const by = step(input, key);
    const next = input === ']' ? 1 : input === '[' ? -1 : 0;
    if (shown.name && shown.name !== 'charts' && by !== 0) shown.scroll(by);
    else if (by !== 0 || next !== 0) chosen.move(by || next);
    else if (tabKey(input) >= 0) shown.open(tabKey(input));
    else if (input === 'c') shown.open(CHARTS_TAB);
    else if (input === 'e') shown.open(EVENTS_TAB);
    else if (input === 't') shown.open(TOOLS_TAB);
    else if (input === 'J') go({page: 'requests', ...(fleet?.location ? {fleet: fleet.location} : {})});
    else if (input === ',') go({page: 'settings'});
    else if (input === 'v') toggleDensity();
    else if (key.tab) shown.cycle(Boolean(key.shift));
    else if (key.escape) shown.open(0);
    else if (key.return) go({page: 'fleet', fleet: fleet.location, name: fleet.name});
    else if (input === 'a') go({page: 'add'});
    else if (input === 'n' && wrong.length > 0) {
      const ids = [...new Set(wrong.map(one => one.fleet))];
      const target = ids[(ids.indexOf(fleet.location) + 1) % ids.length]!;
      chosen.move(fleets.findIndex(one => one.location === target) - chosen.at);
    }
  });
  const wide = width >= 100 && !compact;
  const even = fleets.every(one => Math.abs(one.step_s - fleet.step_s) < 0.15);
  const columnsOf = [
    {name: 'fleet'},
    {name: 'roles'},
    ...(wide ? [{name: 'requests'}] : []),
    {name: 'state'},
    {name: 'req/s', right: true},
    {name: 'TTFT p95', right: true},
    {
      flex: true,
      name: (size: number) =>
        size > 28 && even ? `output tokens/s, ${span(size, fleet.step_s)}` : size > 14 ? 'output tokens/s' : 'tok/s',
    },
  ];
  const previewTargets = buildTargets(fleet, fleet.engines).filter(t => t.kind === 'engine');
  const previewBody = targetBody(fleet, previewTargets, -1, width, compact, 'engine');
  const preview =
    !compact && fleet.engines.length > 0
      ? stack(
          {
            ...previewBody,
            columns: [{name: `engine of ${clip(fleet.name, NAME)}`}, ...previewBody.columns.slice(1)],
            figures: () => [],
            totals: [],
          },
          width,
          fleet.engines.length + 2,
          false,
        )
      : [];
  const body = shown.name
    ? shown.body
    : stack(
        {
          columns: columnsOf,
          count: fleets.length,
          at: chosen.at,
          row: index => fleetRow(fleets[index]!, index === chosen.at, wide),
          noun: 'fleets',
          extra: compact ? undefined : {rows: preview, most: Math.max(...fleets.map(one => one.engines.length)) + 2},
          figures: figures(fleet, clip(fleet.name, NAME), width, compact),
          totals: totals(fleet, width, compact),
          scroll: scrollSlot,
        },
        width,
        room,
        compact,
      );
  const selected: Row = [
    s(glyph.cursor(), 'info'),
    s(fleet.name, 'strong'),
    s(`  ${fleet.target}  `, 'muted'),
    ...condition(fleet),
    ...about(fleet),
  ];
  const keys: [string, string][] = shown.name
    ? lookingKeys()
    : [
        ['1-8/tab', 'views'],
        [glyph.up(), 'select fleet'],
        ['enter', 'open'],
        ...(wrong.length > 0 ? [['n', 'next problem'] as [string, string]] : []),
        ['v', compact ? 'comfortable' : 'compact'],
        ...(width >= 90 ? [['a', 'add a fleet'] as [string, string]] : []),
        ['/', 'find'],
        ['q', 'quit'],
      ];
  return (
    <Frame
      path={['narwhal']}
      top={top(shown.at)}
      body={body}
      foot={[selected, status ? [s(status, 'info')] : state.error ? [s(state.error, 'bad')] : hints(keys, width)]}
      compact={compact}
    />
  );
}

export function Fleet(props: PageProps<'fleet'>) {
  const {place, state, status, refused, density, toggleDensity, back, act, say, memory} = props;
  const [asked, setAsked] = useState<PendingConfirm | null>(null);
  const [joinTyped, setJoinTyped] = useState<string | null>(null);
  memory['asking'] = asked !== null || joinTyped !== null;

  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const fleet = state.fleets.find(one => one.location === place.fleet);
  const rawEngines = fleet?.engines ?? [];

  const sortSlot = `fleet-sort:${place.fleet}`;
  const sortMode = ((memory[sortSlot] as SortMode | undefined) ?? 'engine');
  const sortedEngines = sortEngines(rawEngines, sortMode);
  const targets = buildTargets(fleet, sortedEngines);
  const chosen = choice(memory, `fleet:${place.fleet}`, targets.map(t => t.id));
  const scrollSlot = (memory[`fleet-scroll:${place.fleet}`] ??= {}) as {from?: number};
  const selected = targets[chosen.at];

  const itemActions =
    !fleet?.reachable || !selected
      ? []
      : selected.kind === 'engine'
        ? allowedEngineActions(selected.engine)
        : allowedRouterActions(selected.router);

  const routerSummary: Row = fleet
    ? [
        s(fleet.address, 'info'),
        s(` (${fleet.target})  `, 'muted'),
        ...(fleet.reachable ? pillsOf([fleet]) : condition(fleet)),
      ]
    : [s(place.fleet, 'muted')];
  const top = (at: number) => [
    [
      s('Narwhal  ', 'brand'),
      s(`${clip(place.name, NAME)}  `, 'strong'),
      s(width >= 110 && fleet?.model ? `${fleet.model}  ` : ''),
      ...routerSummary,
      s(width >= 110 && fleet?.window_s ? `  win ${Math.round(fleet.window_s)}s` : '', 'muted'),
    ],
    tabs(at, width),
  ];

  const footLines = 2;
  const room = bodyRoom(rows, top(0).length, compact, footLines);
  const shown = useTabs(props, fleet, fleet ? [fleet] : [], selected?.id ?? '', width, room, compact);

  useEffect(() => {
    if (typeof place.tab === 'number') {
      shown.open(place.tab);
    }
    if (place.action) {
      const spec = ACTIONS[place.action];
      if (spec) {
        const hintKey = spec.key || spec.fleetKey || place.action;
        say(`Select a target and press ${hintKey} to ${place.action}`);
      }
    }
  }, [place.tab, place.action]);

  const promptAction = (action: string, target: string, extra?: {entry?: string; allowOutage?: boolean}) => {
    if (!fleet?.reachable) {
      say('The fleet does not answer');
      return;
    }
    if (!fleet.reach) {
      say(`To change this fleet, open narwhal on ${fleet.target}`);
      return;
    }
    setAsked({
      action,
      target,
      ...(extra?.entry ? {entry: extra.entry} : {}),
      ...(extra?.allowOutage ? {allowOutage: true} : {}),
      choice: 'cancel',
    });
  };

  usePress((input, key) => {
    if (joinTyped !== null) {
      if (key.escape) {
        setJoinTyped(null);
      } else if (key.return) {
        const trimmed = joinTyped.trim();
        setJoinTyped(null);
        if (trimmed) {
          const isPath = /[\\/]|\.(json|ya?ml)$/i.test(trimmed);
          promptAction('join', isPath ? trimmed : trimmed, isPath ? {entry: trimmed} : undefined);
        }
      } else if (key.backspace || key.delete) {
        setJoinTyped([...joinTyped].slice(0, -1).join(''));
      } else if (input && !key.ctrl && !key.meta) {
        setJoinTyped(joinTyped + input.replace(/\p{Cc}/gu, ''));
      }
      return;
    }

    if (asked) {
      if (key.escape || input === 'n') {
        setAsked(null);
      } else if (key.leftArrow || key.rightArrow || key.tab || input === 'h' || input === 'l') {
        setAsked({...asked, choice: asked.choice === 'cancel' ? 'confirm' : 'cancel'});
      } else if (input === 'y') {
        act(asked.action, place.fleet, asked.entry ? '' : asked.target, {
          entry: asked.entry,
          allow_outage: asked.allowOutage,
        });
        setAsked(null);
      } else if (key.return) {
        if (asked.choice === 'confirm') {
          act(asked.action, place.fleet, asked.entry ? '' : asked.target, {
            entry: asked.entry,
            allow_outage: asked.allowOutage,
          });
        }
        setAsked(null);
      }
      return;
    }

    const list = slice(targets.length, chosen.at, room, scrollSlot.from);
    const by = step(input, key, list.size);
    const next = input === ']' ? 1 : input === '[' ? -1 : 0;
    if (shown.name && shown.name !== 'charts' && by !== 0) shown.scroll(by);
    else if (by !== 0 || next !== 0) chosen.move(by || next);
    else if (tabKey(input) >= 0) shown.open(tabKey(input));
    else if (input === 't') shown.open(TOOLS_TAB);
    else if (input === 'J') props.go({page: 'requests', ...(fleet?.location ? {fleet: fleet.location} : {})});
    else if (input === 'v') toggleDensity();
    else if (key.tab) shown.cycle(Boolean(key.shift));
    else if (key.escape && shown.name) shown.open(0);
    else if (key.escape || key.leftArrow) back();
    else if ((key.return || input === 'i') && selected && !shown.name) shown.open(DETAILS_TAB);
    else if (input === 'l' && selected && !shown.name) shown.open(2);
    else if (input === 's' && !shown.name) {
      const nextSort = SORT_MODES[(SORT_MODES.indexOf(sortMode) + 1) % SORT_MODES.length]!;
      memory[sortSlot] = nextSort;
      say(`Sorted by ${nextSort}`);
    } else if (input === 'n') {
      const nonLive = targets
        .map((item, index) => ({item, index}))
        .filter(({item}) => item.kind === 'engine' && item.engine.state !== 'live');
      const target = nonLive.find(({index}) => index > chosen.at) ?? nonLive[0];
      if (target) chosen.move(target.index - chosen.at);
      else say('Every engine is live');
    } else if ((input === 'g' || input === '+') && !shown.name) {
      if (!fleet?.reachable) say('The fleet does not answer');
      else if (!fleet.reach) say(`To change this fleet, open narwhal on ${fleet.target}`);
      else if (selected?.kind === 'engine' && selected.engine.state === 'removed') {
        promptAction('join', selected.id);
      } else {
        setJoinTyped('');
      }
    } else if (
      !shown.name &&
      selected &&
      itemActions.some(one => ACTIONS[one]!.key === input)
    ) {
      const action = itemActions.find(one => ACTIONS[one]!.key === input)!;
      const singleRouter = selected.kind === 'router' && (fleet?.routers?.length ?? 1) <= 1;
      promptAction(action, selected.id, singleRouter ? {allowOutage: true} : undefined);
    } else if (
      !shown.name &&
      FLEET_ACTIONS.some(one => ACTIONS[one]!.fleetKey === input)
    ) {
      const fleetAction = FLEET_ACTIONS.find(one => ACTIONS[one]!.fleetKey === input)!;
      promptAction(fleetAction, FLEET_TARGET);
    }
  });

  if (!fleet) {
    return (
      <Frame
        path={['narwhal', place.name]}
        top={top(0)}
        body={[[s('This fleet stopped.', 'muted')]]}
        foot={[[s(place.fleet, 'muted')], hints([['esc', 'back'], ['q', 'quit']])]}
        compact={compact}
      />
    );
  }

  const body = shown.name
    ? shown.body
    : rawEngines.length > 0
      ? stack(targetBody(fleet, targets, chosen.at, width, compact, sortMode, scrollSlot), width, room, compact)
      : [fleet.waiting ? [s('Connecting to the router', 'muted')] : [s(`${fleet.trouble}: ${fleet.error}`, 'bad')]];

  const facts: Row =
    selected?.kind === 'engine'
      ? [
          s(glyph.cursor(), 'info'),
          s(selected.engine.id, 'strong'),
          s(`  ${selected.engine.role}  `, selected.engine.role),
          s(selected.engine.state, tone(selected.engine.state)),
          s(`   ${selected.engine.requests} running${fleet.slots ? ` of ${fleet.slots} slots` : ''}`),
          ...(fleet.reachable ? about(fleet) : [s('   ', ''), ...condition(fleet), ...about(fleet)]),
        ]
      : selected?.kind === 'router'
        ? [
            s(glyph.cursor(), 'info'),
            s(selected.router.id, 'strong'),
            s(`  ${selected.router.role}  `, 'info'),
            s(selected.router.state, tone(selected.router.state)),
            s(`   ${selected.router.address}`, 'muted'),
            ...about(fleet),
          ]
        : [s(fleet.command, 'muted')];

  const keys: [string, string][] = shown.name
    ? lookingKeys()
    : [
        ['1-8', 'views'],
        ['enter', 'details'],
        ['l', 'logs'],
        ['s', 'sort'],
        ['n', 'next non-live'],
        ...itemActions.map((one): [string, string] => [ACTIONS[one]!.key, one]),
        ['g', 'join'],
        ['W/R/O/A', 'wave/reset/restore/autoscale'],
        ['v', compact ? 'comfortable' : 'compact'],
        ['esc', 'back'],
        ['q', 'quit'],
      ];

  let footRows: Row[];
  if (asked) {
    const confirm = confirmLines(fleet, asked);
    footRows = [confirm.headline, confirm.detail];
  } else if (joinTyped !== null) {
    footRows = [
      [s('Join engine ID or entry file: ', 'warn'), s(joinTyped, 'strong'), s(glyph.caret(), '')],
      hints([['enter', 'continue'], ['esc', 'cancel']], width),
    ];
  } else if (refused) {
    footRows = [facts, ...wrap(refused, 'bad', width, 2)];
  } else {
    footRows = [facts, status ? [s(status, 'info')] : hints(keys, width)];
  }

  return (
    <Frame
      path={['narwhal', fleet.name]}
      top={top(shown.at)}
      body={body}
      foot={footRows}
      compact={compact}
    />
  );
}

export {TABS};
