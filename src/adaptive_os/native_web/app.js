const get = id => document.getElementById(id);
const token = location.hash.slice(1);
const front = get('front');
const modes = get('mode');
const resource = get('resource');
const memorySlice = get('memory-slice');
let units = [];
let slices = [];
let memoryProblems = [];
let status = {};
let lastEvents = '';
let busy = false;

const inMemory = () => resource.value === 'memory';
const selectedSlice = () => slices.find(row => row.name === memorySlice.value);
const mib = bytes => (bytes / 1048576).toFixed(bytes % 1048576 ? 1 : 0) + ' MiB';

async function api(path, data) {
  const options = {headers: {'X-AdaptiveOS-Token': token}};
  if (data !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(data);
  }
  const response = await fetch('/api/' + path, options);
  const body = await response.json();
  if (!response.ok) throw Error(body.error);
  return body;
}

function competing(candidate, protectedUnit) {
  if (candidate.cgroup === protectedUnit.cgroup || protectedUnit.cgroup.startsWith(candidate.cgroup + '/')) {
    return false;
  }
  const parent = candidate.cgroup.slice(0, candidate.cgroup.lastIndexOf('/'));
  return parent !== protectedUnit.cgroup && protectedUnit.cgroup.startsWith(parent + '/');
}

function renderBackgrounds(previous = new Map()) {
  const list = get('backgrounds');
  list.replaceChildren();
  const protectedUnit = units.find(unit => unit.unit === front.value);
  const choices = protectedUnit ? units.filter(unit => inMemory()
    ? unit.unit !== protectedUnit.unit : competing(unit, protectedUnit)) : [];
  get('unit-hint').textContent = !protectedUnit ? 'Choose a protected task first.' :
    inMemory() ? 'All other workloads in the slice are selected. Set their importance.' :
    choices.length ? 'Choose up to seven units competing for CPU.' : 'No competing units in this session.';
  for (const row of choices) {
    const item = document.createElement('div');
    item.className = 'unit';
    item.dataset.unit = row.unit;
    const input = document.createElement('input');
    input.type = 'checkbox';
    const saved = previous.get(row.unit)?.identity === row.identity;
    input.checked = inMemory() || saved;
    input.disabled = inMemory();
    const label = document.createElement('label');
    label.append(input, row.unit);
    const priority = document.createElement('select');
    priority.setAttribute('aria-label', 'Importance of ' + row.unit);
    priority.append(...['Low', 'Normal', 'High'].map(value => new Option(value, value)));
    priority.value = saved ? previous.get(row.unit).importance : 'Normal';
    item.append(label, priority);
    list.append(item);
  }
}

function selectedBackgrounds() {
  return Array.from(get('backgrounds').children).filter(item => item.querySelector('input').checked)
    .map(item => ({...units.find(row => row.unit === item.dataset.unit),
      importance: item.querySelector('select').value}));
}

async function refreshUnits() {
  const current = units.find(unit => unit.unit === front.value);
  const previous = new Map(selectedBackgrounds().map(unit => [unit.unit, unit]));
  if (inMemory()) {
    const name = memorySlice.value;
    const inventory = await api('memory-slices');
    if (!inMemory()) return;
    slices = inventory.slices;
    memoryProblems = inventory.problems;
    memorySlice.replaceChildren(new Option('Choose an eligible slice', ''),
      ...slices.map(slice => new Option(slice.name, slice.name)));
    memorySlice.value = slices.some(slice => slice.name === name) ? name : '';
    units = selectedSlice()?.units || [];
  } else {
    const inventory = await api('units');
    if (inMemory()) return;
    units = inventory.units;
  }
  front.replaceChildren(new Option('Choose a running unit', ''));
  for (const unit of units) front.append(new Option(unit.unit, unit.unit));
  front.value = units.some(unit => unit.unit === current?.unit && unit.identity === current.identity)
    ? current.unit : '';
  renderBackgrounds(previous);
}

function memoryShares(entries) {
  return Object.entries(entries).map(([name, value]) => name + ' ' + mib(value)).join(' · ');
}

function describe(event) {
  if (event.resource === 'memory' && event.window) {
    const verified = memoryShares(event.verified_protection_bytes);
    const projected = memoryShares(event.projected_protection_bytes);
    const metrics = Object.entries(event.tasks).map(([name, task]) => name +
      ' · Usage ' + mib(task.usage_bytes) + ' · Protection ' + mib(task.protection_bytes) +
      ' · PSI ' + task.psi_some_pct + '% · File refaults ' + task.file_refaults);
    const reply = event.jev;
    return [event.action + (verified ? ' · Kernel confirmed ' + verified : ''),
      'Decision by ' + (event.source === 'jev' ? 'Jev' : 'Rule') + ' · ' + event.effective_policy + ' policy',
      reply ? 'Jev ' + reply.model + ' · ' + reply.action + ' · ' + Math.round(reply.latency_ms) + ' ms' : '',
      event.fallback ? 'Fallback · ' + event.fallback : '',
      event.valid ? 'Slice reclaim events ' + event.local_reclaim : 'Memory sample unavailable',
      ...metrics, projected ? 'Shadow projection · ' + projected : ''];
  }
  if (event.initial) return ['Starting protection', memoryShares(event.protection_bytes)];
  if (event.window) {
    const result = event.action + (event.target ? ' ' + event.target : '');
    const applied = event.weight === null ? '' : ' · CPU weight ' + event.weight + ' confirmed';
    const jev = event.jev ? 'Jev ' + event.jev.model + ' · ' + event.jev.action + ' · ' + event.jev.latency_ms + ' ms' : '';
    const metrics = event.valid ? 'CPU stall ' + event.stall_pct + '% · Background CPU ' + event.background_cpu_pct + '%' : 'CPU sample unavailable';
    return [result + applied, 'Decision by ' + (event.source === 'jev' ? 'Jev' : 'Rule') +
      ' · ' + event.effective_policy + ' policy · ' + metrics, jev,
      event.fallback ? 'Fallback · ' + event.fallback : event.reason];
  }
  if (event.error) return [event.error];
  if (event.restoration) return [(event.resource === 'memory' ? 'Memory protection' : 'CPU weight') +
    ' restoration ' + event.restoration, (event.units || []).join(', ')];
  if (event.qualification === 'cancelled') return ['Qualification cancelled', event.contexts + ' windows collected'];
  if (event.qualification) return ['Qualification ' + event.qualification,
    event.contexts + ' windows · ' + Math.round(event.valid_fraction * 100) + '% valid replies · ' +
    event.contended_windows + ' contended windows'];
  if (event.protecting) return ['Protecting ' + event.protecting,
    (event.shadow ? 'Shadow' : 'Live') + ' · ' + event.provider];
  if (event.waiting) return [event.waiting];
  return [event.finished ? 'Run ended with an error' : 'Run ended'];
}

function renderStatus(value) {
  status = value;
  const problems = inMemory() ? memoryProblems : value.problems;
  const slice = selectedSlice();
  const qualified = inMemory() ? !!slice?.qualified : value.qualified;
  get('session').textContent = problems.length || (inMemory() && !slices.length) ? 'Linux setup required' :
    value.stopping ? 'Stopping' : value.running ? 'Run active' : 'Session ready';
  get('selection').disabled = value.running;
  get('modes').disabled = value.running;
  get('check-key').disabled = value.running || value.checking || busy || !token;
  get('stop').disabled = !value.running || value.stopping;
  get('start').disabled = !!problems.length || (inMemory() && !slice) || value.checking || value.running || busy || !token ||
    (modes.value === 'live' && !qualified) ||
    (modes.value !== 'rule' && !value.key_set);
  modes.querySelector('[value=live]').disabled = !qualified;
  get('activity-state').textContent = value.running ? 'Sampling pressure every five seconds.' :
    value.events.length ? 'Most recent decision first.' : 'Start a run to see measurements and decisions.';
  get('memory-diagnostics').textContent = problems.length ? problems.join(' ') :
    slice ? mib(slice.budget) + ' protection budget · ' + mib(slice.high) + ' reclaim threshold · ' +
      (qualified ? 'Jev Live qualified' : 'Jev Live qualification required') :
      slices.length ? 'Choose a slice with the foreground and its competing workloads.' :
        'No eligible slice. Start two to eight user units in a dedicated slice with MemoryLow and MemoryHigh.';
  if (!inMemory() && problems.length) get('notice').textContent = problems.join('\n');
  if (value.key_set && !get('key-result').textContent) get('key-result').textContent = 'Key available for this session.';
  const serialized = JSON.stringify(value.events);
  if (serialized === lastEvents) return;
  lastEvents = serialized;
  const list = get('events');
  list.replaceChildren();
  for (const event of value.events.slice().reverse()) {
    const item = document.createElement('li');
    describe(event).filter(Boolean).forEach((text, index) => {
      const line = document.createElement(index === 0 ? 'strong' : 'span');
      if (index > 0) line.className = index === 1 ? 'metrics' : 'hint';
      line.textContent = text;
      item.append(line);
    });
    list.append(item);
  }
}

const hints = {
  shadow: 'See Jev responses from live measurements without changing CPU weights.',
  qualify: 'Audit 100 Shadow windows, including at least 10 with eligible CPU contention. This takes about eight minutes.',
  live: 'Let qualified Jev decisions change CPU weights within local limits.',
  rule: 'Use the built-in CPU rule, with no Jev requests.',
};
const memoryHints = {
  shadow: 'See Jev decisions and projected reclaim protection without changing settings.',
  qualify: 'Audit 100 Shadow windows, including at least 10 with an eligible intervention. This takes about eight minutes.',
  live: 'Apply qualified Jev decisions within the slice protection budget.',
  rule: 'Apply the built-in Memory rule with no Jev requests.',
};

function updateMode() {
  get('mode-hint').textContent = (inMemory() ? memoryHints : hints)[modes.value];
  get('slice-label').hidden = memorySlice.hidden = get('memory-diagnostics').hidden = !inMemory();
  get('wrap-hint').hidden = inMemory();
  if (status.problems) renderStatus(status);
}

async function perform(action) {
  busy = true;
  if (status.problems) renderStatus(status);
  get('notice').textContent = '';
  try {
    await action();
  } catch (error) {
    get('notice').textContent = error.message;
  } finally {
    busy = false;
    if (status.problems) renderStatus(status);
  }
}

async function poll() {
  try {
    const next = await api('status');
    if (inMemory() && status.running && !next.running) await refreshUnits();
    renderStatus(next);
  } catch (error) {
    get('notice').textContent = error.message;
  } finally {
    setTimeout(poll, 1200);
  }
}

front.addEventListener('change', () => renderBackgrounds());
modes.addEventListener('change', updateMode);
resource.addEventListener('change', () => {
  if (modes.value === 'live') modes.value = 'shadow';
  updateMode();
  perform(refreshUnits);
});
memorySlice.addEventListener('change', () => {
  if (modes.value === 'live' && !selectedSlice()?.qualified) modes.value = 'shadow';
  updateMode();
  perform(refreshUnits);
});
get('refresh').addEventListener('click', () => perform(refreshUnits));
get('key-form').addEventListener('submit', event => {
  event.preventDefault();
  perform(async () => {
    const key = get('key').value.trim();
    get('key').value = '';
    const result = await api('jev', {key, resource: resource.value});
    get('key-result').textContent = result.model + ' · ' + result.action + ' · ' + result.latency_ms + ' ms';
    renderStatus(await api('status'));
  });
});
get('run-form').addEventListener('submit', event => {
  event.preventDefault();
  perform(async () => {
    const chosen = units.find(unit => unit.unit === front.value);
    const backgrounds = selectedBackgrounds();
    if (!chosen || !backgrounds.length || backgrounds.length > 7) {
      throw Error('Choose a protected task and one to seven background tasks.');
    }
    const mode = modes.value;
    await api('start', {foreground: chosen, backgrounds, shadow: mode === 'shadow' || mode === 'qualify',
      qualify: mode === 'qualify', provider: mode === 'rule' ? 'rule' : 'jev',
      resource: resource.value, memory_slice: inMemory() ? memorySlice.value : null});
    renderStatus(await api('status'));
  });
});
get('stop').addEventListener('click', () => perform(async () => {
  await api('stop', {});
  renderStatus(await api('status'));
}));
updateMode();
if (token) {
  perform(refreshUnits);
  poll();
} else {
  get('session').textContent = 'Launch link required';
  get('notice').textContent = 'Open the full launch link printed by adaptive-os native ui.';
  get('selection').disabled = get('modes').disabled = get('check-key').disabled = true;
}
