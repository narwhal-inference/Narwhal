import {Box, useInput, useWindowSize} from 'ink';
import {useState} from 'react';
import {against, emblem, Frame, glyph, Lines, menu, pad, pills, type Row, s, seconds, spark, table} from '../draw.js';
import {clamp, type PageProps, problems, step} from '../nav.js';
import type {Fleet} from '../protocol.js';

export const split = (fleet: Fleet) => ({
  prefill: fleet.engines.filter(engine => engine.role === 'prefill').length,
  decode: fleet.engines.filter(engine => engine.role === 'decode').length,
});

export function condition(fleet: Fleet): Row {
  if (fleet.waiting) return [s('connecting', 'muted')];
  if (!fleet.reachable) return [s('unreachable', 'bad')];
  const off = fleet.engines.filter(engine => engine.state !== 'live' && engine.state !== 'cordoned');
  return off.length === 0 ? [s('live', 'ok')] : [s(`${off.length} ${off[0]!.state}`, off[0]!.state === 'draining' ? 'warn' : 'bad')];
}

const START: [name: string, label: string, note: string][] = [
  ['start local', 'Start a fleet here', 'a small model on four engines'],
  ['connect', 'Connect to a fleet', 'narwhal-fleet.yaml in this directory'],
  ['dev demo', 'Try the demo', 'watch engines change roles'],
];

export function Home({state, areas, status, go, run, memory}: PageProps<'home'>) {
  const {columns, rows} = useWindowSize();
  const held = (memory['home'] ?? {area: 0, at: [0, 0, 0]}) as {area: number; at: number[]};
  const [area, setArea] = useState(held.area);
  const [at, setAt] = useState(held.at);
  memory['home'] = {area, at};
  const fresh = state.searched && state.fleets.length === 0;
  const wrong = problems(state);
  const shelves = areas.filter(one => !(one.id === 'fleets' && fresh));
  const sizes = fresh ? [shelves.length, START.length, 0] : [shelves.length, state.fleets.length, wrong.length];
  const wide = columns >= 110;
  const art = emblem();
  const tall = rows >= 30 && columns >= 80 && art.length > 0;
  const taken = 7 + (tall ? art.length : 3) + (wrong.length > 0 ? 2 + Math.min(7, wrong.length) : 0) + (wide ? 0 : shelves.length + 2) + (status ? 2 : 0);
  const visible = state.fleets.length <= rows - taken ? state.fleets.length : Math.max(2, rows - taken - 1);

  const turn = (by: number) => {
    let next = area;
    do next = (next + by + 3) % 3;
    while (sizes[next] === 0 && next !== area);
    setArea(next);
  };
  useInput((input, key) => {
    const by = step(input, key);
    if (by !== 0) setAt(at.map((value, index) => (index === area ? clamp(value + by, sizes[index]!) : value)));
    else if (key.tab) turn(key.shift ? -1 : 1);
    else if (key.rightArrow && area === 0 && sizes[1]! > 0) setArea(1);
    else if (key.leftArrow) setArea(0);
    else if (key.return) {
      const index = clamp(at[area]!, sizes[area]!);
      if (area === 0) {
        const chosen = shelves[index]!;
        if (chosen.id === 'fleets' && state.fleets.length > 0) setArea(1);
        else go({page: 'area', area: chosen.id});
      } else if (area === 1 && fresh) run(START[index]![0]);
      else if (area === 1 && state.fleets[index]) go({page: 'fleet', fleet: state.fleets[index].name});
      else if (wrong[index]) go({page: 'fleet', fleet: wrong[index].fleet, ...(wrong[index].engine ? {engine: wrong[index].engine} : {})});
    }
  });

  const up = state.fleets.filter(fleet => fleet.reachable);
  const totals = up.map(split);
  const prefill = totals.reduce((sum, one) => sum + one.prefill, 0);
  const decode = totals.reduce((sum, one) => sum + one.decode, 0);
  const tokens = up.reduce((sum, fleet) => sum + (fleet.figures?.output_tokens_per_second.value ?? 0), 0);
  const left = Math.max(...shelves.map(one => one.title.length)) + Math.max(...shelves.map(one => one.note.length)) + 7;
  const room = columns - 4 - (wide ? left : 0);
  const chosen = clamp(at[1]!, state.fleets.length);
  const from = Math.max(0, Math.min(chosen - visible + 1, state.fleets.length - visible));
  const listed = state.fleets.slice(from, from + visible).map((fleet, offset) => {
    const on = area === 1 && from + offset === chosen;
    const {prefill: p, decode: d} = split(fleet);
    const ttft = fleet.figures?.ttft_s.p95 ?? null;
    return [
      [s(on ? glyph.cursor() : '  ', 'info'), s(fleet.name, on ? 'strong' : fleet.reachable ? '' : 'muted')],
      fleet.reachable ? pills(p, d, true) : [s('-')],
      condition(fleet),
      [s(fleet.reachable ? seconds(ttft) : '-', fleet.reachable ? against(ttft, fleet.slo?.ttft_s) : 'muted')],
      spark(fleet.figures?.output_tokens_per_second.series ?? [], fleet.reachable ? 'decode' : 'muted'),
    ];
  });
  const fleets: Row[] = fresh
    ? [[s('No fleet is running on this computer', 'strong')], [], ...menu(START.map(([, label, note]) => [label, note]), area === 1 ? clamp(at[1]!, START.length) : -1)]
    : state.fleets.length === 0
      ? [[s('Looking for fleets', 'muted')]]
      : table([{name: 'fleet'}, {name: 'roles'}, {name: 'state'}, {name: 'TTFT p95', right: true}, {flex: true, name: w => (w > 28 ? `output tokens/s, last ${w} s` : w > 14 ? 'output tokens/s' : 'tok/s')}], listed, room).concat(state.fleets.length > visible ? [[s(`  ${from + 1}-${from + visible} of ${state.fleets.length} fleets`, 'muted')]] : []);
  const headline: Row[] = fresh
    ? [[s('Narwhal', 'brand')], [s('Disaggregated LLM inference, managed from here', 'muted')]]
    : [
        [s('Narwhal', 'brand')],
        [s(`${up.length} of ${state.fleets.length} ${state.fleets.length === 1 ? 'fleet' : 'fleets'} reachable`, 'border'), s(`   ${prefill + decode} engines`, 'muted')],
        [...pills(prefill, decode), s(`   ${Math.round(tokens).toLocaleString('en-US')} output tokens/s`, 'muted')],
      ];
  return (
    <Frame path={['narwhal']} status={status} keys={[[glyph.up(), 'move'], ['enter', 'open'], ['tab', 'next area'], ['/', 'find'], ['q', 'quit']]}>
      <Box>
        {tall ? (
          <Box flexDirection="column" marginRight={3} flexShrink={0}>
            <Lines rows={art} />
          </Box>
        ) : null}
        <Box flexDirection="column" justifyContent="center">
          <Lines rows={headline} />
        </Box>
      </Box>
      <Box marginTop={1} flexDirection={wide ? 'row' : 'column-reverse'}>
        <Box flexDirection="column" width={wide ? left : undefined} flexShrink={0} marginTop={wide ? 0 : 1}>
          <Lines rows={[[s('Go to', 'strong')], ...(wide ? [[]] : []), ...menu(shelves.map(one => [one.title, one.note]), area === 0 ? clamp(at[0]!, shelves.length) : -1)]} />
        </Box>
        <Box flexDirection="column">
          <Lines rows={fleets} />
        </Box>
      </Box>
      {wrong.length > 0 ? (
        <Box marginTop={1} flexDirection="column">
          <Lines
            rows={[
              [s('Needs attention', 'strong')],
              ...wrong.slice(0, 6).map((one, index): Row => {
                const on = area === 2 && index === clamp(at[2]!, wrong.length);
                return [s(on ? glyph.cursor() : '  ', 'info'), ...pad([s(one.engine ? `${one.fleet}/${one.engine}` : one.fleet, on ? 'strong' : '')], 22), s(one.why, one.token)];
              }),
              ...(wrong.length > 6 ? [[s(`  +${wrong.length - 6} more`, 'muted')]] : []),
            ]}
          />
        </Box>
      ) : null}
    </Frame>
  );
}
