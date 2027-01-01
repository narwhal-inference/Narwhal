import {useInput, useWindowSize} from 'ink';
import {useState} from 'react';
import {against, type Cell, Frame, gauge, glyph, history, Lines, pills, rate, type Row, s, seconds, spark, table} from '../draw.js';
import {clamp, type PageProps, step} from '../nav.js';
import type {Engine, Fleet as FleetState, Series} from '../protocol.js';
import {split} from './home.js';

const tone = (state: string) => ({live: 'ok', draining: 'warn', cordoned: 'info'})[state] ?? 'bad';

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

function figures(fleet: FleetState, room: number): Row[] {
  if (!fleet.figures) return [];
  const {ttft_s: ttft, tpot_s: tpot, requests_per_second: requests, output_tokens_per_second: tokens} = fleet.figures;
  const slo = fleet.slo ?? {ttft_s: null, tpot_s: null};
  const latency = (label: string, one: typeof ttft, limit: number | null): Cell[] => [[s(label)], [s(seconds(one.p50), against(one.p50, limit))], [s(seconds(one.p95), against(one.p95, limit))], spark(one.series, 'ok', limit)];
  const flow = (label: string, value: number | null, series: Series, token: string): Cell[] => [[s(label)], [s(rate(value))], [], spark(series, token)];
  return table(
    [{name: ''}, {name: 'median', right: true}, {name: '95th percentile', right: true}, {flex: true, name: 'trend'}],
    [
      latency('time to first token', ttft, slo.ttft_s),
      latency('time per output token', tpot, slo.tpot_s),
      flow('requests per second', requests.value, requests.series, 'prefill'),
      flow('output tokens per second', tokens.value, tokens.series, 'decode'),
    ],
    room,
  );
}

function summary(fleet: FleetState): Row[] {
  if (!fleet.figures) return [];
  const share = fleet.attainment ?? null;
  const rows: Row[] = [
    [
      s('served '),
      s((fleet.served ?? 0).toLocaleString('en-US'), 'strong'),
      s('   failed '),
      s((fleet.failed ?? 0).toLocaleString('en-US'), fleet.failed ? 'bad' : 'strong'),
      s('   refused, rejected or expired '),
      s((fleet.unserved ?? 0).toLocaleString('en-US'), fleet.unserved ? 'warn' : 'strong'),
      ...(share === null ? [] : [s('   SLO '), s(`${(share * 100).toFixed(1)}%`, share >= 0.95 ? 'ok' : share >= 0.85 ? 'warn' : 'bad')]),
    ],
    [
      s('role switches '),
      s(fleet.switches ?? 0, 'strong'),
      ...(fleet.recent ?? []).slice(0, 3).flatMap((flip): Row => [s(`   ${flip.engine} ${glyph.arrow()} ${flip.to}`, flip.to), s(flip.age_s === null ? '' : ` ${flip.age_s} s ago`, 'muted')]),
    ],
  ];
  return fleet.controller ? [...rows, [s('controller  ', 'muted'), s(fleet.controller)]] : rows;
}

export function Fleet({place, state, status, back}: PageProps<'fleet'>) {
  const {columns, rows} = useWindowSize();
  const room = columns - 4;
  const fleet = state.fleets.find(one => one.name === place.fleet);
  const engines = fleet?.engines ?? [];
  const [chosen, setChosen] = useState(place.engine ?? '');
  const at = clamp(engines.findIndex(engine => engine.id === chosen), engines.length);
  const shown = Math.max(3, Math.min(engines.length, rows - 18));
  useInput((input, key) => {
    const by = step(input, key, shown);
    if (by !== 0 && engines.length > 0) {
      const next = engines[clamp(at + by, engines.length)]!.id;
      place.engine = next;
      setChosen(next);
    } else if (key.escape || key.leftArrow) back();
  });
  const keys: [string, string][] = [[glyph.up(), 'engine'], ['esc', 'back'], ['/', 'find'], ['q', 'quit']];
  if (!fleet) {
    return (
      <Frame path={['narwhal', place.fleet]} keys={keys.slice(1)} status={status}>
        <Lines rows={[[s(place.fleet, 'strong')], [s('This fleet stopped.', 'muted')]]} />
      </Frame>
    );
  }
  const {prefill, decode} = split(fleet);
  const from = Math.max(0, Math.min(at - shown + 1, engines.length - shown));
  const most = Math.max(fleet.slots ?? 1, ...engines.map(engine => engine.requests));
  const note = [fleet.slots ? `${fleet.slots} slots per engine` : '', fleet.window_s ? `figures cover the last ${Math.round(fleet.window_s)} s` : ''].filter(Boolean).join('   ');
  const head: Row[] = [
    [s(fleet.name, 'strong'), ...(fleet.model ? [s(`   ${fleet.model}`)] : []), s(`   ${fleet.address}`, 'border'), s(`   ${fleet.location}`, 'muted')],
    fleet.reachable
      ? [...pills(prefill, decode), s(note ? `   ${note}` : '', 'muted')]
      : fleet.waiting
        ? [s('connecting', 'muted')]
        : [s(`router unreachable${fleet.silent_s === null ? '' : ` for ${Math.round(fleet.silent_s)} s`}: ${fleet.error}`, 'bad')],
  ];
  const listed = engines.slice(from, from + shown).map((engine, index) => engineRow(engine, from + index === at, most));
  return (
    <Frame path={['narwhal', fleet.name]} keys={keys} status={status}>
      <Lines
        rows={[
          ...head,
          engines.length > shown ? [s(`engines ${from + 1}-${from + shown} of ${engines.length}`, 'muted')] : [],
          ...(engines.length > 0 ? table([{name: 'engine'}, {name: 'role'}, {name: 'requests'}, {name: 'state'}, {flex: true, name: w => (w > 15 ? `role, last ${w} s` : 'role')}], listed, room) : []),
          [],
          ...figures(fleet, room),
          ...(rows >= 30 ? [[]] : []),
          ...summary(fleet),
        ]}
      />
    </Frame>
  );
}
