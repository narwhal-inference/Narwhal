import {type Key, useApp, useInput, useStdin, useWindowSize} from 'ink';
import {useCallback, useEffect, useReducer, useRef, useState} from 'react';
import {ACTIONS} from './actions.js';
import {setLook} from './draw.js';
import {type ActOptions, type DensityMode, isCompact, type PageProps, type Place, type Press, Pressed} from './nav.js';
import {Add} from './pages/add.js';
import {Area} from './pages/area.js';
import {Find} from './pages/find.js';
import {Splash, SPLASH_MS} from './pages/splash.js';
import {Start} from './pages/start.js';
import {Tools} from './pages/tools.js';
import {Fleet, Home} from './pages/watch.js';
import {type Area as AreaOf, type Hello, type Link, PROTOCOL, type Ran, type State, type ToolResult, type TunnelItem, type View} from './protocol.js';

const INTERRUPTED = 130;
const commandLabel = (name: string) => (name.startsWith('ssh ') ? name : `narwhal ${name}`);
const outcome = ({name, status}: Ran) =>
  status === 0
    ? ''
    : status === INTERRUPTED
      ? `You stopped ${commandLabel(name)}`
      : `${commandLabel(name)} stopped with exit status ${status}`;

type StdinInternals = NodeJS.ReadableStream & {
  isTTY?: boolean;
  _handle?: {reading?: boolean; readStop?: () => number};
  _readableState?: {reading?: boolean};
};

async function handoffTerminal(
  stdin: NodeJS.ReadableStream,
  suspendTerminal: (fn: () => Promise<void>) => Promise<void>,
  fn: () => Promise<void>,
): Promise<void> {
  const stream = stdin as StdinInternals;
  await suspendTerminal(async () => {
    if (stream._handle?.reading) {
      stream._handle.reading = false;
      stream._handle.readStop?.();
    }
    if (stream._readableState) stream._readableState.reading = false;
    await fn();
  });
  if (stream.isTTY) stream.read(0);
}

export function App({link, splashMs = SPLASH_MS}: {link: Link; splashMs?: number}) {
  const {exit, suspendTerminal} = useApp();
  const {stdin} = useStdin();
  const {columns, rows} = useWindowSize();
  const [hello, setHello] = useState<Hello | null>(null);
  const [areas, setAreas] = useState<AreaOf[] | null>(null);
  const [seen, setSeen] = useState(splashMs === 0);
  const [state, setState] = useState<State>({type: 'state', searched: false, error: '', fleets: []});
  const [stack, setStack] = useState<Place[]>([{page: 'home'}]);
  const [status, setStatus] = useState('');
  const [view, setView] = useState<View | null>(null);
  const [refused, setRefused] = useState('');
  const [busy, setBusy] = useState('');
  const [density, setDensity] = useState<DensityMode>('auto');
  const [toolResult, setToolResult] = useState<ToolResult | null>(null);
  const [tunnels, setTunnels] = useState<TunnelItem[]>([]);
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
        } else if (message.type === 'areas') setAreas(message.areas);
        else if (message.type === 'state') setState(message);
        else if (message.type === 'view') setView(message);
        else if (message.type === 'acted') {
          const {action, engine, summary, error} = message;
          const spec = ACTIONS[action];
          setBusy('');
          setRefused(error ? `${spec?.verb ?? action} ${engine} failed: ${error}` : '');
          setStatus(error ? '' : summary || `${engine} ${spec?.past ?? action}`);
        } else if (message.type === 'tool_result') {
          setBusy('');
          setToolResult(message);
          setTunnels(message.tunnels);
          setRefused(message.ok ? '' : message.error);
          setStatus(message.ok ? message.summary : '');
        } else if (message.type === 'saved') {
          setRefused(message.error);
          if (message.error) return;
          memory.current['home:fleets'] = {id: message.location, at: 0};
          setStack([{page: 'home'}]);
          setStatus(`${message.name} is saved`);
        } else {
          const ranNote = outcome(message);
          if (ranNote) setStatus(ranNote);
          const resumeNow = resume.current;
          resume.current = null;
          resumeNow?.();
        }
      },
      () => exit(),
    );
    link.send({type: 'ready'});
  }, [link, exit]);

  const greeted = hello !== null;
  useEffect(() => {
    if (!greeted || seen) return;
    const timer = setTimeout(() => setSeen(true), splashMs);
    return () => clearTimeout(timer);
  }, [greeted, seen, splashMs]);

  const look = useCallback((fleet: string, engine: string, name: string) => link.send({type: 'view', fleet, engine, name}), [link]);
  const here = stack.at(-1)!;
  const ready = areas !== null && (state.searched || state.error !== '');
  const loading = !seen || !ready;
  useInput((input, key) => {
    keys.current.push([input, key]);
    if (keys.current.length === 1) redraw();
  });
  useEffect(() => {
    const [next] = keys.current;
    if (!next || !hello) return;
    const [input, key] = next;
    const typing = here.page === 'find' || here.page === 'add' || memory.current['asking'] === true;
    if (loading) {
      if (input === 'q') exit();
      else if (!seen) setSeen(true);
    } else if (!typing && input === 'q') exit();
    else if (!typing && (input === '/' || (key.ctrl && input === 'k'))) setStack([...stack, {page: 'find'}]);
    else {
      setStatus('');
      if (here.page !== 'add') setRefused('');
      page.current(input, key);
    }
    keys.current.shift();
    redraw();
  });
  if (!hello) return null;
  if (loading) {
    const engines = state.fleets.reduce((sum, fleet) => sum + fleet.engines.length, 0);
    const count = (value: number, noun: string) => `${value} ${noun}${value === 1 ? '' : 's'}`;
    const note = !state.searched ? 'Looking for fleets' : state.fleets.length === 0 ? 'Ready' : `${count(state.fleets.length, 'fleet')}${engines > 0 ? `, ${count(engines, 'engine')}` : ''}`;
    return <Splash version={hello.version} note={note} still={splashMs === 0} />;
  }

  const shared = {
    state,
    areas,
    version: hello.version,
    status: status || busy,
    density,
    toggleDensity: () => setDensity(prev => (isCompact(prev, columns, rows) ? 'comfortable' : 'compact')),
    view,
    look,
    refused,
    toolResult,
    tunnels,
    act: (action: string, fleet: string, engine: string, options?: ActOptions) => {
      setRefused('');
      setStatus('');
      const label = options?.entry || (engine === '@fleet' ? 'fleet' : engine);
      setBusy(`${ACTIONS[action]?.now ?? action} ${label}`);
      link.send({
        type: 'act',
        action,
        fleet,
        engine,
        ...(options?.entry ? {entry: options.entry} : {}),
        ...(options?.allow_outage ? {allow_outage: true} : {}),
      });
    },
    tool: (name: string, params: Record<string, unknown>, fleet?: string) => {
      setRefused('');
      setStatus('');
      setBusy(`Running ${name.replace('_', ' ')}`);
      link.send({type: 'tool', tool: name, params, ...(fleet ? {fleet} : {})});
    },
    shell: (params: Record<string, unknown>, fleet?: string) => {
      setRefused('');
      setStatus('');
      void handoffTerminal(
        stdin,
        suspendTerminal,
        () =>
          new Promise<void>(done => {
            resume.current = done;
            link.send({type: 'shell', params, ...(fleet ? {fleet} : {})});
          }),
      );
    },
    save: (name: string, location: string) => {
      setRefused('');
      link.send({type: 'save', name, location});
    },
    memory: memory.current,
    say: setStatus,
    back: () => {
      setStatus('');
      memory.current['asking'] = false;
      setStack(places => (places.length > 1 ? places.slice(0, -1) : places));
    },
    go: (place: Place, replace = false) => {
      setStatus('');
      setRefused('');
      memory.current['asking'] = false;
      if (place.page === 'fleet' && place.engine) memory.current[`fleet:${place.fleet}`] = {id: place.engine, at: 0};
      if (place.page === 'area' && place.command) memory.current[`area:${place.area}`] = {id: place.command, at: 0};
      setStack(places => [...(replace ? places.slice(0, -1) : places), place]);
    },
    run: (name: string, fleet?: string) => {
      setStatus('');
      void handoffTerminal(
        stdin,
        suspendTerminal,
        () =>
          new Promise<void>(done => {
            resume.current = done;
            link.send({type: 'run', name, ...(fleet ? {fleet} : {})});
          }),
      );
    },
  } satisfies Omit<PageProps<Place['page']>, 'place'>;
  const key = `${stack.length}:${JSON.stringify(here)}`;
  return (
    <Pressed value={page}>
      {here.page === 'fleet' ? (
        <Fleet key={key} place={here} {...shared} />
      ) : here.page === 'tools' ? (
        <Tools key={key} place={here} {...shared} />
      ) : here.page === 'area' ? (
        <Area key={key} place={here} {...shared} />
      ) : here.page === 'add' ? (
        <Add key={key} place={here} {...shared} />
      ) : here.page === 'find' ? (
        <Find key={key} place={here} {...shared} />
      ) : state.fleets.length === 0 ? (
        <Start key="start" place={here} {...shared} />
      ) : (
        <Home key={key} place={here} {...shared} />
      )}
    </Pressed>
  );
}
