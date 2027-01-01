import {Box, useWindowSize} from 'ink';
import {useEffect, useMemo, useState} from 'react';
import {emblem, Lines, type Row, s, splash, widthOf} from '../draw.js';
import {ARRIVED_MS, drawable, posing, swimmer} from '../swim.js';

const FRAME_MS = 33;
const TEXT_MS = ARRIVED_MS - 100;
export const SPLASH_MS = ARRIVED_MS + 400;

export function Splash({version, note, still}: {version: string; note: string; still: boolean}) {
  const {columns, rows} = useWindowSize();
  const height = Math.max(4, rows - 1);
  const art = [splash(), emblem(), []].find(one => one.length + 5 <= height && one.every(row => widthOf(row) <= columns))!;
  const swims = !still && art === splash() && drawable(art);
  const draw = useMemo(() => (swims ? swimmer(art) : null), [swims, art]);
  const [time, setTime] = useState(0);
  const moving = draw !== null && time < ARRIVED_MS;
  useEffect(() => {
    if (!moving) return;
    const start = performance.now();
    const timer = setInterval(() => setTime(performance.now() - start), FRAME_MS);
    return () => clearInterval(timer);
  }, [moving]);

  const left = Math.max(0, (columns - Math.max(0, ...art.map(widthOf))) >> 1);
  const top = Math.max(0, (height - art.length - 5) >> 1);
  const screen: Row[] = moving ? draw!(posing(time, (columns - left) * 2), columns, height, left, top) : Array.from({length: height}, (_, index) => (art[index - top] ? [s(' '.repeat(left)), ...art[index - top]!] : []));
  const text: Row[] = [[], [s('Narwhal', 'brand'), s(` ${version}`, 'muted')], [s('Disaggregated LLM inference', 'muted')], [], [s(note, 'info')]];
  if (!moving || time >= TEXT_MS) {
    text.forEach((row, index) => {
      const at = top + art.length + index;
      if (row.length > 0 && at < height) screen[at] = [s(' '.repeat(Math.max(0, (columns - widthOf(row)) >> 1))), ...row];
    });
  }
  return (
    <Box flexDirection="column" width={columns} height={height} overflow="hidden">
      <Lines rows={screen} />
    </Box>
  );
}
