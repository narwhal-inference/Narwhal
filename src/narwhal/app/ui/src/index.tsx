import {render} from 'ink';
import {App} from './app.js';
import {pipes} from './protocol.js';

process.on('SIGINT', () => {});
process.on('uncaughtException', (error: NodeJS.ErrnoException) => {
  if (error.code !== 'EIO') process.stderr.write(`narwhal: ${error.stack ?? error.message}\n`);
  process.exit(1);
});

const link = pipes(Number(process.env['NARWHAL_APP_IN']), Number(process.env['NARWHAL_APP_OUT']));
const app = render(<App link={link} />, {alternateScreen: true, incrementalRendering: true});
let status = 0;
try {
  await app.waitUntilExit();
} catch (error) {
  status = 1;
  process.stderr.write(`narwhal: ${error instanceof Error ? error.message : String(error)}\n`);
}
process.exit(status);
