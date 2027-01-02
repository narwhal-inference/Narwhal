import {useWindowSize} from 'ink';
import {extent, Frame, glyph, hints, inside, menu, s, slice} from '../draw.js';
import {choice, type PageProps, resolveCommandPlace, step, usePress} from '../nav.js';

export function Area({place, state, areas, status, back, go, memory}: PageProps<'area'>) {
  const {rows} = useWindowSize();
  const area = areas.find(one => one.id === place.area) ?? areas[0]!;
  const chosen = choice(memory, `area:${place.area}`, area.commands.map(one => one.name));
  const {from, size, more} = slice(area.commands.length, chosen.at, inside(rows) - 5);
  usePress((input, key) => {
    const by = step(input, key, size);
    const command = area.commands[chosen.at];
    if (by !== 0) chosen.move(by);
    else if (key.escape || key.leftArrow) back();
    else if (key.return && command) {
      go(resolveCommandPlace(command.place, state, command.name));
    }
  });
  const command = area.commands[chosen.at];
  return (
    <Frame
      path={['narwhal', area.title.toLowerCase()]}
      top={[[s(area.title, 'brand'), s(`   ${area.note}`, 'muted')]]}
      body={[
        ...menu(area.commands.map(one => [one.name, one.summary]), chosen.at).slice(from, from + size),
        ...(more ? [extent(from, size, area.commands.length, 'commands')] : []),
      ]}
      foot={[
        status
          ? [s(status, 'info')]
          : command
            ? [s(glyph.cursor(), 'info'), s(`narwhal ${command.name}`, 'strong'), s('   opens screen', 'muted')]
            : [],
        hints([[glyph.up(), 'move'], ['enter', 'open'], ['esc', 'back'], ['/', 'find'], ['q', 'quit']]),
      ]}
    />
  );
}
