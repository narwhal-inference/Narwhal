import {useWindowSize} from 'ink';
import {useState} from 'react';
import {extent, Frame, glyph, inside, Lines, menu, s, slice} from '../draw.js';
import {choice, type PageProps, step, usePress} from '../nav.js';

export function Area({place, areas, status, back, run, say, memory}: PageProps<'area'>) {
  const {rows} = useWindowSize();
  const area = areas.find(one => one.id === place.area)!;
  const chosen = choice(memory, `area:${place.area}`, area.commands.map(one => one.name));
  const [asked, setAsked] = useState('');
  const {from, size, more} = slice(area.commands.length, chosen.at, inside(rows, status) - 2);
  usePress((input, key) => {
    const by = step(input, key, size);
    const command = area.commands[chosen.at]!;
    if (key.return && command.changes && asked !== command.name) {
      setAsked(command.name);
      say(`narwhal ${command.name} changes a fleet or this computer. Press enter again to run it.`);
      return;
    }
    if (asked) say('');
    setAsked('');
    if (by !== 0) chosen.move(by);
    else if (key.escape || key.leftArrow) back();
    else if (key.return && command.runs) run(command.name);
    else if (key.return) say(`narwhal ${command.name} needs options. See narwhal ${command.name} --help.`);
  });
  return (
    <Frame path={['narwhal', area.title.toLowerCase()]} status={status} keys={[[glyph.up(), 'move'], ['enter', 'run'], ['esc', 'back'], ['/', 'find'], ['q', 'quit']]}>
      <Lines
        rows={[
          [s(area.title, 'strong'), s(`   ${area.note}`, 'muted')],
          [],
          ...menu(area.commands.slice(from, from + size).map(one => [one.name, one.summary]), chosen.at - from),
          ...(more ? [extent(from, size, area.commands.length, 'commands')] : []),
        ]}
      />
    </Frame>
  );
}
