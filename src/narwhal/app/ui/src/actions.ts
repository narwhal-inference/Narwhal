import {glyph, type Row, s} from './draw.js';
import type {Engine, Fleet, RouterItem} from './protocol.js';

export const FLEET_TARGET = '@fleet';

export type ActionSpec = {
  key: string;
  verb: string;
  now: string;
  past: string;
  asks: string;
  removes?: boolean;
  adds?: boolean;
  fleetKey?: string;
};

export const ACTIONS: Record<string, ActionSpec> = {
  drain: {
    key: 'd',
    fleetKey: 'W',
    verb: 'Drain',
    now: 'Draining',
    past: 'is drained',
    asks: 'Finishes in-flight requests and stops new request placement.',
    removes: true,
  },
  readmit: {
    key: 'e',
    verb: 'Readmit',
    now: 'Readmitting',
    past: 'is back in placement',
    asks: 'Runs readmission checks and returns the engine to placement.',
    adds: true,
  },
  restart: {
    key: 'r',
    verb: 'Restart',
    now: 'Restarting',
    past: 'restarted',
    asks: 'Drains requests, restarts the process, and verifies readiness.',
    removes: true,
  },
  join: {
    key: 'g',
    verb: 'Join',
    now: 'Joining',
    past: 'joined placement',
    asks: 'Validates the running engine and adds it to router membership.',
    adds: true,
  },
  remove: {
    key: 'x',
    verb: 'Remove',
    now: 'Removing',
    past: 'left router membership',
    asks: 'Drains requests and removes the engine from router membership.',
    removes: true,
  },
  reset: {
    key: 'R',
    fleetKey: 'R',
    verb: 'Reset',
    now: 'Resetting',
    past: 'reset finished',
    asks: 'Readmits drained or blocked engines and joins missing configured engines.',
    adds: true,
  },
  cordon: {
    key: 'c',
    verb: 'Cordon',
    now: 'Cordoning',
    past: 'is cordoned',
    asks: 'Drains and stops the engine while keeping its checkpoint in host RAM.',
    removes: true,
  },
  restore: {
    key: 'o',
    fleetKey: 'O',
    verb: 'Restore',
    now: 'Restoring',
    past: 'is restored',
    asks: 'Starts from the host-RAM checkpoint cache and returns to placement.',
    adds: true,
  },
  autoscale: {
    key: 'A',
    fleetKey: 'A',
    verb: 'Autoscale',
    now: 'Autoscaling',
    past: 'autoscale check finished',
    asks: 'Runs one autoscaling check and cordons or restores unpinned engines.',
  },
};

const ENGINE_ALLOWED: Record<string, string[]> = {
  live: ['drain', 'restart', 'cordon', 'remove'],
  draining: ['readmit', 'restart', 'remove'],
  ejected: ['restart', 'readmit', 'remove'],
  quarantined: ['restart', 'readmit', 'remove'],
  cordoned: ['restore'],
  removed: ['join'],
};

export const allowedEngineActions = (engine: Engine): string[] => ENGINE_ALLOWED[engine.state] ?? [];

export const allowedRouterActions = (_router: RouterItem): string[] => ['restart'];

export const FLEET_ACTIONS = ['drain', 'reset', 'restore', 'autoscale'] as const;

export type PendingConfirm = {
  action: string;
  target: string;
  entry?: string;
  allowOutage?: boolean;
  choice: 'cancel' | 'confirm';
};

export function confirmLines(fleet: Fleet, pending: PendingConfirm): {headline: Row; detail: Row} {
  const spec = ACTIONS[pending.action]!;
  const engines = fleet.engines;
  const livePrefill = engines.filter(e => e.role === 'prefill' && e.state === 'live').length;
  const liveDecode = engines.filter(e => e.role === 'decode' && e.state === 'live').length;

  let targetText = `${spec.verb} ${pending.target} in ${fleet.name}?`;
  let impactText = spec.asks;
  let remainingText = `Remaining live engines: ${livePrefill} prefill, ${liveDecode} decode.`;
  let warnTone = 'warn';

  if (pending.target === FLEET_TARGET) {
    if (pending.action === 'drain') {
      targetText = `Wave-drain fleet ${fleet.name}?`;
      impactText = 'Drains every engine together. Completion requests return HTTP 503 during the wave.';
      remainingText = 'Remaining live engines: 0 prefill, 0 decode during wave.';
      warnTone = 'bad';
    } else if (pending.action === 'restore') {
      targetText = `Restore all cordoned engines in ${fleet.name}?`;
    } else {
      targetText = `${spec.verb} fleet ${fleet.name}?`;
    }
  } else if (pending.target === 'router' || pending.target === 'standby-router') {
    const paired = (fleet.routers?.length ?? 1) > 1;
    targetText = `Restart ${pending.target} in ${fleet.name}?`;
    impactText = paired
      ? 'Restarts this router while its peer serves traffic.'
      : 'Single router without standby: requests pause briefly until restart finishes.';
    if (!paired) warnTone = 'bad';
  } else if (pending.entry) {
    targetText = `Join entry ${pending.entry} in ${fleet.name}?`;
  } else {
    const engine = engines.find(e => e.id === pending.target);
    const role = engine?.role;
    if (engine && (role === 'prefill' || role === 'decode')) {
      const liveRole = engines.filter(e => e.role === role && e.state === 'live').length;
      const after =
        spec.removes && engine.state === 'live'
          ? Math.max(0, liveRole - 1)
          : spec.adds && engine.state !== 'live'
            ? liveRole + 1
            : liveRole;
      if (spec.removes && engine.state === 'live' && after === 0) {
        impactText = `It is the only live ${role} engine. Requests are refused until one returns.`;
        warnTone = 'bad';
      }
      remainingText = `Remaining live ${role} engines: ${after}.`;
    }
  }

  const cancelSelected = pending.choice === 'cancel';
  const mark = glyph.cursor().trim();
  const cancelBtn: Row = cancelSelected
    ? [s(`[${mark} Cancel ]`, 'chosen')]
    : [s('  Cancel  ', 'muted')];
  const confirmBtn: Row = !cancelSelected
    ? [s(`[${mark} ${spec.verb} ]`, 'warn')]
    : [s(`  ${spec.verb}  `, 'muted')];

  return {
    headline: [s(`${targetText} `, 'warn'), s(impactText, warnTone === 'bad' ? 'bad' : '')],
    detail: [
      s(`${remainingText}  `, 'info'),
      ...cancelBtn,
      s('  '),
      ...confirmBtn,
      s('   tab/arrows choose  enter select  esc cancel', 'muted'),
    ],
  };
}
