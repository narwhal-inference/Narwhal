import {render} from 'ink';
import {App} from './app.js';
import {pipes} from './protocol.js';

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
