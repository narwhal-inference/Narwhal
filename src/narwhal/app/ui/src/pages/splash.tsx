import {Box, useWindowSize} from 'ink';
import {useEffect, useMemo, useState} from 'react';
import {clip, emblem, glyph, hero, isAscii, isMuted, Lines, pad, type Row, s, splash, widthOf} from '../draw.js';
import {ARRIVED_MS, drawable, posing, swimmer} from '../swim.js';

const FRAME_MS = 33;
const TEXT_MS = ARRIVED_MS - 100;
export const SPLASH_MS = ARRIVED_MS + 400;

const WORDMARK_WIDE = [
  '⣶⡄   ⣶   ⣴⣦   ⣶⠶⠶⠶⢦⡀ ⣶  ⣀  ⣶ ⣶    ⣶   ⣴⣦   ⣶',
  '⣿⠹⣆  ⣿  ⣸⠇⠸⣇  ⣿   ⢀⡿ ⢻⡄⢰⣿⡆⢠⡟ ⣿    ⣿  ⣸⠇⠸⣇  ⣿',
  '⣿ ⠹⣆ ⣿ ⢀⣿⣤⣤⣿⡀ ⣿⠛⠛⢿⡋  ⠸⣇⣿ ⣿⣸⠇ ⣿⠶⠶⠶⠶⣿ ⢀⣿⣤⣤⣿⡀ ⣿',
  '⣿  ⠹⣆⣿ ⣼⠃  ⠘⣧ ⣿  ⠈⢷⡀  ⣿⡏ ⢹⣿  ⣿    ⣿ ⣼⠃  ⠘⣧ ⣿',
  '⠿   ⠘⠿ ⠿    ⠿ ⠿   ⠈⠷  ⠸⠇ ⠸⠇  ⠿    ⠿ ⠿    ⠿ ⠿⠶⠶⠶⠶',
] as const;

const WORDMARK_MEDIUM = [
  '⣶⣄  ⣶  ⢠⣶⡄  ⣶⠶⠶⠶⣄ ⣶ ⢀⡀ ⣶ ⣶   ⣶  ⢠⣶⡄  ⣶',
  '⣿⠘⣧ ⣿ ⢠⡟ ⢻⡄ ⣿⣤⣤⣴⠏ ⢻⣄⡾⢷⣠⡟ ⣿⣤⣤⣤⣿ ⢠⡟ ⢻⡄ ⣿',
  '⣿ ⠘⢧⣿ ⣼⠛⠛⠛⣧ ⣿ ⠈⢷⡀ ⠈⣿⠇⠸⣿⠁ ⣿   ⣿ ⣼⠛⠛⠛⣧ ⣿',
  '⠛   ⠛ ⠛   ⠛ ⠛   ⠛  ⠛  ⠛  ⠛   ⠛ ⠛   ⠛ ⠛⠛⠛⠛',
] as const;

function sliceLeft(row: Row, columns: number): Row {
  if (columns <= 0) return [];
  const kept: Row = [];
  let seen = 0;
  for (const [text, token] of row) {
    if (seen >= columns) break;
    let piece = '';
    for (const ch of text) {
      const next = seen + widthOf([[ch, '']]);
      if (next > columns) break;
      piece += ch;
      seen = next;
    }
    if (piece) kept.push([piece, token]);
  }
  return seen < columns ? [...kept, s(' '.repeat(columns - seen))] : kept;
}

function copyBlock(version: string, note: string, wordmark: readonly string[], maxWidth: number): Row[] {
  const dot = glyph.dot();
  const mark = isAscii() ? '*' : '■';
  const statusPrefix = `Narwhal ${version}  ${dot}  `;
  const noteRoom = Math.max(0, maxWidth - widthOf([[statusPrefix, '']]));
  const shownNote = noteRoom > 0 ? clip(note, noteRoom) : '';
  const statusRow: Row =
    widthOf([[statusPrefix, '']]) <= maxWidth
      ? [s(`Narwhal ${version}`, 'muted'), ...(shownNote ? [s(`  ${dot}  `, 'muted'), s(shownNote, 'info')] : [])]
      : [s(clip(`Narwhal ${version} ${dot} ${note}`, maxWidth), 'info')];
  const heading = wordmark.map((line): Row => [s(line, wordmark.length === 1 ? 'brand' : 'logo_body')]);
  return [
    [s(mark, 'logo_tusk'), s(` OPEN SOURCE ${dot} APACHE 2.0`, 'muted')],
    [],
    ...heading,
    [],
    [s('ADAPTIVE DISAGGREGATED INFERENCE', 'strong')],
    [s('ON A ROLE-FREE FLEET', 'strong')],
    [],
    [s('narwhal-inference.com', 'logo_tusk')],
    statusRow,
  ];
}

export function Splash({version, note, still}: {version: string; note: string; still: boolean}) {
  const {columns, rows} = useWindowSize();
  const height = Math.max(Math.min(4, rows), rows - 1);
  const cardMode = columns >= 80 && height >= 18;

  const marginX = cardMode && columns >= 88 ? Math.max(2, (columns - 124) >> 1) : 0;
  const cardWidth = cardMode ? Math.max(80, columns - marginX * 2) : columns;
  const marginY = cardMode && height >= 22 ? Math.max(1, (height - 33) >> 1) : 0;
  const cardHeight = cardMode ? Math.max(18, height - marginY * 2) : height;
  const innerWidth = Math.max(0, cardWidth - 2);
  const innerHeight = Math.max(0, cardHeight - 2);

  const candidates = useMemo(() => {
    if (!cardMode) {
      const picked = [splash(), emblem(), []].find(one => one.length + 4 <= height && one.every(row => widthOf(row) <= columns))!;
      return {art: picked, wordmark: ['N A R W H A L'] as readonly string[], gap: 0};
    }
    const arts = [hero(), splash(), emblem()].filter(one => one.length > 0 && one.length + 2 <= innerHeight);
    const wordmarks: readonly (readonly string[])[] = isAscii() ? [['N A R W H A L']] : [WORDMARK_WIDE, WORDMARK_MEDIUM, ['N A R W H A L']];
    for (const art of arts) {
      const artWidth = Math.max(0, ...art.map(widthOf));
      for (const wm of wordmarks) {
        if (wm.length > 1 && wm.length + 10 > innerHeight) continue;
        const copyWidth = Math.max(32, ...wm.map(line => line.length));
        const gap = wm === WORDMARK_WIDE ? 7 : 5;
        if (artWidth + gap + copyWidth + 4 <= innerWidth) {
          return {art, wordmark: wm, gap};
        }
      }
    }
    const wm = !isAscii() && innerHeight >= 15 && innerWidth >= 52 ? WORDMARK_WIDE : !isAscii() && innerHeight >= 14 && innerWidth >= 45 ? WORDMARK_MEDIUM : (['N A R W H A L'] as const);
    return {art: [] as Row[], wordmark: wm, gap: 0};
  }, [cardMode, columns, height, innerHeight, innerWidth]);

  const {art, wordmark, gap} = candidates;
  const swims = !still && (art === hero() || art === splash()) && drawable(art);
  const draw = useMemo(() => (swims ? swimmer(art) : null), [swims, art]);
  const [time, setTime] = useState(0);
  const moving = draw !== null && time < ARRIVED_MS;
  useEffect(() => {
    if (!moving) return;
    const start = performance.now();
    const timer = setInterval(() => setTime(performance.now() - start), FRAME_MS);
    return () => clearInterval(timer);
  }, [moving]);

  if (!cardMode) {
    const compact: Row[] = [
      [s(clip(`Narwhal ${version}`, columns), 'brand')],
      [s(clip('ADAPTIVE DISAGGREGATED INFERENCE', columns), 'muted')],
      [s(clip(note, columns), 'info')],
    ].filter(row => columns > 0 && widthOf(row) > 0);
    const artWidth = Math.max(0, ...art.map(widthOf));
    const artLeft = Math.max(0, (columns - artWidth) >> 1);
    const total = art.length + (art.length > 0 ? 1 : 0) + compact.length;
    const top = Math.max(0, (height - total) >> 1);
    const screen: Row[] = moving
      ? draw!(posing(time, (columns - artLeft) * 2), columns, height, artLeft, top)
      : Array.from({length: height}, (_, index) => (art[index - top] ? [s(' '.repeat(artLeft)), ...art[index - top]!] : []));
    if (!moving || time >= TEXT_MS) {
      const base = top + art.length + (art.length > 0 ? 1 : 0);
      compact.forEach((row, index) => {
        const at = base + index;
        if (at < height) screen[at] = [s(' '.repeat(Math.max(0, (columns - widthOf(row)) >> 1))), ...row];
      });
    }
    return (
      <Box flexDirection="column" width={columns} height={height} overflow="hidden">
        <Lines rows={screen.slice(0, Math.max(1, rows))} />
      </Box>
    );
  }

  const artWidth = Math.max(0, ...art.map(widthOf));
  const baseCopyWidth = Math.max(32, ...wordmark.map(line => line.length));
  const totalWidth = artWidth > 0 ? artWidth + gap + baseCopyWidth : baseCopyWidth;
  const artLeft = Math.max(0, (innerWidth - totalWidth) >> 1);
  const copyLeft = artWidth > 0 ? artLeft + artWidth + gap : artLeft;
  const copyRoom = Math.max(0, innerWidth - copyLeft);
  const rightRows = copyBlock(version, note, wordmark, copyRoom);
  const artTop = Math.max(0, (innerHeight - art.length) >> 1);
  const rightTop = Math.max(0, (innerHeight - rightRows.length) >> 1);
  const showText = !moving || time >= TEXT_MS;

  const interior: Row[] = moving
    ? draw!(posing(time, (innerWidth - artLeft) * 2 + Math.max(0, (artWidth - 24) * 2)), innerWidth, innerHeight, artLeft, artTop)
    : Array.from({length: innerHeight}, (_, y) => {
        const artRow = y >= artTop && y < artTop + art.length ? art[y - artTop]! : null;
        return artRow ? [...(artLeft > 0 ? [s(' '.repeat(artLeft))] : []), ...pad(artRow, innerWidth - artLeft)] : [s(' '.repeat(innerWidth))];
      });

  if (showText) {
    rightRows.forEach((rightRow, index) => {
      const y = rightTop + index;
      if (y >= 0 && y < innerHeight && rightRow.length > 0) {
        interior[y] = [...sliceLeft(interior[y] ?? [], copyLeft), ...pad(rightRow, copyRoom)];
      }
    });
  }

  const prefix: Row = marginX > 0 ? [s(' '.repeat(marginX))] : [];
  const topEdge: Row = [
    ...prefix,
    s(isAscii() ? `+${'-'.repeat(innerWidth)}+` : `┌${'─'.repeat(innerWidth)}┐`, 'logo_body'),
  ];
  const side = isAscii() ? '|' : '│';
  const bottomEdge: Row = isAscii()
    ? [...prefix, s(`+${'='.repeat(innerWidth)}+`, 'logo_tusk')]
    : isMuted()
      ? [...prefix, s(`└${'─'.repeat(innerWidth)}┘`, 'logo_body')]
      : [...prefix, s('▀'.repeat(cardWidth), 'logo_tusk')];

  const screen: Row[] = Array.from({length: height}, (_, y) => {
    const dy = y - marginY;
    if (dy < 0 || dy >= cardHeight) return [];
    if (dy === 0) return topEdge;
    if (dy === cardHeight - 1) return bottomEdge;
    return [...prefix, s(side, 'logo_body'), ...(interior[dy - 1] ?? [s(' '.repeat(innerWidth))]), s(side, 'logo_body')];
  });

  return (
    <Box flexDirection="column" width={columns} height={height} overflow="hidden">
      <Lines rows={screen} />
    </Box>
  );
}
