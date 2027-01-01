import {stripVTControlCharacters} from 'node:util';
import {Box, Text, useWindowSize} from 'ink';
import type {ReactNode} from 'react';
import stringWidth from 'string-width';
import type {Look, Segment, Series} from './protocol.js';

export type Row = Segment[];
export type Cell = Row | ((width: number) => Row);
export type Column = {name: string | ((width: number) => string); right?: boolean; flex?: boolean};

let look: Look = {tokens: {}, emblem: [], ascii: false, muted: true};
export const setLook = (next: Look) => {
  look = next;
};
export const emblem = () => look.emblem;
export const plain = () => look.ascii || look.muted;

const pick = (fancy: string, ascii: string) => (look.ascii ? ascii : fancy);
export const glyph = {
  cursor: () => pick('▸ ', '> '),
  rule: () => pick('─', '-'),
  gutter: () => pick('│', '|'),
  arrow: () => pick('→', '->'),
  up: () => pick('↑/↓', 'up/down'),
  dot: () => pick('·', '-'),
  caret: () => pick('█', '_'),
  ticks: () => pick('▁▂▃▄▅▆▇█', '.,:-=+*#'),
};

const UNSAFE = /[\p{Cc}\u2028\u2029\u202a-\u202e\u2066-\u2069]/u;
const clean = (text: string) => (UNSAFE.test(text) ? stripVTControlCharacters(text).replace(new RegExp(UNSAFE, 'gu'), ' ') : text);

export const s = (text: string | number, token = ''): Segment => [clean(String(text)), token];
export const widthOf = (row: Row) => row.reduce((total, [text]) => total + stringWidth(text), 0);
export const pad = (row: Row, width: number, right = false): Row => {
  const gap = s(' '.repeat(Math.max(0, width - widthOf(row))));
  return right ? [gap, ...row] : [...row, gap];
};

export const Line = ({row}: {row: Row}) => (
  <Text wrap="truncate">
    {row.length === 0
      ? ' '
      : row.map(([text, token], index) => (
          <Text key={index} {...look.tokens[token]}>
            {text}
          </Text>
        ))}
  </Text>
);
export const Lines = ({rows}: {rows: Row[]}) => (
  <Box flexDirection="column" flexShrink={0}>
    {rows.map((row, index) => (
      <Line key={index} row={row} />
    ))}
  </Box>
);

export const inside = (rows: number, status: string) => Math.max(4, rows - 1) - 2 - (status ? 2 : 0);

export function slice(count: number, at: number, room: number): {from: number; size: number; more: boolean} {
  const more = count > room;
  const size = more ? Math.max(1, room - 1) : count;
  return {from: Math.max(0, Math.min(at - size + 1, count - size)), size, more};
}

export const extent = (from: number, size: number, count: number, noun: string): Row => [s(`  ${from + 1}-${from + size} of ${count} ${noun}`, 'muted')];

export function clip(text: string, width: number): string {
  if (stringWidth(text) <= width) return text;
  let kept = '';
  for (const glyph of text) {
    if (stringWidth(kept + glyph) > width - 1) break;
    kept += glyph;
  }
  return `${kept}${look.ascii ? '.' : '…'}`;
}

function join(cells: Row[]): Row {
  return cells.flatMap((cell, index) => (index === 0 ? cell : [s('   '), ...cell]));
}

export function table(columns: Column[], rows: Cell[][], width: number): Row[] {
  const title = (column: Column, size: number) => (typeof column.name === 'function' ? column.name(size) : column.name);
  const fixed = columns.map((column, index) =>
    column.flex ? 0 : Math.max(stringWidth(title(column, 0)), ...rows.map(row => widthOf(row[index] as Row))),
  );
  const spare = width - fixed.reduce((a, b) => a + b, 0) - 3 * (columns.length - 1);
  const sizes = columns.map((column, index) => (column.flex ? Math.max(0, spare) : fixed[index]!));
  const shown = columns.map((_, index) => index).filter(index => !columns[index]!.flex || spare >= 6);
  return [
    join(shown.map(index => pad([s(title(columns[index]!, sizes[index]!), 'strong')], sizes[index]!, columns[index]!.right))),
    [s(glyph.rule().repeat(Math.max(0, width)))],
    ...rows.map(row =>
      join(
        shown.map(index => {
          const cell = row[index]!;
          return typeof cell === 'function' ? cell(sizes[index]!) : pad(cell, sizes[index]!, columns[index]!.right);
        }),
      ),
    ),
  ];
}

function upper(ordered: number[], slo: number | null): number {
  const count = ordered.length;
  const last = ordered[count - 1]!;
  if (count <= 2) return last;
  if (count === 3) {
    const median = ordered[1]!;
    return median > 0 && last > Math.max(median * 3, (slo ?? 0) * 2) ? median : last;
  }
  const q25 = ordered[Math.trunc(0.25 * (count - 1))]!;
  const q75 = ordered[Math.trunc(0.75 * (count - 1))]!;
  const iqr = Math.max(0, q75 - q25);
  const fence = iqr > 0 ? q75 + 2 * iqr : q75 > 0 ? q75 * 2 : last;
  const inliers = ordered.filter(value => value <= fence);
  return Math.max(ordered[Math.trunc(0.85 * (count - 1))]!, inliers.at(-1) ?? 0);
}

export function trend(values: Series, slo: number | null = null): string {
  const ordered = values.filter(value => value !== null).sort((a, b) => a - b);
  if (ordered.length === 0) return ' '.repeat(values.length);
  const first = ordered[0]!;
  const last = ordered.at(-1)!;
  let low = first;
  let high = upper(ordered, slo);
  if (slo !== null && slo > 0) {
    low = Math.min(0, first);
    high = Math.max(slo, high);
  } else if (high <= low && last > first) {
    low = first > 0 ? 0 : low;
    high = first > 0 ? first * 2 : last;
  }
  const ticks = glyph.ticks();
  return values
    .map(value => {
      if (value === null) return ' ';
      if (high <= low) return ticks[3];
      const at = Math.max(0, Math.min(1, (value - low) / (high - low)));
      return ticks[Math.trunc(at * 7 + 0.5)];
    })
    .join('');
}

export const against = (value: number | null, slo: number | null | undefined): string =>
  value === null || !slo ? '' : value > slo ? 'bad' : value >= 0.85 * slo ? 'warn' : 'ok';

function merge(cells: Segment[]): Row {
  const row: Row = [];
  for (const [text, token] of cells) {
    const last = row.at(-1);
    if (last && last[1] === token) last[0] += text;
    else row.push([text, token]);
  }
  return row;
}

const empty = (width: number): Row => (width > 0 ? [s((look.ascii ? '.' : look.muted ? '·' : '▁').repeat(width), 'rule')] : []);

export const spark =
  (values: Series, token: string, slo: number | null = null) =>
  (width: number): Row => {
    const seen = values.slice(-width);
    const ticks = trend(seen, slo);
    const cells = seen.map((value, index): Segment => (value === null ? s(empty(1)[0]![0], 'rule') : s(ticks[index]!, slo ? against(value, slo) : token)));
    return [...empty(width - seen.length), ...merge(cells)];
  };

export const history =
  (roles: string, states: string) =>
  (width: number): Row => {
    const shown = roles.slice(-width);
    const marks = states.slice(-width);
    const cells = [...shown].map((role, index): Segment => {
      const before = index === 0 ? role : shown[index - 1]!;
      const state = marks[index]!;
      if (plain()) {
        if (role === ' ') return s(' ');
        if (state === 'C') return s('~');
        if (before !== ' ' && before !== role) return s('|');
        if (state === 'R') return s('.');
        return s(state === 'E' || state === 'Q' ? '-' : role);
      }
      if (state === 'C') return s('░', 'info');
      if (role === ' ') return s(' ');
      if (before !== ' ' && before !== role) return s('┃', 'strong');
      return s('█', role === 'P' ? 'prefill' : role === 'D' ? 'decode' : 'muted');
    });
    return [...(width > shown.length ? [s(glyph.rule().repeat(width - shown.length), 'rule')] : []), ...merge(cells)];
  };

export function gauge(value: number, most: number, token: string): Row {
  const halves = Math.max(0, Math.min(24, Math.round((value / Math.max(1, most)) * 24)));
  const full = halves >> 1;
  if (plain()) return [s(`[${'='.repeat(Math.round(full * (10 / 12)))}${'-'.repeat(10 - Math.round(full * (10 / 12)))}] ${value}`)];
  return [s('━'.repeat(full) + (halves % 2 ? '╸' : ''), token), s('━'.repeat(12 - full - (halves % 2)), 'rule'), s(` ${value}`)];
}

export function pills(prefill: number, decode: number, short = false): Row {
  const label = (count: number, role: string) => (short ? `${count}${role[0]!.toUpperCase()}` : `${count} ${role}`);
  if (look.muted) return [s(`[${label(prefill, 'prefill')}][${label(decode, 'decode')}]`)];
  return [s(` ${label(prefill, 'prefill')} `, 'prefill_pill'), s(` ${label(decode, 'decode')} `, 'decode_pill')];
}

export const seconds = (value: number | null): string => (value === null ? '-' : value < 1 ? `${Math.round(value * 1000)}ms` : `${value.toFixed(2)}s`);
export const rate = (value: number | null): string => (value === null ? '-' : value.toLocaleString('en-US', {minimumFractionDigits: 1, maximumFractionDigits: 1}));

export const menu = (items: [label: string, note: string][], at: number): Row[] => {
  const width = Math.max(0, ...items.map(([label]) => stringWidth(label)));
  return items.map(([label, note], index) => [
    s(index === at ? glyph.cursor() : '  ', 'info'),
    ...pad([s(label, index === at ? 'chosen' : 'strong')], width + 2),
    s(note, 'muted'),
  ]);
};

export function Frame({path, keys, status, children}: {path: string[]; keys: [key: string, label: string][]; status?: string; children: ReactNode}) {
  const {columns, rows} = useWindowSize();
  const edge = (left: string, right: string, label: string): Row => {
    const text = stringWidth(label) + 4 > columns ? '' : ` ${label} `;
    const room = Math.max(0, columns - 2 - stringWidth(text));
    return [s(left + glyph.rule().repeat(room >> 1) + text + glyph.rule().repeat(room - (room >> 1)) + right, 'border')];
  };
  const corner = look.ascii ? ['+', '+', '+', '+'] : ['╭', '╮', '╰', '╯'];
  return (
    <Box flexDirection="column" width={columns} height={Math.max(4, rows - 1)}>
      <Line row={edge(corner[0]!, corner[1]!, path.join(` ${glyph.dot()} `))} />
      <Box flexDirection="column" flexGrow={1} overflow="hidden" borderStyle={look.ascii ? 'classic' : 'round'} borderTop={false} borderBottom={false} borderColor={look.tokens['border']?.color} paddingX={1}>
        {children}
        {status ? (
          <Box marginTop={1} flexShrink={0}>
            <Line row={[s(glyph.cursor(), 'info'), s(status, 'muted')]} />
          </Box>
        ) : null}
      </Box>
      <Line row={edge(corner[2]!, corner[3]!, keys.map(([key, label]) => `[${key}] ${label}`).join(' '))} />
    </Box>
  );
}
