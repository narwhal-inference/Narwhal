import {useWindowSize} from 'ink';
import {useState} from 'react';
import {extent, Frame, glyph, hints, inside, menu, s, slice} from '../draw.js';
import {choice, type PageProps, step, usePress} from '../nav.js';

export function Area({place, areas, status, back, run, say, memory}: PageProps<'area'>) {
  const {rows} = useWindowSize();
  const area = areas.find(one => one.id === place.area)!;
  const chosen = choice(memory, `area:${place.area}`, area.commands.map(one => one.name));
  const [asked, setAsked] = useState('');
  const {from, size, more} = slice(area.commands.length, chosen.at, inside(rows) - 5);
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
  const command = area.commands[chosen.at]!;
  return (
    <Frame
      path={['narwhal', area.title.toLowerCase()]}
      top={[[s(area.title, 'brand'), s(`   ${area.note}`, 'muted')]]}
      body={[
        ...menu(area.commands.map(one => [one.name, one.summary]), chosen.at).slice(from, from + size),
        ...(more ? [extent(from, size, area.commands.length, 'commands')] : []),
      ]}
      foot={[
        status ? [s(status, asked ? 'warn' : 'info')] : [s(glyph.cursor(), 'info'), s(`narwhal ${command.name}`, 'strong'), s(command.runs ? '' : '   needs options', 'muted')],
        hints([[glyph.up(), 'move'], ['enter', 'run'], ['esc', 'back'], ['/', 'find'], ['q', 'quit']]),
      ]}
    />
  );
}
