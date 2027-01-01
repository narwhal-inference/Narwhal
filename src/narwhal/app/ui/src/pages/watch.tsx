import {useWindowSize} from 'ink';
import {useEffect, useState} from 'react';
import {ACTIONS, allowed} from '../actions.js';
import {attention, type Body, condition, figures, pillsOf, span, stack, TABS, tabs, totals} from '../bands.js';
import {across, against, bars, type Cell, clip, extent, Frame, gauge, glyph, hints, history, inside, type Row, rate, s, seconds, slice, wrap} from '../draw.js';
import {choice, clamp, type PageProps, problems, step, usePress} from '../nav.js';
import type {Engine, Fleet as FleetState, View} from '../protocol.js';

const VIEWS = ['', 'explain', 'logs', 'journal'];
const ASK = 4;
const REFRESH_MS = 2000;
const NAME = 32;
const USUAL_SLOTS = 8;

const tone = (state: string) => ({live: 'ok', draining: 'warn', cordoned: 'info'})[state] ?? 'bad';
const running = (fleet: FleetState) => fleet.engines.reduce((sum, engine) => sum + engine.requests, 0);

function engineRow(engine: Engine, on: boolean, most: number): Cell[] {
  const idle = engine.state === 'cordoned';
  return [
    [s(on ? glyph.cursor() : '  ', 'info'), s(engine.id, on ? 'strong' : '')],
    [s(engine.role, idle ? 'info' : engine.role === 'prefill' || engine.role === 'decode' ? engine.role : 'muted')],
    idle ? [s('-', 'muted')] : gauge(engine.requests, most, engine.role),
    [s(engine.state, tone(engine.state))],
    history(engine.roles, engine.states),
  ];
}
const engineBody = (fleet: FleetState, at: number, width: number): Body => {
  const most = Math.max(fleet.slots ?? USUAL_SLOTS, ...fleet.engines.map(engine => engine.requests));
  return {
    columns: [{name: 'engine'}, {name: 'role'}, {name: 'requests'}, {name: 'state'}, {flex: true, name: size => (size > 15 ? `role, ${span(size, fleet.step_s)}` : 'role')}],
    count: fleet.engines.length,
    at,
    row: index => engineRow(fleet.engines[index]!, index === at, most),
    noun: 'engines',
    figures: figures(fleet, '', width),
    totals: totals(fleet, width),
  };
};

function fleetRow(fleet: FleetState, on: boolean, wide: boolean): Cell[] {
  const up = fleet.reachable ? fleet.figures : null;
  const none: Row = [s('-', 'muted')];
  const ttft = up?.ttft_s.p95 ?? null;
  const busy = running(fleet);
  const load = (fleet.slots ?? USUAL_SLOTS) * Math.max(1, fleet.engines.length);
  return [
    [s(on ? glyph.cursor() : '  ', 'info'), s(clip(fleet.name, NAME), on ? 'strong' : fleet.reachable ? '' : 'muted')],
    up ? pillsOf([fleet], true) : none,
    ...(wide ? [up ? gauge(busy, load, 'info') : none] : []),
    condition(fleet),
    up ? [s(rate(up.requests_per_second.value))] : none,
    up ? [s(seconds(ttft), against(ttft, fleet.slo?.ttft_s))] : none,
    size => bars(fleet.figures?.output_tokens_per_second.series ?? [], fleet.reachable ? 'decode' : 'muted')(size)[0]!,
  ];
}

function about(fleet: FleetState): Row {
  const lease = fleet.lease?.role ? [s(`   ${fleet.lease.role} router`), s(fleet.lease.epoch === null ? '' : `   lease epoch ${fleet.lease.epoch}`)] : [];
  if (fleet.trouble === 'stopped') return [s(`   ${fleet.error}`, 'muted')];
  if (!fleet.reachable && !fleet.waiting) return [s(fleet.silent_s === null ? '   ' : `   for ${Math.round(fleet.silent_s)} s   `, 'bad'), s(fleet.error, 'muted')];
  return [...lease, s(fleet.controller ? `   controller ${fleet.controller}` : '', 'muted')];
}

function looked(view: View | null, fleet: FleetState | undefined, engine: string, name: string): Row[] {
  if (!fleet || !view || view.fleet !== fleet.location || view.engine !== engine || view.name !== name) return [[s('Loading', 'muted')]];
  return view.rows.map(row => row.map(([text, token]) => s(text, token)));
}

type Scroll = {tab: number; up: number};

function useTabs({memory, view, look, run, say}: Pick<PageProps<'home'>, 'memory' | 'view' | 'look' | 'run' | 'say'>, fleet: FleetState | undefined, engine: string, room: number) {
  const held = (memory['tab'] ??= {tab: 0, up: 0}) as Scroll;
  const name = VIEWS[held.tab] ?? '';
  const location = fleet?.location ?? '';
  useEffect(() => {
    if (!name || !location) return;
    look(location, engine, name);
    const timer = setInterval(() => look(location, engine, name), REFRESH_MS);
    return () => clearInterval(timer);
  }, [name, location, engine, look]);
  const rows = name ? looked(view, fleet, engine, name) : [];
  const fixed = name === 'journal' && rows.length > 1 ? 1 : 0;
  const count = rows.length - fixed;
  const size = Math.max(1, room - fixed - 1);
  const last = Math.max(0, count - size);
  held.up = Math.min(held.up, last);
  const from = name === 'explain' ? held.up : last - held.up;
  const body = [...rows.slice(0, fixed), ...rows.slice(fixed + from, fixed + from + size), ...(count > size ? [extent(from, size, count, 'lines')] : [])];
  const open = (tab: number) => {
    if (tab === ASK) {
      if (fleet?.reachable && fleet.reach) run('ask', location);
      else if (fleet?.reachable) say(`To ask this fleet, open narwhal on ${fleet.target}`);
      else say('The fleet does not answer');
    } else Object.assign(held, {tab, up: 0});
  };
  const scroll = (by: number) => {
    held.up = clamp(held.up + (name === 'explain' ? by : -by), last + 1);
  };
  return {at: held.tab, name, body, open, scroll, size};
}

const lastOf = (engines: Engine[], id: string): string => {
  const role = engines.find(one => one.id === id && one.state === 'live')?.role;
  return role && !engines.some(one => one.id !== id && one.role === role && one.state === 'live') ? role : '';
};
const tabKey = (input: string) => (/^[1-5]$/.test(input) ? Number(input) - 1 : -1);
const LOOKING: [string, string][] = [['1-5', 'views'], [glyph.up(), 'scroll'], ['[ ]', 'previous, next'], ['esc', 'back'], ['/', 'find'], ['q', 'quit']];

export function Home(props: PageProps<'home'>) {
  const {state, status, go, memory} = props;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const {fleets} = state;
  const wrong = problems(state);
  const chosen = choice(memory, 'home:fleets', fleets.map(one => one.location));
  const fleet = fleets[chosen.at]!;
  const up = fleets.filter(one => one.reachable);
  const models = [...new Set(up.map(one => one.model).filter(Boolean))];
  const window = fleet.window_s ? `  win ${Math.round(fleet.window_s)}s` : '';
  const reached: Row = [s(`${up.length} of ${fleets.length} ${fleets.length === 1 ? 'fleet' : 'fleets'} reachable`, 'info'), s('  '), ...pillsOf(up)];
  const top = (at: number) =>
    [[s('Narwhal  ', 'brand'), s(width >= 110 && models.length === 1 ? `${models[0]}  ` : '', 'strong'), ...reached, s(width >= 110 ? window : '', 'muted'), ...attention(wrong)], tabs(at)];
  const room = inside(rows) - top(0).length - 4;
  const shown = useTabs(props, fleet, '', room);
  usePress((input, key) => {
    const by = step(input, key);
    const next = input === ']' ? 1 : input === '[' ? -1 : 0;
    if (shown.name && by !== 0) shown.scroll(by);
    else if (by !== 0 || next !== 0) chosen.move(by || next);
    else if (tabKey(input) >= 0) shown.open(tabKey(input));
    else if (key.tab) shown.open((shown.at + (key.shift ? ASK - 1 : 1)) % ASK);
    else if (key.escape) shown.open(0);
    else if (key.return) go({page: 'fleet', fleet: fleet.location, name: fleet.name});
    else if (input === 'a') go({page: 'add'});
    else if (input === 'n' && wrong.length > 0) {
      const ids = [...new Set(wrong.map(one => one.fleet))];
      const target = ids[(ids.indexOf(fleet.location) + 1) % ids.length]!;
      chosen.move(fleets.findIndex(one => one.location === target) - chosen.at);
    }
  });
  const wide = width >= 100;
  const even = fleets.every(one => Math.abs(one.step_s - fleet.step_s) < 0.15);
  const columnsOf = [{name: 'fleet'}, {name: 'roles'}, ...(wide ? [{name: 'requests'}] : []), {name: 'state'}, {name: 'req/s', right: true}, {name: 'TTFT p95', right: true}, {flex: true, name: (size: number) => (size > 28 && even ? `output tokens/s, ${span(size, fleet.step_s)}` : size > 14 ? 'output tokens/s' : 'tok/s')}];
  const engines = engineBody(fleet, -1, width);
  const preview = fleet.engines.length > 0 ? stack({...engines, columns: [{name: `engine of ${clip(fleet.name, NAME)}`}, ...engines.columns.slice(1)], figures: () => [], totals: []}, width, fleet.engines.length + 2) : [];
  const body = shown.name
    ? shown.body
    : stack({columns: columnsOf, count: fleets.length, at: chosen.at, row: index => fleetRow(fleets[index]!, index === chosen.at, wide), noun: 'fleets', extra: {rows: preview, most: Math.max(...fleets.map(one => one.engines.length)) + 2}, figures: figures(fleet, clip(fleet.name, NAME), width), totals: totals(fleet, width)}, width, room);
  const selected: Row = [s(glyph.cursor(), 'info'), s(fleet.name, 'strong'), s(`  ${fleet.target}  `, 'muted'), ...condition(fleet), ...about(fleet)];
  const keys: [string, string][] = shown.name ? LOOKING : [['1-5/tab', 'views'], [glyph.up(), 'select fleet'], ['enter', 'open'], ...(wrong.length > 0 ? [['n', 'next problem'] as [string, string]] : []), ...(width >= 90 ? [['a', 'add a fleet'] as [string, string]] : []), ['/', 'find'], ['q', 'quit']];
  return <Frame path={['narwhal']} top={top(shown.at)} body={body} foot={[selected, status ? [s(status, 'info')] : state.error ? [s(state.error, 'bad')] : hints(keys, width)]} />;
}

export function Fleet(props: PageProps<'fleet'>) {
  const {place, state, status, refused, back, act, say, memory} = props;
  const [asked, setAsked] = useState<{action: string; engine: string} | null>(null);
  memory['asking'] = asked !== null;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const fleet = state.fleets.find(one => one.location === place.fleet);
  const engines = fleet?.engines ?? [];
  const chosen = choice(memory, `fleet:${place.fleet}`, engines.map(engine => engine.id));
  const engine = engines[chosen.at];
  const acts = engine && fleet?.reachable ? allowed(engine) : [];
  const router: Row = fleet ? [s(fleet.address, 'info'), s(` (${fleet.target})  `, 'muted'), ...(fleet.reachable ? pillsOf([fleet]) : condition(fleet))] : [s(place.fleet, 'muted')];
  const top = (at: number) =>
    [[s('Narwhal  ', 'brand'), s(`${clip(place.name, NAME)}  `, 'strong'), s(width >= 110 && fleet?.model ? `${fleet.model}  ` : ''), ...router, s(width >= 110 && fleet?.window_s ? `  win ${Math.round(fleet.window_s)}s` : '', 'muted')], tabs(at)];
  const room = inside(rows) - top(0).length - 4;
  const shown = useTabs(props, fleet, engine?.id ?? '', room);
  usePress((input, key) => {
    if (asked) {
      if (key.return) act(asked.action, place.fleet, asked.engine);
      if (key.return || key.escape || input === 'n') setAsked(null);
      return;
    }
    const list = slice(engines.length, chosen.at, room);
    const by = step(input, key, list.size);
    const next = input === ']' ? 1 : input === '[' ? -1 : 0;
    if (shown.name && by !== 0) shown.scroll(by);
    else if (by !== 0 || next !== 0) chosen.move(by || next);
    else if (tabKey(input) >= 0) shown.open(tabKey(input));
    else if (key.tab) shown.open((shown.at + (key.shift ? ASK - 1 : 1)) % ASK);
    else if (key.escape && shown.name) shown.open(0);
    else if (key.escape || key.leftArrow) back();
    else if (key.return && engine) shown.open(VIEWS.indexOf('logs'));
    else if (fleet?.reachable && engine && acts.some(one => ACTIONS[one]!.key === input)) {
      if (fleet.reach) setAsked({action: acts.find(one => ACTIONS[one]!.key === input)!, engine: engine.id});
      else say(`To change this fleet, open narwhal on ${fleet.target}`);
    }
    else if (input === 'n') {
      const wrong = engines.map((one, index) => ({one, index})).filter(({one}) => one.state !== 'live' && one.state !== 'cordoned');
      const target = wrong.find(({index}) => index > chosen.at) ?? wrong[0];
      if (target) chosen.move(target.index - chosen.at);
    }
  });
  if (!fleet) {
    return <Frame path={['narwhal', place.name]} top={top(0)} body={[[s('This fleet stopped.', 'muted')]]} foot={[[s(place.fleet, 'muted')], hints([['esc', 'back'], ['q', 'quit']])]} />;
  }
  const body = shown.name ? shown.body : engines.length > 0 ? stack(engineBody(fleet, chosen.at, width), width, room) : [fleet.waiting ? [s('Connecting to the router', 'muted')] : [s(`${fleet.trouble}: ${fleet.error}`, 'bad')]];
  const facts: Row = engine ? [s(glyph.cursor(), 'info'), s(engine.id, 'strong'), s(`  ${engine.role}  `, engine.role), s(engine.state, tone(engine.state)), s(`   ${engine.requests} running${fleet.slots ? ` of ${fleet.slots} slots` : ''}`), ...(fleet.reachable ? about(fleet) : [s('   ', ''), ...condition(fleet), ...about(fleet)])] : [s(fleet.command, 'muted')];
  const sick = engines.some(one => one.state !== 'live' && one.state !== 'cordoned');
  const keys: [string, string][] = shown.name ? LOOKING : [['1-5/tab', 'views'], [glyph.up(), 'select engine'], ['enter', 'logs'], ...acts.map((one): [string, string] => [ACTIONS[one]!.key, one]), ...(sick ? [['n', 'next problem'] as [string, string]] : []), ['esc', 'back'], ['/', 'find'], ['q', 'quit']];
  const question = asked ? ACTIONS[asked.action]! : null;
  const alone = asked && ACTIONS[asked.action]!.removes ? lastOf(engines, asked.engine) : '';
  const line: Row = question ? [s(`${question.verb} ${asked!.engine} of ${fleet.name}? `, 'warn'), ...(alone ? [s(`It is the only ${alone} engine. Requests are refused until it returns.`, 'bad')] : [s(question.asks)]), s('  enter', 'keycap'), s(' yes  ', 'muted'), s('esc', 'keycap'), s(' no', 'muted')] : status ? [s(status, 'info')] : hints(keys, width);
  return <Frame path={['narwhal', fleet.name]} top={top(shown.at)} body={body} foot={[facts, ...(refused && !question ? wrap(refused, 'bad', width) : [line])]} />;
}

export {TABS};
