import {writeFileSync} from 'node:fs';
import {build} from 'esbuild';

const flag = name => {
  const at = process.argv.indexOf(name);
  return at >= 0 && at + 1 < process.argv.length ? process.argv[at + 1] : undefined;
};

const shared = {
  bundle: true,
  platform: 'node',
  format: 'esm',
  target: 'node22',
  legalComments: 'none',
  define: {'process.env.NODE_ENV': '"production"'},
  alias: {'react-devtools-core': './stub.mjs'},
  banner: {js: "import{createRequire}from'node:module';const require=createRequire(import.meta.url);"},
};

if (process.argv.includes('--test')) {
  await build({...shared, entryPoints: ['test/app.test.tsx'], outfile: flag('--outfile') ?? 'build/test.mjs'});
} else {
  const metafile = flag('--metafile');
  const result = await build({
    ...shared,
    entryPoints: ['src/index.tsx'],
    outfile: flag('--outfile') ?? '../app.mjs',
    minify: true,
    metafile: Boolean(metafile),
  });
  if (metafile && result.metafile) {
    writeFileSync(metafile, JSON.stringify(result.metafile, null, 2) + '\n');
  }
}
