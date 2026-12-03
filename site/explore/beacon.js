// The satellite's newest extended beacon, as a small card under the picture and its facts.
// data/beacon.json is rebuilt with the site (cts1_gallery/beacon.py); the page asks for it
// again every few minutes, so a screen left on picks up a new one by itself.

const URL_ = new URL('../data/beacon.json', import.meta.url);
const REFETCH_MS = 5 * 60000;
const STALE_MS = 24 * 3600e3;

const num = (x, d = 0) => x.toLocaleString('en-GB', { maximumFractionDigits: d, minimumFractionDigits: d }).replace(/,/g, ' ');
const has = (...v) => v.every((x) => typeof x === 'number' && Number.isFinite(x));
// "6 - Rwheel sun tracking control" -> "Rwheel sun tracking"
const mode = (s) => (typeof s === 'string' ? s.replace(/^\d+\s*-\s*/, '').replace(/\s+control$/i, '') : null);
const utc = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });

function ago(ms) {
  const m = Math.max(0, Math.round(ms / 60000));
  if (m < 60) return `${m} min ago`;
  if (m < 48 * 60) return `${Math.floor(m / 60)} h ${m % 60} min ago`;
  return `${Math.floor(m / 1440)} days ago`;
}

// [label, value] for whatever the beacon carries
export function beaconRows(b) {
  const rows = [];
  const add = (label, ok, value) => { if (ok) rows.push([label, value()]); };
  add('Battery', has(b.obc_adc_battery_percent), () => `${num(b.obc_adc_battery_percent)}%`);
  add('Net battery power', has(b.eps_total_avg_net_battery_power_W), () => `${num(b.eps_total_avg_net_battery_power_W, 2)} W`);
  add('Control mode', mode(b.adcs_control_mode), () => mode(b.adcs_control_mode));
  add('Pointing error', has(b.adcs_pointing_error_deg), () => `${num(b.adcs_pointing_error_deg, 2)}°`);
  // the four above are what the one-row card shows where there isn't room for the rest
  add('Battery voltage', has(b.obc_adc_battery_voltage_V), () => `${num(b.obc_adc_battery_voltage_V, 2)} V`);
  add('Power used', has(b.eps_total_avg_power_distributed_W), () => `${num(b.eps_total_avg_power_distributed_W, 2)} W`);
  add('Spin rate', has(b.adcs_angular_rate_norm_deg_per_sec), () => `${num(b.adcs_angular_rate_norm_deg_per_sec, 2)}°/s`);
  add('Roll, pitch, yaw', has(b.adcs_estimated_roll_angle_deg, b.adcs_estimated_pitch_angle_deg, b.adcs_estimated_yaw_angle_deg),
    () => [b.adcs_estimated_roll_angle_deg, b.adcs_estimated_pitch_angle_deg, b.adcs_estimated_yaw_angle_deg].map((x) => num(x, 1)).join(', ') + '°');
  add('Estimation mode', mode(b.adcs_attitude_estimation_mode), () => mode(b.adcs_attitude_estimation_mode));
  add('Wheel speeds, rpm', has(b.adcs_wheel_speed_x_rpm, b.adcs_wheel_speed_y_rpm, b.adcs_wheel_speed_z_rpm),
    () => [b.adcs_wheel_speed_x_rpm, b.adcs_wheel_speed_y_rpm, b.adcs_wheel_speed_z_rpm].map((x) => num(x)).join(', '));
  add('Attitude control power', has(b.adcs_total_power_consumed_W), () => `${num(b.adcs_total_power_consumed_W, 2)} W`);
  add('Commands waiting', has(b.distinct_tcmds_pending), () => num(b.distinct_tcmds_pending));
  return rows;
}

const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
};

/** The card. `onChange` runs when it appears or its height may have changed. */
export function createBeaconCard({ onChange } = {}) {
  const root = el('section', 'bc');
  root.setAttribute('aria-label', 'Latest extended beacon');
  const head = el('p', 'bc-head');
  const age = el('span', 'bc-age');
  head.append(el('span', 'bc-title', 'Latest extended beacon'), age);
  const list = el('dl', 'bc-list');
  root.append(head, list);
  let heard = NaN;
  let shown = '';

  const tick = () => {
    if (Number.isNaN(heard)) return;
    const gap = Date.now() - heard;
    age.textContent = `Heard ${utc.format(heard)} UTC, ${ago(gap)}`;
    root.classList.toggle('bc-stale', gap > STALE_MS);
  };

  async function load() {
    try {
      const res = await fetch(URL_, { cache: 'no-cache' });
      if (!res.ok) return;
      const text = await res.text();
      if (text === shown) return;
      const b = JSON.parse(text);
      const at = Date.parse(b.received_at);
      const rows = beaconRows(b);
      if (Number.isNaN(at) || !rows.length) return;
      shown = text;
      heard = at;
      list.replaceChildren(...rows.map(([label, value]) => {
        const item = el('div', 'bc-item');
        item.append(el('dt', null, label), el('dd', null, value));
        return item;
      }));
      tick();
      onChange?.();
    } catch { /* offline, or not built yet: keep what's shown */ }
  }

  const timers = [setInterval(load, REFETCH_MS), setInterval(tick, 30000)];
  load();
  return {
    element: root,
    ready: () => !Number.isNaN(heard),
    dispose() { timers.forEach(clearInterval); root.remove(); },
  };
}
