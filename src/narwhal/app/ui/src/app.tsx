import {type Key, useApp, useInput, useStdin, useWindowSize} from 'ink';
import {useCallback, useEffect, useReducer, useRef, useState} from 'react';
import {ACTIONS} from './actions.js';
import {setLook} from './draw.js';
import {
  type ActOptions,
  type ChatTurn,
  type DensityMode,
  isCompact,
  type PageProps,
  type Place,
  type Press,
  Pressed,
  resolveCommandPlace,
} from './nav.js';
import {Add} from './pages/add.js';
import {Area} from './pages/area.js';
import {Ask} from './pages/ask.js';
import {Deploy} from './pages/deploy.js';
import {Find} from './pages/find.js';
import {Diagnose, Measure} from './pages/forms.js';
import {Help} from './pages/help.js';
import {Requests} from './pages/requests.js';
import {Settings} from './pages/settings.js';
import {Splash, SPLASH_MS} from './pages/splash.js';
import {Start} from './pages/start.js';
import {Tools} from './pages/tools.js';
import {Fleet, Home} from './pages/watch.js';
import {
  type AppDefaults,
  type Area as AreaOf,
  type DemoStatus,
  type DeployProgress,
  type DeployResult,
  type Hello,
  type JobItem,
  type JournalResult,
  type Link,
  PROTOCOL,
  type Ran,
  type SettingsState,
  type State,
  type ToolResult,
  type TunnelItem,
  type View,
} from './protocol.js';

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

const DEFAULT_DEFAULTS: AppDefaults = {
  default_template: 'reference-v1.json',
  served_name: 'narwhal-tiny',
  engine_count: 4,
  port_base: 8000,
  start_note: 'narwhal-tiny on 4 engines',
  templates: [{name: 'reference-v1.json', model: 'narwhal-tiny', engines: 4, direct: false}],
  backends: [],
  default_backend: '',
  cards: [],
  workspace_cards: [],
  workspace_fleets: [],
  workspace_traces: [],
};

const DEFAULT_SETTINGS: SettingsState = {
  path: '~/.config/narwhal/settings.json',
  saved: {theme: 'auto', density: 'auto', window_s: 30, default_fleet: ''},
  effective: {theme: 'auto', density: 'auto', window_s: 30, default_fleet: ''},
  overrides: {},
};

function resolveInitialPlace(raw: Record<string, unknown>, currentState: State): Place {
  const page = String(raw['page'] ?? '');
  if (page === 'fleet' && typeof raw['fleet'] === 'string') {
    return {
      page: 'fleet',
      fleet: raw['fleet'],
      name: typeof raw['name'] === 'string' && raw['name'] ? raw['name'] : raw['fleet'],
      ...(typeof raw['tab'] === 'number' ? {tab: raw['tab']} : {}),
      ...(typeof raw['action'] === 'string' ? {action: raw['action']} : {}),
    };
  }
  if (page === 'ask') {
    return {
      page: 'ask',
      mode: raw['mode'] === 'demo' ? 'demo' : 'chat',
      ...(typeof raw['fleet'] === 'string' ? {fleet: raw['fleet']} : {}),
      ...(typeof raw['maxTokens'] === 'number' ? {maxTokens: raw['maxTokens']} : {}),
      ...(typeof raw['demoSeconds'] === 'number' ? {demoSeconds: raw['demoSeconds']} : {}),
      ...(typeof raw['demoConcurrency'] === 'number' ? {demoConcurrency: raw['demoConcurrency']} : {}),
      ...(raw['autoStartDemo'] === true ? {autoStartDemo: true} : {}),
      ...(Array.isArray(raw['endpointFleets']) ? {endpointFleets: raw['endpointFleets'].map(String)} : {}),
    };
  }
  if (page === 'requests') {
    const flt = raw['filter'];
    const filter = flt === 'slow' || flt === 'failed' || flt === 'retried' || flt === 'summary' ? flt : 'recent';
    return {
      page: 'requests',
      filter,
      ...(typeof raw['fleet'] === 'string' ? {fleet: raw['fleet']} : {}),
    };
  }
  if (page === 'measure') {
    const preset =
      raw['preset'] && typeof raw['preset'] === 'object' ? (raw['preset'] as Record<string, string>) : undefined;
    return {
      page: 'measure',
      form: typeof raw['form'] === 'string' ? raw['form'] : 'what-if',
      ...(preset ? {preset} : {}),
    };
  }
  if (page === 'diagnose') {
    const preset =
      raw['preset'] && typeof raw['preset'] === 'object' ? (raw['preset'] as Record<string, string>) : undefined;
    return {
      page: 'diagnose',
      form: typeof raw['form'] === 'string' ? raw['form'] : 'doctor',
      ...(preset ? {preset} : {}),
    };
  }
  return resolveCommandPlace(raw, currentState);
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
  const [defaults, setDefaults] = useState<AppDefaults>(DEFAULT_DEFAULTS);
  const [settings, setSettings] = useState<SettingsState>(DEFAULT_SETTINGS);
  const [toolResult, setToolResult] = useState<ToolResult | null>(null);
  const [tunnels, setTunnels] = useState<TunnelItem[]>([]);
  const [deployResult, setDeployResult] = useState<DeployResult | null>(null);
  const [deployProgress, setDeployProgress] = useState<DeployProgress | null>(null);
  const [chatTurns, setChatTurns] = useState<ChatTurn[]>([]);
  const [demoStatus, setDemoStatus] = useState<DemoStatus | null>(null);
  const [journalResult, setJournalResult] = useState<JournalResult | null>(null);
  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [, redraw] = useReducer((count: number) => count + 1, 0);
  const memory = useRef<Record<string, unknown>>({});
  const resume = useRef<(() => void) | null>(null);
  const keys = useRef<[string, Key][]>([]);
  const page = useRef<Press>(() => {});
  const turnSeq = useRef(0);
  const activeTurnId = useRef('');
  const appliedInitial = useRef(false);
  const appliedDefaultFleet = useRef(false);

  useEffect(() => {
    link.listen(
      message => {
        if (message.type === 'hello') {
          if (message.protocol !== PROTOCOL) exit(new Error(`protocol ${message.protocol} is not ${PROTOCOL}`));
          setLook(message.look);
          if (message.defaults) setDefaults(message.defaults);
          if (message.settings) {
            setSettings(message.settings);
            setDensity(message.settings.effective.density);
          }
          if (message.initial) {
            setSeen(true);
          }
          setHello(message);
        } else if (message.type === 'areas') {
          setAreas(message.areas);
        } else if (message.type === 'state') {
          setState(message);
        } else if (message.type === 'view') {
          setView(message);
        } else if (message.type === 'acted') {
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
        } else if (message.type === 'deploy_result') {
          setBusy('');
          setDeployResult(message);
          setRefused(message.ok ? '' : message.error);
          setStatus(message.ok ? message.summary : '');
        } else if (message.type === 'deploy_progress') {
          setDeployProgress(message);
          setBusy(message.running ? message.summary : '');
          if (!message.running) {
            setRefused(message.ok ? '' : message.failure_cause || message.summary);
            setStatus(message.ok ? message.summary : '');
          }
        } else if (message.type === 'ask_chunk') {
          setChatTurns(prev =>
            prev.map(turn =>
              turn.id !== message.turn_id
                ? turn
                : message.kind === 'reasoning'
                  ? {...turn, reasoning: turn.reasoning + message.text}
                  : {...turn, reply: turn.reply + message.text},
            ),
          );
        } else if (message.type === 'ask_done') {
          if (activeTurnId.current === message.turn_id) activeTurnId.current = '';
          setChatTurns(prev =>
            prev.map(turn =>
              turn.id !== message.turn_id
                ? turn
                : {
                    ...turn,
                    streaming: false,
                    cancelled: message.cancelled,
                    error: message.error,
                    reply: message.reply || turn.reply,
                    reasoning: message.reasoning || turn.reasoning,
                    done: message,
                  },
            ),
          );
        } else if (message.type === 'demo_status') {
          setDemoStatus(message);
          if (message.error) setRefused(message.error);
        } else if (message.type === 'journal_result') {
          setJournalResult(message);
        } else if (message.type === 'job_state') {
          setJobs(message.jobs);
          if (message.error) setRefused(message.error);
          else if (message.latest && message.latest.state === 'done') setStatus(message.latest.summary);
          else if (message.latest && message.latest.state === 'failed') setRefused(message.latest.error);
        } else if (message.type === 'settings') {
          setLook(message.look);
          setSettings(message.settings);
          setDensity(message.settings.effective.density);
          setRefused(message.error);
          if (!message.error) setStatus('Saved settings');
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

  useEffect(() => {
    if (!hello || !(state.searched || state.error !== '')) return;
    if (hello.initial && !appliedInitial.current) {
      appliedInitial.current = true;
      const resolved = resolveInitialPlace(hello.initial, state);
      if (resolved.page !== 'home') {
        setStack([{page: 'home'}, resolved]);
      }
    }
  }, [hello, state]);

  const greeted = hello !== null;
  useEffect(() => {
    if (!greeted || seen) return;
    const timer = setTimeout(() => setSeen(true), splashMs);
    return () => clearTimeout(timer);
  }, [greeted, seen, splashMs]);

  const look = useCallback(
    (fleet: string, engine: string, name: string) => link.send({type: 'view', fleet, engine, name}),
    [link],
  );
  const here = stack.at(-1)!;
  const ready = areas !== null && (state.searched || state.error !== '') && (!hello?.initial || appliedInitial.current);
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
    else if (!typing && input === '?' && here.page !== 'help') setStack([...stack, {page: 'help'}]);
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
    const note = !state.searched
      ? 'Looking for fleets'
      : state.fleets.length === 0
        ? 'Ready'
        : `${count(state.fleets.length, 'fleet')}${engines > 0 ? `, ${count(engines, 'engine')}` : ''}`;
    return <Splash version={hello.version} note={note} still={splashMs === 0} />;
  }

  if (!appliedDefaultFleet.current && state.searched && state.fleets.length > 0) {
    appliedDefaultFleet.current = true;
    const pref = settings.effective.default_fleet;
    if (pref && !memory.current['home:fleets']) {
      const match = state.fleets.find(f => f.name === pref || f.location === pref);
      if (match) memory.current['home:fleets'] = {id: match.location, at: 0};
    }
  }

  const shared = {
    state,
    areas,
    version: hello.version,
    status: status || busy,
    density,
    toggleDensity: () => setDensity(prev => (isCompact(prev, columns, rows) ? 'comfortable' : 'compact')),
    defaults,
    settings,
    saveSettings: (params: Record<string, unknown>) => {
      setRefused('');
      link.send({type: 'settings_save', params});
    },
    view,
    look,
    refused,
    toolResult,
    tunnels,
    deployResult,
    deployProgress,
    chatTurns,
    sendAsk: (fleet: string, prompt: string, maxTokens: number) => {
      turnSeq.current += 1;
      const turnId = `t${turnSeq.current}`;
      activeTurnId.current = turnId;
      const historyMessages = chatTurns
        .filter(t => !t.cancelled && !t.error && t.reply)
        .flatMap(t => [
          {role: 'user', content: t.prompt},
          {role: 'assistant', content: t.reply},
        ]);
      const nextTurn: ChatTurn = {
        id: turnId,
        prompt,
        reasoning: '',
        reply: '',
        streaming: true,
        cancelled: false,
        error: '',
        done: null,
      };
      setChatTurns(prev => [...prev, nextTurn]);
      link.send({
        type: 'ask_send',
        turn_id: turnId,
        fleet,
        messages: [...historyMessages, {role: 'user', content: prompt}],
        max_tokens: maxTokens,
      });
    },
    cancelAsk: () => {
      if (activeTurnId.current) {
        link.send({type: 'ask_cancel', turn_id: activeTurnId.current});
      }
    },
    clearChat: () => {
      setChatTurns([]);
    },
    demoStatus,
    journalResult,
    jobs,
    startJob: (form: string, params: Record<string, unknown>, fleet?: string) => {
      setRefused('');
      setStatus('');
      link.send({type: 'job_start', form, params, ...(fleet ? {fleet} : {})});
    },
    cancelJob: (id: string) => {
      link.send({type: 'job_cancel', id});
    },
    link,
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
      ) : here.page === 'deploy' ? (
        <Deploy key={key} place={here} {...shared} />
      ) : here.page === 'ask' ? (
        <Ask key={key} place={here} {...shared} />
      ) : here.page === 'requests' ? (
        <Requests key={key} place={here} {...shared} />
      ) : here.page === 'measure' ? (
        <Measure key={key} place={here} {...shared} />
      ) : here.page === 'diagnose' ? (
        <Diagnose key={key} place={here} {...shared} />
      ) : here.page === 'settings' ? (
        <Settings key={key} place={here} {...shared} />
      ) : here.page === 'help' ? (
        <Help key={key} place={here} {...shared} />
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
