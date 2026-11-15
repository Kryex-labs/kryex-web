// Minify the website copy of the Kryex Code renderer in place (build_site_demo.py runs this last).
// Comments and whitespace go, local names shorten; top-level names stay as they are (esbuild's transform
// never renames them without a module format), so every window.__kryex* hook and script-to-script global
// keeps working. Only public/kryex-code-live changes -- the desktop app's source is never touched.
const fs = require('fs');
const path = require('path');
const esbuild = require('esbuild');

const root = process.argv[2];
let before = 0, after = 0, files = 0;
const walk = (dir) => {
  for (const name of fs.readdirSync(dir)) {
    const p = path.join(dir, name);
    if (fs.statSync(p).isDirectory()) { walk(p); continue; }
    const ext = path.extname(name);
    if (ext !== '.js' && ext !== '.css') continue;
    const src = fs.readFileSync(p, 'utf8');
    const out = esbuild.transformSync(src, {
      loader: ext.slice(1), minify: true, legalComments: 'none', target: 'es2020', charset: 'utf8',
    }).code;
    fs.writeFileSync(p, out);
    before += Buffer.byteLength(src); after += Buffer.byteLength(out); files += 1;
  }
};
walk(root);
console.log(`minified ${files} files: ${(before / 1e6).toFixed(2)} MB -> ${(after / 1e6).toFixed(2)} MB`);
