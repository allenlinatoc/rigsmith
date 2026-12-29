const message = document.querySelector('#message');
const projectForm = document.querySelector('#project-form');
let currentPlan = null;
let previewGeneration = 0;
let detailsGeneration = 0;
let profileData = {};
let registeredProjects = [];
let lastSelectedProject = null;
let resolvedProjectInput = null;
let profileEdited = false;
let releaseEdited = false;
let projectProfileGeneration = 0;
let projectProfilesPending = Promise.resolve(true);
let projectProfilesFailed = false;
let projectProfilesError = null;
let relocationGeneration = 0;
let relocationSource = null;
let relocationPlan = null;
let relocationChoices = new Map();
let refreshGeneration = 0;
let automaticReconciliation = null;
let preferenceGeneration = 0;
let preferenceChanging = false;
let pendingRelocatedSelection = null;
let nativePlan = null;
let nativeGeneration = 0;
let nativeReviewRequired = true;

function cancelNativePreview() {
  nativeGeneration += 1;
  nativePlan = null;
  document.querySelector('#native-review').hidden = true;
}

function nativeRegistrationText(registration) {
  const actions = registration.preview.actions.map(action => `${action.status} · ${registration.preview.root}/${action.name}`);
  const overlaps = (registration.scope_overlaps || []).map(item => `Duplicate ${item.scope} skill discovery · ${item.destination} (${item.release})`);
  return [`${registration.client} · ${registration.scope} · ${registration.actual_strategy}`,
    registration.project, `${registration.version} (${registration.release})`, ...actions, ...overlaps].filter(Boolean).join('\n');
}

async function previewNative(selection, releaseOperation = false) {
  cancelNativePreview();
  const generation = nativeGeneration;
  try {
    const result = await api(releaseOperation ? '/api/native/release/plan' : '/api/native/plan', selection);
    if (generation !== nativeGeneration) return;
    nativePlan = {...result, releaseOperation};
    const preview = result.action === 'repair' ? result.preview.preview : result.action === 'migrate' ? result.preview.registration : result.preview;
    const details = preview.entries ? preview.entries.map(entry => entry.preview ? nativeRegistrationText(entry.preview) : `${entry.client} · ${entry.project || entry.scope} · ${entry.conflicts.join(', ')}`) : [nativeRegistrationText(preview)];
    const roleEntries = preview.role_entries || [];
    roleEntries.forEach(entry => {
      const actions = (entry.preview?.actions || []).map(action => `${action.action} · ${entry.project}/${action.path}`);
      details.push([`Codex roles · ${entry.project}`, ...actions, ...entry.conflicts].join('\n'));
    });
    if (result.action === 'repair') details.push(`Republish missing owned packages: ${result.preview.missing.map(item => item.name).join(', ') || 'none'}`);
    if (result.action === 'migrate') {
      details.push(...result.preview.legacy_cleanup.map(item => `${item.status === 'CONFLICT_REMOVE' ? 'PRESERVE' : item.status} · ${item.path}`));
      details.push(...result.preview.legacy_observations.map(item => `Existing legacy path · ${item.path}`));
      details.push('Migration removes reviewed unchanged legacy files. Preview publication again after cleanup.');
    }
    if (result.conflicts.length) details.push(`Conflicts: ${result.conflicts.join('; ')}`);
    if (releaseOperation) details.unshift(`${selection.action} · Release ${preview.release}`);
    document.querySelector('#native-actions').textContent = details.join('\n\n') || 'No native registrations require changes.';
    document.querySelector('#native-incomplete-label').hidden = !releaseOperation || result.action === 'restore' || Boolean(roleEntries.length) || !result.conflicts.length;
    document.querySelector('#native-incomplete').checked = false;
    document.querySelector('#native-apply').disabled = result.conflicts.length > 0 || Boolean(preview.incompatible_archive);
    document.querySelector('#native-review').hidden = false;
  } catch (error) { if (generation === nativeGeneration) notify(error); }
}

function renderNativeStatus(status) {
  const list = document.querySelector('#native-status');
  if (!list) return;
  list.replaceChildren();
  nativeReviewRequired = !status || status.state !== 'synchronized' || Boolean(status.preview?.entries?.length) || Boolean(status.preview?.role_entries?.length);
  if (!status) { list.append(row('Native registration status unavailable')); return; }
  list.append(row(status.error || status.state.replaceAll('_', ' ')));
  if (status.router_cleanup?.state === 'started') {
    list.append(row('Router deactivation was interrupted. Inspect the recorded paths, backups, integration receipts and PATH registration before recovery.'));
    status.router_cleanup.items.forEach(item => list.append(row(`${item.target} · ${item.path} · backup ${item.backup || 'none'}`)));
  }
  (status.project_removals || []).forEach(operation => {
    const item = row(`${operation.project} · ${operation.state.replaceAll('_', ' ')} · ${operation.next_action}`);
    item.append(button('Resume', async () => {
      if (!window.confirm(`Resume reviewed cleanup for ${operation.project}?`)) return;
      const result = await api('/api/project-removal/resume', {id: operation.id, confirmed: true});
      await refresh();
      notify(result.complete ? 'Project removal completed.' : 'Cleanup stage verified; project removal remains pending.');
    }));
    if (operation.state === 'prepared') item.append(button('Cancel', async () => {
      if (!window.confirm(`Cancel the unstarted project removal for ${operation.project}?`)) return;
      await api('/api/project-removal/cancel', {id: operation.id, confirmed: true});
      await refresh();
      notify('Unstarted project removal cancelled.');
    }));
    list.append(item);
  });
  (status.first_installs || []).forEach(operation => {
    const item = row(`${operation.project} · ${operation.state.replaceAll('_', ' ')} · ${operation.next_action}`);
    if (operation.can_resume ?? operation.state !== 'roles_published') item.append(button('Resume', async () => {
      if (!window.confirm(`Resume the reviewed first installation for ${operation.project}?`)) return;
      await api('/api/first-install/resume', {id: operation.operation_id, confirmed: true});
      await refresh();
      notify('First-install stage advanced; review the remaining status.');
    }));
    if (operation.state === 'prepared') item.append(button('Cancel', async () => {
      if (!window.confirm(`Cancel the unstarted first installation for ${operation.project}?`)) return;
      await api('/api/first-install/cancel', {id: operation.operation_id, confirmed: true});
      await refresh();
      notify('Unstarted first installation cancelled.');
    }));
    list.append(item);
  });
  const entries = status.preview?.entries || [];
  if (status.state === 'synchronized' && !entries.length && !status.preview?.role_entries?.length) list.append(row('No native publication enabled'));
  entries.forEach(entry => {
    const registration = entry.preview;
    const summary = status.registrations?.find(item => item.id === entry.id);
    const detail = registration ? nativeRegistrationText(registration) : `${entry.client} · ${entry.project || entry.scope} · ${entry.strategy}`;
    const item = row(`${summary?.state || status.state} · ${detail}${entry.conflicts.length ? ` · Conflict: ${entry.conflicts.join('; ')}` : ''}`);
    item.append(button('Preview repair', () => previewNative({action: 'repair', intent_id: entry.id})));
    list.append(item);
  });
  (status.role_registrations || []).forEach(entry => {
    list.append(row(`${entry.state} · Codex roles · ${entry.project}${entry.conflicts.length ? ` · Conflict: ${entry.conflicts.join('; ')}` : ''}`));
  });
}

function scheduleProjectProfiles() {
  const generation = ++projectProfileGeneration;
  const release = projectForm.elements.release.value;
  const select = projectForm.elements.profile;
  projectProfilesFailed = false;
  select.disabled = true;
  projectProfilesPending = (async () => {
    try {
      const profiles = release ? await api(`/api/release-profiles?release=${encodeURIComponent(release)}`) : profileData;
      if (generation !== projectProfileGeneration) return false;
      const selected = select.value;
      select.replaceChildren();
      Object.keys(profiles).sort().forEach(name => select.add(new Option(name, name)));
      if (selected && !Object.prototype.hasOwnProperty.call(profiles, selected)) {
        select.add(new Option(`${selected} (pinned snapshot or unavailable)`, selected));
      }
      if (selected) select.value = selected;
      else if (Object.prototype.hasOwnProperty.call(profiles, 'default')) select.value = 'default';
      if (projectProfilesError && message.textContent === projectProfilesError) notify('');
      projectProfilesError = null;
      return true;
    } catch (error) {
      if (generation === projectProfileGeneration) {
        projectProfilesFailed = true;
        projectProfilesError = error instanceof Error ? error.message : String(error);
        notify(projectProfilesError);
      }
      return false;
    } finally {
      if (generation === projectProfileGeneration) select.disabled = false;
    }
  })();
  return projectProfilesPending;
}

function invalidatePreview() {
  previewGeneration += 1;
  detailsGeneration += 1;
  currentPlan = null;
  document.querySelector('#preview').hidden = true;
  document.querySelector('#project-details').hidden = true;
}

function fillProject(project, keepProfile = false, keepRelease = false) {
  if (projectForm.elements.enroll) projectForm.elements.enroll.checked = false;
  lastSelectedProject = project.path;
  resolvedProjectInput = project.path;
  projectForm.elements.project.value = project.path;
  const profiles = projectForm.elements.profile;
  if (!keepProfile && ![...profiles.options].some(option => option.value === project.profile)) {
    profiles.add(new Option(`${project.profile} (pinned snapshot)`, project.profile));
  }
  if (!keepProfile) profiles.value = project.profile;
  if (!keepRelease && project.release && ![...projectForm.elements.release.options].some(option => option.value === project.release)) {
    projectForm.elements.release.add(new Option(`${project.release} (unavailable)`, project.release));
  }
  if (!keepRelease) projectForm.elements.release.value = project.release || '';
  scheduleProjectProfiles();
}

function selectProject(project) {
  cancelRelocation();
  invalidatePreview();
  profileEdited = false;
  releaseEdited = false;
  fillProject(project);
}

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || 'Request failed');
  return result;
}
function notify(error) { message.textContent = error instanceof Error ? error.message : error; }
function row(text) { const element = document.createElement('div'); element.className = 'row'; element.textContent = text; return element; }
function projectStatusText(status) {
  const files = status.files.map(file => `${file.status} · .rigsmith/${file.path}\n  Installed SHA-256: ${file.installed_hash}\n  Current SHA-256: ${file.current_hash ?? '(missing)'}`).join('\n\n');
  const pending = (status.pending_first_installs || []).map(item => `First installation pending: ${item.state} · ${item.next_action}`);
  const choice = status.discovery_choices;
  const discovery = choice ? `Clients: ${choice.clients.join(', ') || '(none)'} · agents: ${choice.agents_enabled ? 'enabled' : 'disabled'} · skills: ${choice.skills_enabled ? 'enabled' : 'disabled'}${choice.router_only ? ' · router only' : ''}` : '';
  const warning = [status.identity_error || (status.relocation_from?.length ? `Possible relocation from ${status.relocation_from.join(', ')}` : ''), discovery, ...pending].filter(Boolean).join('\n');
  return `Project: ${status.project}\nProfile: ${status.settings.profile}\nPolicy: ${status.settings.policy}\nVersion: ${status.release.version}\nVersion hash: ${status.release.version_hash}${warning ? `\n${warning}` : ''}\n\n${files}`;
}
function actionRow(action, prefix = '') {
  const text = `${action.status} · ${prefix}${action.path}`;
  if (!action.review) return row(text);
  const label = document.createElement('label');
  label.className = 'row review-choice';
  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.value = action.path;
  checkbox.checked = true;
  const description = document.createElement('span');
  description.textContent = text;
  label.append(checkbox, description);
  return label;
}
function button(label, action) { const element = document.createElement('button'); element.textContent = label; element.type = 'button'; element.onclick = async () => { try { await action(); } catch (error) { notify(error); } }; return element; }
async function showProjectDetails(endpoint, data, render) {
  const generation = ++detailsGeneration;
  document.querySelector('#project-details').hidden = true;
  try {
    const result = await api(endpoint, data);
    if (generation !== detailsGeneration) return;
    const details = document.querySelector('#project-details');
    details.hidden = false;
    details.textContent = render(result);
  } catch (error) { if (generation === detailsGeneration) notify(error); }
}
function showRuntime(runtime) {
  const changed = Boolean(runtime?.restart_required);
  const note = document.querySelector('#restart-note');
  note.hidden = !changed;
  note.textContent = runtime?.active_release ? 'The active release changed. Restart the dashboard to use it.' : 'Rigsmith is deactivated. Close this dashboard.';
  document.querySelector('#restart').hidden = !changed || !runtime?.active_release;
}

function cancelRelocation() {
  relocationGeneration += 1;
  relocationSource = null;
  relocationPlan = null;
  relocationChoices = new Map();
  document.querySelector('#relocation-panel').hidden = true;
  document.querySelector('#relocation-review').hidden = true;
}

function invalidateRelocationReview() {
  relocationGeneration += 1;
  relocationPlan = null;
  relocationChoices = new Map();
  document.querySelector('#relocation-review').hidden = true;
}

function startRelocation(project) {
  cancelRelocation();
  invalidatePreview();
  relocationSource = project.path;
  document.querySelector('#relocation-source').textContent = `Registered location: ${project.path}`;
  document.querySelector('#relocation-destination').value = project.relocations?.[0]?.new || '';
  document.querySelector('#relocation-search').value = '';
  document.querySelector('#relocation-candidates').replaceChildren();
  document.querySelector('#relocation-panel').hidden = false;
}

function updateRelocationApply() {
  const preview = relocationPlan?.preview;
  const missingChoice = [...relocationChoices.values()].some(select => !select.value);
  const pending = preview?.pending || [];
  document.querySelector('#relocation-apply').disabled = !preview || missingChoice ||
    pending.some(item => !item.safe) || (pending.length > 0 && !document.querySelector('#relocation-pending').checked);
}

function renderRelocationPlan(plan) {
  relocationPlan = plan;
  relocationChoices = new Map();
  const preview = plan.preview;
  const files = preview.files.map(item => `${item.status} · .rigsmith/${item.path}\n  Installed: ${item.installed_hash}\n  Current: ${item.current_hash ?? '(missing)'}`).join('\n');
  const backups = preview.backups.map(item => `${item.id}: ${item.original} → ${item.target}\n  Origin: ${item.origin}${item.associated ? ' · associated' : ' · choice required'}${item.integrity_error ? ` · ${item.integrity_error}` : ''}${item.conflicting_owner ? ' · referenced by another owner' : ''}${item.unsafe_origin ? ' · unsafe historical origin' : ''}`).join('\n');
  const pending = preview.pending.map(item => `${item.id}: ${item.action} .rigsmith/${item.path} · ${item.safe ? 'reviewable' : 'cannot safely move'}\n  Before: ${item.before ?? '(missing)'} · Current: ${item.current ?? '(missing)'} · Expected: ${item.effective_after ?? '(missing)'} · Backup: ${item.original_backup || 'none'}`).join('\n');
  const roleMoves = (preview.native_roles?.roles || []).map(item => `${item.receipt.destination} → ${item.target}\n  SHA-256: ${item.receipt.hash}`).join('\n');
  document.querySelector('#relocation-summary').textContent =
    `From: ${preview.old} (${preview.old_state})\nTo: ${preview.new}\nProfile: ${preview.registration.profile}\nPolicy: ${preview.registration.policy}\nRelease: ${preview.registration.release || 'follow active'}\nConfidence: ${preview.confidence}\nIdentity match: ${preview.identity_match ? 'yes' : 'no'}\nRecorded IDs: ${JSON.stringify(preview.identity)}\nDestination IDs: ${JSON.stringify(preview.directory_identity)}\n${preview.reasons.join('\n')}\n${preview.settings_error || ''}\n\nCurrent settings:\n${preview.settings ? JSON.stringify(preview.settings, null, 2) : '(unavailable)'}\n\nManaged files (${preview.files.length}):\n${files}\n\nNative roles (${preview.native_roles?.roles.length || 0}):\n${roleMoves || 'none'}\n\nBackups (${preview.backups.length}):\n${backups || 'none'}\n\nInterrupted operations (${preview.pending.length}):\n${pending || 'none'}`;
  const choices = document.querySelector('#relocation-choices');
  choices.replaceChildren();
  preview.backups.filter(item => !item.associated).forEach(item => {
    const label = document.createElement('label');
    label.textContent = `Backup ${item.id} (${item.original})`;
    const select = document.createElement('select');
    select.add(new Option('Choose a destination', ''));
    select.add(new Option('Retain historical destination', 'retain'));
    if (!item.integrity_error && !item.conflicting_owner && !item.unsafe_origin) {
      select.add(new Option(`Retarget to ${item.target}`, 'retarget'));
    }
    select.onchange = updateRelocationApply;
    label.append(select);
    choices.append(label);
    relocationChoices.set(item.id, select);
  });
  document.querySelector('#relocation-pending').checked = false;
  document.querySelector('#relocation-pending-label').hidden = preview.pending.length === 0;
  document.querySelector('#relocation-review').hidden = false;
  updateRelocationApply();
}

async function discoverRelocation() {
  if (!relocationSource) return;
  invalidateRelocationReview();
  const generation = relocationGeneration;
  const candidate = document.querySelector('#relocation-destination').value.trim() || null;
  const search = document.querySelector('#relocation-search').value.trim();
  const result = await api('/api/project/relocation/discover', {
    old: relocationSource, candidate, search_roots: search ? [search] : []
  });
  if (generation !== relocationGeneration) return;
  const list = document.querySelector('#relocation-candidates');
  list.replaceChildren();
  result.candidates.forEach(item => {
    const entry = row(`${item.new} · ${item.confidence}${item.reasons.length ? ` · ${item.reasons.join('; ')}` : ''}`);
    entry.append(button('Use', () => {
      document.querySelector('#relocation-destination').value = item.new;
      invalidateRelocationReview();
    }));
    list.append(entry);
  });
  if (!result.candidates.length) list.append(row('No matching candidate found. You can enter a destination for review.'));
  (result.unmatched || []).forEach(item => list.append(row(`${item.old}: ${item.reason}`)));
  result.warnings.forEach(warning => list.append(row(warning)));
  if (result.incomplete) list.append(row('Search was incomplete; automatic reconciliation is unavailable.'));
}

async function previewRelocation() {
  if (!relocationSource) return;
  invalidateRelocationReview();
  const generation = relocationGeneration;
  const result = await api('/api/project/relocation/plan', {
    old: relocationSource, new: document.querySelector('#relocation-destination').value.trim()
  });
  if (generation === relocationGeneration) renderRelocationPlan(result);
}

async function applyRelocation() {
  if (!relocationPlan || document.querySelector('#relocation-apply').disabled) return;
  const plan = relocationPlan;
  const generation = relocationGeneration;
  if (!window.confirm(`Update the registration from ${plan.preview.old} to ${plan.preview.new}?`)) return;
  const backupDecisions = Object.fromEntries([...relocationChoices].map(([id, select]) => [id, select.value]));
  const selected = projectForm.elements.project.value;
  document.querySelector('#relocation-apply').disabled = true;
  let result;
  try {
    result = await api('/api/project/relocation/apply', {
      id: plan.id, confirmed: true, backup_decisions: backupDecisions,
      review_pending: document.querySelector('#relocation-pending').checked
    });
  } catch (error) {
    if (generation === relocationGeneration) {
      invalidateRelocationReview();
      notify(error);
    }
    return;
  }
  if (generation !== relocationGeneration) {
    await refresh();
    return;
  }
  cancelRelocation();
  invalidatePreview();
  projectProfileGeneration += 1;
  if (projectForm.elements.project.value === selected && selected === result.old) {
    projectForm.elements.project.value = result.new;
    pendingRelocatedSelection = result.new;
    lastSelectedProject = null;
  }
  const refreshNotice = await refresh();
  notify([`Relocated ${result.old} → ${result.new}`, refreshNotice].filter(Boolean).join(' '));
}

async function refresh() {
  const generation = ++refreshGeneration;
  const selection = projectForm.elements.project.value;
  const selectionGeneration = previewGeneration;
  const preferenceRequest = preferenceGeneration;
  const responses = await Promise.allSettled([
    api('/api/status'), api('/api/projects'), api('/api/profiles'), api('/api/releases'), api('/api/backups'), api('/api/integrations'), api('/api/runtime'), api('/api/project/relocation/preference'), api('/api/native/status')
  ]);
  if (generation !== refreshGeneration) return;
  const defaults = [null, registeredProjects, profileData, [], [], [], null, null, null];
  let [status, projects, profiles, releases, backups, clients, runtime, preference, nativeStatus] = responses.map((response, index) =>
    response.status === 'fulfilled' ? response.value : defaults[index]);
  const errors = responses.filter(response => response.status === 'rejected').map(response => response.reason.message);
  let relocationNotice = '';
  if (preference && preferenceRequest === preferenceGeneration && !preferenceChanging) {
    document.querySelector('#auto-relocate').checked = preference?.enabled === true;
  }
  if (preference?.enabled === true && !preferenceChanging && !runtime?.restart_required) {
    try {
      if (!automaticReconciliation) {
        automaticReconciliation = api('/api/project/relocation/reconcile', {automatic: true})
          .finally(() => { automaticReconciliation = null; });
      }
      const result = await automaticReconciliation;
      if (generation !== refreshGeneration) return;
      const moved = result.results.filter(item => item.status === 'relocated');
      const needsReview = result.results.filter(item => item.status !== 'relocated').length + (result.unmatched?.length || 0);
      if (moved.length) {
        const selectedMove = moved.find(item => item.old === selection);
        const updateSelection = selectedMove && projectForm.elements.project.value === selection && previewGeneration === selectionGeneration;
        invalidatePreview();
        projectProfileGeneration += 1;
        if (moved.some(item => item.old === relocationSource)) cancelRelocation();
        if (updateSelection) {
          projectForm.elements.project.value = selectedMove.new;
          pendingRelocatedSelection = selectedMove.new;
          lastSelectedProject = null;
        }
        try {
          projects = await api('/api/projects');
          if (generation !== refreshGeneration) return;
        } catch (error) {
          if (generation !== refreshGeneration) return;
          errors.push(`Reloading projects: ${error.message}`);
        }
      }
      const warnings = (result.warnings || []).slice(0, 3).join('; ');
      if (moved.length || needsReview || result.incomplete || warnings) {
        const pairs = moved.map(item => `${item.old} → ${item.new}`).join('; ');
        const review = [...result.results.filter(item => item.status !== 'relocated')
          .map(item => `${item.old}: ${item.reason || (item.reasons || []).join('; ')}`),
          ...(result.unmatched || []).map(item => `${item.old}: ${item.reason}`)].slice(0, 3).join('; ');
        relocationNotice = `${moved.length} project(s) reconciled${pairs ? `: ${pairs}` : ''}${needsReview ? `; ${needsReview} need review${review ? ` (${review})` : ''}` : ''}${result.incomplete ? '; discovery incomplete' : ''}${warnings ? `; ${warnings}` : ''}.`;
      }
    } catch (error) {
      if (generation !== refreshGeneration) return;
      errors.push(`Automatic relocation: ${error.message}`);
    }
  }
  if (relocationSource && !projects.some(project => project.path === relocationSource)) {
    const matches = projects.filter(project => (project.relocated_from || []).includes(relocationSource));
    if (matches.length === 1) {
      const previousSource = relocationSource;
      cancelRelocation();
      if (!relocationNotice) relocationNotice = `Project registration moved: ${previousSource} → ${matches[0].path}. The previous relocation review was closed.`;
    }
  }
  if (projectForm.elements.project.value === selection && previewGeneration === selectionGeneration &&
      !projects.some(project => project.path === selection)) {
    const matches = projects.filter(project => (project.relocated_from || []).includes(selection));
    if (matches.length === 1) {
      invalidatePreview();
      projectProfileGeneration += 1;
      if (relocationSource === selection) cancelRelocation();
      projectForm.elements.project.value = matches[0].path;
      pendingRelocatedSelection = matches[0].path;
      lastSelectedProject = null;
      if (!relocationNotice) relocationNotice = `Project registration moved: ${selection} → ${matches[0].path}.`;
    }
  }
  registeredProjects = projects;
  document.querySelector('#release').textContent = status ? `${status.version} · ${status.version_hash}` : 'Active release unavailable. Review the archived releases below.';
  if (responses[6].status === 'fulfilled') showRuntime(runtime);
  const projectList = document.querySelector('#projects'); projectList.replaceChildren();
  projects.forEach(project => {
    const settings = project.settings_error ? ` · Settings unavailable: ${project.settings_error}` : project.settings_modified ? ' · Settings modified' : '';
    const version = releases.find(release => release.valid && release.version_hash === project.current_release)?.version;
    const current = project.current_release ? ` · ${version ? `${version} ` : ''}${project.current_release.slice(0, 12)}` : '';
    const state = project.path_state || (project.exists ? 'registered' : 'missing');
    const stateLabel = {missing: 'Missing', unavailable: 'Unavailable', 'case-changed': 'Case changed'}[state] || state;
    const suggestions = (project.relocations || []).map(item =>
      `${item.new} (${item.confidence}${item.reasons?.length ? `: ${item.reasons.join('; ')}` : ''})`).join(', ');
    const pathError = project.path_error || project.identity_error;
    const item = row(`${project.path} · ${project.profile} · ${project.policy}${state === 'registered' ? ' · Registered' + current + settings : ` · ${stateLabel}${suggestions ? ` · Possible: ${suggestions}` : ''}${pathError ? ` · ${pathError}` : ''}`}`);
    if (state !== 'registered' || !project.exists) {
      item.append(button('Relocate', () => startRelocation(project)));
      if (state === 'missing') item.append(button('Forget', async () => {
        if (!window.confirm(`Forget the missing project ${project.path}? Its ownership records will be removed. Backups will remain.`)) return;
        await api('/api/project/forget', {project: project.path});
        await refresh();
        notify('Missing project forgotten');
      }));
      projectList.append(item);
      return;
    }
    item.append(button('Select', () => selectProject(project)),
      button('Status', () => showProjectDetails('/api/project/status', {project: project.path}, projectStatusText)),
      button('Context', () => showProjectDetails('/api/context', {project: project.path}, result => result.context)));
    projectList.append(item);
  });
  const profileSelect = document.querySelector('#profile');
  const previousProfile = profileSelect.value;
  profileSelect.replaceChildren();
  Object.keys(profiles).sort().forEach(name => profileSelect.add(new Option(name, name)));
  if (previousProfile && !Object.prototype.hasOwnProperty.call(profiles, previousProfile)) {
    profileSelect.add(new Option(`${previousProfile} (not in active release)`, previousProfile));
  }
  if (previousProfile) profileSelect.value = previousProfile;
  else if (Object.prototype.hasOwnProperty.call(profiles, 'default')) profileSelect.value = 'default';
  profileData = profiles;
  const editorSelect = document.querySelector('#profile-editor-select');
  const editor = document.querySelector('#profile-editor');
  const previousEditor = editorSelect.value;
  const previousEditorText = editor.value;
  editorSelect.replaceChildren();
  Object.keys(profiles).sort().forEach(name => editorSelect.add(new Option(name, name)));
  if (previousEditor) {
    if (!Object.prototype.hasOwnProperty.call(profiles, previousEditor)) {
      editorSelect.add(new Option(`${previousEditor} (unavailable)`, previousEditor));
    }
    editorSelect.value = previousEditor;
    editor.value = previousEditorText;
  } else if (editorSelect.value) editor.value = JSON.stringify(profiles[editorSelect.value], null, 2);
  const releaseSelect = document.querySelector('#release-select');
  const previousRelease = releaseSelect.value;
  releaseSelect.replaceChildren(new Option('Follow active release', ''));
  const releaseList = document.querySelector('#releases'); releaseList.replaceChildren();
  releases.forEach(release => {
    if (!release.valid) {
      releaseList.append(row(`${release.version_hash} · Unavailable · ${release.error}`));
      return;
    }
    releaseSelect.add(new Option(`${release.version} · ${release.version_hash.slice(0, 12)}`, release.version_hash));
    const item = row(`${release.version} · ${release.version_hash}`);
    item.append(button('Activate', async () => { if (nativeReviewRequired) return previewNative({action: 'rollback', release: release.version_hash}, true); await api('/api/rollback', {release: release.version_hash}); await refresh(); notify('Release activated'); }));
    releaseList.append(item);
  });
  if (previousRelease && ![...releaseSelect.options].some(option => option.value === previousRelease)) {
    releaseSelect.add(new Option(`${previousRelease} (unavailable)`, previousRelease));
  }
  releaseSelect.value = previousRelease;
  const selectedProject = registeredProjects.find(project => project.path === projectForm.elements.project.value);
  if (selectedProject && selectedProject.path !== lastSelectedProject && pendingRelocatedSelection === selectedProject.path) {
    fillProject(selectedProject, profileEdited, releaseEdited);
    pendingRelocatedSelection = null;
  } else if (selectedProject && selectedProject.path !== lastSelectedProject) selectProject(selectedProject);
  else if (!selectedProject) lastSelectedProject = null;
  scheduleProjectProfiles();
  const backupList = document.querySelector('#backups'); backupList.replaceChildren();
  backups.forEach(backup => { const item = row(`${backup.created} · ${backup.original}${backup.origin && backup.origin !== backup.original ? ` · Origin: ${backup.origin}` : ''}${backup.historical_destination ? ' · Historical destination' : ''}`); item.append(button('Restore', async () => { if (backup.active_pointer) { await previewNative({action: 'restore', backup_id: backup.id}, true); return; } if (backup.historical_destination && !window.confirm(`Restore this backup to its historical destination ${backup.original}?`)) return; await api('/api/restore', {id: backup.id, confirm_historical: Boolean(backup.historical_destination)}); await refresh(); notify('Backup restored'); })); backupList.append(item); });
  const integrations = document.querySelector('#integrations'); integrations.replaceChildren();
  clients.forEach(client => { const item = row(`${client.target} · ${client.error || client.path}`); if (!client.error) item.append(button('Enable', async () => { if (!window.confirm(`${client.hash ? 'Update and back up' : 'Create'} ${client.path}?`)) return; await api('/api/router', {target: client.target, enabled: true, before: client.hash, path: client.path}); await refresh(); notify(`${client.target} enabled`); }), button('Disable', async () => { if (!window.confirm(`Remove the Rigsmith router for ${client.target}?`)) return; await api('/api/router', {target: client.target, enabled: false}); await refresh(); notify(`${client.target} disabled`); })); integrations.append(item); });
  renderNativeStatus(nativeStatus);
  const refreshNotice = [relocationNotice, errors.length ? `Some dashboard data could not be loaded: ${errors.join('; ')}` : ''].filter(Boolean).join(' ');
  if (refreshNotice) notify(refreshNotice);
  return refreshNotice;
}
async function preview(operation) {
  invalidatePreview();
  const generation = previewGeneration;
  const inputPath = projectForm.elements.project.value;
  if (resolvedProjectInput !== inputPath) {
    const result = await api('/api/project/lookup', {project: inputPath});
    if (generation !== previewGeneration) return;
    if (result.relocation_from?.length) {
      const source = registeredProjects.find(item => item.path === result.relocation_from[0]) || {path: result.relocation_from[0]};
      startRelocation(source);
      document.querySelector('#relocation-destination').value = inputPath;
      notify('Review the existing project registration before changing its files.');
      return;
    }
    if (result.project) fillProject(result.project, profileEdited, releaseEdited);
    else {
      if (!profileEdited && [...projectForm.elements.profile.options].some(option => option.value === 'default')) {
        projectForm.elements.profile.value = 'default';
      }
      if (!releaseEdited) {
        projectForm.elements.release.value = '';
        scheduleProjectProfiles();
      }
      lastSelectedProject = null;
      resolvedProjectInput = inputPath;
    }
  }
  if (operation === 'install') {
    if (projectProfilesFailed) scheduleProjectProfiles();
    if (!await projectProfilesPending) return;
  }
  if (generation !== previewGeneration) return;
  const data = new FormData(projectForm); const release = data.get('release');
  const project = data.get('project');
  const request = {operation, project, profile: data.get('profile'), policy: release ? 'pinned' : 'follow', release: release || null};
  if (operation === 'install' && (data.get('enroll') || (!lastSelectedProject && (data.get('codex') || data.get('router_only'))))) {
    if (data.get('enroll')) request.enroll = true;
    request.clients = data.get('codex') ? ['codex'] : [];
    request.router_only = Boolean(data.get('router_only'));
    request.agents = data.get('agents') ? null : false;
    request.skills = data.get('skills') ? null : false;
  }
  const plan = await api('/api/plan', request);
  if (generation !== previewGeneration) return;
  currentPlan = plan;
  const list = document.querySelector('#actions'); list.replaceChildren();
  list.append(row(`${operation === 'uninstall' ? 'Uninstall from' : 'Install in'} ${project}`));
  if (currentPlan.installation) list.append(row(`Release ${currentPlan.installation.version} · ${currentPlan.installation.release} · Profile ${currentPlan.installation.profile}`));
  currentPlan.actions.forEach(action => list.append(actionRow(action, '.rigsmith/')));
  if (currentPlan.native) {
    currentPlan.native.registrations.forEach(registration => list.append(row(nativeRegistrationText(registration))));
    for (const entry of currentPlan.native.transition?.role_entries || []) {
      for (const action of entry.preview?.actions || []) {
        list.append(row(`${action.action} · ${entry.project}/${action.path}`));
      }
    }
    (currentPlan.native.role_removal?.actions || []).forEach(action => list.append(row(`${action.action} · ${currentPlan.native.role_removal.project}/${action.path}`)));
    if (currentPlan.native.conflicts.length) list.append(row(`Native conflicts: ${currentPlan.native.conflicts.join('; ')}`));
  }
  const discovery = currentPlan.first_install;
  let discoveryConflicts = false;
  if (discovery) {
    if (discovery.legacy_project_id) list.append(row('Enroll this registered project with its existing router.'));
    list.append(row(`Codex agents: ${discovery.agents_enabled ? 'enabled' : 'disabled'} · skills: ${discovery.skills_enabled ? 'enabled' : 'disabled'}`));
    if (discovery.publication_notice) list.append(row(discovery.publication_notice));
    for (const action of discovery.roles?.actions || []) {
      list.append(row(`${action.action} · ${action.path}${action.conflicts.length ? ` · ${action.conflicts.join('; ')}` : ''}`));
      discoveryConflicts ||= action.action !== 'CREATE';
    }
    if (discovery.skills) list.append(row(discovery.skills.warning));
    for (const action of discovery.skills?.actions || []) {
      list.append(row(`${action.status} · ${discovery.skills.root}/${action.name}${action.discovery_conflicts.length ? ` · ${action.discovery_conflicts.join('; ')}` : ''}`));
      discoveryConflicts ||= action.status !== 'CREATE';
    }
  }
  document.querySelector('#apply').disabled = discoveryConflicts || Boolean(currentPlan.native?.conflicts.length);
  document.querySelector('#preview').hidden = false;
}
function runRelocation(action) {
  const pending = action();
  const generation = relocationGeneration;
  return pending.catch(error => { if (generation === relocationGeneration) notify(error); });
}
document.querySelector('#relocation-discover').onclick = () => runRelocation(discoverRelocation);
document.querySelector('#relocation-preview').onclick = () => runRelocation(previewRelocation);
document.querySelector('#relocation-apply').onclick = () => runRelocation(applyRelocation);
document.querySelector('#relocation-cancel').onclick = cancelRelocation;
document.querySelector('#relocation-destination').addEventListener('input', invalidateRelocationReview);
document.querySelector('#relocation-search').addEventListener('input', invalidateRelocationReview);
document.querySelector('#relocation-pending').onchange = updateRelocationApply;
document.querySelector('#auto-relocate').onchange = async event => {
  const control = event.target;
  const enabled = control.checked;
  if (enabled && !window.confirm('Enable automatic reconciliation for verified folder moves? Identities will be recorded for intact registered projects.')) {
    control.checked = false;
    return;
  }
  const generation = ++preferenceGeneration;
  preferenceChanging = true;
  control.disabled = true;
  let persisted = false;
  try {
    const result = await api('/api/project/relocation/preference', {enabled});
    if (generation !== preferenceGeneration) return;
    persisted = true;
    control.checked = result.enabled;
    preferenceChanging = false;
    const notice = await refresh();
    const review = result.baseline.filter(item => item.status === 'review').length;
    notify(`${notice || (enabled ? 'Automatic relocation enabled' : 'Automatic relocation disabled')}${review ? `; ${review} baseline project(s) need review` : ''}`);
  } catch (error) {
    if (generation === preferenceGeneration) {
      if (!persisted) control.checked = !enabled;
      notify(error);
    }
  } finally {
    if (generation === preferenceGeneration) {
      preferenceChanging = false;
      control.disabled = false;
    }
  }
};
projectForm.onsubmit = async event => { event.preventDefault(); try { await preview('install'); } catch (error) { notify(error); } };
projectForm.addEventListener('input', event => {
  invalidatePreview();
  if (event?.target === projectForm.elements.project) {
    cancelRelocation();
    pendingRelocatedSelection = null;
    resolvedProjectInput = null;
    lastSelectedProject = null;
    profileEdited = false;
    releaseEdited = false;
  } else if (event?.target === projectForm.elements.profile) profileEdited = true;
  else if (event?.target === projectForm.elements.release) releaseEdited = true;
});
projectForm.addEventListener('change', event => {
  invalidatePreview();
  if (event?.target === projectForm.elements.profile) profileEdited = true;
  else if (event?.target === projectForm.elements.release) { releaseEdited = true; scheduleProjectProfiles(); }
});
projectForm.elements.project.onchange = event => { const project = registeredProjects.find(item => item.path === event.target.value); if (project) selectProject(project); };
document.querySelector('#uninstall').onclick = async () => { try { await preview('uninstall'); } catch (error) { notify(error); } };
document.querySelector('#project-instructions').onclick = async () => {
  const generation = previewGeneration;
  const detailsRequest = ++detailsGeneration;
  document.querySelector('#project-details').hidden = true;
  try {
    if (projectProfilesFailed) scheduleProjectProfiles();
    if (!await projectProfilesPending || generation !== previewGeneration || detailsRequest !== detailsGeneration) return;
    const profile = projectForm.elements.profile.value;
    if (!profile) throw new Error('Select a profile to view its instructions');
    const release = projectForm.elements.release.value || null;
    const result = await api('/api/instructions', {profile, release});
    if (generation !== previewGeneration || detailsRequest !== detailsGeneration) return;
    const details = document.querySelector('#project-details');
    details.hidden = false;
    details.textContent = result.context;
  } catch (error) { if (generation === previewGeneration && detailsRequest === detailsGeneration) notify(error); }
};
document.querySelector('#apply').onclick = async () => { try { if (!currentPlan || currentPlan.native?.conflicts.length) return; const preserve = [...document.querySelectorAll('#actions input:checked')].map(item => item.value); const id = currentPlan.id; invalidatePreview(); const result = await api('/api/apply', {id, preserve}); await refresh(); notify(result.complete ? 'Changes applied' : result.message || 'Operation incomplete because managed files were preserved'); } catch (error) { await refresh().catch(() => {}); notify(error); } };
document.querySelector('#update-form').onsubmit = async event => { event.preventDefault(); try { const data = new FormData(event.target); const selection = {upstream: data.get('upstream') || null, branch: data.get('branch') || null}; if (nativeReviewRequired) return previewNative({action: 'update', ...selection}, true); notify('Updating…'); await api('/api/update', selection); await refresh(); const runtime = await api('/api/runtime'); notify(runtime.restart_required ? 'Rigsmith updated. Restart the dashboard to continue.' : 'Rigsmith updated'); } catch (error) { notify(error); } };
document.querySelector('#check-update').onclick = async () => { try { const data = new FormData(document.querySelector('#update-form')); const result = await api('/api/check-update', {upstream: data.get('upstream') || null, branch: data.get('branch') || null}); notify(result.update_available === null ? `Latest commit ${result.latest_commit}; installed source commit is unknown` : result.update_available ? `Update available: ${result.latest_commit}` : 'Rigsmith is up to date'); } catch (error) { notify(error); } };
document.querySelector('#refresh').onclick = () => refresh().catch(notify);
document.querySelector('#validate-release').onclick = async () => { try { await api('/api/validate'); notify('Release integrity and component checks passed'); } catch (error) { notify(error); } };
document.querySelector('#restart').onclick = async () => {
  try {
    const expected = (await api('/api/runtime')).active_release;
    await api('/api/restart', {});
    notify('Restarting dashboard…');
    for (let attempt = 0; attempt < 60; attempt += 1) {
      await new Promise(resolve => setTimeout(resolve, 500));
      try {
        await fetch('/', {cache: 'no-store'});
        const response = await fetch('/api/runtime', {cache: 'no-store'});
        if (response.status === 404) {
          window.location.reload();
          return;
        }
        if (!response.ok) continue;
        const runtime = await response.json();
        if (!runtime.restart_required && runtime.server_release === expected) {
          window.location.reload();
          return;
        }
      } catch (error) {
        // The server is unavailable while the new release starts.
      }
    }
    notify('The dashboard did not restart. Start it again with rigsmith serve.');
  } catch (error) { notify(error); }
};
document.querySelector('#profile-editor-select').onchange = event => { document.querySelector('#profile-editor').value = JSON.stringify(profileData[event.target.value], null, 2); };
document.querySelector('#profile-save').onclick = async () => {
  try {
    const editor = document.querySelector('#profile-editor');
    const select = document.querySelector('#profile-editor-select');
    const draft = editor.value;
    const selected = select.value;
    const profile = JSON.parse(draft);
    const result = await api('/api/profile/save', {profile});
    if (result.review) {
      const affected = result.review.role_entries.flatMap(entry =>
        entry.preview.actions.filter(action => action.action !== 'KEEP')
          .map(action => `${action.action} · ${entry.project}/${action.path}`));
      if (!window.confirm([`Save ${profile.id} and reconcile roles in following projects?`, ...affected].join('\n'))) return;
      if (editor.value !== draft || select.value !== selected) throw new Error('Profile changed during review. Preview again.');
      await api('/api/profile/save', {profile, native_revision: result.review.revision});
    }
    await refresh();
    const unchanged = editor.value === draft && select.value === selected;
    if (unchanged && Object.prototype.hasOwnProperty.call(profileData, profile.id)) {
      select.value = profile.id;
      editor.value = JSON.stringify(profileData[profile.id], null, 2);
    }
    notify(unchanged ? 'Profile saved' : 'Profile saved; the editor changed since submission');
  } catch (error) { notify(error); }
};
document.querySelector('#profile-delete').onclick = async () => { try { await api('/api/profile/delete', {name: document.querySelector('#profile-editor-select').value}); await refresh(); notify('Profile deleted'); } catch (error) { notify(error); } };
document.querySelector('#profile-instructions').onclick = async () => { try { const result = await api('/api/instructions', {profile: document.querySelector('#profile-editor-select').value}); const details = document.querySelector('#profile-details'); details.hidden = false; details.textContent = result.context; } catch (error) { notify(error); } };
document.querySelector('#recover').onclick = async () => { try { const result = await api('/api/recover', {}); notify(`Recovered ${result.operations.length} operations`); } catch (error) { notify(error); } };
document.querySelector('#deactivate').onclick = async () => { try { if (!window.confirm('Deactivate Rigsmith and remove its global client routers? Project data and releases will remain.')) return; if (nativeReviewRequired) return previewNative({action: 'deactivate'}, true); await api('/api/deactivate', {}); notify('Rigsmith deactivated. Close this dashboard.'); } catch (error) { notify(error); } };
document.querySelector('#legacy-preview').onclick = async () => { try { invalidatePreview(); const generation = previewGeneration; const plan = await api('/api/legacy/plan', {}); if (generation !== previewGeneration) return; currentPlan = plan; const list = document.querySelector('#actions'); list.replaceChildren(); list.append(row('Legacy cleanup')); currentPlan.actions.forEach(action => list.append(actionRow(action))); document.querySelector('#preview').hidden = false; document.querySelector('#preview').scrollIntoView(); } catch (error) { notify(error); } };
const nativeForm = document.querySelector('#native-form');
if (nativeForm) {
  const nativeSelection = action => {
    const scope = nativeForm.elements.scope.value;
    const selection = {action, scope};
    if (scope === 'project') selection.project = nativeForm.elements.project.value;
    else if (['publish', 'migrate'].includes(action) && nativeForm.elements.skills.value.trim()) selection.skills = nativeForm.elements.skills.value.split(',').map(name => name.trim());
    return selection;
  };
  nativeForm.addEventListener('input', cancelNativePreview);
  nativeForm.onsubmit = event => { event.preventDefault(); previewNative(nativeSelection('publish')); };
  document.querySelector('#native-remove').onclick = () => previewNative(nativeSelection('remove'));
  document.querySelector('#native-refresh').onclick = () => previewNative({action: 'refresh'});
  document.querySelector('#native-migrate').onclick = () => previewNative(nativeSelection('migrate'));
  document.querySelector('#native-cancel').onclick = cancelNativePreview;
  document.querySelector('#native-incomplete').onchange = event => {
    document.querySelector('#native-apply').disabled = !nativePlan || Boolean(nativePlan.preview.incompatible_archive) || Boolean(nativePlan.preview.role_entries?.some(entry => entry.conflicts.length)) || (nativePlan.conflicts.length > 0 && (nativePlan.action === 'restore' || Boolean(nativePlan.preview.role_entries?.length) || !event.target.checked));
  };
  document.querySelector('#native-apply').onclick = async () => {
    try {
      if (!nativePlan || nativePlan.preview.role_entries?.some(entry => entry.conflicts.length)) return;
      const acceptIncomplete = nativePlan.releaseOperation && document.querySelector('#native-incomplete').checked;
      if (nativePlan.conflicts.length && (nativePlan.action === 'restore' || nativePlan.preview.role_entries?.length || !acceptIncomplete)) return;
      const {id, releaseOperation} = nativePlan;
      cancelNativePreview();
      await api(releaseOperation ? '/api/native/release/apply' : '/api/native/apply', {id, confirmed: true, accept_incomplete: Boolean(acceptIncomplete)});
      await refresh();
      notify('Native changes applied');
    } catch (error) { notify(error); }
  };
}
refresh().catch(notify);
setInterval(() => { api('/api/runtime').then(showRuntime).catch(() => {}); }, 5000);
