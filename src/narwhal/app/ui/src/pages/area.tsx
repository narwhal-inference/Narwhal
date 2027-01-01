import {useInput, useWindowSize} from 'ink';
import {useState} from 'react';
import {Frame, glyph, Lines, menu, s} from '../draw.js';
import {clamp, type PageProps, step} from '../nav.js';

export function Area({place, areas, status, back, run, say}: PageProps<'area'>) {
  const {rows} = useWindowSize();
  const area = areas.find(one => one.id === place.area)!;
  const [at, setAt] = useState(() => clamp(area.commands.findIndex(one => one.name === place.command), area.commands.length));
  const visible = Math.max(3, rows - 8);
  useInput((input, key) => {
    const by = step(input, key, visible);
    if (by !== 0) setAt(clamp(at + by, area.commands.length));
    else if (key.escape || key.leftArrow) back();
    else if (key.return) {
      const command = area.commands[at]!;
      if (command.runs) run(command.name);
      else say(`narwhal ${command.name} needs options. See narwhal ${command.name} --help.`);
    }
  });
  const from = Math.max(0, Math.min(at - visible + 1, area.commands.length - visible));
  return (
    <Frame path={['narwhal', area.title.toLowerCase()]} status={status} keys={[[glyph.up(), 'move'], ['enter', 'run'], ['esc', 'back'], ['/', 'find'], ['q', 'quit']]}>
      <Lines rows={[[s(area.title, 'strong'), s(`   ${area.note}`, 'muted')], [], ...menu(area.commands.slice(from, from + visible).map(one => [one.name, one.summary]), at - from)]} />
    </Frame>
  );
}
