import {against, bars, extent, glyph, pills, plain, type Row, s, seconds, slice, table, type Cell, type Column, rate, widthOf} from './draw.js';
import type {Problem} from './nav.js';
import type {Fleet, Series} from './protocol.js';

export const TABS = ['Watch', 'Explain', 'Logs', 'Journal', 'Ask', 'Charts', 'Events', 'Tools'];

export const split = (fleet: Fleet) => ({
  prefill: fleet.engines.filter(engine => engine.role === 'prefill').length,
  decode: fleet.engines.filter(engine => engine.role === 'decode').length,
});

export function tabs(at: number, width = 120): Row {
  const spacer = width < 92 ? ' ' : '  ';
  return TABS.flatMap((name, index): Row => {
    const gap = s(index === 0 ? '' : spacer);
    return index === at ? [gap, s(` ${index + 1} ${name} `, 'prefill_pill')] : [gap, s(`${index + 1}`, 'keycap'), s(` ${name}`, 'muted')];
  });
}

export const attention = (wrong: Problem[]): Row => (wrong.length === 0 ? [] : [s(`   ${wrong.length} ${wrong.length === 1 ? 'needs' : 'need'} attention`, 'bad')]);

export type Body = {
  columns: Column[];
  count: number;
  at: number;
  row: (index: number) => Cell[];
  noun: string;
  extra?: {rows: Row[]; most: number};
  figures: (height: number) => Row[];
  totals: Row[];
  scroll?: {from?: number};
};

const LEAST = 4;
const TALLEST = 4;

export function stack(
  {columns, count, at, row, noun, extra, figures, totals, scroll}: Body,
  width: number,
  room: number,
  compact = false,
): Row[] {
  const some = Math.min(count, LEAST);
  const plot = figures(1);
  const headerRows = compact ? 1 : 2;
  const gapCost = compact ? 0 : 1;
  let spare = room - headerRows;
  const withPlot = plot.length > 0 && (compact ? spare - some >= plot.length : spare - some > plot.length);
  if (withPlot) spare -= plot.length + gapCost;
  const withTotals =
    totals.length > 0 &&
    (compact
      ? spare - Math.min(count, 10) >= totals.length
      : spare - Math.min(count, LEAST + 2) > totals.length);
  if (withTotals) spare -= totals.length + gapCost;
  const list = slice(count, at, Math.max(1, Math.min(count, spare)), scroll?.from);
  if (scroll) scroll.from = list.from;
  spare -= list.size + (list.more ? 1 : 0);
  const block = extra ? [...extra.rows, ...Array.from({length: Math.max(0, extra.most - extra.rows.length)}, (): Row => [])] : [];
  const withExtra = block.length > 0 && !list.more && spare > block.length;
  if (withExtra) spare -= block.length + gapCost;
  let height = 1;
  while (!compact && withPlot && height < TALLEST && spare >= 4) {
    height++;
    spare -= 4;
  }
  const listed = Array.from({length: list.size}, (_, offset) => row(list.from + offset));
  const blocks = [
    [...table(columns, listed, width, compact), ...(list.more ? [extent(list.from, list.size, count, noun)] : [])],
    ...(withExtra ? [block] : []),
    ...(withPlot ? [height === 1 ? plot : figures(height)] : []),
    ...(withTotals ? [totals] : []),
  ];
  if (compact) return blocks.flat();
  return blocks.flatMap((part, index) => (index === 0 ? part : [...(spare-- > blocks.length ? [[], []] : [[]]), ...part]));
}

const UNKNOWN: NonNullable<Fleet['figures']> = {ttft_s: {p50: null, p95: null, series: []}, tpot_s: {p50: null, p95: null, series: []}, requests_per_second: {value: null, series: []}, output_tokens_per_second: {value: null, series: []}};

export const span = (size: number, step: number) => `last ${Math.round(size * step)} s`;

const markSlo = (value: number | null, slo: number | null): string =>
  `${seconds(value)}${plain() && value !== null && slo !== null && slo > 0 && value > slo ? '!' : ''}`;

export function figures(fleet: Fleet, name: string, width: number, compact = false) {
  return (height: number): Row[] => {
    const {ttft_s: ttft, tpot_s: tpot, requests_per_second: requests, output_tokens_per_second: tokens} = fleet.figures ?? UNKNOWN;
    const line = (label: string, middle: Row, high: Row, series: Series, token: string, slo: number | null = null): Cell[][] => {
      const drawn = bars(series, token, {slo, height});
      const held = new Map<number, Row[]>();
      const at = (size: number) => held.get(size) ?? held.set(size, drawn(size)).get(size)!;
      return Array.from({length: height}, (_, index): Cell[] => (index === height - 1 ? [[s(label)], middle, high, size => at(size)[index]!] : [[], [], [], size => at(size)[index]!]));
    };
    const latency = (label: string, one: typeof ttft, slo: number | null) =>
      line(label, [s(markSlo(one.p50, slo), against(one.p50, slo))], [s(markSlo(one.p95, slo), against(one.p95, slo))], one.series, 'ok', slo);
    const flow = (label: string, one: typeof requests, token: string) => line(label, [s(rate(one.value))], [], one.series, token);
    return table(
      [{name}, {name: 'median', right: true}, {name: '95th percentile', right: true}, {flex: true, name: size => (size > 20 ? `trend, ${span(size, fleet.step_s)}` : 'trend')}],
      [
        ...latency('time to first token', ttft, fleet.slo?.ttft_s ?? null),
        ...latency('time per output token', tpot, fleet.slo?.tpot_s ?? null),
        ...flow('requests per second', requests, 'prefill'),
        ...flow('output tokens per second', tokens, 'decode'),
      ],
      width,
      compact,
    );
  };
}

export function totals(fleet: Fleet, width: number, compact = false): Row[] {
  if (!fleet.figures) return compact ? [] : [[], []];
  const share = fleet.attainment ?? null;
  const count = (text: string, value: number, token: string): Row => [s(text), s(value.toLocaleString('en-US'), token)];
  if (compact) {
    return [
      [
        ...count('served ', fleet.served ?? 0, fleet.served ? 'ok' : 'strong'),
        ...count('  failed ', fleet.failed ?? 0, fleet.failed ? 'bad' : 'strong'),
        ...count('  unserved ', fleet.unserved ?? 0, fleet.unserved ? 'warn' : 'strong'),
        ...(share === null ? [] : [s('  SLO '), s(`${(share * 100).toFixed(1)}%`, share >= 0.95 ? 'ok' : share >= 0.85 ? 'warn' : 'bad')]),
        ...count('  switches ', fleet.switches ?? 0, 'strong'),
      ],
    ];
  }
  const flips = (fleet.recent ?? []).map((flip): Row => [s(`   ${flip.engine} ${glyph.arrow()} ${flip.to}`, flip.to), s(flip.age_s === null ? '' : ` ${flip.age_s} s ago`, 'muted')]);
  const lead = count('role switches ', fleet.switches ?? 0, 'strong');
  const shown: Row[] = [];
  let left = width - widthOf(lead) - 10;
  for (const flip of flips) {
    left -= widthOf(flip);
    if (left < 0) break;
    shown.push(flip);
  }
  return [
    [
      ...count('served ', fleet.served ?? 0, fleet.served ? 'ok' : 'strong'),
      ...count('   failed ', fleet.failed ?? 0, fleet.failed ? 'bad' : 'strong'),
      ...count('   refused, rejected or expired ', fleet.unserved ?? 0, fleet.unserved ? 'warn' : 'strong'),
      ...(share === null ? [] : [s('   SLO '), s(`${(share * 100).toFixed(1)}%`, share >= 0.95 ? 'ok' : share >= 0.85 ? 'warn' : 'bad')]),
    ],
    [...lead, ...shown.flat(), ...(flips.length > shown.length ? [s(`   +${flips.length - shown.length} more`, 'muted')] : [])],
  ];
}

export function condition(fleet: Fleet): Row {
  if (fleet.waiting) return [s('connecting', 'muted')];
  if (!fleet.reachable) return [s(fleet.trouble, fleet.trouble === 'stopped' ? 'muted' : 'bad')];
  const off = fleet.engines.filter(engine => engine.state !== 'live' && engine.state !== 'cordoned');
  return off.length === 0 ? [s('live', 'ok')] : [s(`${off.length} ${off[0]!.state}`, off[0]!.state === 'draining' ? 'warn' : 'bad')];
}

export const pillsOf = (fleets: Fleet[], short = false): Row => {
  const all = fleets.map(split);
  return pills(all.reduce((sum, one) => sum + one.prefill, 0), all.reduce((sum, one) => sum + one.decode, 0), short);
};
