const get = id => document.getElementById(id);
const token = location.hash.slice(1);
const front = get('front');
const modes = get('mode');
let units = [];
let status = {};
let lastEvents = '';
let busy = false;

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
  const choices = protectedUnit ? units.filter(unit => competing(unit, protectedUnit)) : [];
  get('unit-hint').textContent = !protectedUnit ? 'Choose a protected task first.' :
    choices.length ? 'Choose up to seven units competing for CPU.' : 'No competing units in this session.';
  for (const row of choices) {
    const item = document.createElement('div');
    item.className = 'unit';
    item.dataset.unit = row.unit;
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.checked = previous.get(row.unit)?.identity === row.identity;
    const label = document.createElement('label');
    label.append(input, row.unit);
    const priority = document.createElement('select');
    priority.setAttribute('aria-label', 'Importance of ' + row.unit);
    priority.append(...['Low', 'Normal', 'High'].map(value => new Option(value, value)));
    priority.value = input.checked ? previous.get(row.unit).importance : 'Normal';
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
  units = (await api('units')).units;
  front.replaceChildren(new Option('Choose a running unit', ''));
  for (const unit of units) front.append(new Option(unit.unit, unit.unit));
  front.value = units.some(unit => unit.unit === current?.unit && unit.identity === current.identity)
    ? current.unit : '';
  renderBackgrounds(previous);
}

function describe(event) {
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
  if (event.restoration) return ['CPU weight restoration ' + event.restoration, (event.units || []).join(', ')];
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
  get('session').textContent = value.problems.length ? 'Linux setup required' :
    value.stopping ? 'Stopping' : value.running ? 'Run active' : 'Session ready';
  get('selection').disabled = value.running;
  get('modes').disabled = value.running;
  get('check-key').disabled = value.running || value.checking || busy || !token;
  get('stop').disabled = !value.running || value.stopping;
  get('start').disabled = !!value.problems.length || value.checking || busy || !token ||
    (modes.value !== 'rule' && !value.key_set);
  modes.querySelector('[value=live]').disabled = !value.qualified;
  get('activity-state').textContent = value.running ? 'Sampling CPU pressure every five seconds.' :
    value.events.length ? 'Most recent decision first.' : 'Start a run to see CPU measurements and decisions.';
  if (value.problems.length) get('notice').textContent = value.problems.join('\n');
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

function updateMode() {
  get('mode-hint').textContent = hints[modes.value];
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
    renderStatus(await api('status'));
  } catch (error) {
    get('notice').textContent = error.message;
  } finally {
    setTimeout(poll, 1200);
  }
}

front.addEventListener('change', () => renderBackgrounds());
modes.addEventListener('change', updateMode);
get('refresh').addEventListener('click', () => perform(refreshUnits));
get('key-form').addEventListener('submit', event => {
  event.preventDefault();
  perform(async () => {
    const key = get('key').value.trim();
    get('key').value = '';
    const result = await api('jev', {key});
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
      qualify: mode === 'qualify', provider: mode === 'rule' ? 'rule' : 'jev'});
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
