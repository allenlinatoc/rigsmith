// Exercise dashboard preview safety without requiring a browser or JS dependencies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tagName = '') { this.tagName = tagName.toUpperCase(); this.children = []; this.listeners = {}; this.options = []; this.hidden = false; this.value = ''; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  append(...children) { this.children.push(...children); }
  prepend(child) { this.children.unshift(child); }
  replaceChildren(...children) { this.children = children; this.options = children; this.value = children[0]?.value || ''; }
  add(option) { this.options.push(option); if (this.options.length === 1) this.value = option.value; }
  scrollIntoView() {}
}

async function main() {
  const elements = new Map();
  const element = selector => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  const form = element('#project-form');
  form.elements = {project: {value: '/project-a'}, profile: element('#profile'), release: element('#release-select')};
  const nativeForm = element('#native-form');
  nativeForm.elements = {scope: {value: 'user'}, project: {value: ''}, skills: {value: 'harness-ai-plans'}};
  const document = {
    querySelector: element,
    querySelectorAll: selector => selector === '#actions input:checked'
      ? element('#actions').children.flatMap(item => item.children).filter(item => item.tagName === 'INPUT' && item.checked)
      : [],
    createElement: tagName => new Element(tagName),
  };
  let planResponse;
  let planActions = [];
  let resolvePlan;
  let allowGet = false;
  let projects = [];
  let releases = [];
  let backups = [];
  let profiles = {advisory: {}, default: {}};
  let lookupProject = null;
  let lookupPending = false;
  let resolveLookup;
  let archivePending = false;
  let archiveFailure = false;
  let resolveArchive;
  let instructionsPending = false;
  let resolveInstructions;
  let statusPending = false;
  let resolveStatus;
  let savePending = false;
  let roleReview = false;
  let resolveSave;
  let nativePending = false;
  let resolveNative;
  let nativeStatus = {state: 'synchronized', preview: {entries: []}};
  let firstInstallPreview = null;
  let projectNativePreview = null;
  let nativeConflicts = [];
  let roleConflicts = [];
  let releaseSkillConflicts = [];
  const requests = [];
  const fetch = (url, options) => {
    if (!options || options.method !== 'POST') {
      if (!allowGet) return new Promise(() => {}); // Keep the unrelated initial refresh pending.
      if (url.startsWith('/api/release-profiles?')) {
        if (archivePending) return new Promise(resolve => { resolveArchive = resolve; });
        if (archiveFailure) return Promise.resolve({ok: false, json: async () => ({error: 'Archive unavailable'})});
        return Promise.resolve({ok: true, json: async () => ({default: {}, advisory: {}, 'old-special': {}})});
      }
      const data = {'/api/status': null, '/api/projects': projects, '/api/profiles': profiles,
        '/api/releases': releases, '/api/backups': backups, '/api/integrations': [], '/api/runtime': null,
        '/api/native/status': nativeStatus};
      return Promise.resolve({ok: true, json: async () => data[url]});
    }
    const body = JSON.parse(options.body);
    requests.push({url, body});
    if (url === '/api/project/lookup') {
      if (lookupPending) return new Promise(resolve => { resolveLookup = resolve; });
      return Promise.resolve({ok: true, json: async () => ({project: lookupProject})});
    }
    if (url === '/api/plan') {
      if (planResponse === 'pending') return new Promise(resolve => { resolvePlan = resolve; });
      return Promise.resolve({ok: true, json: async () => ({id: 'plan-1', actions: planActions, first_install: firstInstallPreview, native: projectNativePreview})});
    }
    if (url === '/api/apply') return new Promise(() => {});
    if (url === '/api/native/plan') {
      const response = {ok: true, json: async () => ({id: 'native-plan', action: body.action, conflicts: nativeConflicts,
        preview: {client: 'codex', scope: body.scope, actual_strategy: 'copy', release: 'a'.repeat(64), version: 'A',
          preview: {root: '/native/skills', actions: [{name: 'harness-ai-plans', status: 'CREATE'}]}}})};
      if (nativePending) return new Promise(resolve => { resolveNative = () => resolve(response); });
      return Promise.resolve(response);
    }
    if (url === '/api/native/release/plan') return Promise.resolve({ok: true, json: async () => ({
      id: 'release-plan', action: body.action, conflicts: [...roleConflicts, ...releaseSkillConflicts], preview: {release: 'b'.repeat(64), entries: [],
        role_entries: [{project_id: 'role-project', project: '/project-a', conflicts: roleConflicts,
          preview: {actions: [{action: 'UPDATE', path: '.codex/agents/example.toml'}]}}]}})});
    if (url === '/api/native/apply') return Promise.resolve({ok: true, json: async () => ({operations: []})});
    if (url === '/api/native/release/apply') return Promise.resolve({ok: true, json: async () => ({state: 'completed'})});
    if (url === '/api/first-install/resume' || url === '/api/first-install/cancel') {
      return Promise.resolve({ok: true, json: async () => ({state: 'router_bound'})});
    }
    if (url === '/api/project-removal/resume' || url === '/api/project-removal/cancel') {
      return Promise.resolve({ok: true, json: async () => ({state: 'roles_completed', complete: false})});
    }
    if (url === '/api/project/status') {
      if (statusPending) return new Promise(resolve => { resolveStatus = resolve; });
      return Promise.resolve({ok: true, json: async () => ({project: body.project,
        settings: {profile: 'default', policy: 'follow'}, release: {version: '2', version_hash: 'a'.repeat(64)},
        files: [{status: 'modified', path: 'project.json', installed_hash: '1'.repeat(64), current_hash: '2'.repeat(64)},
          {status: 'missing', path: 'RIGSMITH.md', installed_hash: '3'.repeat(64), current_hash: null}]})});
    }
    if (url === '/api/context') return Promise.resolve({ok: true, json: async () => ({context: `Current context for ${body.project}`})});
    if (url === '/api/instructions') {
      if (instructionsPending) return new Promise(resolve => { resolveInstructions = resolve; });
      return Promise.resolve({ok: true, json: async () => ({context: `Instructions for ${body.profile} at ${body.release}`})});
    }
    if (url === '/api/update') return Promise.resolve({ok: false, json: async () => ({error: 'Profile custom-follow is incompatible'})});
    if (url === '/api/profile/save') {
      if (roleReview && !body.native_revision) {
        return Promise.resolve({ok: true, json: async () => ({saved: false, review: {
          revision: 'role-change', role_entries: [{project: '/reviewed', preview: {
            actions: [{action: 'REMOVE', path: '.codex/agents/old.toml'}]}}]}})});
      }
      if (roleReview) assert.equal(body.native_revision, 'role-change');
      const finish = () => {
        profiles[body.profile.id] = body.profile;
        return {ok: true, json: async () => ({saved: true})};
      };
      if (savePending) return new Promise(resolve => { resolveSave = () => resolve(finish()); });
      return Promise.resolve(finish());
    }
    throw new Error(`Unexpected request ${url}`);
  };
  class FormData {
    constructor(source) { this.values = Object.fromEntries(Object.entries(source.elements).map(([key, value]) => [key, value.value])); }
    get(key) { return this.values[key]; }
  }
  class Option { constructor(text, value) { this.text = text; this.value = value; } }
  const context = vm.createContext({document, fetch, FormData, Option, setInterval: () => {}, window: {}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../webui/static/app.js'), 'utf8'), context);
  const legacyChoice = vm.runInContext("actionRow({status: 'CONFLICT', path: 'codex:AGENTS.md', review: true})", context);
  assert.equal(legacyChoice.tagName, 'LABEL');
  assert.equal(legacyChoice.children[1].textContent, 'CONFLICT · codex:AGENTS.md');
  const submit = () => form.onsubmit({preventDefault() {}});
  const preview = element('#preview');
  const apply = element('#apply');

  allowGet = true;
  await vm.runInContext('refresh()', context);
  assert.equal(form.elements.profile.value, 'default');
  const updateForm = element('#update-form');
  updateForm.elements = {upstream: {value: '/upstream'}, branch: {value: ''}};
  await updateForm.onsubmit({preventDefault() {}, target: updateForm});
  assert.equal(element('#message').textContent, 'Profile custom-follow is incompatible');
  element('#profile-editor-select').value = 'default';
  element('#profile-editor').value = JSON.stringify({id: 'team', description: 'Team profile'});
  await element('#profile-save').onclick();
  assert.equal(element('#profile-editor-select').value, 'team');
  assert.equal(JSON.parse(element('#profile-editor').value).id, 'team');
  savePending = true;
  element('#profile-editor').value = JSON.stringify({id: 'team-copy', description: 'Saved version'});
  const pendingSave = element('#profile-save').onclick();
  element('#profile-editor').value = 'new unsaved changes';
  resolveSave();
  await pendingSave;
  assert.equal(element('#profile-editor-select').value, 'team');
  assert.equal(element('#profile-editor').value, 'new unsaved changes');
  assert.match(element('#message').textContent, /editor changed/);
  savePending = false;
  roleReview = true;
  element('#profile-editor').value = JSON.stringify({id: 'project-choice', description: 'Reviewed changes'});
  context.window.confirm = message => {
    assert.match(message, /REMOVE .*reviewed.*old\.toml/);
    return false;
  };
  await element('#profile-save').onclick();
  assert.equal(profiles['project-choice'], undefined);
  context.window.confirm = () => true;
  await element('#profile-save').onclick();
  assert.equal(profiles['project-choice'].description, 'Reviewed changes');
  roleReview = false;
  form.elements.profile.value = 'advisory';
  await vm.runInContext('refresh()', context);
  assert.equal(form.elements.profile.value, 'advisory');
  const release = 'a'.repeat(64);
  releases = [{valid: true, version: '2', version_hash: release}];
  projects = [{path: '/project-a', exists: true, profile: 'default', policy: 'follow', release: null, current_release: release, settings_modified: true}];
  await vm.runInContext('refresh()', context);
  assert.match(element('#projects').children[0].textContent, /Settings modified/);
  assert.match(element('#projects').children[0].textContent, /2 aaaaaaaaaaaa/);
  await element('#projects').children[0].children[1].onclick();
  assert.match(element('#project-details').textContent, /modified · \.rigsmith\/project\.json/);
  assert.match(element('#project-details').textContent, /Installed SHA-256: 111111111111/);
  assert.match(element('#project-details').textContent, /Current SHA-256: 222222222222/);
  assert.match(element('#project-details').textContent, /Current SHA-256: \(missing\)/);
  statusPending = true;
  const lateStatus = element('#projects').children[0].children[1].onclick();
  await element('#projects').children[0].children[2].onclick();
  resolveStatus({ok: true, json: async () => ({project: 'stale', settings: {}, release: {}, files: []})});
  await lateStatus;
  assert.equal(element('#project-details').textContent, 'Current context for /project-a');
  const previousMessage = element('#message').textContent;
  const lateFailure = element('#projects').children[0].children[1].onclick();
  await element('#projects').children[0].children[2].onclick();
  resolveStatus({ok: false, json: async () => ({error: 'Stale status error'})});
  await lateFailure;
  assert.equal(element('#message').textContent, previousMessage);
  statusPending = false;
  form.elements.release.value = release;
  form.listeners.change({target: form.elements.release});
  await vm.runInContext('projectProfilesPending', context);
  assert.ok(form.elements.profile.options.some(option => option.value === 'old-special'));
  form.elements.profile.value = 'old-special';
  form.listeners.change({target: form.elements.profile});
  await element('#project-instructions').onclick();
  assert.equal(requests.filter(request => request.url === '/api/instructions').at(-1).body.release, release);
  assert.equal(requests.filter(request => request.url === '/api/instructions').at(-1).body.profile, 'old-special');
  assert.match(element('#project-details').textContent, /Instructions for old-special/);
  instructionsPending = true;
  const pendingInstructions = element('#project-instructions').onclick();
  await new Promise(resolve => setImmediate(resolve));
  form.elements.profile.value = 'default';
  form.listeners.change({target: form.elements.profile});
  resolveInstructions({ok: true, json: async () => ({context: 'Stale instructions'})});
  await pendingInstructions;
  assert.equal(element('#project-details').hidden, true);
  instructionsPending = false;
  form.elements.profile.value = 'old-special';
  await vm.runInContext('refresh()', context);
  await vm.runInContext('projectProfilesPending', context);
  assert.equal(form.elements.profile.value, 'old-special');
  archivePending = true;
  form.listeners.change({target: form.elements.release});
  assert.equal(form.elements.profile.disabled, true);
  form.elements.release.value = '';
  form.listeners.change({target: form.elements.release});
  await vm.runInContext('projectProfilesPending', context);
  resolveArchive({ok: true, json: async () => ({stale: {}})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(form.elements.profile.disabled, false);
  assert.ok(!form.elements.profile.options.some(option => option.value === 'stale'));
  archivePending = false;
  archiveFailure = true;
  form.elements.release.value = release;
  form.listeners.change({target: form.elements.release});
  await vm.runInContext('projectProfilesPending', context);
  await element('#uninstall').onclick();
  assert.equal(requests.filter(request => request.url === '/api/plan').at(-1).body.operation, 'uninstall');
  const plansBeforeFailure = requests.filter(request => request.url === '/api/plan').length;
  await submit();
  assert.equal(requests.filter(request => request.url === '/api/plan').length, plansBeforeFailure);
  assert.equal(element('#message').textContent, 'Archive unavailable');
  archiveFailure = false;
  await submit();
  assert.equal(requests.filter(request => request.url === '/api/plan').at(-1).body.release, release);
  assert.equal(element('#message').textContent, '');
  form.elements.profile.value = 'advisory';
  form.elements.release.value = release;
  element('#profile-editor').value = 'unsaved profile text';
  await vm.runInContext('refresh()', context);
  assert.equal(form.elements.profile.value, 'advisory');
  assert.equal(form.elements.release.value, release);
  assert.equal(element('#profile-editor').value, 'unsaved profile text');
  releases = [];
  await vm.runInContext('refresh()', context);
  assert.equal(form.elements.release.value, release);
  assert.match(form.elements.release.options.find(option => option.value === release).text, /unavailable/);
  vm.runInContext('selectProject(registeredProjects[0])', context);
  assert.equal(form.elements.profile.value, 'default');
  assert.equal(form.elements.release.value, '');
  lookupProject = {path: '/project-a', exists: true, profile: 'advisory', policy: 'pinned', release};
  form.elements.project.value = '/PROJECT-A/';
  form.listeners.input({target: form.elements.project});
  await submit();
  let lastPlan = requests.filter(request => request.url === '/api/plan').at(-1).body;
  assert.equal(lastPlan.project, '/project-a');
  assert.equal(lastPlan.profile, 'advisory');
  assert.equal(lastPlan.policy, 'pinned');
  assert.equal(lastPlan.release, release);
  form.elements.project.value = '/PROJECT-A/';
  form.listeners.input({target: form.elements.project});
  form.elements.profile.value = 'default';
  form.listeners.change({target: form.elements.profile});
  await submit();
  lastPlan = requests.filter(request => request.url === '/api/plan').at(-1).body;
  assert.equal(lastPlan.profile, 'default');
  assert.equal(lastPlan.release, release);
  lookupProject = null;
  form.elements.project.value = '/new-project';
  form.listeners.input({target: form.elements.project});
  await submit();
  lastPlan = requests.filter(request => request.url === '/api/plan').at(-1).body;
  assert.equal(lastPlan.profile, 'default');
  assert.equal(lastPlan.policy, 'follow');
  lookupPending = true;
  form.elements.project.value = '/pending-project';
  form.listeners.input({target: form.elements.project});
  const plansBeforeLookup = requests.filter(request => request.url === '/api/plan').length;
  const pendingLookup = submit();
  form.elements.project.value = '/changed-project';
  form.listeners.input({target: form.elements.project});
  resolveLookup({ok: true, json: async () => ({project: lookupProject})});
  await pendingLookup;
  assert.equal(requests.filter(request => request.url === '/api/plan').length, plansBeforeLookup);
  lookupPending = false;
  vm.runInContext('selectProject(registeredProjects[0])', context);
  allowGet = false;

  planActions = [{status: 'UPDATE', path: 'project.json', review: true}];
  await submit();
  assert.equal(preview.hidden, false);
  assert.match(element('#actions').children[0].textContent, /Install in \/project-a/);
  assert.equal(element('#actions').children[1].tagName, 'LABEL');
  assert.equal(element('#actions').children[1].children[0].value, 'project.json');
  assert.equal(element('#actions').children[1].children[0].checked, true);
  assert.equal(element('#actions').children[1].children[1].textContent, 'UPDATE · .rigsmith/project.json');
  planActions = [];
  form.elements.project.value = '/project-b';
  form.listeners.input();
  assert.equal(preview.hidden, true);
  await apply.onclick();
  assert.equal(requests.filter(request => request.url === '/api/apply').length, 0);

  planResponse = 'pending';
  const waiting = submit();
  await new Promise(resolve => setImmediate(resolve));
  form.elements.project.value = '/project-c';
  form.listeners.input();
  resolvePlan({ok: true, json: async () => ({id: 'late-plan', actions: []})});
  await waiting;
  assert.equal(preview.hidden, true);
  await apply.onclick();
  assert.equal(requests.filter(request => request.url === '/api/apply').length, 0);

  planResponse = null;
  planActions = [{status: 'CONFLICT', path: 'RIGSMITH.md', review: true},
                 {status: 'CONFLICT', path: 'project.json', review: true}];
  await submit();
  assert.match(element('#actions').children[0].textContent, /Install in \/project-c/);
  element('#actions').children[1].children[0].checked = false;
  apply.onclick();
  await apply.onclick();
  assert.equal(preview.hidden, true);
  assert.equal(requests.filter(request => request.url === '/api/apply').length, 1);
  assert.deepEqual(requests.filter(request => request.url === '/api/apply')[0].body.preserve, ['project.json']);

  allowGet = true;
  nativePending = true;
  const pendingNative = vm.runInContext("previewNative({action: 'publish', scope: 'user'})", context);
  nativeForm.elements.skills.value = 'harness-code-review';
  nativeForm.listeners.input();
  resolveNative();
  await pendingNative;
  assert.equal(element('#native-review').hidden, true);
  await element('#native-apply').onclick();
  assert.equal(requests.filter(request => request.url === '/api/native/apply').length, 0);
  nativePending = false;
  nativeConflicts = ['overlapping skills at different releases'];
  await vm.runInContext("previewNative({action: 'publish', scope: 'user'})", context);
  assert.equal(element('#native-apply').disabled, true);
  assert.match(element('#native-actions').textContent, /overlapping skills/);
  await element('#native-apply').onclick();
  assert.equal(requests.filter(request => request.url === '/api/native/apply').length, 0);
  nativeConflicts = [];
  await vm.runInContext("previewNative({action: 'publish', scope: 'user'})", context);
  assert.equal(element('#native-review').hidden, false);
  assert.equal(element('#native-apply').disabled, false);
  assert.match(element('#native-actions').textContent, /\/native\/skills\/harness-ai-plans/);
  const draft = form.elements.project.value;
  element('#profile-editor').value = 'draft profile during publication';
  await element('#native-apply').onclick();
  await element('#native-apply').onclick();
  assert.equal(requests.filter(request => request.url === '/api/native/apply').length, 1);
  assert.equal(form.elements.project.value, draft);
  assert.equal(element('#profile-editor').value, 'draft profile during publication');
  assert.equal(nativeForm.elements.skills.value, 'harness-code-review');
  await vm.runInContext("previewNative({action: 'rollback', release: 'b'.repeat(64)}, true)", context);
  assert.match(element('#native-actions').textContent, /UPDATE.*example\.toml/);
  assert.equal(element('#native-apply').disabled, false);
  await element('#native-apply').onclick();
  assert.equal(requests.filter(request => request.url === '/api/native/release/apply').length, 1);
  roleConflicts = ['role file changed'];
  await vm.runInContext("previewNative({action: 'rollback', release: 'b'.repeat(64)}, true)", context);
  assert.equal(element('#native-apply').disabled, true);
  element('#native-incomplete').onchange({target: {checked: true}});
  assert.equal(element('#native-apply').disabled, true);
  await element('#native-apply').onclick();
  assert.equal(requests.filter(request => request.url === '/api/native/release/apply').length, 1);
  roleConflicts = [];
  releaseSkillConflicts = ['skill file changed'];
  await vm.runInContext("previewNative({action: 'rollback', release: 'b'.repeat(64)}, true)", context);
  assert.equal(element('#native-incomplete-label').hidden, true);
  element('#native-incomplete').onchange({target: {checked: true}});
  assert.equal(element('#native-apply').disabled, true);
  releaseSkillConflicts = [];
  roleConflicts = ['role file changed'];
  backups = [{id: 'active-backup', original: '/home/.rigsmith/active.json', created: 'today', active_pointer: true}];
  await vm.runInContext('refresh()', context);
  await element('#backups').children[0].children[0].onclick();
  assert.deepEqual(requests.filter(request => request.url === '/api/native/release/plan').at(-1).body,
    {action: 'restore', backup_id: 'active-backup'});
  assert.equal(element('#native-apply').disabled, true);
  assert.equal(requests.filter(request => request.url === '/api/restore').length, 0);
  nativeStatus = null;
  await vm.runInContext('refresh()', context);
  assert.equal(vm.runInContext('nativeReviewRequired', context), true);
  nativeStatus = {state: 'pending', router_cleanup: {state: 'started', items: [
    {target: 'codex', path: '/home/.codex/AGENTS.md', backup: 'backup-1'}]}};
  await vm.runInContext('refresh()', context);
  assert.match(element('#native-status').children[1].textContent, /Router deactivation was interrupted/);
  assert.match(element('#native-status').children[2].textContent, /AGENTS\.md.*backup-1/);
  nativeStatus = {state: 'pending', project_removals: [{id: 'remove-1', project: '/project-a',
    state: 'prepared', next_action: 'Resume or cancel.'}]};
  context.window.confirm = () => true;
  await vm.runInContext('refresh()', context);
  const removal = element('#native-status').children[1];
  assert.deepEqual(removal.children.map(child => child.textContent), ['Resume', 'Cancel']);
  await removal.children[0].onclick();
  assert.deepEqual(requests.filter(request => request.url === '/api/project-removal/resume').at(-1).body,
    {id: 'remove-1', confirmed: true});
  nativeStatus.project_removals[0].state = 'roles_completed';
  await vm.runInContext('refresh()', context);
  assert.deepEqual(element('#native-status').children[1].children.map(child => child.textContent), ['Resume']);
  for (const state of ['skills_completed', 'files_started', 'files_executing', 'committed']) {
    nativeStatus.project_removals[0].state = state;
    await vm.runInContext('refresh()', context);
    assert.deepEqual(element('#native-status').children[1].children.map(child => child.textContent), ['Resume']);
  }
  nativeStatus = {state: 'pending', first_installs: [{operation_id: 'first-1', project: '/project-a',
    state: 'prepared', next_action: 'Install the reviewed router or cancel.'}]};
  context.window.confirm = () => true;
  await vm.runInContext('refresh()', context);
  const pending = element('#native-status').children[1];
  assert.match(pending.textContent, /\/project-a.*prepared/);
  assert.deepEqual(pending.children.map(child => child.textContent), ['Resume', 'Cancel']);
  await pending.children[0].onclick();
  assert.deepEqual(requests.filter(request => request.url === '/api/first-install/resume').at(-1).body,
    {id: 'first-1', confirmed: true});
  nativeStatus.first_installs[0].state = 'roles_published';
  await vm.runInContext('refresh()', context);
  assert.equal(element('#native-status').children[1].children.length, 0);
  form.elements.project.value = '/new-project';
  form.elements.codex = {value: 'on'};
  form.elements.agents = {value: 'on'};
  form.elements.skills = {value: ''};
  form.elements.router_only = {value: ''};
  form.listeners.input({target: form.elements.project});
  lookupProject = null;
  firstInstallPreview = {agents_enabled: true, skills_enabled: false, publication_notice: 'Native publication remains pending.',
    roles: {actions: [{action: 'CONFLICT', path: '.codex/agents/example.toml', conflicts: ['Existing role']}]}, skills: null};
  await submit();
  const discoveryRequest = requests.filter(request => request.url === '/api/plan').at(-1).body;
  assert.deepEqual(discoveryRequest.clients, ['codex']);
  assert.equal(discoveryRequest.skills, false);
  assert.ok(element('#actions').children.some(child => /publication remains pending/.test(child.textContent)));
  assert.match(element('#actions').children.at(-1).textContent, /CONFLICT.*Existing role/);
  assert.equal(apply.disabled, true);
  firstInstallPreview.roles.actions[0] = {action: 'CREATE', path: '.codex/agents/example.toml', conflicts: []};
  form.elements.enroll = {value: 'on'};
  firstInstallPreview.legacy_project_id = 'legacy';
  await submit();
  assert.equal(requests.filter(request => request.url === '/api/plan').at(-1).body.enroll, true);
  assert.ok(element('#actions').children.some(child => /existing router/.test(child.textContent)));
  assert.equal(apply.disabled, false);
  form.elements.enroll.value = '';
  firstInstallPreview = null;
  projectNativePreview = {registrations: [], role_removal: {project: '/new-project', actions: [
    {action: 'REMOVE', path: '.codex/agents/example.toml'}]}, conflicts: ['Role cleanup requires integration']};
  await submit();
  assert.equal(apply.disabled, true);
  assert.ok(element('#actions').children.some(child => /REMOVE.*example\.toml/.test(child.textContent)));
  const priorApplies = requests.filter(request => request.url === '/api/apply').length;
  await apply.onclick();
  assert.equal(requests.filter(request => request.url === '/api/apply').length, priorApplies);
}

main().catch(error => { console.error(error); process.exitCode = 1; });
