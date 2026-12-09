'use strict';

// The npm adapter and the Python engine are versioned independently, but the
// adapter refuses to drive an engine older than MINIMUM_PYTHON_PACKAGE. If a
// Python release raises [project] version in pyproject.toml and the floor in
// index.js is left behind, nothing in the build notices: the published adapter
// would keep accepting engines that lack the commands it calls. Conversely, a
// floor above the engine this repository actually builds would make the very
// source tree it ships with unusable. These tests pin the two numbers together.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');

function numericTriple(value, label) {
  assert.match(value, /^\d+\.\d+\.\d+$/, `${label} must be a plain MAJOR.MINOR.PATCH version`);
  return value.split('.').map(Number);
}

function compareTriples(left, right) {
  for (let index = 0; index < 3; index += 1) {
    if (left[index] !== right[index]) return left[index] < right[index] ? -1 : 1;
  }
  return 0;
}

test('the adapter engine floor never exceeds the Python package version', () => {
  const adapter = fs.readFileSync(path.join(ROOT, 'index.js'), 'utf8');
  const floorMatch = adapter.match(/^const MINIMUM_PYTHON_PACKAGE = '([^']+)';$/m);
  assert.ok(floorMatch, 'index.js must declare MINIMUM_PYTHON_PACKAGE as a single-quoted constant');

  const pyproject = fs.readFileSync(path.join(ROOT, 'pyproject.toml'), 'utf8');
  const versionMatch = pyproject.match(/^version = "([^"]+)"$/m);
  assert.ok(versionMatch, 'pyproject.toml must declare a [project] version');

  const floor = numericTriple(floorMatch[1], 'MINIMUM_PYTHON_PACKAGE');
  const engine = numericTriple(versionMatch[1], 'pyproject.toml [project] version');

  assert.ok(
    compareTriples(floor, engine) <= 0,
    `index.js requires Python >= ${floorMatch[1]} but pyproject.toml builds ${versionMatch[1]}; ` +
      'the adapter would refuse the engine this repository ships.',
  );
});

test('the npm adapter version is a plain MAJOR.MINOR.PATCH version', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));
  numericTriple(manifest.version, 'package.json version');
});

test('package and citation versions match pyproject', () => {
  const pyproject = fs.readFileSync(path.join(ROOT, 'pyproject.toml'), 'utf8');
  const versionMatch = pyproject.match(/^version = "([^"]+)"$/m);
  assert.ok(versionMatch, 'pyproject.toml must declare a [project] version');
  const engine = versionMatch[1];
  const initSource = fs.readFileSync(path.join(ROOT, 'src/sra/__init__.py'), 'utf8');
  assert.ok(
    initSource.includes(`__version__ = "${engine}"`),
    `src/sra/__init__.py must declare __version__ = "${engine}" to match pyproject.toml`,
  );
  const citation = fs.readFileSync(path.join(ROOT, 'CITATION.cff'), 'utf8');
  const citationVersions = [...citation.matchAll(/^\s*version:\s*["']?([^\s"']+)["']?\s*$/gm)].map(
    (match) => match[1],
  );
  assert.deepEqual(citationVersions, [engine, engine]);
});
