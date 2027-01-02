import {useWindowSize} from 'ink';
import {useEffect, useReducer} from 'react';
import {across, ascii, bodyRoom, extent, Frame, glyph, hints, type Row, s, wrap} from '../draw.js';
import {clamp, isCompact, type PageProps, usePress} from '../nav.js';

const SECTIONS = ['Setup', 'Stages', 'Roll & SSH', 'Endpoint'] as const;
type Section = 0 | 1 | 2 | 3;

const TARGET_NOTES: Record<'local' | 'ssh' | 'kubernetes', string> = {
  local: 'run a workstation fleet on this computer from an installed dev template',
  ssh: 'inspect GPU hosts over SSH and write narwhal-fleet.yaml and a mode-0600 secrets file',
  kubernetes: 'write a cluster NarwhalFleet manifest reconciled by the Kubernetes controller',
};

type DeployMemory = {
  section: Section;
  cursor: number;
  editing: boolean;
  scroll: number;
  confirm: {op: string; label: string; warn: string; choice: 'cancel' | 'confirm'} | null;
  queriedEndpoint: boolean;
  target: 'local' | 'ssh' | 'kubernetes';
  // Local setup
  template: string;
  localRun: string;
  fleetName: string;
  engineCount: string;
  portBase: string;
  accelerator: string;
  localModel: string;
  alongside: boolean;
  // SSH & K8s setup
  out: string;
  hosts: string;
  knownHosts: string;
  remoteModel: string;
  sshName: string;
  namespace: string;
  modelClaim: string;
  engines: string;
  nodes: string;
  backend: string;
  transport: string;
  gpusPerEngine: string;
  interfaceName: string;
  jump: string;
  routerPair: boolean;
  engineKey: boolean;
  force: boolean;
  warmStandby: boolean;
  warmStandbySize: string;
  autoscale: boolean;
  minEngines: string;
  maxEngines: string;
  nodeRoles: string;
  nodePins: string;
  // Stages & ops
  logStage: string;
  logRole: string;
  deleteDown: boolean;
  batchSize: string;
  releaseManifest: string;
  skipSignature: boolean;
  // Endpoint & saved fleets
  addName: string;
  addLocation: string;
  addUrl: string;
  forgetName: string;
  epFleets: string;
  epBind: string;
  epUrls: string;
};

type Control =
  | {kind: 'choice'; key: keyof DeployMemory; label: string; choices: [val: string, note: string][]}
  | {kind: 'field'; key: keyof DeployMemory; label: string; help: string}
  | {kind: 'toggle'; key: keyof DeployMemory; label: string; help: string}
  | {kind: 'action'; id: string; label: string; note: string; warn?: string};

function sectionTabs(active: Section): Row {
  return SECTIONS.flatMap((name, idx): Row => {
    const gap = s(idx === 0 ? '' : '  ');
    return idx === active
      ? [gap, s(` ${idx + 1} ${name} `, 'prefill_pill')]
      : [gap, s(`${idx + 1}`, 'keycap'), s(` ${name}`, 'muted')];
  });
}

function quoteArg(val: string): string {
  return /^[A-Za-z0-9_./:@=-]+$/.test(val) ? val : `'${val.replace(/'/g, "'\\''")}'`;
}

function buildInitPreview(held: DeployMemory): string {
  const parts = ['narwhal', 'deploy', 'init', '--target', held.target];
  if (held.target === 'local') {
    if (held.localRun && held.localRun !== 'runs/dev') parts.push('--run', quoteArg(held.localRun));
    if (held.template) parts.push('--template', quoteArg(held.template));
    if (held.engineCount.trim()) parts.push('--engine-count', quoteArg(held.engineCount.trim()));
    if (held.portBase.trim()) parts.push('--port-base', quoteArg(held.portBase.trim()));
    if (held.accelerator && held.accelerator !== 'auto') parts.push('--accelerator', quoteArg(held.accelerator));
    if (held.localModel.trim()) parts.push('--model', quoteArg(held.localModel.trim()));
    return parts.join(' ');
  }
  if (held.out && held.out !== 'narwhal-fleet.yaml') parts.push('--out', quoteArg(held.out));
  if (held.target === 'kubernetes') {
    if (held.namespace && held.namespace !== 'narwhal') parts.push('--namespace', quoteArg(held.namespace));
    if (held.remoteModel.trim()) parts.push('--model', quoteArg(held.remoteModel.trim()));
    if (held.modelClaim && held.modelClaim !== 'models') parts.push('--model-claim', quoteArg(held.modelClaim));
    if (held.nodes.trim()) parts.push('--node', quoteArg(held.nodes.trim()));
    else if (held.engines.trim()) parts.push('--engines', quoteArg(held.engines.trim()));
    if (held.force) parts.push('--force');
  } else {
    if (held.hosts.trim()) parts.push('--hosts', quoteArg(held.hosts.trim()));
    if (held.knownHosts.trim()) parts.push('--known-hosts', quoteArg(held.knownHosts.trim()));
    if (held.remoteModel.trim()) parts.push('--model', quoteArg(held.remoteModel.trim()));
    if (held.sshName && held.sshName !== 'first-fleet') parts.push('--name', quoteArg(held.sshName));
    if (held.jump.trim()) parts.push('--jump', quoteArg(held.jump.trim()));
    if (held.interfaceName.trim()) parts.push('--interface', quoteArg(held.interfaceName.trim()));
    if (held.routerPair) parts.push('--router-pair');
    if (held.engineKey) parts.push('--engine-key');
  }
  if (held.backend && held.backend !== 'auto') parts.push('--backend', quoteArg(held.backend));
  if (held.transport && held.transport !== 'auto') parts.push('--transport', quoteArg(held.transport));
  if (held.gpusPerEngine.trim()) parts.push('--gpus-per-engine', quoteArg(held.gpusPerEngine.trim()));
  if (held.warmStandby) {
    parts.push('--warm-standby', '--warm-standby-size-limit', quoteArg(held.warmStandbySize || '64Gi'));
  }
  if (held.autoscale) {
    parts.push('--autoscale', '--min-engines', quoteArg(held.minEngines || '2'), '--max-engines', quoteArg(held.maxEngines || '8'));
  }
  return parts.join(' ');
}

export function Deploy(props: PageProps<'deploy'>) {
  const {place, defaults, status, refused, density, toggleDensity, back, deployResult, deployProgress, link, memory} = props;
  const {columns, rows} = useWindowSize();
  const width = across(columns);
  const compact = isCompact(density, columns, rows);
  const [, redraw] = useReducer((c: number) => c + 1, 0);

  const sectionFromPlace = (sec?: string): Section =>
    sec === 'stages' ? 1 : sec === 'ops' ? 2 : sec === 'endpoint' ? 3 : 0;

  const held = (memory['deploy:state'] ??= {
    section: sectionFromPlace(place.section),
    cursor: 0,
    editing: false,
    scroll: 0,
    confirm: null,
    queriedEndpoint: false,
    target: place.target ?? 'local',
    template: defaults.default_template || 'reference-v1.json',
    localRun: 'runs/dev',
    fleetName: '',
    engineCount: '',
    portBase: '',
    accelerator: 'auto',
    localModel: '',
    alongside: false,
    out: 'narwhal-fleet.yaml',
    hosts: '',
    knownHosts: '~/.ssh/known_hosts',
    remoteModel: '',
    sshName: 'first-fleet',
    namespace: 'narwhal',
    modelClaim: 'models',
    engines: '',
    nodes: '',
    backend: 'auto',
    transport: 'auto',
    gpusPerEngine: '',
    interfaceName: '',
    jump: '',
    routerPair: false,
    engineKey: false,
    force: false,
    warmStandby: false,
    warmStandbySize: '64Gi',
    autoscale: false,
    minEngines: '2',
    maxEngines: '8',
    nodeRoles: '',
    nodePins: '',
    logStage: '',
    logRole: '',
    deleteDown: false,
    batchSize: '',
    releaseManifest: '',
    skipSignature: false,
    addName: '',
    addLocation: '',
    addUrl: '',
    forgetName: '',
    epFleets: '',
    epBind: '127.0.0.1:8080',
    epUrls: '',
  } satisfies DeployMemory) as DeployMemory;

  useEffect(() => {
    if (place.section) held.section = sectionFromPlace(place.section);
    if (place.target) held.target = place.target;
    redraw();
  }, [place.section, place.target]);

  useEffect(() => {
    if (held.section === 3 && !held.queriedEndpoint) {
      held.queriedEndpoint = true;
      link.send({type: 'deploy', op: 'fleets_list', params: {}});
    }
  }, [held.section, link]);

  memory['asking'] = held.editing || held.confirm !== null;

  const templateChoices: [string, string][] = defaults.templates.map(t => [
    t.name,
    `${t.model} on ${t.engines} ${t.engines === 1 ? 'engine' : 'engines'} (${t.direct ? 'direct binary' : 'launched'})`,
  ]);
  const backendChoices: [string, string][] = [
    ['auto', `use default backend (${defaults.default_backend})`],
    ...defaults.backends.map((b): [string, string] => [b, `serve engines with the ${b} backend`]),
  ];
  const transportChoices: [string, string][] = [
    ['auto', 'derive RDMA when active HCAs exist, otherwise TCP'],
    ['ucx_tcp', 'transfer KV blocks over TCP sockets'],
    ['ucx_rdma', 'transfer KV blocks over InfiniBand or RoCE RDMA verbs'],
  ];

  const payload = (): Record<string, unknown> => ({
    target: held.target,
    template: held.template,
    run: held.target === 'local' ? held.localRun : '',
    fleet_name: held.fleetName,
    engine_count: held.engineCount,
    port_base: held.portBase,
    accelerator: held.accelerator === 'auto' ? '' : held.accelerator,
    model: held.target === 'local' ? held.localModel : held.remoteModel,
    alongside: held.alongside,
    out: held.out,
    fleet: held.out,
    hosts: held.hosts,
    known_hosts: held.knownHosts,
    name: held.sshName,
    namespace: held.namespace,
    model_claim: held.modelClaim,
    engines: held.engines,
    nodes: held.nodes,
    backend: held.backend,
    transport: held.transport,
    gpus_per_engine: held.gpusPerEngine,
    interface: held.interfaceName,
    jump: held.jump,
    router_pair: held.routerPair,
    engine_key: held.engineKey,
    force: held.force,
    warm_standby: held.warmStandby,
    warm_standby_size_limit: held.warmStandbySize,
    autoscale: held.autoscale,
    min_engines: held.minEngines,
    max_engines: held.maxEngines,
    node_roles: held.nodeRoles,
    node_pins: held.nodePins,
    stage: held.logStage,
    role: held.logRole,
    delete: held.deleteDown,
    batch_size: held.batchSize,
    release_manifest: held.releaseManifest,
    skip_signature_check: held.skipSignature,
  });

  const controlsFor = (sec: Section): Control[] => {
    if (sec === 0) {
      const targetCtrl: Control = {
        kind: 'choice',
        key: 'target',
        label: 'target',
        choices: [
          ['local', TARGET_NOTES.local],
          ['ssh', TARGET_NOTES.ssh],
          ['kubernetes', TARGET_NOTES.kubernetes],
        ],
      };
      if (held.target === 'local') {
        return [
          targetCtrl,
          {kind: 'choice', key: 'template', label: 'template', choices: templateChoices},
          {kind: 'field', key: 'localRun', label: 'run dir', help: 'local run directory holding fleet.yaml and logs'},
          {kind: 'field', key: 'fleetName', label: 'save name', help: 'optional fleet name to add to Home when started'},
          {kind: 'field', key: 'engineCount', label: 'engines', help: 'optional engine count override (blank uses template)'},
          {kind: 'field', key: 'portBase', label: 'port base', help: 'optional router port base override (blank uses template)'},
          {
            kind: 'choice',
            key: 'accelerator',
            label: 'accelerator',
            choices: [
              ['auto', 'select best local accelerator build automatically'],
              ['cuda', 'use pinned CUDA GPU engine build'],
              ['metal', 'use pinned Apple Metal engine build'],
              ['cpu', 'use CPU engine build'],
            ],
          },
          {kind: 'field', key: 'localModel', label: 'model path', help: 'optional local checkpoint override'},
          {kind: 'toggle', key: 'alongside', label: 'alongside', help: 'allow running beside an existing local fleet'},
          {kind: 'action', id: 'init', label: 'Write fleet file', note: 'write fleet.yaml without starting any process'},
          {kind: 'action', id: 'plan', label: 'Plan stages', note: 'preview stages without starting any process'},
          {
            kind: 'action',
            id: 'start',
            label: 'Start',
            note: 'execute stages and add fleet to Home when ready',
            warn: `Start local fleet in ${held.localRun}?`,
          },
        ];
      }
      if (held.target === 'kubernetes') {
        return [
          targetCtrl,
          {kind: 'field', key: 'out', label: 'fleet file', help: 'output NarwhalFleet YAML path'},
          {kind: 'field', key: 'namespace', label: 'namespace', help: 'Kubernetes DNS-label namespace'},
          {kind: 'field', key: 'remoteModel', label: 'model', help: 'served model name or hf:// / s3:// source'},
          {kind: 'field', key: 'modelClaim', label: 'model PVC', help: 'PersistentVolumeClaim holding staged weights'},
          {kind: 'field', key: 'engines', label: 'node count', help: 'optional engine count (blank derives from GPU nodes)'},
          {kind: 'field', key: 'nodes', label: 'nodes', help: 'optional comma-separated node DNS names'},
          {kind: 'choice', key: 'backend', label: 'backend', choices: backendChoices},
          {kind: 'choice', key: 'transport', label: 'transport', choices: transportChoices},
          {kind: 'field', key: 'gpusPerEngine', label: 'GPUs/engine', help: 'optional tensor-parallel GPUs per engine'},
          {kind: 'toggle', key: 'warmStandby', label: 'warm standby', help: 'cache checkpoints in host RAM'},
          ...(held.warmStandby
            ? [{kind: 'field', key: 'warmStandbySize', label: 'standby size', help: 'tmpfs size limit such as 64Gi'} as Control]
            : []),
          {kind: 'toggle', key: 'autoscale', label: 'autoscale', help: 'reconcile swing engines from router demand'},
          ...(held.autoscale
            ? [
                {kind: 'field', key: 'minEngines', label: 'min engines', help: 'minimum active engines'} as Control,
                {kind: 'field', key: 'maxEngines', label: 'max engines', help: 'maximum active engines'} as Control,
              ]
            : []),
          {kind: 'toggle', key: 'force', label: 'overwrite', help: 'allow replacing an existing manifest'},
          {kind: 'action', id: 'init', label: 'Write fleet file', note: 'write NarwhalFleet YAML without starting'},
          {kind: 'action', id: 'plan', label: 'Plan stages', note: 'preview Kubernetes reconciliation plan'},
          {
            kind: 'action',
            id: 'start',
            label: 'Start',
            note: 'apply manifest and follow cluster stages',
            warn: `Apply ${held.out} and run Kubernetes deployment stages?`,
          },
        ];
      }
      return [
        targetCtrl,
        {kind: 'field', key: 'out', label: 'fleet file', help: 'output NarwhalFleet YAML path'},
        {kind: 'field', key: 'hosts', label: 'SSH hosts', help: 'comma-separated SSH destinations (e.g. deploy@gpu-1)'},
        {kind: 'field', key: 'knownHosts', label: 'known_hosts', help: 'SSH known_hosts file with host public keys'},
        {kind: 'field', key: 'remoteModel', label: 'model', help: 'checkpoint path on hosts or hf:// / s3:// URL'},
        {kind: 'field', key: 'sshName', label: 'fleet label', help: 'monitoring fleet label and run folder name'},
        {kind: 'choice', key: 'backend', label: 'backend', choices: backendChoices},
        {kind: 'choice', key: 'transport', label: 'transport', choices: transportChoices},
        {kind: 'field', key: 'gpusPerEngine', label: 'GPUs/engine', help: 'optional GPUs per engine'},
        {kind: 'field', key: 'interfaceName', label: 'interface', help: 'optional fabric network interface'},
        {kind: 'field', key: 'jump', label: 'SSH jump', help: 'optional bastion user@host'},
        {kind: 'toggle', key: 'routerPair', label: 'router pair', help: 'configure primary/standby routers + HAProxy + witness'},
        {kind: 'toggle', key: 'engineKey', label: 'engine key', help: 'generate engineKey in mode-0600 secrets file'},
        {kind: 'toggle', key: 'warmStandby', label: 'warm standby', help: 'cache checkpoints in host RAM'},
        ...(held.warmStandby
          ? [{kind: 'field', key: 'warmStandbySize', label: 'standby size', help: 'tmpfs size limit such as 64Gi'} as Control]
          : []),
        {kind: 'toggle', key: 'autoscale', label: 'autoscale', help: 'enable demand-driven engine scaling'},
        ...(held.autoscale
          ? [
              {kind: 'field', key: 'minEngines', label: 'min engines', help: 'minimum active engines'} as Control,
              {kind: 'field', key: 'maxEngines', label: 'max engines', help: 'maximum active engines'} as Control,
            ]
          : []),
        {kind: 'action', id: 'init', label: 'Write fleet file', note: 'inspect hosts and write fleet + secrets files'},
        {kind: 'action', id: 'plan', label: 'Plan stages', note: 'preview SSH stage graph without starting'},
        {
          kind: 'action',
          id: 'start',
          label: 'Start',
          note: 'execute SSH deployment stages',
          warn: `Execute SSH deployment stages for ${held.out}?`,
        },
      ];
    }
    if (sec === 1) {
      const canResume = Boolean(deployProgress?.can_resume);
      return [
        {
          kind: 'choice',
          key: 'target',
          label: 'target',
          choices: [
            ['local', TARGET_NOTES.local],
            ['ssh', TARGET_NOTES.ssh],
            ['kubernetes', TARGET_NOTES.kubernetes],
          ],
        },
        ...(held.target === 'local'
          ? [{kind: 'field', key: 'localRun', label: 'run dir', help: 'local run directory'} as Control]
          : [{kind: 'field', key: 'out', label: 'fleet file', help: 'NarwhalFleet YAML manifest'} as Control]),
        {kind: 'field', key: 'fleetName', label: 'save name', help: 'optional fleet name to register on Home'},
        {kind: 'field', key: 'logStage', label: 'log stage', help: 'optional stage name filter for deploy logs'},
        {kind: 'field', key: 'logRole', label: 'log role', help: 'optional role filter (router, engine-1)'},
        {kind: 'action', id: 'plan', label: 'Plan stages (deploy plan)', note: 'preview stages that will run or be reused'},
        ...(canResume
          ? [
              {
                kind: 'action',
                id: 'resume',
                label: 'Resume from failed stage',
                note: 'resume deploy run from the failed stage',
                warn: 'Resume deployment from the failed stage?',
              } as Control,
            ]
          : []),
        {
          kind: 'action',
          id: 'start',
          label: canResume ? 'Run stages again (Start)' : 'Start (deploy run)',
          note: 'execute stage graph and monitor progress',
          warn: 'Start deployment stages (deploy run)?',
        },
        {kind: 'action', id: 'status', label: 'Check status (deploy status)', note: 'inspect recorded stages and live checks'},
        {kind: 'action', id: 'logs', label: 'Read logs (deploy logs)', note: 'read redacted stage or container logs'},
        {kind: 'toggle', key: 'deleteDown', label: 'delete dir', help: 'remove run directory or cluster resource on down'},
        {
          kind: 'action',
          id: 'down',
          label: 'Stop fleet (deploy down)',
          note: 'stop running processes or cluster workload',
          warn: held.deleteDown ? 'Stop this fleet and delete its run directory?' : 'Stop this fleet?',
        },
      ];
    }
    if (sec === 2) {
      return [
        {
          kind: 'choice',
          key: 'target',
          label: 'target',
          choices: [
            ['ssh', 'SSH multi-host deployment'],
            ['kubernetes', 'Kubernetes cluster deployment (roll only)'],
          ],
        },
        {kind: 'field', key: 'out', label: 'fleet file', help: 'NarwhalFleet YAML manifest'},
        {kind: 'field', key: 'batchSize', label: 'batch size', help: 'optional engines rolled per wave'},
        {kind: 'field', key: 'releaseManifest', label: 'manifest', help: 'optional local narwhal-release-manifest.json'},
        {kind: 'toggle', key: 'skipSignature', label: 'unsigned', help: 'skip cosign signature check on local manifest'},
        {
          kind: 'action',
          id: 'roll',
          label: 'Roll upgrade (deploy roll)',
          note: 'drain and upgrade engines in waves',
          warn: `Run rolling upgrade across ${held.out}?`,
        },
        {kind: 'action', id: 'discover', label: 'Discover hardware (deploy discover)', note: 'probe SSH GPUs, topology, and interfaces'},
        {kind: 'action', id: 'access', label: 'Verify SSH access (deploy access)', note: 'check non-interactive SSH login and Docker'},
        {
          kind: 'action',
          id: 'transfer-measure',
          label: 'Measure KV transfer (deploy transfer-measure)',
          note: 'benchmark cross-engine KV transfer throughput',
          warn: `Send KV transfer measurement probes across ${held.out}?`,
        },
        {kind: 'action', id: 'cache-groups', label: 'Inspect cache groups (deploy cache-groups)', note: 'derive prefix-cache locality groups'},
        {
          kind: 'action',
          id: 'fabric',
          label: 'Measure fabric (deploy fabric)',
          note: 'run RDMA/TCP fabric bandwidth gate across SSH hosts',
          warn: `Run active network fabric benchmark across ${held.out}?`,
        },
      ];
    }
    return [
      {kind: 'action', id: 'fleets_list', label: 'Refresh fleets & endpoint status', note: 'narwhal fleets list / fleets endpoint status'},
      {kind: 'field', key: 'addName', label: 'save name', help: 'lowercase fleet name (e.g. prod-west)'},
      {kind: 'field', key: 'addLocation', label: 'location', help: 'run dir, HOST:DIR, or narwhal-fleet.yaml'},
      {kind: 'field', key: 'addUrl', label: 'client URL', help: 'optional HTTP(S) client URL for SSH/K8s fleet'},
      {kind: 'action', id: 'fleets_add', label: 'Save fleet (fleets add)', note: 'add named fleet to registry'},
      {kind: 'field', key: 'forgetName', label: 'forget name', help: 'saved fleet name to remove (fleet keeps running)'},
      {kind: 'action', id: 'fleets_forget', label: 'Forget fleet (fleets forget)', note: 'delete saved name from registry'},
      {kind: 'field', key: 'epFleets', label: 'balance', help: 'comma-separated saved fleet names (blank = all)'},
      {kind: 'field', key: 'epBind', label: 'bind addr', help: 'listen address (default 127.0.0.1:8080; unauthenticated)'},
      {kind: 'field', key: 'epUrls', label: 'URL map', help: 'optional FLEET=http://HOST:PORT overrides'},
      {
        kind: 'action',
        id: 'endpoint_up',
        label: 'Start endpoint (fleets endpoint up)',
        note: 'balance requests across saved fleets with HAProxy',
      },
      {kind: 'action', id: 'endpoint_down', label: 'Stop endpoint (fleets endpoint down)', note: 'stop local HAProxy endpoint'},
    ];
  };

  if (held.section === 2 && held.target === 'local') {
    held.target = 'ssh';
  }

  const controls = controlsFor(held.section);
  held.cursor = clamp(held.cursor, controls.length);
  const current = controls[held.cursor]!;

  const top: Row[] = [
    [
      s('Narwhal  ', 'brand'),
      s('Deploy  ', 'strong'),
      s(`target ${held.target}`, 'info'),
      ...(deployProgress?.running ? [s(`   running ${deployProgress.current_stage || 'stages'}...`, 'warn')] : []),
    ],
    sectionTabs(held.section),
  ];
  const room = bodyRoom(rows, top.length, compact);
  const moveCursor = (next: number) => {
    held.cursor = next;
    const visible = Math.max(1, room - 1);
    if (held.cursor < held.scroll) held.scroll = held.cursor;
    else if (held.cursor >= held.scroll + visible) {
      held.scroll = held.cursor - Math.max(1, room - 2);
    }
  };

  const dispatchAction = (id: string) => {
    held.scroll = 0;
    if (id === 'start' || id === 'resume') {
      const fromSetup = id === 'start' && held.section === 0;
      held.section = 1;
      held.cursor = 0;
      link.send({
        type: 'deploy_run',
        params: {
          ...payload(),
          ...(id === 'resume' ? {resume: true} : {}),
          ...(fromSetup ? {from_setup: true} : {}),
        },
      });
      return;
    }
    if (id === 'fleets_list') {
      link.send({type: 'deploy', op: 'fleets_list', params: {}});
      return;
    }
    if (id === 'fleets_add') {
      link.send({type: 'deploy', op: 'fleets_add', params: {name: held.addName, location: held.addLocation, url: held.addUrl}});
      return;
    }
    if (id === 'fleets_forget') {
      link.send({type: 'deploy', op: 'fleets_forget', params: {name: held.forgetName}});
      return;
    }
    if (id === 'endpoint_up') {
      link.send({type: 'deploy', op: 'endpoint_up', params: {fleets: held.epFleets, bind: held.epBind, urls: held.epUrls}});
      return;
    }
    if (id === 'endpoint_down') {
      link.send({type: 'deploy', op: 'endpoint_down', params: {}});
      return;
    }
    link.send({type: 'deploy', op: id, params: payload()});
  };

  usePress((input, key) => {
    if (held.confirm !== null) {
      if (key.escape || input === 'n') held.confirm = null;
      else if (key.leftArrow || key.rightArrow || key.tab || input === 'h' || input === 'l') {
        held.confirm.choice = held.confirm.choice === 'cancel' ? 'confirm' : 'cancel';
      } else if (input === 'y') {
        const op = held.confirm.op;
        held.confirm = null;
        dispatchAction(op);
      } else if (key.return) {
        const picked = held.confirm;
        held.confirm = null;
        if (picked.choice === 'confirm') dispatchAction(picked.op);
      }
      redraw();
      return;
    }

    if (held.editing && current.kind === 'field') {
      const val = String(held[current.key] ?? '');
      if (key.escape || key.return) held.editing = false;
      else if (key.backspace || key.delete) (held[current.key] as string) = [...val].slice(0, -1).join('');
      else if (key.ctrl && input === 'u') (held[current.key] as string) = '';
      else if (input && !key.ctrl && !key.meta) (held[current.key] as string) = val + input.replace(/\p{Cc}/gu, '');
      redraw();
      return;
    }

    if (key.escape) {
      back();
      return;
    }
    if (/^[1-4]$/.test(input)) {
      held.section = (Number(input) - 1) as Section;
      held.cursor = 0;
      held.scroll = 0;
    } else if (input === '[') {
      held.section = ((held.section + 3) % 4) as Section;
      held.cursor = 0;
      held.scroll = 0;
    } else if (input === ']') {
      held.section = ((held.section + 1) % 4) as Section;
      held.cursor = 0;
      held.scroll = 0;
    } else if (key.upArrow || input === 'k') {
      moveCursor(clamp(held.cursor - 1, controls.length));
    } else if (key.downArrow || input === 'j' || key.tab) {
      moveCursor(key.tab ? (held.cursor + 1) % controls.length : clamp(held.cursor + 1, controls.length));
    } else if (key.home) {
      moveCursor(0);
    } else if (key.end) {
      moveCursor(Math.max(0, controls.length - 1));
    } else if (key.leftArrow && current.kind === 'choice') {
      const idx = current.choices.findIndex(([v]) => v === String(held[current.key]));
      const next = current.choices[(Math.max(0, idx) - 1 + current.choices.length) % current.choices.length]![0];
      (held[current.key] as string) = next;
    } else if ((key.rightArrow || input === ' ') && current.kind === 'choice') {
      const idx = current.choices.findIndex(([v]) => v === String(held[current.key]));
      const next = current.choices[(Math.max(0, idx) + 1) % current.choices.length]![0];
      (held[current.key] as string) = next;
    } else if (input === ' ' && current.kind === 'toggle') {
      (held[current.key] as boolean) = !held[current.key];
    } else if (key.pageUp) {
      held.scroll = Math.max(0, held.scroll - 6);
    } else if (key.pageDown) {
      held.scroll += 6;
    } else if (input === 'v') {
      toggleDensity();
    } else if (key.return) {
      if (current.kind === 'field') held.editing = true;
      else if (current.kind === 'toggle') (held[current.key] as boolean) = !held[current.key];
      else if (current.kind === 'choice') {
        const idx = current.choices.findIndex(([v]) => v === String(held[current.key]));
        const next = current.choices[(Math.max(0, idx) + 1) % current.choices.length]![0];
        (held[current.key] as string) = next;
      } else if (current.warn) {
        held.confirm = {op: current.id, label: current.label, warn: current.warn, choice: 'cancel'};
      } else {
        dispatchAction(current.id);
      }
    }
    redraw();
  });

  const controlRows: Row[] = controls.map((item, idx): Row => {
    const on = idx === held.cursor;
    const lead = s(on ? glyph.cursor() : '  ', 'info');
    if (item.kind === 'choice') {
      const val = String(held[item.key] ?? '');
      const note = item.choices.find(([v]) => v === val)?.[1] ?? '';
      return [lead, s(item.label.padEnd(14), on ? 'chosen' : 'strong'), s(val.padEnd(16), 'info'), s(`  ${note}`, 'muted')];
    }
    if (item.kind === 'field') {
      const val = String(held[item.key] ?? '');
      const ed = on && held.editing;
      return [
        lead,
        s(item.label.padEnd(14), on ? 'chosen' : 'strong'),
        s(val || (ed ? '' : `<${item.help}>`), val ? '' : 'muted'),
        s(ed ? glyph.caret() : ''),
      ];
    }
    if (item.kind === 'toggle') {
      const enabled = Boolean(held[item.key]);
      return [
        lead,
        s(item.label.padEnd(14), on ? 'chosen' : 'strong'),
        s(enabled ? '[x] yes' : '[ ] no', enabled ? 'ok' : 'muted'),
        s(`   ${item.help}`, 'muted'),
      ];
    }
    return [lead, s(`[ ${item.label} ]`, on ? 'chosen' : 'info'), s(`  ${item.note}`, 'muted')];
  });

  const okGlyph = ascii() ? '+' : '✓';
  const badGlyph = ascii() ? 'x' : '✗';
  const skipGlyph = ascii() ? '-' : '·';
  const runGlyph = ascii() ? '>' : '▸';

  const progressRows: Row[] = [];
  if (deployProgress && (held.section === 1 || deployProgress.running || !deployProgress.ok)) {
    progressRows.push([
      s('Stage execution  ', 'strong'),
      s(
        deployProgress.running
          ? `running (${deployProgress.current_stage || 'starting'})`
          : deployProgress.ok
            ? 'succeeded'
            : `failed at ${deployProgress.failed_stage}`,
        deployProgress.running ? 'info' : deployProgress.ok ? 'ok' : 'bad',
      ),
      s(`  ${deployProgress.run}`, 'muted'),
    ]);
    for (const st of deployProgress.stages) {
      const mark =
        st.state === 'passed'
          ? okGlyph
          : st.state === 'failed'
            ? badGlyph
            : st.state === 'running'
              ? runGlyph
              : skipGlyph;
      const tok =
        st.state === 'passed'
          ? 'ok'
          : st.state === 'failed'
            ? 'bad'
            : st.state === 'running'
              ? 'info'
              : 'muted';
      progressRows.push([
        s(`  ${mark} `, tok),
        s(st.stage.padEnd(20), st.state === 'running' ? 'strong' : ''),
        s(st.state.padEnd(10), tok),
        ...(st.detail ? [s(`  ${st.detail}`, st.state === 'failed' ? 'bad' : 'muted')] : []),
      ]);
    }
    if (!deployProgress.ok && deployProgress.failure_cause) {
      progressRows.push(...wrap(`Failure cause: ${deployProgress.failure_cause}`, 'bad', width, 3));
      if (deployProgress.stage_log.length > 0) {
        progressRows.push([s('Stage log:', 'warn')]);
        for (const line of deployProgress.stage_log.slice(-10)) {
          progressRows.push([s(`  ${line}`, 'muted')]);
        }
      }
    } else if (deployProgress.ok && deployProgress.summary) {
      progressRows.push([s(deployProgress.summary, 'ok')]);
    }
  }

  const cliRow: Row[] =
    held.section === 0
      ? [[s('$ ', 'muted'), s(buildInitPreview(held), 'info')]]
      : held.section === 3
        ? [[s('Note: ', 'warn'), s('Multi-fleet endpoint binds 127.0.0.1:8080 by default and does not authenticate clients.', 'muted')]]
        : [];

  const resultRows: Row[] = deployResult
    ? deployResult.rows.map(r => r.map(([text, tok]) => s(text, tok)))
    : [];

  const allRows: Row[] = [
    ...controlRows,
    ...(cliRow.length > 0 ? [[], ...cliRow] : []),
    ...(progressRows.length > 0 ? [[], ...progressRows] : []),
    ...(resultRows.length > 0 ? [[], ...resultRows] : []),
  ];
  const visible = Math.max(1, room - 1);
  const maxScroll = allRows.length > room ? Math.max(0, allRows.length - visible) : 0;
  held.scroll = clamp(held.scroll, Math.max(1, maxScroll + 1));
  const body =
    allRows.length > room
      ? [
          ...allRows.slice(held.scroll, held.scroll + visible),
          extent(held.scroll, visible, allRows.length, 'lines'),
        ]
      : allRows;

  const mark = glyph.cursor().trim();
  const footFirst: Row =
    held.confirm !== null
      ? [
          s(`${held.confirm.warn}  `, 'warn'),
          held.confirm.choice === 'cancel' ? s(`[${mark} Cancel ]`, 'chosen') : s('  Cancel  ', 'muted'),
          s('  '),
          held.confirm.choice === 'confirm' ? s(`[${mark} ${held.confirm.label} ]`, 'warn') : s(`  ${held.confirm.label}  `, 'muted'),
        ]
      : current.kind === 'choice'
        ? [s(`${current.label}: ${current.choices.find(([v]) => v === String(held[current.key]))?.[1] ?? ''}`, 'muted')]
        : current.kind === 'action'
          ? [s(current.note, 'muted')]
          : [s(`${current.label}: ${current.help}`, held.editing ? 'info' : 'muted')];

  const keys: [string, string][] = held.editing
    ? [['enter/esc', 'done'], ['ctrl+u', 'clear']]
    : held.confirm !== null
      ? [['tab/arrows', 'choose'], ['enter', 'select'], ['esc', 'cancel']]
      : [
          ['1-4/[ ]', 'section'],
          [glyph.up(), 'select'],
          ['enter', current.kind === 'field' ? 'edit' : current.kind === 'choice' ? 'cycle' : 'run'],
          ['pgup/pgdn', 'scroll'],
          ['esc', 'back'],
          ['q', 'quit'],
        ];

  const secondFoot: Row[] =
    refused && held.confirm === null
      ? wrap(refused, 'bad', width, 1)
      : status && held.confirm === null
        ? [[s(status, 'info')]]
        : [hints(keys, width)];

  return (
    <Frame
      path={['narwhal', 'deploy', SECTIONS[held.section]!.toLowerCase()]}
      top={top}
      body={body}
      foot={[footFirst, ...secondFoot]}
      compact={compact}
    />
  );
}
