import {Box, useWindowSize} from 'ink';
import {useEffect, useState} from 'react';
import {emblem, Lines, type Row, s, splash, widthOf} from '../draw.js';

const ROW_MS = 30;

export function Splash({version, note, still}: {version: string; note: string; still: boolean}) {
  const {columns, rows} = useWindowSize();
  const art = [splash(), emblem(), []].find(one => one.length + 5 <= rows && one.every(row => widthOf(row) <= columns))!;
  const [drawn, setDrawn] = useState(still ? art.length : 0);
  useEffect(() => {
    if (drawn >= art.length) return;
    const timer = setTimeout(() => setDrawn(drawn + 1), ROW_MS);
    return () => clearTimeout(timer);
  }, [drawn, art.length]);
  const width = Math.max(0, ...art.map(widthOf));
  const pad = (row: Row): Row => [...row, s(' '.repeat(Math.max(0, width - widthOf(row))))];
  return (
    <Box flexDirection="column" alignItems="center" justifyContent="center" width={columns} height={Math.max(4, rows - 1)}>
      {art.length > 0 ? <Lines rows={art.map((row, index) => pad(index < drawn ? row : []))} /> : null}
      <Box marginTop={1} flexShrink={0}>
        <Lines rows={[[s('Narwhal', 'brand'), s(` ${version}`, 'muted')]]} />
      </Box>
      <Lines rows={[[s('Disaggregated LLM inference', 'muted')]]} />
      <Box marginTop={1} flexShrink={0}>
        <Lines rows={[[s(note || ' ', 'info')]]} />
      </Box>
    </Box>
  );
}
