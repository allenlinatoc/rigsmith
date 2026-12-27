// Exercise relocation review and refresh races without browser dependencies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag = '') { this.tagName = tag.toUpperCase(); this.children = []; this.listeners = {}; this.options = []; this.hidden = false; this.value = ''; this.checked = false; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; this.options = children; this.value = children[0]?.value || ''; }
  add(option) { this.options.push(option); if (this.options.length === 1) this.value = option.value; }
  scrollIntoView() {}
}

async function harness() {
  const elements = new Map();
  const element = selector => { if (!elements.has(selector)) elements.set(selector, new Element()); return elements.get(selector); };
  const form = element('#project-form');
  form.elements = {project: {value: '/old'}, profile: element('#profile'), release: element('#release-select')};
  const document = {querySelector: element, querySelectorAll: () => [], createElement: tag => new Element(tag)};
  const release = 'a'.repeat(64);
  const missing = {path: '/old', exists: false, path_state: 'missing', profile: 'default', policy: 'follow', release: null,
    relocations: [{new: '/new', confidence: 'review', reasons: ['Review backup']}]};
  const current = {path: '/new', exists: true, path_state: 'registered', profile: 'default', policy: 'follow', release: null};
  const preview = {old: '/old', new: '/new', registration: {profile: 'default', policy: 'follow', release: null},
    confidence: 'review', identity_match: true, reasons: ['Review backup'], settings: {profile: 'default'}, settings_error: null,
    native_roles: {roles: [{receipt: {destination: '/old/.codex/agents/example.toml', hash: 'rolehash'},
      target: '/new/.codex/agents/example.toml'}]},
    files: [{path: 'project.json', status: 'modified', installed_hash: '1', current_hash: '2'}],
    backups: [{id: 'backup', original: '/old/.rigsmith/file', target: '/new/.rigsmith/file', origin: '/old/.rigsmith/file',
      associated: false, integrity_error: null, conflicting_owner: false, unsafe_origin: false}],
    pending: [{id: 'operation', path: 'project.json', action: 'UPDATE', safe: true}]};
  const state = {projects: [missing], preference: false, requests: [], preview, missing, current,
    delayPlan: false, resolvePlan: null, delayApply: false, resolveApply: null,
    delayReconcile: false, resolveReconcile: null, autoMove: false, unmatched: [],
    failProjectsAfterMove: false, moved: false, failPreference: false, failRuntime: false,
    profiles: {default: {}, advisory: {}}};
  const response = data => ({ok: true, json: async () => data});
  const fetch = (url, options) => {
    if (!options || options.method !== 'POST') {
      if (url.startsWith('/api/release-profiles?')) return Promise.resolve(response({default: {}, advisory: {}}));
      if (url === '/api/projects' && state.failProjectsAfterMove && state.moved) {
        return Promise.resolve({ok: false, json: async () => ({error: 'project list unavailable'})});
      }
      if ((url === '/api/project/relocation/preference' && state.failPreference) ||
          (url === '/api/runtime' && state.failRuntime)) {
        return Promise.resolve({ok: false, json: async () => ({error: 'dashboard state unavailable'})});
      }
      const values = {'/api/status': null, '/api/projects': state.projects, '/api/profiles': state.profiles,
        '/api/releases': [{valid: true, version: '2', version_hash: release}], '/api/backups': [],
        '/api/integrations': [], '/api/runtime': null, '/api/project/relocation/preference': {enabled: state.preference}};
      return Promise.resolve(response(values[url]));
    }
    const body = JSON.parse(options.body);
    state.requests.push({url, body});
    if (url === '/api/project/relocation/discover') return Promise.resolve(response({candidates: [state.preview], unmatched: [], warnings: [], incomplete: false}));
    if (url === '/api/project/relocation/plan') {
      if (state.delayPlan) return new Promise(resolve => { state.resolvePlan = () => resolve(response({id: 'plan', preview: state.preview})); });
      return Promise.resolve(response({id: 'plan', preview: state.preview}));
    }
    if (url === '/api/project/relocation/apply') {
      const finish = () => { state.projects = [state.current]; return response({old: '/old', new: '/new', receipts: 2, backups: 1}); };
      if (state.delayApply) return new Promise(resolve => { state.resolveApply = () => resolve(finish()); });
      return Promise.resolve(finish());
    }
    if (url === '/api/project/relocation/preference') {
      state.preference = body.enabled;
      return Promise.resolve(response({enabled: body.enabled, baseline: []}));
    }
    if (url === '/api/project/relocation/reconcile') {
      const finish = () => {
        const moved = state.autoMove ? [{status: 'relocated', old: '/old', new: '/new', receipts: 2, backups: 0}] : [];
        if (state.autoMove) { state.projects = [state.current]; state.autoMove = false; state.moved = true; }
        return response({results: moved, unmatched: state.unmatched, warnings: [], incomplete: false});
      };
      if (state.delayReconcile) return new Promise(resolve => { state.resolveReconcile = () => resolve(finish()); });
      return Promise.resolve(finish());
    }
    throw new Error(`Unexpected request ${url}`);
  };
  class FormData { constructor(source) { this.values = Object.fromEntries(Object.entries(source.elements).map(([key, value]) => [key, value.value])); } get(key) { return this.values[key]; } }
  class Option { constructor(text, value) { this.text = text; this.value = value; } }
  const context = vm.createContext({document, fetch, FormData, Option, window: {confirm: () => true},
    setInterval: () => {}, setTimeout, clearTimeout, console});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../webui/static/app.js'), 'utf8'), context);
  await vm.runInContext('refresh()', context);
  return {context, element, form, state, release};
}

async function manualReviewPreservesDrafts() {
  const {context, element, form, state, release} = await harness();
  assert.equal(state.requests.filter(item => item.url.endsWith('/reconcile')).length, 0);
  const row = element('#projects').children[0];
  assert.match(row.textContent, /Review backup/);
  assert.equal(row.children[0].textContent, 'Relocate');
  assert.equal(row.children[1].textContent, 'Forget');
  await row.children[0].onclick();
  assert.equal(element('#relocation-panel').hidden, false);
  await element('#relocation-discover').onclick();
  assert.match(element('#relocation-candidates').children[0].textContent, /\/new/);
  await element('#relocation-preview').onclick();
  assert.match(element('#relocation-summary').textContent, /Review backup/);
  assert.match(element('#relocation-summary').textContent, /\/old\/\.codex\/agents\/example\.toml.*\/new\/\.codex\/agents\/example\.toml/);
  assert.equal(element('#relocation-apply').disabled, true);
  const choice = vm.runInContext("relocationChoices.get('backup')", context);
  choice.value = 'retain';
  choice.onchange();
  assert.equal(element('#relocation-apply').disabled, true);
  element('#relocation-pending').checked = true;
  element('#relocation-pending').onchange();
  assert.equal(element('#relocation-apply').disabled, false);
  form.elements.profile.value = 'advisory';
  form.listeners.input({target: form.elements.profile});
  form.elements.release.value = release;
  form.listeners.change({target: form.elements.release});
  element('#profile-editor').value = 'unsaved profile draft';
  await element('#relocation-apply').onclick();
  await vm.runInContext('projectProfilesPending', context);
  const applied = state.requests.find(item => item.url.endsWith('/apply'));
  assert.deepEqual(applied.body.backup_decisions, {backup: 'retain'});
  assert.equal(applied.body.review_pending, true);
  assert.equal(form.elements.project.value, '/new');
  assert.equal(form.elements.profile.value, 'advisory');
  assert.equal(form.elements.release.value, release);
  assert.equal(element('#profile-editor').value, 'unsaved profile draft');
}

async function staleReviewCannotChangeSelection() {
  const {element, form, state} = await harness();
  await element('#projects').children[0].children[0].onclick();
  state.delayPlan = true;
  const pending = element('#relocation-preview').onclick();
  form.elements.project.value = '/unrelated';
  form.listeners.input({target: form.elements.project});
  state.resolvePlan();
  await pending;
  assert.equal(element('#relocation-panel').hidden, true);
  assert.equal(element('#relocation-review').hidden, true);
  assert.equal(form.elements.project.value, '/unrelated');
  assert.equal(state.requests.filter(item => item.url.endsWith('/apply')).length, 0);
}

async function optedInRefreshUpdatesSelectedPath() {
  const {context, element, form, state, release} = await harness();
  form.elements.profile.value = 'advisory';
  form.listeners.input({target: form.elements.profile});
  form.elements.release.value = release;
  form.listeners.change({target: form.elements.release});
  element('#profile-editor').value = 'another unsaved draft';
  state.autoMove = true;
  const control = element('#auto-relocate');
  control.checked = true;
  await control.onchange({target: control});
  await vm.runInContext('projectProfilesPending', context);
  assert.equal(state.preference, true);
  assert.equal(state.requests.filter(item => item.url.endsWith('/reconcile')).length, 1);
  assert.equal(form.elements.project.value, '/new');
  assert.equal(form.elements.profile.value, 'advisory');
  assert.equal(form.elements.release.value, release);
  assert.equal(element('#profile-editor').value, 'another unsaved draft');
  assert.match(element('#message').textContent, /\/old → \/new/);
}

async function delayedApplyDoesNotReplaceNewSelection() {
  const {context, element, form, state} = await harness();
  await element('#projects').children[0].children[0].onclick();
  await element('#relocation-preview').onclick();
  const choice = vm.runInContext("relocationChoices.get('backup')", context);
  choice.value = 'retain';
  choice.onchange();
  element('#relocation-pending').checked = true;
  element('#relocation-pending').onchange();
  state.delayApply = true;
  const pending = element('#relocation-apply').onclick();
  form.elements.project.value = '/unrelated';
  form.listeners.input({target: form.elements.project});
  element('#profile-editor').value = 'keep this draft';
  state.resolveApply();
  await pending;
  assert.equal(form.elements.project.value, '/unrelated');
  assert.equal(element('#profile-editor').value, 'keep this draft');
  assert.equal(element('#relocation-panel').hidden, true);
  assert.match(element('#projects').children[0].textContent, /\/new/);
  assert.equal(vm.runInContext('registeredProjects[0].path', context), '/new');
}

async function delayedAutomaticRefreshDoesNotReplaceNewSelection() {
  const {context, form, state} = await harness();
  state.preference = true;
  state.autoMove = true;
  state.delayReconcile = true;
  const pending = vm.runInContext('refresh()', context);
  for (let attempt = 0; attempt < 50 && !state.resolveReconcile; attempt += 1) await new Promise(resolve => setImmediate(resolve));
  assert.ok(state.resolveReconcile, 'automatic reconciliation was not requested');
  form.elements.project.value = '/unrelated';
  form.listeners.input({target: form.elements.project});
  state.resolveReconcile();
  await pending;
  assert.equal(form.elements.project.value, '/unrelated');
}

async function externalMoveRefreshPreservesDrafts() {
  const {context, element, form, state, release} = await harness();
  form.elements.profile.value = 'advisory';
  form.listeners.input({target: form.elements.profile});
  form.elements.release.value = release;
  form.listeners.change({target: form.elements.release});
  element('#profile-editor').value = 'external move draft';
  state.projects = [{...state.current, relocated_from: ['/old']}];
  await vm.runInContext('refresh()', context);
  await vm.runInContext('projectProfilesPending', context);
  assert.equal(form.elements.project.value, '/new');
  assert.equal(form.elements.profile.value, 'advisory');
  assert.equal(form.elements.release.value, release);
  assert.equal(element('#profile-editor').value, 'external move draft');
  assert.equal(state.requests.filter(item => item.url.endsWith('/reconcile')).length, 0);
}

async function externalMoveClosesUnrelatedOpenReview() {
  const {context, element, form, state} = await harness();
  form.elements.project.value = '/unrelated';
  form.listeners.input({target: form.elements.project});
  await element('#projects').children[0].children[0].onclick();
  await element('#relocation-preview').onclick();
  assert.equal(element('#relocation-review').hidden, false);
  state.projects = [{...state.current, relocated_from: ['/old']}];
  await vm.runInContext('refresh()', context);
  assert.equal(form.elements.project.value, '/unrelated');
  assert.equal(element('#relocation-panel').hidden, true);
  assert.equal(element('#relocation-review').hidden, true);
  assert.match(element('#message').textContent, /previous relocation review was closed/);
  assert.equal(vm.runInContext('relocationPlan', context), null);
}

async function automaticMoveReportsReloadFailureAndUnmatchedReasons() {
  const {context, element, form, state} = await harness();
  state.preference = true;
  state.autoMove = true;
  state.failProjectsAfterMove = true;
  state.unmatched = [{old: '/missing', reason: 'No recorded identity; review an explicit mapping'}];
  element('#preview').hidden = false;
  vm.runInContext("currentPlan = {id: 'stale'}", context);
  await vm.runInContext('refresh()', context);
  assert.equal(form.elements.project.value, '/new');
  assert.equal(element('#preview').hidden, true);
  assert.equal(vm.runInContext('currentPlan', context), null);
  assert.match(element('#message').textContent, /\/old → \/new/);
  assert.match(element('#message').textContent, /\/missing: No recorded identity/);
  assert.match(element('#message').textContent, /project list unavailable/);
  assert.equal(vm.runInContext('registeredProjects[0].path', context), '/old');
  state.failProjectsAfterMove = false;
  await vm.runInContext('refresh()', context);
  assert.equal(vm.runInContext('registeredProjects[0].path', context), '/new');
  assert.match(element('#projects').children[0].textContent, /Registered/);
}

async function refreshPreservesUnavailablePreferenceAndProfileDraft() {
  const {context, element, state} = await harness();
  element('#auto-relocate').checked = true;
  element('#restart-note').hidden = false;
  element('#restart-note').textContent = 'Restart required';
  element('#profile-editor-select').value = 'advisory';
  element('#profile-editor').value = 'unsaved advisory draft';
  state.profiles = {default: {}};
  state.failPreference = true;
  state.failRuntime = true;
  await vm.runInContext('refresh()', context);
  assert.equal(element('#auto-relocate').checked, true);
  assert.equal(element('#restart-note').hidden, false);
  assert.equal(element('#restart-note').textContent, 'Restart required');
  assert.equal(element('#profile-editor-select').value, 'advisory');
  assert.equal(element('#profile-editor').value, 'unsaved advisory draft');
  assert.match(element('#message').textContent, /dashboard state unavailable/);
  assert.equal(state.requests.filter(item => item.url.endsWith('/reconcile')).length, 0);
}

Promise.resolve().then(manualReviewPreservesDrafts).then(staleReviewCannotChangeSelection)
  .then(optedInRefreshUpdatesSelectedPath).then(delayedApplyDoesNotReplaceNewSelection)
  .then(delayedAutomaticRefreshDoesNotReplaceNewSelection).then(externalMoveRefreshPreservesDrafts)
  .then(externalMoveClosesUnrelatedOpenReview)
  .then(automaticMoveReportsReloadFailureAndUnmatchedReasons)
  .then(refreshPreservesUnavailablePreferenceAndProfileDraft)
  .catch(error => { console.error(error); process.exitCode = 1; });
