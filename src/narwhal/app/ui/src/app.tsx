import {useApp, useInput} from 'ink';
import {useEffect, useRef, useState} from 'react';
import {setLook} from './draw.js';
import type {PageProps, Place} from './nav.js';
import {Area} from './pages/area.js';
import {Fleet} from './pages/fleet.js';
import {Find} from './pages/find.js';
import {Home} from './pages/home.js';
import {type Hello, type Link, PROTOCOL, type State} from './protocol.js';

export function App({link}: {link: Link}) {
  const {exit, suspendTerminal} = useApp();
  const [hello, setHello] = useState<Hello | null>(null);
  const [state, setState] = useState<State>({type: 'state', searched: false, fleets: []});
  const [stack, setStack] = useState<Place[]>([{page: 'home'}]);
  const [status, setStatus] = useState('');
  const memory = useRef<Record<string, unknown>>({});
  const resume = useRef<(() => void) | null>(null);

  useEffect(() => {
    link.listen(
      message => {
        if (message.type === 'hello') {
          if (message.protocol !== PROTOCOL) exit(new Error(`protocol ${message.protocol} is not ${PROTOCOL}`));
          setLook(message.look);
          setHello(message);
        } else if (message.type === 'state') setState(message);
        else {
          setStatus(message.status === 0 ? '' : `narwhal ${message.name} stopped with exit status ${message.status}`);
          resume.current?.();
        }
      },
      () => exit(),
    );
    link.send({type: 'ready'});
  }, [link, exit]);

  const here = stack.at(-1)!;
  useInput((input, key) => {
    if (here.page === 'find') return;
    if (input === 'q') exit();
    else if (input === '/' || (key.ctrl && input === 'k')) setStack([...stack, {page: 'find'}]);
  });
  if (!hello) return null;

  const shared = {
    state,
    areas: hello.areas,
    status,
    memory: memory.current,
    say: setStatus,
    back: () => {
      setStatus('');
      setStack(places => (places.length > 1 ? places.slice(0, -1) : places));
    },
    go: (place: Place, replace = false) => {
      setStatus('');
      setStack(places => [...(replace ? places.slice(0, -1) : places), place]);
    },
    run: (name: string) => {
      setStatus('');
      void suspendTerminal(
        () =>
          new Promise<void>(done => {
            resume.current = done;
            link.send({type: 'run', name});
          }),
      );
    },
  } satisfies Omit<PageProps<Place['page']>, 'place'>;
  const key = `${stack.length}:${JSON.stringify({...here, engine: undefined})}`;
  if (here.page === 'fleet') return <Fleet key={key} place={here} {...shared} />;
  if (here.page === 'area') return <Area key={key} place={here} {...shared} />;
  if (here.page === 'find') return <Find key={key} place={here} {...shared} />;
  return <Home key={key} place={here} {...shared} />;
}
