import {build} from 'esbuild';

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
  await build({...shared, entryPoints: ['test/app.test.tsx'], outfile: 'build/test.mjs'});
} else {
  await build({...shared, entryPoints: ['src/index.tsx'], outfile: '../app.mjs', minify: true});
}
