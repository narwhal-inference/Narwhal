import {useWindowSize} from 'ink';
import {extent, Frame, glyph, hints, inside, menu, type Row, s, slice} from '../draw.js';
import {choice, type PageProps, step, usePress} from '../nav.js';

const START: [name: string, label: string, note: string][] = [
  ['start local', 'Start a fleet here', 'a small model on four engines'],
  ['add', 'Connect to a fleet', 'on this computer, over SSH, or on Kubernetes'],
  ['dev demo', 'Try the demo', 'watch engines change roles'],
];

export function Start({state, areas, version, status, go, run, memory}: PageProps<'home'>) {
  const {rows} = useWindowSize();
  const shelves = areas.filter(one => one.id !== 'fleets');
  const items: [id: string, label: string, note: string][] = state.searched ? [...START, ...shelves.map((one): [string, string, string] => [`area ${one.id}`, one.title, one.note])] : [];
  const chosen = choice(memory, 'start', items.map(([id]) => id));
  const title: Row = state.error ? [s(`Cannot list the fleets: ${state.error}`, 'bad')] : state.searched ? [s('No fleet is running on this computer', 'strong')] : [s('Looking for fleets', 'muted')];
  const top: Row[] = [[s('Narwhal', 'brand'), s(` ${version}`, 'muted')], title];
  usePress((input, key) => {
    const by = step(input, key);
    const id = items[chosen.at]?.[0];
    if (by !== 0) chosen.move(by);
    else if (input === 't' || input === '8') go({page: 'tools'});
    else if (key.return && id === 'area tools') go({page: 'tools'});
    else if (key.return && id?.startsWith('area ')) go({page: 'area', area: id.slice(5)});
    else if (key.return && id === 'add') go({page: 'add'});
    else if (key.return && id) run(id);
  });
  const list = slice(items.length, chosen.at, inside(rows) - top.length - 4);
  const shown = menu(items.map(([, label, note]) => [label, note]), chosen.at).slice(list.from, list.from + list.size);
  return (
    <Frame
      path={['narwhal']}
      top={top}
      body={[...shown, ...(list.more ? [extent(list.from, list.size, items.length, 'choices')] : [])]}
      foot={[status ? [s(status, 'info')] : [s(/^(start local|dev demo)$/.test(items[chosen.at]?.[0] ?? '') ? 'Press enter to run it in this terminal' : '', 'muted')], hints([[glyph.up(), 'move'], ['enter', 'open'], ['/', 'find'], ['q', 'quit']])]}
    />
  );
}
