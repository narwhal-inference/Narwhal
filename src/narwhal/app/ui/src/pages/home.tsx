import {Box, useWindowSize} from 'ink';
import {against, clip, emblem, extent, Frame, glyph, inside, Lines, menu, pad, pills, type Row, s, seconds, slice, spark, table, widthOf} from '../draw.js';
import {choice, type PageProps, type Problem, problems, step, usePress} from '../nav.js';
import type {Fleet} from '../protocol.js';

export const split = (fleet: Fleet) => ({
  prefill: fleet.engines.filter(engine => engine.role === 'prefill').length,
  decode: fleet.engines.filter(engine => engine.role === 'decode').length,
});

export function condition(fleet: Fleet): Row {
  if (fleet.waiting) return [s('connecting', 'muted')];
  if (!fleet.reachable) return [s(fleet.trouble, 'bad')];
  const off = fleet.engines.filter(engine => engine.state !== 'live' && engine.state !== 'cordoned');
  return off.length === 0 ? [s('live', 'ok')] : [s(`${off.length} ${off[0]!.state}`, off[0]!.state === 'draining' ? 'warn' : 'bad')];
}

const START: [name: string, label: string, note: string][] = [
  ['start local', 'Start a fleet here', 'a small model on four engines'],
  ['connect', 'Connect to a fleet', 'narwhal-fleet.yaml in this directory'],
  ['dev demo', 'Try the demo', 'watch engines change roles'],
];
const SOME_PROBLEMS = 6;
const NAME = 40;
type Part = 'areas' | 'fleets' | 'start' | 'problems';

const named = (one: Problem) => clip(one.engine ? `${one.name}/${one.engine}` : one.name, NAME);

function troubles(wrong: Problem[], at: number, room: number): Row[] {
  const {from, size, more} = slice(wrong.length, Math.max(0, at), room);
  const width = Math.max(...wrong.map(one => widthOf([s(named(one))])));
  return [
    [s('Needs attention', 'strong')],
    ...wrong.slice(from, from + size).map((one, offset): Row => {
      const on = from + offset === at;
      return [s(on ? glyph.cursor() : '  ', 'info'), ...pad([s(named(one), on ? 'strong' : '')], width + 2), s(one.why, one.token)];
    }),
    ...(more ? [extent(from, size, wrong.length, 'problems')] : []),
  ];
}

function listing(fleets: Fleet[], at: number, room: number, width: number): Row[] {
  const {from, size, more} = slice(fleets.length, Math.max(0, at), room);
  const rows = fleets.slice(from, from + size).map((fleet, offset) => {
    const on = from + offset === at;
    const {prefill, decode} = split(fleet);
    const ttft = fleet.figures?.ttft_s.p95 ?? null;
    return [
      [s(on ? glyph.cursor() : '  ', 'info'), s(clip(fleet.name, NAME), on ? 'strong' : fleet.reachable ? '' : 'muted')],
      fleet.reachable ? pills(prefill, decode, true) : [s('-')],
      condition(fleet),
      [s(fleet.reachable ? seconds(ttft) : '-', fleet.reachable ? against(ttft, fleet.slo?.ttft_s) : 'muted')],
      spark(fleet.figures?.output_tokens_per_second.series ?? [], fleet.reachable ? 'decode' : 'muted'),
    ];
  });
  const columns = [{name: 'fleet'}, {name: 'roles'}, {name: 'state'}, {name: 'TTFT p95', right: true}, {flex: true, name: (w: number) => (w > 28 ? `output tokens/s, last ${w} s` : w > 14 ? 'output tokens/s' : 'tok/s')}];
  return [...table(columns, rows, width), ...(more ? [extent(from, size, fleets.length, 'fleets')] : [])];
}

export function Home({state, areas, version, status, go, run, memory}: PageProps<'home'>) {
  const {columns, rows} = useWindowSize();
  const fresh = state.searched && state.fleets.length === 0;
  const wrong = problems(state);
  const shelves = areas.filter(one => !(one.id === 'fleets' && fresh));
  const parts: Part[] = ['areas', ...(fresh ? (['start'] as const) : state.fleets.length > 0 ? (['fleets'] as const) : []), ...(wrong.length > 0 ? (['problems'] as const) : [])];
  const held = (memory['home'] ??= {part: 'areas'}) as {part: Part};
  const part = parts.includes(held.part) ? held.part : 'areas';
  const chosen = {
    areas: choice(memory, 'home:areas', shelves.map(one => one.id)),
    fleets: choice(memory, 'home:fleets', state.fleets.map(one => one.location)),
    start: choice(memory, 'home:start', START.map(([name]) => name)),
    problems: choice(memory, 'home:problems', wrong.map(one => `${one.fleet} ${one.engine ?? ''}`)),
  };
  const at = (one: Part) => (one === part ? chosen[one].at : -1);

  usePress((input, key) => {
    const by = step(input, key);
    const turn = (next: number) => (held.part = parts[(next + parts.length) % parts.length]!);
    if (by !== 0) chosen[part].move(by);
    else if (key.tab) turn(parts.indexOf(part) + (key.shift ? -1 : 1));
    else if (key.rightArrow && part === 'areas' && parts.length > 1) turn(1);
    else if (key.leftArrow) turn(0);
    else if (key.return) {
      const index = chosen[part].at;
      if (part === 'areas') {
        if (shelves[index]!.id === 'fleets' && state.fleets.length > 0) held.part = 'fleets';
        else go({page: 'area', area: shelves[index]!.id});
      } else if (part === 'start') run(START[index]![0]);
      else if (part === 'fleets') go({page: 'fleet', fleet: state.fleets[index]!.location, name: state.fleets[index]!.name});
      else go({page: 'fleet', fleet: wrong[index]!.fleet, name: wrong[index]!.name, ...(wrong[index]!.engine ? {engine: wrong[index]!.engine} : {})});
    }
  });

  const up = state.fleets.filter(fleet => fleet.reachable);
  const totals = up.map(split);
  const prefill = totals.reduce((sum, one) => sum + one.prefill, 0);
  const decode = totals.reduce((sum, one) => sum + one.decode, 0);
  const tokens = up.reduce((sum, fleet) => sum + (fleet.figures?.output_tokens_per_second.value ?? 0), 0);
  const title: Row = [s('Narwhal', 'brand'), s(`  ${version}`, 'muted')];
  const reached = `${up.length} of ${state.fleets.length} ${state.fleets.length === 1 ? 'fleet' : 'fleets'} reachable`;

  const wide = columns >= 110;
  const room = inside(rows, status);
  const count = state.fleets.length;
  const least = fresh ? START.length + 2 : count === 0 ? 1 : Math.min(count, 3) + (count > 3 ? 1 : 0) + 2;
  const shelf = shelves.length + (wide ? 2 : 1);
  const body = wide ? Math.max(shelf, least) : least + 1 + shelf;
  const alarm = wrong.length > 0 ? 2 + Math.min(2, wrong.length) : 0;
  const compact = 4 + body + alarm > room;
  const art = emblem();
  const tall = !compact && columns >= 80 && art.length > 0 && Math.max(3, art.length) + 1 + body + alarm <= room && rows >= 30;
  const top = tall ? Math.max(3, art.length) : 3;
  const spare = room - top - 1;
  const whole = wide ? Math.max(shelf, count + 2) : count + 3 + shelf;
  const shown = wrong.length === 0 ? 0 : Math.min(wrong.length, Math.max(spare - whole - 2, Math.min(SOME_PROBLEMS, spare - body - 2)));
  const left = Math.max(...shelves.map(one => one.title.length)) + Math.max(...shelves.map(one => one.note.length)) + 7;

  const goTo = (most: number): Row[] => {
    const {from, size} = slice(shelves.length, Math.max(0, at('areas')), most);
    return menu(shelves.slice(from, from + size).map(one => [one.title, one.note]), at('areas') - from);
  };
  const fleets = (most: number, width: number): Row[] => {
    if (fresh) return [[s('No fleet is running on this computer', 'strong')], [], ...menu(START.map(([, label, note]) => [label, note]), at('start'))];
    if (count === 0) return [state.error ? [s(`Cannot list the fleets: ${state.error}`, 'bad')] : [s('Looking for fleets', 'muted')]];
    return listing(state.fleets, at('fleets'), most, width);
  };
  const frame = {path: ['narwhal'], status, keys: [[glyph.up(), 'move'], ['enter', 'open'], ['tab', 'next area'], ['/', 'find'], ['q', 'quit']] as [string, string][]};

  if (compact) {
    const line: Row = [...title.slice(0, 1), s(fresh ? '' : `  ${reached}`, 'border'), s(wrong.length > 0 ? `  ${wrong.length} need attention` : '', 'bad')];
    return (
      <Frame {...frame}>
        <Lines rows={[line, [], ...(part === 'areas' ? goTo(room - 2) : part === 'problems' ? troubles(wrong, at('problems'), room - 3) : fleets(room - 4, columns - 4))]} />
      </Frame>
    );
  }
  const headline: Row[] = fresh
    ? [title, [s('Disaggregated LLM inference, managed from here', 'muted')]]
    : [title, [s(reached, 'border'), s(`   ${prefill + decode} engines`, 'muted')], [...pills(prefill, decode), s(`   ${Math.round(tokens).toLocaleString('en-US')} output tokens/s`, 'muted')]];
  const fleetRoom = spare - (shown > 0 ? shown + 2 : 0) - (wide ? 0 : 1 + shelf) - 2;
  return (
    <Frame {...frame}>
      <Box flexShrink={0} height={top}>
        {tall ? (
          <Box flexDirection="column" marginRight={3} flexShrink={0}>
            <Lines rows={art} />
          </Box>
        ) : null}
        <Box flexDirection="column" justifyContent="center">
          <Lines rows={headline} />
        </Box>
      </Box>
      <Box marginTop={1} flexShrink={0} flexDirection={wide ? 'row' : 'column-reverse'}>
        <Box flexDirection="column" width={wide ? left : undefined} flexShrink={0} marginTop={wide ? 0 : 1}>
          <Lines rows={[[s('Go to', 'strong')], ...(wide ? [[]] : []), ...goTo(shelves.length)]} />
        </Box>
        <Lines rows={fleets(fleetRoom, columns - 4 - (wide ? left : 0))} />
      </Box>
      {shown > 0 ? (
        <Box marginTop={1} flexShrink={0}>
          <Lines rows={troubles(wrong, at('problems'), shown)} />
        </Box>
      ) : null}
    </Frame>
  );
}
