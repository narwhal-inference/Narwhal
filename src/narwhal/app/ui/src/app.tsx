import {type Key, useApp, useInput} from 'ink';
import {useEffect, useReducer, useRef, useState} from 'react';
import {setLook} from './draw.js';
import {type PageProps, type Place, type Press, Pressed} from './nav.js';
import {Area} from './pages/area.js';
import {Fleet} from './pages/fleet.js';
import {Find} from './pages/find.js';
import {Home} from './pages/home.js';
import {type Hello, type Link, PROTOCOL, type Ran, type State} from './protocol.js';

const INTERRUPTED = 130;
const outcome = ({name, status}: Ran) => (status === 0 ? '' : status === INTERRUPTED ? `You stopped narwhal ${name}` : `narwhal ${name} stopped with exit status ${status}`);

export function App({link}: {link: Link}) {
  const {exit, suspendTerminal} = useApp();
  const [hello, setHello] = useState<Hello | null>(null);
  const [state, setState] = useState<State>({type: 'state', searched: false, error: '', fleets: []});
  const [stack, setStack] = useState<Place[]>([{page: 'home'}]);
  const [status, setStatus] = useState('');
  const [, redraw] = useReducer((count: number) => count + 1, 0);
  const memory = useRef<Record<string, unknown>>({});
  const resume = useRef<(() => void) | null>(null);
  const keys = useRef<[string, Key][]>([]);
  const page = useRef<Press>(() => {});

  useEffect(() => {
    link.listen(
      message => {
        if (message.type === 'hello') {
          if (message.protocol !== PROTOCOL) exit(new Error(`protocol ${message.protocol} is not ${PROTOCOL}`));
          setLook(message.look);
          setHello(message);
        } else if (message.type === 'state') setState(message);
        else {
          setStatus(outcome(message));
          resume.current?.();
        }
      },
      () => exit(),
    );
    link.send({type: 'ready'});
  }, [link, exit]);

  const here = stack.at(-1)!;
  useInput((input, key) => {
    keys.current.push([input, key]);
    if (keys.current.length === 1) redraw();
  });
  useEffect(() => {
    const [next] = keys.current;
    if (!next || !hello) return;
    const [input, key] = next;
    if (here.page !== 'find' && input === 'q') exit();
    else if (here.page !== 'find' && (input === '/' || (key.ctrl && input === 'k'))) setStack([...stack, {page: 'find'}]);
    else page.current(input, key);
    keys.current.shift();
    redraw();
  });
  if (!hello) return null;

  const shared = {
    state,
    areas: hello.areas,
    version: hello.version,
    status,
    memory: memory.current,
    say: setStatus,
    back: () => {
      setStatus('');
      setStack(places => (places.length > 1 ? places.slice(0, -1) : places));
    },
    go: (place: Place, replace = false) => {
      setStatus('');
      if (place.page === 'fleet' && place.engine) memory.current[`fleet:${place.fleet}`] = {id: place.engine, at: 0};
      if (place.page === 'area' && place.command) memory.current[`area:${place.area}`] = {id: place.command, at: 0};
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
  const key = `${stack.length}:${JSON.stringify(here)}`;
  return (
    <Pressed value={page}>
      {here.page === 'fleet' ? (
        <Fleet key={key} place={here} {...shared} />
      ) : here.page === 'area' ? (
        <Area key={key} place={here} {...shared} />
      ) : here.page === 'find' ? (
        <Find key={key} place={here} {...shared} />
      ) : (
        <Home key={key} place={here} {...shared} />
      )}
    </Pressed>
  );
}
