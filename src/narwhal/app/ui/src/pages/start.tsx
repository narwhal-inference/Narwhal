import {useWindowSize} from 'ink';
import {extent, Frame, glyph, hints, inside, menu, type Row, s, slice} from '../draw.js';
import {choice, type PageProps, resolveCommandPlace, step, usePress} from '../nav.js';

export function Start({state, areas, version, status, defaults, go, memory}: PageProps<'home'>) {
  const {rows} = useWindowSize();
  const startItems: [name: string, label: string, note: string][] = [
    ['start local', 'Start a fleet here', defaults.start_note],
    ['add', 'Connect to a fleet', 'on this computer, over SSH, or on Kubernetes'],
    ['dev demo', 'Try the demo', 'watch engines change roles'],
  ];
  const shelves = areas.filter(one => one.id !== 'fleets');
  const items: [id: string, label: string, note: string][] = state.searched
    ? [
        ...startItems,
        ...shelves.map((one): [string, string, string] => [`area ${one.id}`, one.title, one.note]),
        ['settings', 'Settings', 'theme, density, time window, and default fleet'],
      ]
    : [];
  const chosen = choice(memory, 'start', items.map(([id]) => id));
  const title: Row = state.error
    ? [s(`Cannot list the fleets: ${state.error}`, 'bad')]
    : state.searched
      ? [s('No fleet is running on this computer', 'strong')]
      : [s('Looking for fleets', 'muted')];
  const top: Row[] = [[s('Narwhal', 'brand'), s(` ${version}`, 'muted')], title];

  usePress((input, key) => {
    const by = step(input, key);
    const id = items[chosen.at]?.[0];
    if (by !== 0) chosen.move(by);
    else if (input === 't' || input === '8') go({page: 'tools'});
    else if (input === ',') go({page: 'settings'});
    else if (key.return && id === 'start local') go({page: 'deploy', target: 'local', section: 'setup'});
    else if (key.return && id === 'add') go({page: 'add'});
    else if (key.return && id === 'dev demo') go({page: 'ask', mode: 'demo'});
    else if (key.return && id === 'settings') go({page: 'settings'});
    else if (key.return && id?.startsWith('area ')) {
      const areaId = id.slice(5);
      const area = areas.find(a => a.id === areaId);
      if (area?.place) go(resolveCommandPlace(area.place, state));
      else go({page: 'area', area: areaId});
    }
  });

  const list = slice(items.length, chosen.at, inside(rows) - top.length - 4);
  const shown = menu(items.map(([, label, note]) => [label, note]), chosen.at).slice(list.from, list.from + list.size);
  const currentId = items[chosen.at]?.[0] ?? '';
  const footNote =
    currentId === 'start local'
      ? 'Opens the local deploy setup; nothing starts until you select Start'
      : currentId === 'dev demo'
        ? 'Opens the two-phase demo traffic screen'
        : '';
  return (
    <Frame
      path={['narwhal']}
      top={top}
      body={[...shown, ...(list.more ? [extent(list.from, list.size, items.length, 'choices')] : [])]}
      foot={[
        status ? [s(status, 'info')] : [s(footNote, 'muted')],
        hints([[glyph.up(), 'move'], ['enter', 'open'], [',', 'settings'], ['?', 'keys'], ['/', 'find'], ['q', 'quit']]),
      ]}
    />
  );
}
