// The compare view's resource data: what the files of two builds hold besides code (scan-resources.py), read from the repository's
// assets branch, where everything is stored once, named by its hash. For each build, builds/<build>/index.json.gz has every file the
// scan read, with its hash, and for each file version the hashes of the parts of what was found in it (an executable's icons,
// strings, exports, ...); builds/<build>/files.csv.gz lists every file of the build. The parts are in parts/, images in icons/,
// cursors/, bitmaps/ and images/, whole files in files/, registry keys in registry/.
'use strict';

// GitHub's raw file links, which other sites can read (the site's own repository's, when it's on GitHub Pages)
const ASSETS = (() => {
  const host = location.hostname.match(/^([^.]+)\.github\.io$/i);
  const repo = host && location.pathname.split('/')[1];
  return `https://raw.githubusercontent.com/${host && repo ? `${host[1]}/${repo}` : 'ThioJoe/Windows-Feature-ID-Scanner'}/assets/`;
})();

const resCaches = { index: new Map(), files: new Map(), parts: new Map(), registry: new Map() };

function resCached(map, key, load) {
  if (!map.has(key)) map.set(key, load().catch((e) => { map.delete(key); throw e; }));
  return map.get(key);
}

// At most MAX_FETCHES of the branch's files are read at a time: a comparison of builds of different versions reads thousands, more than
// a browser lets a page have open at once (Chrome failed hundreds of them with net::ERR_INSUFFICIENT_RESOURCES)
const MAX_FETCHES = 48;
let fetching = 0;
const fetchQueue = [];

// A file of the branch, read with read(response)
async function assetFetch(path, read) {
  if (fetching < MAX_FETCHES) fetching++;
  else await new Promise((resolve) => fetchQueue.push(resolve));  // (Then it has the place of a read that finished)
  try {
    // GitHub answers HTTP 429 when one address reads many raw files in a short time (a comparison reads about a thousand): wait and try
    // again, longer each time
    for (let attempt = 0; ; attempt++) {
      const res = await fetch(ASSETS + path);
      if (res.status === 429 && attempt < 5) {
        await new Promise((resolve) => setTimeout(resolve, 2 ** attempt * (1000 + Math.random() * 1000)));
        continue;
      }
      if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`);
      return await read(res);
    }
  } finally {
    const next = fetchQueue.shift();
    if (next) next();
    else fetching--;
  }
}

// A .gz file's text (decompressed here, unless the browser already did on the way)
async function assetGzText(path) {
  const bytes = new Uint8Array(await assetFetch(path, (res) => res.arrayBuffer()));
  if (bytes[0] !== 0x1f || bytes[1] !== 0x8b) return new TextDecoder().decode(bytes);
  return new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
}

const loadResIndex = (key) => resCached(resCaches.index, key, async () => JSON.parse(await assetGzText(`builds/${encodeURIComponent(key)}/index.json.gz`)));
const loadPart = (hash) => resCached(resCaches.parts, hash, () => assetFetch(`parts/${hash.slice(0, 2)}/${hash}.json`, (res) => res.json()));
const loadRegistry = (hash) => resCached(resCaches.registry, hash, () => assetFetch(`registry/${hash.slice(0, 2)}/${hash}.json`, (res) => res.json()));
const loadFileList = (key) => resCached(resCaches.files, key, async () => parseFileList(await assetGzText(`builds/${encodeURIComponent(key)}/files.csv.gz`)));
// derived/images.json (analyze-images.py, when the site is published): for each kind of image, the hashes of those whose files differ
// from another's but whose pixels are the same, mapped to one of them, and those that are almost all white, which are shown on a
// darker checkerboard (both empty where it's missing, as when testing the site)
let imageInfo = { samePixels: {}, light: {} }, imageInfoLoad = null;
const loadImageInfo = () => imageInfoLoad || (imageInfoLoad = getJson('images.json', DERIVED).catch(() => ({})).then((d) => {
  imageInfo = { samePixels: d.samePixels || {}, light: Object.fromEntries(Object.entries(d.light || {}).map(([k, v]) => [k, new Set(v)])) };
  return imageInfo;
}));
const samePixelsAs = (kind, hash) => (imageInfo.samePixels[kind] || {})[hash] || hash;
const lightImage = (kind, hash) => Boolean(imageInfo.light[kind] && imageInfo.light[kind].has(hash));

// What a file is matched across builds by: its path in lower case (Windows doesn't tell paths apart by case), without what changes in
// folder names when what's in them is updated: the hash a driver package's folder in the driver store is named with
// (ntprint.inf_amd64_6fe9a2a3d1e1d2f8), and the version the Windows Security platform's and the servicing stack's folders are named with;
// without the version a servicing package's manifest is named with (…~amd64~~10.0.28000.3784.mum), which each update that changes the
// package changes, and the number the folders of the system apps in SystemApps\SxS are named with (MicrosoftWindows.61869836.InpApp_…),
// which another build can have another of; and without the part of a user's SID that each installation makes at random, which the
// user's scheduled tasks are named with (OneDrive Reporting Task-S-1-5-21-3232315755-792266115-1101815571-1000), and the ID Edge's updater
// names its tasks with
const userSid = (s) => s.replace(/(s-1-5-21)-\d+-\d+-\d+(?=-\d+)/gi, '$1-*');
const fileKey = (path) => userSid(path.toLowerCase()
  .replace(/^(windows\\system32\\tasks\\microsoftedgeupdatetask(?:machine|user[^\\{]*?)(?:core|ua))\{[0-9a-f-]+\}$/, '$1')
  .replace(/^(windows\\system32\\driverstore\\filerepository\\[^\\]+?)_[0-9a-f]{16}(?=\\|\.ini$)/, '$1')
  .replace(/^(windows\\system32\\securityhealth|windows\\servicing\\version)\\\d+\.\d+\.\d+\.\d+[^\\]*(?=\\)/, '$1\\*')
  .replace(/^(windows\\servicing\\packages\\[^\\]+~)\d+(?:\.\d+)+(?=\.mum$)/, '$1*')
  .replace(/^(windows\\systemapps\\sxs\\microsoftwindows)\.\d+\./, '$1.*.'));
// A servicing package manifest's version, in a form that sorts as the version does
const manifestVersion = (path) => ((path.match(/~(\d+(?:\.\d+)+)\.mum$/i) || [])[1] || '').split('.').map((x) => x.padStart(10, '0')).join('.');
// (The whole path where another path has the same key already: two versions of a driver package; of a package's manifests, the newest
// has the key, as those of the versions an update replaced stay until Windows cleans them up)
const setByFileKey = (map, path, value) => {
  const k = fileKey(path), other = map.get(k);
  if (!other) map.set(k, value);
  else if (/~\*\.mum$/.test(k) && manifestVersion(path) > manifestVersion(other.path)) map.set(other.path.toLowerCase(), other).set(k, value);
  else map.set(path.toLowerCase(), value);
};

// files.csv.gz: path, size, hash (a path with a comma or quote is quoted, as Python's csv module writes it). Keyed by fileKey().
function parseFileList(text) {
  const files = new Map();
  let i = 0, header = true;
  while (i < text.length) {
    const fields = [];
    for (;;) {
      let value = '';
      if (text[i] === '"') {
        i++;
        for (;;) {
          const j = text.indexOf('"', i);
          if (j < 0) { value += text.slice(i); i = text.length; break; }
          value += text.slice(i, j);
          i = j + 1;
          if (text[i] === '"') { value += '"'; i++; } else break;
        }
      } else {
        let j = i;
        while (j < text.length && text[j] !== ',' && text[j] !== '\n' && text[j] !== '\r') j++;
        value = text.slice(i, j);
        i = j;
      }
      fields.push(value);
      if (text[i] === ',') { i++; continue; }
      if (text[i] === '\r') i++;
      if (text[i] === '\n') i++;
      break;
    }
    if (header) { header = false; continue; }
    if (fields.length >= 3 && fields[0]) setByFileKey(files, fields[0], { path: fields[0], size: fields[1], hash: fields[2] });
  }
  return files;
}

// A file's name; a .pri file's, which most are named alike (resources.pri), with its package's folder (without the publisher ID)
const fileName = (path) => {
  const name = path.slice(path.lastIndexOf('\\') + 1);
  if (!/\.pri$/i.test(name)) return name;
  const folders = path.split('\\').slice(0, -1);
  const pris = folders.length > 1 && folders[folders.length - 1].toLowerCase() === 'pris';
  return `${folders[folders.length - (pris ? 2 : 1)].replace(/_[a-z0-9]{13}$/i, '')}\\${pris ? 'pris\\' : ''}${name}`;
};
const fileCell = (r) => `<span title="${esc(r.path)}">${esc(fileName(r.path))}</span>`;
const changeCell = (r) => `<span class="chg ${r.change}">${r.change}</span>`;
const CHANGE_ORDER = { added: 0, removed: 1, changed: 2 };
const changeColumn = { title: 'Change', value: (r) => r.change, sortKey: (r) => CHANGE_ORDER[r.change], html: changeCell };
const textCell = (s) => (s === null || s === undefined ? '<span class="muted">(none)</span>' : `<span class="res-text">${esc(s)}</span>`);
// An ID that can be a long path (a .pri file's resource, a XAML page), which may break after / _ and .
const breakable = (s) => esc(s).replace(/([/_.])/g, '$1<wbr>');

const imageUrl = (kind, w, h, hash, ext) => `${ASSETS}${kind}/${w}x${h}/${hash[0]}/${hash}.${ext || 'png'}`;
const imgHtml = (src, title, max, light) => `<img class="res-img${light ? ' light' : ''}" loading="lazy" src="${esc(src)}" title="${esc(title)}" alt="" style="max-width:${max}px;max-height:${max}px">`;
// An icon's or cursor's images: [width, height, bits, hash, (hotspot x, y)]; its preview is the largest
const largestImage = (images) => (images || []).reduce((m, x) => (!m || x[0] * x[1] > m[0] * m[1] || (x[0] * x[1] === m[0] * m[1] && x[2] > m[2]) ? x : m), null);
const imagePreview = (kind, images, max = 48) => {
  const x = largestImage(images);
  return x ? imgHtml(imageUrl(kind, x[0], x[1], x[3]), `${x[0]}×${x[1]}, ${x[2]}-bit`, max, lightImage(kind, x[3])) : '<span class="muted">(none)</span>';
};
// The old and new images of an icon or cursor in two rows, a column for each size and bit depth (those in `only`, a set of keys, when
// it's given), so that the same size lines up
const imageGrid = (kind, before, after, only) => {
  const key = (x) => `${x[0]}x${x[1]}x${x[2]}`;
  const sizes = new Map();
  [before, after].forEach((list, side) => (list || []).forEach((x) => {
    if (only && !only.has(key(x))) return;
    if (!sizes.has(key(x))) sizes.set(key(x), { x, sides: [[], []] });
    sizes.get(key(x)).sides[side].push(x);
  }));
  const columns = [...sizes.values()].sort((p, q) => p.x[0] * p.x[1] - q.x[0] * q.x[1] || p.x[2] - q.x[2])
    .flatMap(({ sides }) => Array.from({ length: Math.max(sides[0].length, sides[1].length) }, (_, i) => [sides[0][i], sides[1][i]]));
  // (Where only the other has the size, a box the size of its image that says so)
  const cell = (x, other) => (x ? `<td><span class="res-size">${imgHtml(imageUrl(kind, x[0], x[1], x[3]), `${x[0]}×${x[1]}, ${x[2]}-bit`, 96, lightImage(kind, x[3]))}<br>${x[0]}×${x[1]}<span class="muted">, ${x[2]}-bit</span></span></td>`
    : `<td><span class="res-size"><span class="res-none" style="width:${Math.min(other[0], 96)}px;height:${Math.min(other[1], 96)}px" title="No ${other[0]}×${other[1]}, ${other[2]}-bit image">none</span><br>&nbsp;</span></td>`);
  const row = (label, side, list) => `<tr><th>${label}</th>${list && list.length ? columns.map((c) => cell(c[side], c[1 - side])).join('') : `<td colspan="${columns.length}" class="muted">(none)</td>`}</tr>`;
  return `<div class="res-grid-wrap"><table class="res-grid">${row('Old', 0, before)}${row('New', 1, after)}</table></div>`;
};

// Added, removed and changed keys of two objects (with equal() for what counts as the same)
function objectDiff(before, after, equal = (x, y) => JSON.stringify(x) === JSON.stringify(y)) {
  const rows = [];
  before = before || {};
  after = after || {};
  for (const [k, v] of Object.entries(after)) {
    if (!(k in before)) rows.push({ change: 'added', key: k, new: v, old: null });
    else if (!equal(before[k], v)) rows.push({ change: 'changed', key: k, new: v, old: before[k] });
  }
  for (const [k, v] of Object.entries(before)) if (!(k in after)) rows.push({ change: 'removed', key: k, old: v, new: null });
  return rows;
}

// objectDiff of two message tables by their text: a message the other table has under another ID isn't listed, and an added and a
// removed message with the same ID are one changed row. A message table made from an event manifest is numbered in order, so an event
// added to the manifest gives every message after it another ID.
function messageDiff(before, after) {
  before = before || {};
  after = after || {};
  const same = (k) => k in before && k in after && JSON.stringify(before[k]) === JSON.stringify(after[k]);
  // The messages of one table that the other has under no other ID (each message of the other table matches one)
  const unmatched = (from, other) => {
    const left = new Map(), out = {};
    for (const [k, v] of Object.entries(other)) if (!same(k)) left.set(JSON.stringify(v), (left.get(JSON.stringify(v)) || 0) + 1);
    for (const [k, v] of Object.entries(from)) {
      if (same(k)) continue;
      const t = JSON.stringify(v);
      if (left.get(t) > 0) left.set(t, left.get(t) - 1);
      else out[k] = v;
    }
    return out;
  };
  const added = unmatched(after, before), removed = unmatched(before, after);
  const rows = [];
  for (const [k, v] of Object.entries(added)) rows.push(k in removed ? { change: 'changed', key: k, new: v, old: removed[k] } : { change: 'added', key: k, new: v, old: null });
  for (const [k, v] of Object.entries(removed)) if (!(k in added)) rows.push({ change: 'removed', key: k, old: v, new: null });
  return rows;
}

// Whether two hashes of a file are of the same content: since November 2026, what scan-resources.py stores is named by 20 hex digits
// of its SHA-256 instead of 16, except what the assets branch already had (which keeps its name), so one can be the start of the other
const sameHash = (a, b) => a === b || (!!a && !!b && (a.startsWith(b) || b.startsWith(a)));

function listDiff(before, after) {
  const o = new Set(before || []), n = new Set(after || []);
  return [...[...n].filter((x) => !o.has(x)).map((x) => ({ change: 'added', key: x })), ...[...o].filter((x) => !n.has(x)).map((x) => ({ change: 'removed', key: x }))];
}

// The registry keys a build's scan recorded, under the names scan-resources.py gives them
const REGISTRY_TITLES = { policyManager: 'MDM/CSP policies', services: 'Services and drivers', etwProviders: 'ETW providers', activatableClasses: 'WinRT activatable classes' };

// Every key of a registry tree with its values, by its path below the tree's root
function flattenRegistry(tree, path = '', out = {}) {
  if (path) out[path] = tree.values || {};
  for (const [name, sub] of Object.entries(tree.keys || {})) flattenRegistry(sub, path ? `${path}\\${name}` : name, out);
  return out;
}

const registryText = (values) => Object.entries(values || {}).map(([k, v]) => `${k || '(default)'} = ${Array.isArray(v) ? v.join('; ') : v}`).join('\n');

// Values Windows writes as it runs, which differ between any two installations, so they're left out of the comparison (key path, then
// the value's name): in services, network bindings, times and counters, IDs made for the machine and performance counter numbers;
// whether an ETW provider was ever enabled; the WNF state names of MDM/CSP policies, and the processor and graphics power settings
// Windows registers as MDM/CSP knobs for the hardware it finds (which differ between the runners builds were scanned on). These are
// the ones seen to differ between builds. Also left out of services, as they depend on the VM and when it ran (each seen to go back
// and forth between the builds of a version): a random RPC endpoint, TCP/IP's health data, PushToInstall's last run date, a counter,
// BITS's start type and the filter manager's settings from OneSettings; the keys the runner's processor's power management driver
// (AmdPPM or intelppm) makes when it starts; what RasMan changes when it installs the WAN miniports the first time it starts (its
// dependencies, wanarp's start, the miniports' NDIS versions); the keyboard's layer drivers and whether the network adapter is a boot
// device, which depend on how the VM was installed; the services of the apps that update themselves (Gaming Services, Copilot) and of
// the Defender platform's updates, and what those write in KslD
const REGISTRY_STATE = {
  services: new RegExp([/^[^\\]+\\(Linkage|State|SQMState|SecureTimeLimits|Epoch2?)\\/,
    /^[^\\]+\\Performance\\(First Counter|Last Counter|First Help|Last Help|Object List)$/,
    /^(CLFS\\Authentication\\Key|W32Time\\Config\\LastKnownGoodTime|TPM\\OsBootCount|TPM\\(WMI|ProvisionInfo)\\.*|rdyboost\\(Diagnostics|AttachState)\\.*)$/,
    /^(rdyboost\\Parameters\\(ReadyBootVolumeUniqueId|LastBootPlanUserTime|BootPlan|EffectivePends)|spaceport\\Parameters\\(ControlId|PrimordialId))$/,
    /^(LanmanServer\\Parameters\\Guid|Tcpip6\\Parameters\\Dhcpv6DUID|HyperVideo\\Video\\VideoID|srvnet\\Parameters\\MajorSequence)$/,
    /^(pla\\Configuration\\(RPCEndPoint)?|Tcpip\\Parameters\\Health|PushToInstall\\Parameters\\LastAppUpdateRecoveryRunDate|dcsvc\\Parameters\\IdleTimerCount|BITS\\Start)$/,
    /^(FltMgr\\OneSettings|AmdPPM\\(Parameters|SharedState)|intelppm\\(Parameters|SharedState))\\/,
    /^(RasMan\\(DependOnService|Parameters\\MiniportsInstalled)|wanarp\\Start|i8042prt\\Parameters\\LayerDriver (JPN|KOR)|netvsc\\BootFlags|KslD\\(DeviceNameTdt|Silo|Version))$/,
    /^(NdisWan|ndiswanlegacy|ndproxy|PptpMiniport|RasAgileVpn|Rasl2tp|RasPppoe|RasSstp|tunnel|wanarp|wanarpv6)\\(Driver|Ndis)M(aj|in)orVersion$/,
    /^(GamingServices|GamingServicesNet|gameflt|Xvdd|GameInputRedistService|XboxService|MicrosoftCopilotElevationService|MDCoreSvc|WdAiNisDrv)\\/].map((r) => r.source).join('|'), 'i'),
  etwProviders: /^[^\\]+\\Enabled$/i,
  policyManager: /^knobs\\Power\/Policy\/Settings\/|\\wnfStateName\d*$/i,
};
// A build's registry keys as compared: without those values, and without the keys that had only those (or have none, under a key
// whose values are all left out)
function registryForCompare(label, flat) {
  const state = REGISTRY_STATE[label];
  if (!state) return flat;
  const out = {};
  for (const [key, values] of Object.entries(flat)) {
    const kept = Object.fromEntries(Object.entries(values).filter(([name]) => !state.test(`${key}\\${name}`)));
    if (Object.keys(kept).length || (!Object.keys(values).length && !state.test(`${key}\\`))) out[key] = kept;
  }
  return out;
}
// Two keys' values are the same if they differ only in what changes with an update of a driver package, the Windows Security platform
// or Edge (the folder names in their paths, as fileKey()), Copilot, OneDrive or an app from the Store (its package's version and
// architecture), or the Defender platform (which moves its programs from Program Files to a folder of its version, and its drivers into
// drivers\wd), in which of the Windows App Runtime's packages (the Store's or Windows' own, in SystemApps) registered it last, in letter
// case, in how a path under the Windows folder is written, or in the order of a list
const registryPathForm = (s) => s.toLowerCase()
  .replace(/(\\driverstore\\filerepository\\[^\\]+?)_[0-9a-f]{16}(?=\\)/g, '$1')
  .replace(/(\\securityhealth)\\\d+\.\d+\.\d+\.\d+[^\\]*(?=\\)/g, '$1\\*')
  .replace(/(\\microsoft\\(?:edge[a-z]*|copilot)\\application|\\microsoft onedrive)\\\d+\.\d+\.\d+\.\d+(?=\\)/g, '$1\\*')
  .replace(/_\d+(?:\.\d+)+_(?:x64|x86|arm64|arm|neutral)__/g, '__')
  .replace(/(?:[a-z]:\\windows\\systemapps|[a-z]:\\program files\\windowsapps)\\microsoft\.windowsappruntime[^\\]*\\/g, '<windows app runtime>\\')
  .replace(/(?:%programfiles%|[a-z]:\\program files|\\device\\harddiskvolume\d+\\program files)\\windows defender\\|(?:%programdata%|[a-z]:\\programdata|\\device\\harddiskvolume\d+\\programdata)\\microsoft\\windows defender\\platform\\[^\\]+\\/g, '<windows defender>\\')
  .replace(/\\drivers\\wd\\/g, '\\drivers\\')
  .replace(/^\\systemroot\\/, '');
const registryCompareForm = (values) => JSON.stringify(Object.entries(values || {}).map(([k, v]) =>
  [k.toLowerCase(), Array.isArray(v) ? v.map((x) => (typeof x === 'string' ? registryPathForm(x) : x)).sort() : typeof v === 'string' ? registryPathForm(v) : v]).sort());
const registryEqual = (x, y) => registryCompareForm(x) === registryCompareForm(y);

// Scheduled tasks Windows reschedules or turns on and off as it runs, and the fields it changes in them, which a comparison leaves out
// (the task's lower-case URI, then the fields, wherever they are in it). Seen over 37 comparisons of a build with the one before it:
// OneSettings' cache refresh repeats at an interval chosen at random for each installation (3 to 4.7 hours; it differed in 32), from
// its own date or from when Windows was set up (7); the Update Orchestrator reschedules its tasks and turns them on and off (Schedule
// Scan every 6 or 22 hours, Schedule Work on or off: 15 each), and writes them again with or without a battery setting and a security
// descriptor (2 each); the Store's install service turns its retry task's triggers on and off (20), one from its own date or from when
// Windows was set up (4); PushToInstall's registration task switches between two schedules, back and forth from one build to the next
// (7); .NET's native image tasks for critical work are on while there's some (5); the attestation key's certificate task has a
// one-time trigger at the time Windows was set up or not (6); and the Maps update task is on in some builds and off in others (5)
const TASK_STATE = [
  [/^\\microsoft\\windows\\flighting\\onesettings\\refreshcache$/, ['Repetition/Interval', 'StartBoundary']],
  [/^\\microsoft\\windows\\updateorchestrator\\/, ['triggers', 'disabled', 'Enabled', 'DisallowStartIfOnBatteries', 'securityDescriptor']],
  [/^\\microsoft\\windows\\installservice\\smartretry$/, ['Enabled', 'StartBoundary']],
  [/^\\microsoft\\windows\\pushtoinstall\\registration$/, ['triggers']],
  [/^\\microsoft\\windows\\\.net framework\\\.net framework ngen v4\.0\.30319( 64)? critical$/, ['disabled', 'Enabled']],
  [/^\\microsoft\\windows\\certificateservicesclient\\aikcertenrolltask$/, ['triggers']],
  [/^\\microsoft\\windows\\maps\\mapsupdatetask$/, ['disabled', 'Enabled']],
];
// A task's settings that are the Task Scheduler schema's defaults, which Windows writes out when it registers a task again and builds
// scanned before December 2026 have (the scan leaves out the others)
const TASK_DEFAULTS = { ExecutionTimeLimit: 'PT72H', 'MaintenanceSettings/Exclusive': 'false' };
// A task's value as compared: a duration of days, hours, minutes and seconds by its length, and a time with its time zone by the moment
// it is, which Windows can write another way when it registers a task again (P1D as PT24H or P1DT0H, 2016-01-01T00:00:00Z as
// 2015-12-31T16:00:00-08:00)
const taskValueForm = (v) => {
  const d = /^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$/.exec(v);
  if (d && d.slice(1).some((x) => x !== undefined)) return `${((+(d[1] || 0) * 24 + +(d[2] || 0)) * 60 + +(d[3] || 0)) * 60 + +(d[4] || 0)} s`;
  const t = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$/i.test(v) && new Date(v);
  return t && !isNaN(t) ? t.toISOString() : v;
};

// What kind of whole file it is, from where it is: the groups the compare view lists them in
function fileGroup(path) {
  const p = path.toLowerCase();
  if (p.startsWith('windows\\policydefinitions\\')) return 'Group Policy templates';
  if (p.includes('cloudexperiencehost') || p.includes('microsoftwindows.client.oobe')) return 'Setup (OOBE)';
  if (p.startsWith('windows\\system32\\windowspowershell\\')) return 'PowerShell modules';
  if (p.startsWith('windows\\servicing\\packages\\')) return 'Servicing packages';
  if (p.startsWith('windows\\system32\\tasks\\')) return 'Scheduled tasks';
  if (p.startsWith('windows\\media\\')) return 'Sounds';
  if (p.startsWith('windows\\resources\\themes\\')) return 'Themes';
  if (p.startsWith('windows\\web\\')) return 'Wallpapers and lock screens';
  if (p.startsWith('windows\\cursors\\')) return 'Cursors';
  return 'Shell UI files';
}

// Folders of apps that update themselves (Edge, Copilot, the Store's apps, OneDrive where it's installed for all users, as in 26H1, and
// Gaming Services, which the Xbox app installs), of the Windows Security platform, which Windows Update updates on its own schedule (the
// same update left 26200.10251 and 26300.10251 with different versions of it), and Windows' temporary folder (SystemTemp, whose folders
// are named at random): what they hold depends on when the build's VM ran, not on the build
const SELF_UPDATING = ['program files (x86)\\microsoft\\edge', 'program files (x86)\\microsoft\\copilot\\', 'program files (x86)\\microsoft\\temp\\', 'program files\\windowsapps\\',
  'windows\\systemtemp\\', 'program files\\microsoft onedrive\\', 'program files\\microsoft gameinput\\', 'program files\\xboxservice\\', 'windows\\system32\\securityhealth\\'];
// What Gaming Services and Defender's platform updates put in System32 and the driver store (Gaming Services' are the same files in every
// build scanned since November 26, of every version, and in none scanned before; MpSigStub.exe is in some builds of a version and not in
// others, and drivers\wd and the ConfigDefender modules are in 28000.3620 only); and the scheduled tasks of Edge's updater and OneDrive,
// which register them again as they update (Edge's with another ID and its updater's version, in 35 of 37 comparisons of a build with
// the one before it, OneDrive's with a start time chosen at random and its version in the program's path)
const SELF_UPDATING_FILES = new RegExp([
  /^windows\\(system32|syswow64)\\(game(confighelper|launchhelper|platformservices)\.dll|gamingservicesproxy_\d+\.dll|gamingtcuihelpers\.dll|xgame(runtime\.dll|control\.exe|helper\.exe)|gameinputredist\.dll|syntheticgamepad\.dll)$/,
  /^windows\\system32\\driverstore\\filerepository\\(gameflt|xvdd|synthgpdriver|xboxsyntheticdeviceext|xboxwirelessaccessorydriver)\.inf_/,
  /^windows\\system32\\(mpsigstub\.exe$|drivers\\wd\\|windowspowershell\\v1\.0\\modules\\configdefender(performance)?\\)/,
  /^windows\\system32\\tasks\\(microsoftedgeupdatetask|onedrive )/].map((r) => r.source).join('|'));
// Files Windows makes or rewrites as it runs, which differ between any two installations: caches (.NET's native images, the merged
// resource cache, precompiled INFs, the font and theme caches, the print spooler's driver cabinets and queue folders, compatibility
// databases named with the time they were made or downloaded as Windows runs), logs and traces, registry hives and databases
// (Windows\appcompat's, WMI's, the licensing store's, ...), the SYSTEM account's DPAPI keys, and state such as the driver store's .ini
// files, OEM INFs (numbered in the order drivers were installed) and the edition matrix; the records of which updates were installed
// (the package catalogs, which CatRoot has copies of, the servicing sessions, the cumulative update's compressed manifests, and the
// manifests of packages named for an update, or of versions a newer one replaced); and the tasks SoftLanding makes for the content
// Windows downloads for it, named with a random ID
const FILE_STATE = new RegExp([
  /^windows\\assembly\\nativeimages_|^windows\\rescache\\|\.pnf$|^windows\\system32\\fntcache\.dat$|^windows\\fonts\\staticcache\.dat$/,
  /^windows\\resources\\themes\\[^\\]+\\vscache\\|^windows\\system32\\spool\\(drivers\\[^\\]+\\pcc|v4dirs)\\|^windows\\system32\\old[0-9a-f]+\.tmp$/,
  /^windows\\apppatch\\(mergesdbfilessource\\|[0-9a-f]{16}\.[^\\]+\.sdb$|directxapps\.sdb$)|^windows\\microsoft\.net\\framework(64)?\\v[^\\]+\\fxupdate\.dat$/,
  /\.(log\d?|etl|blf|regtrans-ms|crmlog)$|^windows\\system32\\(sleepstudy|wdi)\\|^windows\\debug\\|^windows\\servicing\\sessions\\/,
  /^windows\\appcompat\\|^windows\\system32\\wbem\\(repository|autorecover)\\|^windows\\system32\\smi\\store\\|^windows\\system32\\spp\\store(_test)?\\/,
  /^windows\\security\\database\\|^windows\\servicestate\\|^windows\\system32\\(applocker|winbiodatabase|microsoft\\protect|grouppolicy(users)?|ras\\sstpproxy|sysprep\\actionfiles)\\/,
  /^windows\\bootstat\.dat$|^windows\\system32\\recovery\\reagent\.xml$|^windows\\system32\\driverstore\\filerepository\\[^\\]+\.ini$|^windows\\inf\\oem\d+\.inf$/,
  /^windows\\servicing\\editions\\editionmatrix\.xml$|^windows\\system32\\[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
  /^windows\\system32\\catroot\\|^windows\\servicing\\(mumx\\|packages\\[^\\]+\.cat$|packages\\[^\\]+~\d+(\.\d+)+\.mum$)/,
  /^windows\\servicing\\packages\\(package_(\d+_)?for_|(shared|wrapper)-[0-9a-f]{64}~|[^\\~]*-ekb(-wrapper)?-package~)/,
  /^windows\\system32\\tasks\\softlanding\\[^\\]+\\[^\\]+-\{[0-9a-f-]{36}\}$/].map((r) => r.source).join('|'));
const notCompared = (key) => SELF_UPDATING.some((s) => key.startsWith(s)) || SELF_UPDATING_FILES.test(key) || FILE_STATE.test(key);
// (A package's manifest, matched by the package's name: only whether it's there is compared. What's read from it is its release type,
// which Windows rewrites in the manifests of the optional features an update services to that update's: 91 went from Security Update in
// 28000.3782 to Update in 28000.3784)
const packageManifest = (key) => /^windows\\servicing\\packages\\[^\\]+~\*\.mum$/.test(key);
// Windows\SystemApps\Shared\<name>\<hash>\: copies of the system apps' files, in folders named with a hash that changes when the file does.
// Compared by path, a changed file there would be listed as removed and added again, so a copy is left out where the same build has the
// same file (the same hash) at another path, where it's compared. sharedCopies(): that test for one build's [key, hash] pairs.
const sharedPath = (key) => /^windows\\systemapps\\shared\\[^\\]+\\[0-9a-f]{64}\\/.test(key);
function sharedCopies(files) {
  const elsewhere = new Set(files.filter(([key]) => !sharedPath(key)).map(([, hash]) => hash));
  return (key, hash) => sharedPath(key) && elsewhere.has(hash);
}

// The compare view's resource sections. Adds nothing once isCurrent() says a newer render has started.
async function renderResourcesCompare(out, a, b, q, isCurrent) {
  const entryOf = (key) => (index.builds.find((x) => x.key === key) || {}).resources;
  const missing = [a, b].filter((x) => !entryOf(x.key));
  const box = section(out, 'compare:res', 'h2', '', 'Resource Data <span class="count">(icons, UI text, APIs, files and registry)</span>', true);
  box.classList.add('indented');
  if (missing.length) {
    figures(box, [['No resource data yet', missing.map((x) => esc(buildLabel(x))).join(', ')]]);
    return;
  }
  const status = document.createElement('p');
  status.className = 'muted';
  status.textContent = 'Loading the resource data…';
  box.appendChild(status);
  let ia, ib;
  try {
    [ia, ib] = await Promise.all([loadResIndex(a.key), loadResIndex(b.key)]);
  } catch (e) {
    if (isCurrent()) status.textContent = 'Could not load the resource data: ' + e.message;
    return;
  }
  if (!isCurrent()) return;
  status.remove();

  // The files read in either build, and the changed ones
  const files = (ix) => { const m = new Map(); for (const [p, h] of Object.entries(ix.files)) setByFileKey(m, p, { path: p, hash: h }); return m; };
  const fa = files(ia), fb = files(ib);
  const copyA = sharedCopies([...fa].map(([k, f]) => [k, f.hash])), copyB = sharedCopies([...fb].map(([k, f]) => [k, f.hash]));
  const changes = [];
  for (const [k, n] of fb) {
    if (copyB(k, n.hash) || notCompared(k)) continue;
    const o = fa.get(k);
    if (!o) changes.push({ path: n.path, change: 'added', old: null, new: ib.entries[n.hash] });
    else if (!sameHash(o.hash, n.hash) && !packageManifest(k)) changes.push({ path: n.path, change: 'changed', old: ia.entries[o.hash], new: ib.entries[n.hash] });
  }
  for (const [k, o] of fa) if (!fb.has(k) && !copyA(k, o.hash) && !notCompared(k)) changes.push({ path: o.path, change: 'removed', old: ia.entries[o.hash], new: null });
  const partOf = (entry, part) => (entry && entry.d && entry.d[part]) || null;
  const partChanged = (c, part) => partOf(c.old, part) !== partOf(c.new, part);
  const loadBoth = (c, part) => Promise.all([partOf(c.old, part), partOf(c.new, part)].map((h) => (h ? loadPart(h) : null)));
  const matchesQ = (...texts) => !q || texts.some((t) => t !== null && t !== undefined && String(t).toLowerCase().includes(q));
  // (Changed is filled in once the tasks are compared, below)
  const changeCount = (change) => fmt(changes.filter((c) => c.change === change).length);
  figures(box, [['Files read', `${fmt(fa.size)} → ${fmt(fb.size)}`], ['Changed', '…', 'changed'], ['Added', changeCount('added'), 'added'],
    ['Removed', changeCount('removed'), 'removed']], ['• Files read: the files the scan reads resource data from (All files lists every file)',
    '• Changed, added and removed: of those, without what All files leaves out',
    '• Not counted as changed: task files Windows wrote again with the same task, and other files made again with the same content, such as .winmd and .pri files',
    '• Images and files load from the repository\'s assets branch'].join('\n'));

  // One subsection: its rows (a promise) in a table with these columns. Its place is kept in order while all the subsections load
  // at the same time. One with no rows is a tag instead, in a box after the others (quiet), in the same order. Its note (noteText, a
  // function giving text whose lines that start with "• " or "◦ " are bullet points) is an info icon's, after its count or name.
  const pending = [];
  const quiet = tagBox(box, q ? 'No matching changes' : 'No changes');
  // (A subsection's place before the box, and its tag in the box, hidden until it has no rows)
  const place = () => {
    const slot = document.createElement('div');
    box.insertBefore(slot, quiet.el);
    return [slot, quiet.add()];
  };
  const showTag = (slot, tag, title, text) => {
    slot.remove();
    tag.show(esc(title), text);
  };
  const sub = (id, title, rowsPromise, columns, detail, noteText) => {
    const [slot, tag] = place();
    pending.push((async () => {
      let rows;
      try {
        rows = await rowsPromise;
      } catch (e) {
        tag.remove();
        if (isCurrent()) slot.innerHTML = `<p class="muted">${esc(title)}: could not load (${esc(e.message)})</p>`;
        return;
      }
      if (!isCurrent()) return;
      const text = noteText && noteText();
      if (!rows.length) {
        showTag(slot, tag, title, text);
        return;
      }
      tag.remove();
      rows.forEach((r, i) => { r.id = i; });
      const counts = Object.keys(CHANGE_ORDER).map((c) => [c, rows.filter((r) => r.change === c).length]).filter(([, n]) => n)
        .map(([c, n]) => `<span class="${c}">${fmt(n)} ${c}</span>`).join(', ');
      const sec = section(slot, 'compare:res:' + id, 'h3', '', `${esc(title)} <span class="count">${counts}</span>${noteIcon(text)}`);
      renderTable(sec, rows, columns, undefined, detail);
    })());
  };

  // Icons and cursors of executables, by their group's ID. One whose only image is 1×1 is a placeholder: programs built from Chromium's
  // code (copilotapp.exe, mscopilot.exe) keep the places of the icons they don't use, since Windows refers to an icon by its position in
  // the file, with a 1×1 image in each. Those are left out where neither build has more than a placeholder, so a real icon that
  // replaces one, or that one replaces, still shows.
  const placeholder = (images) => !images || (images.length > 0 && images.every((x) => x[0] <= 1 && x[1] <= 1));
  const sizeKey = (x) => `${x[0]}x${x[1]}x${x[2]}`;
  const leftOut = { icons: { placeholder: [], samePixels: [] }, cursors: { placeholder: [], samePixels: [] } };
  const groupRows = (part, kind) => Promise.all(changes.filter((c) => partChanged(c, part)).map(async (c) => {
    const [[o, n]] = await Promise.all([loadBoth(c, part), loadImageInfo()]);
    const rows = objectDiff(o, n).map((r) => ({ ...r, path: c.path, kind })).filter((r) => matchesQ(r.path, r.key));
    // A changed icon's variations whose files differ but whose pixels are the same count as unchanged
    for (const r of rows.filter((x) => x.change === 'changed')) {
      const after = new Map(r.new.map((x) => [sizeKey(x), x[3]]));
      r.samePixels = new Set(r.old.filter((x) => after.has(sizeKey(x)) && after.get(sizeKey(x)) !== x[3] && samePixelsAs(kind, after.get(sizeKey(x))) === samePixelsAs(kind, x[3])).map(sizeKey));
    }
    return rows;
  })).then((x) => x.flat().filter((r) => {
    if (placeholder(r.old) && placeholder(r.new)) leftOut[kind].placeholder.push(r);
    else if (r.change === 'changed' && !changedVariations(r).size) leftOut[kind].samePixels.push(r);
    else return true;
    return false;
  }));
  const leftOutNote = (kind) => () => {
    const count = (rows) => `${fmt(rows.length)} ${kind === 'icons' ? 'icon' : 'cursor'}${rows.length === 1 ? '' : 's'}`;
    const files = (rows) => {
      const names = [...new Set(rows.map((r) => fileName(r.path)))].sort();
      return names.slice(0, 5).join(', ') + (names.length > 5 ? ` and ${fmt(names.length - 5)} more files` : '');
    };
    const { placeholder: p, samePixels: s } = leftOut[kind];
    if (!p.length && !s.length) return '';
    return ['Not counted:',
      ...(p.length ? [`• ${count(p)} whose only image is a 1×1 placeholder`, `◦ In ${files(p)}`,
        '◦ Programs built from Chromium\'s code keep one in place of each icon they don\'t use'] : []),
      ...(s.length ? [`• ${count(s)} with the same pixels as before, only stored in PNG files compressed differently`, `◦ In ${files(s)}`] : [])].join('\n');
  };
  // The variations (an image of one size and bit depth) the change is in: all of an added or removed icon's, those of a changed icon
  // that were added, removed or changed (not those whose files differ but whose pixels are the same)
  const changedVariations = (r) => {
    const pairs = (list) => new Set((list || []).map((x) => `${sizeKey(x)}:${x[3]}`));
    const o = pairs(r.old), n = pairs(r.new);
    const keys = new Set([...(r.old || []).filter((x) => !n.has(`${sizeKey(x)}:${x[3]}`)), ...(r.new || []).filter((x) => !o.has(`${sizeKey(x)}:${x[3]}`))].map(sizeKey));
    (r.samePixels || []).forEach((k) => keys.delete(k));
    return keys;
  };
  // A changed icon's variations that changed, so that its preview is one of them rather than its largest
  const differing = (r) => {
    if (r.change !== 'changed') return [r.old, r.new];
    const keys = changedVariations(r);
    const oc = r.old.filter((x) => keys.has(sizeKey(x))), nc = r.new.filter((x) => keys.has(sizeKey(x)));
    return [oc.length ? oc : r.old, nc.length ? nc : r.new];
  };
  const variationsText = (r) => {
    const all = new Set([...(r.old || []), ...(r.new || [])].map(sizeKey)).size;
    return `${r.change === 'changed' ? `${fmt(changedVariations(r).size)} of ` : ''}${fmt(all)} variation${all === 1 ? '' : 's'}`;
  };
  const groupColumns = (kind) => [changeColumn,
    { title: 'File', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'ID', value: (r) => r.key, cls: 'id' },
    { title: 'Variations', value: variationsText, sortKey: (r) => changedVariations(r).size, cls: 'mods' },
    { title: 'Old', value: () => '', html: (r) => imagePreview(kind, differing(r)[0]), cls: 'res-cell' },
    { title: 'New', value: () => '', html: (r) => imagePreview(kind, differing(r)[1]), cls: 'res-cell' }];
  // A changed icon's details show the variations that changed, and say how many didn't
  const groupDetail = (kind) => async (r) => {
    const only = r.change === 'changed' ? changedVariations(r) : null;
    const all = new Set([...(r.old || []), ...(r.new || [])].map(sizeKey)).size;
    const same = r.samePixels ? r.samePixels.size : 0;
    const unchanged = only && only.size < all ? `${fmt(all - only.size)} of ${fmt(all)} variations unchanged` +
      (same ? ` (${fmt(same)} of them stored in a PNG file compressed differently, with the same pixels)` : '') : '';
    return `<div class="res-detail">${imageGrid(kind, r.old, r.new, only)}` +
      `${unchanged ? `<p class="muted">${unchanged}</p>` : ''}<p class="muted">${esc(r.path)}</p></div>`;
  };
  await sub('icons', 'Icons', groupRows('icons', 'icons'), groupColumns('icons'), groupDetail('icons'), leftOutNote('icons'));
  await sub('cursors', 'Cursors in executables', groupRows('cursors', 'cursors'), groupColumns('cursors'), groupDetail('cursors'), leftOutNote('cursors'));

  // Bitmaps and other images in executables (left out: a changed one whose file differs but whose pixels are the same)
  const sameImages = [];
  const imageRows = Promise.all(changes.filter((c) => partChanged(c, 'bitmaps') || partChanged(c, 'images')).map(async (c) => {
    const [[ob, nb], [oi, ni]] = await Promise.all([loadBoth(c, 'bitmaps'), loadBoth(c, 'images'), loadImageInfo()]);
    const bitmaps = objectDiff(ob, nb).map((r) => ({ ...r, kind: 'bitmaps' }));
    const images = objectDiff(oi, ni).map((r) => ({ ...r, kind: 'images' }));
    return [...bitmaps, ...images].map((r) => ({ ...r, path: c.path })).filter((r) => matchesQ(r.path, r.key));
  })).then((x) => x.flat().filter((r) => {
    const same = r.change === 'changed' && r.old[0] === r.new[0] && r.old[1] === r.new[1] && samePixelsAs(r.kind, r.old[2]) === samePixelsAs(r.kind, r.new[2]);
    if (same) sameImages.push(r);
    return !same;
  }));
  const resourceImage = (r, x) => {
    if (!x) return '<span class="muted">(none)</span>';
    const [w, h, hash, ext] = x;
    return ext === 'svg' ? imgHtml(`${ASSETS}images/svg/${hash[0]}/${hash}.svg`, 'SVG', 96) : imgHtml(imageUrl(r.kind, w, h, hash, ext), `${w}×${h}`, 96, lightImage(r.kind, hash));
  };
  const sameImagesNote = () => {
    if (!sameImages.length) return '';
    const names = [...new Set(sameImages.map((r) => fileName(r.path)))].sort();
    return ['Not counted:', `• ${fmt(sameImages.length)} image${sameImages.length === 1 ? '' : 's'} with the same pixels as before, only stored in a file compressed differently`,
      `◦ In ${names.slice(0, 5).join(', ')}${names.length > 5 ? ` and ${fmt(names.length - 5)} more files` : ''}`].join('\n');
  };
  await sub('bitmaps', 'Bitmaps and images in executables and .pri files', imageRows, [changeColumn,
    { title: 'File', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'ID', value: (r) => r.key, cls: 'id' },
    { title: 'Old', value: () => '', html: (r) => resourceImage(r, r.old), cls: 'res-cell' },
    { title: 'New', value: () => '', html: (r) => resourceImage(r, r.new), cls: 'res-cell' }], undefined, sameImagesNote);

  // UI text: string and message tables, dialogs and menus, and the strings of .pri files (by resource name)
  const dialogText = (d) => (d ? [d.title, ...(d.controls || []).map((x) => x[2]).filter((t) => t && !t.startsWith('#'))].filter(Boolean).join(' · ') : null);
  const textRows = Promise.all(changes.filter((c) => ['strings', 'messages', 'dialogs', 'menus'].some((p) => partChanged(c, p))).map(async (c) => {
    const rows = [];
    const ext = (c.path.match(/\.(json|resjson|resw)$/i) || [])[1];
    const stringKind = (c.new || c.old).kind === 'pri' ? '.pri string' : ext ? `.${ext.toLowerCase()} string` : 'String';
    for (const [part, kind] of [['strings', stringKind], ['messages', 'Message']]) {
      if (!partChanged(c, part)) continue;
      const [o, n] = await loadBoth(c, part);
      rows.push(...(part === 'messages' ? messageDiff : objectDiff)(o, n).map((r) => ({ ...r, kind, old: r.old, new: r.new })));
    }
    if (partChanged(c, 'dialogs')) {
      const [o, n] = await loadBoth(c, 'dialogs');
      rows.push(...objectDiff(o, n).map((r) => ({ ...r, kind: 'Dialog', old: dialogText(r.old), new: dialogText(r.new) })).filter((r) => r.old !== r.new));
    }
    if (partChanged(c, 'menus')) {
      const [o, n] = await loadBoth(c, 'menus');
      for (const id of new Set([...Object.keys(o || {}), ...Object.keys(n || {})])) {
        const items = (m) => (m && m[id] ? m[id].map((x) => x[0]).filter((t) => t && !t.endsWith('-')) : []);
        rows.push(...listDiff(items(o), items(n)).map((r) => ({ change: r.change, key: id, kind: 'Menu', old: r.change === 'removed' ? r.key : null, new: r.change === 'added' ? r.key : null })));
      }
    }
    return rows.map((r) => ({ ...r, path: c.path })).filter((r) => matchesQ(r.path, r.key, r.old, r.new));
  })).then((x) => x.flat());
  await sub('text', 'UI text', textRows, [changeColumn,
    { title: 'File', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'Kind', value: (r) => r.kind, cls: 'mods' },
    { title: 'ID', value: (r) => r.key, html: (r) => breakable(r.key), sortKey: (r) => Number(r.key) || r.key, cls: 'id wrap' },
    { title: 'Old', value: (r) => r.old, html: (r) => textCell(r.old), cls: 'sgm' },
    { title: 'New', value: (r) => r.new, html: (r) => textCell(r.new), cls: 'sgm' }]);

  // Compiled XAML pages (.xbf), in .pri files and on their own, with the strings their string tables gained and lost: the names of their elements,
  // properties and resources, x:Uid and x:Name values, and literal text. Each is [hash, hash of the XAML it was compiled from (from its
  // header), strings]. A changed page whose XAML is the same was only compiled again, and is left out.
  const recompiled = [];
  const xamlRows = Promise.all(changes.filter((c) => partChanged(c, 'xaml')).map(async (c) => {
    const [o, n] = await loadBoth(c, 'xaml');
    return objectDiff(o, n).map((r) => {
      const before = new Set(r.old ? r.old[2] : []), after = new Set(r.new ? r.new[2] : []);
      return { ...r, path: c.path, gained: [...after].filter((s) => !before.has(s)), lost: [...before].filter((s) => !after.has(s)) };
    });
  })).then((x) => x.flat().filter((r) => {
    if (r.change === 'changed' && r.old[1] && r.old[1] === r.new[1]) {
      recompiled.push(r);
      return false;
    }
    return matchesQ(r.path, r.key, ...r.gained, ...r.lost);
  }));
  const stringsCell = (r) => [[r.gained, 'added', '+'], [r.lost, 'removed', '−']].filter(([list]) => list.length)
    .map(([list, cls, sign]) => `<div><span class="res-sign ${cls}">${sign}</span> <span class="res-text">${esc(list.join(' · '))}</span></div>`).join('') ||
    '<span class="muted">(the same strings)</span>';
  await sub('xaml', 'XAML pages', xamlRows, [changeColumn,
    { title: 'File', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'Page', value: (r) => r.key, html: (r) => breakable(r.key), cls: 'id wrap' },
    { title: 'Strings gained (+) and lost (−)', value: (r) => [...r.gained, ...r.lost].join('\n'), html: stringsCell, cls: 'sgm' }], undefined,
  () => (recompiled.length ? ['Not counted:',
    `• ${fmt(recompiled.length)} page${recompiled.length === 1 ? '' : 's'} compiled again from the same XAML (the same hash of it in the header)`].join('\n') : ''));

  // APIs: exported functions, and WinRT types and their members
  const apiRows = Promise.all(changes.filter((c) => partChanged(c, 'exports') || partChanged(c, 'types')).map(async (c) => {
    const rows = [];
    if (partChanged(c, 'exports')) {
      const [o, n] = await loadBoth(c, 'exports');
      rows.push(...listDiff(o, n).map((r) => ({ ...r, kind: 'Export', name: r.key })));
    }
    if (partChanged(c, 'types')) {
      const [o, n] = await loadBoth(c, 'types');
      for (const r of objectDiff(o, n)) {
        if (r.change !== 'changed') { rows.push({ change: r.change, kind: `WinRT ${(r.new || r.old).kind}`, name: r.key }); continue; }
        for (const m of ['methods', 'properties', 'events', 'fields']) {
          rows.push(...listDiff(r.old[m], r.new[m]).map((x) => ({ change: x.change, kind: `WinRT ${m.replace(/s$/, '').replace(/ie$/, 'y')}`, name: `${r.key}.${x.key}` })));
        }
      }
    }
    return rows.map((r) => ({ ...r, path: c.path })).filter((r) => matchesQ(r.path, r.name));
  })).then((x) => x.flat());
  await sub('apis', 'APIs', apiRows, [changeColumn,
    { title: 'File', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'Kind', value: (r) => r.kind, cls: 'mods' },
    { title: 'Name', value: (r) => r.name, cls: 'name wide' }]);

  // Fonts: characters and emoji sequences whose glyph is new, gone or different, drawn with each build's own font file
  const fontFaces = new Map();
  const fontFamily = (entry) => {
    const hash = entry.file.split('/').pop().split('.')[0];
    if (!fontFaces.has(hash)) {
      const face = new FontFace('res-' + hash, `url(${ASSETS}${entry.file})`);
      document.fonts.add(face);
      face.load().catch(() => {});
      fontFaces.set(hash, 'res-' + hash);
    }
    return fontFaces.get(hash);
  };
  const glyphText = (key) => key.split(' ').map((cp) => String.fromCodePoint(parseInt(cp, 16))).join('');
  const glyph = (entry, key) => (entry ? `<span class="res-glyph" style="font-family:'${fontFamily(entry)}'">${esc(glyphText(key))}</span>` : '<span class="muted">(none)</span>');
  const fontRows = Promise.all(changes.filter((c) => (c.old || c.new || {}).kind === 'font' && ['codepoints', 'sequences'].some((p) => partChanged(c, p))).map(async (c) => {
    const rows = [];
    for (const part of ['codepoints', 'sequences']) {
      const [o, n] = await loadBoth(c, part);
      rows.push(...objectDiff(o, n).map((r) => ({ ...r, c })));
    }
    return rows.map((r) => ({ ...r, path: c.path })).filter((r) => matchesQ(r.path, r.key));
  })).then((x) => x.flat());
  await sub('fonts', 'Font glyphs', fontRows, [changeColumn,
    { title: 'Font', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'Character', value: (r) => r.key, html: (r) => `<span class="id">U+${esc(r.key.replace(/ /g, ' U+'))}</span>`, cls: 'mods' },
    { title: 'Old', value: () => '', html: (r) => glyph(r.change === 'added' ? null : r.c.old, r.key), cls: 'res-cell' },
    { title: 'New', value: () => '', html: (r) => glyph(r.change === 'removed' ? null : r.c.new, r.key), cls: 'res-cell' }]);

  // What's read from several files of a build together (scan-resources.py's read_summaries): a part for each Group Policy template and
  // PowerShell module (and Settings page, whose search entries the site compares from Super God Mode's copy of the index instead), by
  // name in the build's index. rowsOf(name, old part, new part) gives the rows of one that differs.
  const summaryRows = async (label, rowsOf) => {
    const ho = ia[label], hn = ib[label];
    if (!ho || !hn) return [];  // (A build whose index doesn't have it)
    const names = [...new Set([...Object.keys(ho), ...Object.keys(hn)])].filter((k) => !ho[k] || !hn[k] || !sameHash(ho[k], hn[k]));
    return (await Promise.all(names.map(async (k) => rowsOf(k, ...(await Promise.all([ho[k] && loadPart(ho[k]), hn[k] && loadPart(hn[k])])))))).flat();
  };
  // A record's fields (a policy, a task): one per line, a field holding fields (a task's settings) as one field each, by path
  const recordFields = (rec) => {
    const out = {};
    for (const [k, v] of Object.entries(rec || {})) {
      if (v && typeof v === 'object' && !Array.isArray(v)) for (const [k2, v2] of Object.entries(v)) out[`${k}/${k2}`] = v2;
      else out[k] = v;
    }
    return out;
  };
  const fieldText = (v) => (v === undefined || v === null ? null : Array.isArray(v) ? v.map((x) => (x && typeof x === 'object' ? Object.entries(x).map(([k, y]) => `${k}=${y}`).join(', ') : String(x))).join('\n') : String(v));
  // A field's label (one in a field holding fields: "Setting: ExecutionTimeLimit")
  const fieldLabel = (labels, k) => labels[k] || (k.includes('/') && labels[k.split('/')[0]] ? `${labels[k.split('/')[0]]}: ${k.slice(k.indexOf('/') + 1)}` : k);
  // The fields of a changed record that differ, by their labels (not those its row's same says are the same as compared)
  const changedFields = (r, labels = {}) => {
    if (r.change !== 'changed') return [];
    const o = recordFields(r.old), n = recordFields(r.new);
    return [...new Set([...Object.keys(o), ...Object.keys(n)])].filter((k) => JSON.stringify(o[k]) !== JSON.stringify(n[k]) && !(r.same && r.same(k))).map((k) => fieldLabel(labels, k));
  };
  const changedColumn = (labels) => ({ title: 'What changed', value: (r) => changedFields(r, labels).join(', '), cls: 'mods' });
  // A record's details: for a changed one the fields that differ, old and new; for an added or removed one all of them
  const fieldsDetail = (labels = {}, format = {}) => async (r) => {
    const o = recordFields(r.old), n = recordFields(r.new);
    const keys = [...new Set([...Object.keys(n), ...Object.keys(o)])].filter((k) => r.change !== 'changed' || (JSON.stringify(o[k]) !== JSON.stringify(n[k]) && !(r.same && r.same(k))));
    const cell = (k, v) => (format[k] && v !== undefined && v !== null ? format[k](v) : textCell(fieldText(v)));
    const rows = keys.map((k) => `<tr><th>${esc(fieldLabel(labels, k))}</th>` +
      (r.change === 'changed' ? `<td>${cell(k, o[k])}</td><td>${cell(k, n[k])}</td>` : `<td>${cell(k, r.change === 'added' ? n[k] : o[k])}</td>`) + '</tr>');
    return `<div class="res-detail"><table class="res-fields">${r.change === 'changed' ? '<tr><th></th><th>Old</th><th>New</th></tr>' : ''}${rows.join('')}</table></div>`;
  };
  const rec = (r) => r.new || r.old || {};

  // Group Policy: the policies of the Group Policy templates (.admx), with the English text of their .adml files
  const GP_FIELDS = { class: 'Applies to', displayName: 'Name', explainText: 'Help text', key: 'Registry key', valueName: 'Registry value', category: 'Category',
    supportedOn: 'Supported on', values: 'Values', elements: 'Options', presentation: 'Options shown' };
  const GP_CLASS = { Machine: 'Computer', User: 'User', Both: 'Computer and user' };
  // A policy's registry key and value (a template can write the key with a backslash at its end)
  const gpRegistry = (r) => [(rec(r).key || '').replace(/\\+$/, ''), rec(r).valueName].filter(Boolean).join('\\');
  const gpRows = summaryRows('groupPolicy', (k, o, n) => objectDiff(o && o.policies, n && n.policies).map((r) => ({ ...r, template: (n || o).file })))
    .then((rows) => rows.filter((r) => matchesQ(r.template, r.key, rec(r).displayName, rec(r).category, rec(r).key, rec(r).valueName)));
  await sub('grouppolicy', 'Group Policy', gpRows, [changeColumn,
    { title: 'Template', value: (r) => r.template, cls: 'name' },
    { title: 'Policy', value: (r) => rec(r).displayName || r.key, html: (r) => `${esc(rec(r).displayName || r.key)}<div class="muted">${esc(r.key)}</div>`, cls: 'sgm' },
    { title: 'Category', value: (r) => rec(r).category, cls: 'sgm' },
    { title: 'Applies to', value: (r) => GP_CLASS[rec(r).class] || rec(r).class, cls: 'mods' },
    { title: 'Registry', value: gpRegistry, html: (r) => `<span class="res-path">${breakable(gpRegistry(r))}</span>`, cls: 'sgm' },
    changedColumn(GP_FIELDS)], fieldsDetail(GP_FIELDS));

  // PowerShell modules' commands (from each module manifest's lists, or its CDXML files and script modules), and their versions
  const psRows = summaryRows('powershell', (k, o, n) => {
    const module = (n || o).name;
    const rows = objectDiff(o && o.commands, n && n.commands).map((r) => ({ change: r.change, module, name: r.key, kind: r.new || r.old }));
    if (o && n && o.version !== n.version) rows.push({ change: 'changed', module, name: '(module version)', kind: `${o.version || '?'} → ${n.version || '?'}` });
    return rows;
  }).then((rows) => rows.filter((r) => matchesQ(r.module, r.name)));
  await sub('powershell', 'PowerShell commands', psRows, [changeColumn,
    { title: 'Module', value: (r) => r.module, cls: 'name' },
    { title: 'Command', value: (r) => r.name, cls: 'name wide' },
    { title: 'Kind', value: (r) => r.kind, cls: 'mods' }], undefined,
  () => 'Modules whose cmdlets are in a .NET assembly:\n• Only the cmdlets their manifest names are listed');

  // Scheduled tasks: what each runs, when, and as whom
  const TASK_FIELDS = { uri: 'Task', runs: 'Runs', runsAs: 'Runs as', actions: 'Actions', description: 'Description', author: 'Author', disabled: 'Disabled',
    triggers: 'Triggers', securityDescriptor: 'Security descriptor', version: 'Version', source: 'Source', documentation: 'Documentation', settings: 'Setting' };
  // A task as compared: Windows Security's platform updates move its tasks' program into a folder of the new platform's version, so it
  // depends on when the build's VM ran; a task's name (URI) is the same in any letter case; and a user's task has the user's SID, part of
  // which each installation makes at random. Its triggers are compared, not what's written from them (runs); a setting that's the
  // schema's default (TASK_DEFAULTS) is the same as none; and its values by what they are (taskValueForm). Left out of the tasks Windows
  // reschedules or turns on and off as it runs (TASK_STATE): what it changes in them.
  const taskForCompare = (t) => {
    const drop = new Set(['runs', ...TASK_STATE.filter(([re]) => re.test((t.uri || '').toLowerCase())).flatMap(([, fields]) => fields)]);
    const settings = Object.entries(t.settings || {}).filter(([k, v]) => TASK_DEFAULTS[k] !== v);
    return JSON.stringify({ ...t, settings: settings.length ? Object.fromEntries(settings) : undefined }, (k, v) => (drop.has(k) ? undefined
      : typeof v !== 'string' ? v : userSid(k === 'uri' ? v.toLowerCase()
        : taskValueForm(v.replace(/C:\\ProgramData\\Microsoft\\Windows Defender\\Platform\\[^\\]+\\|C:\\Program Files\\Windows Defender\\/gi, '<Windows Defender>\\')))));
  };
  // For a changed task, which of its fields (by path, as recordFields gives them) are the same as compared, so only the others are
  // said to have changed
  const sameTaskFields = (o, n) => {
    const [fo, fn] = [o, n].map((t) => recordFields(JSON.parse(taskForCompare(t))));
    return (k) => JSON.stringify(fo[k]) === JSON.stringify(fn[k]);
  };
  // (The paths of the changed task files whose task is the same as compared, which the Files subsection leaves out)
  const sameTasks = new Set();
  const taskRows = Promise.all(changes.filter((c) => partChanged(c, 'task')).map(async (c) => {
    const [o, n] = await loadBoth(c, 'task');
    if (o && n && taskForCompare(o) === taskForCompare(n)) {
      sameTasks.add(c.path);
      return [];
    }
    return [{ change: o && n ? 'changed' : n ? 'added' : 'removed', path: c.path, key: (n || o).uri || c.path, old: o, new: n, same: o && n && sameTaskFields(o, n) }];
  })).then((x) => x.flat().filter((r) => matchesQ(r.key, ...(rec(r).runs || []), ...(rec(r).actions || []), rec(r).runsAs)));
  await sub('tasks', 'Scheduled tasks', taskRows, [changeColumn,
    { title: 'Task', value: (r) => r.key, html: (r) => `<span class="res-path">${breakable(r.key)}</span>${rec(r).disabled ? ' <span class="muted">(disabled)</span>' : ''}`, cls: 'sgm' },
    { title: 'Runs', value: (r) => (rec(r).runs || []).join('; '), html: (r) => textCell((rec(r).runs || []).join('\n') || 'Only when started (no triggers)'), cls: 'sgm' },
    { title: 'Runs as', value: (r) => rec(r).runsAs, cls: 'mods' },
    { title: 'Action', value: (r) => (rec(r).actions || []).join('; '), html: (r) => textCell((rec(r).actions || []).join('\n')), cls: 'sgm' },
    changedColumn(TASK_FIELDS)], fieldsDetail(TASK_FIELDS),
  () => ['Not compared:', '• Edge updater\'s and OneDrive\'s tasks (registered again when they update)',
    '• Schedules and on/off states Windows changes as it runs, in:', '◦ OneSettings\\RefreshCache', '◦ UpdateOrchestrator\\*', '◦ InstallService\\SmartRetry',
    '◦ PushToInstall\\Registration', '◦ .NET Framework\\.NET Framework NGEN v4.0.30319 (64) Critical', '◦ CertificateServicesClient\\AikCertEnrollTask', '◦ Maps\\MapsUpdateTask',
    'Counted as not set:', '• Settings that have their default value'].join('\n'));

  // App packages' manifests (AppxManifest.xml) of the system apps: their identity, apps, capabilities, extensions and dependencies.
  // manifestChanges: what differs between two versions of a manifest (its 'manifest' parts), as rows of kind and name
  const manifestChanges = (o, n) => {
    if (!o || !n) return [{ change: n ? 'added' : 'removed', kind: 'Package', name: [((n || o).identity || {}).Name, ((n || o).identity || {}).Version].filter(Boolean).join(' ') }];
    const rows = [];
    for (const [field, kind] of [['capabilities', 'Capability'], ['extensions', 'Extension'], ['apps', 'App'], ['dependencies', 'Dependency']]) {
      rows.push(...listDiff(o[field], n[field]).map((x) => ({ change: x.change, kind, name: x.key })));
    }
    for (const field of ['identity', 'displayName', 'publisherDisplayName', 'description']) {
      const fo = recordFields({ [field]: o[field] }), fn = recordFields({ [field]: n[field] });
      for (const k of new Set([...Object.keys(fo), ...Object.keys(fn)])) {
        if (JSON.stringify(fo[k]) !== JSON.stringify(fn[k])) rows.push({ change: 'changed', kind: k.replace(/^identity\//, ''), name: `${fo[k] ?? '(none)'} → ${fn[k] ?? '(none)'}` });
      }
    }
    return rows;
  };
  const manifestRows = Promise.all(changes.filter((c) => partChanged(c, 'manifest')).map(async (c) => {
    const [o, n] = await loadBoth(c, 'manifest');
    const pkg = fileName(c.path.replace(/\\appxmanifest\.xml$/i, '').replace(/_[a-z0-9]{13}$/i, ''));
    return manifestChanges(o, n).map((x) => ({ ...x, pkg, path: c.path }));
  })).then((x) => x.flat().filter((r) => matchesQ(r.pkg, r.kind, r.name)));
  await sub('manifests', 'App packages', manifestRows, [changeColumn,
    { title: 'Package', value: (r) => r.pkg, html: (r) => `<span title="${esc(r.path)}">${esc(r.pkg)}</span>`, cls: 'name' },
    { title: 'Kind', value: (r) => r.kind, cls: 'mods' },
    { title: 'Name', value: (r) => r.name, html: (r) => `<span class="res-path">${breakable(r.name)}</span>`, cls: 'sgm' }]);

  // Themes (.theme files): their settings
  const themeRows = Promise.all(changes.filter((c) => partChanged(c, 'theme')).map(async (c) => {
    const [o, n] = await loadBoth(c, 'theme');
    return objectDiff(o, n).map((r) => ({ ...r, path: c.path }));
  })).then((x) => x.flat().filter((r) => matchesQ(r.path, r.key, r.old, r.new)));
  await sub('themes', 'Themes', themeRows, [changeColumn,
    { title: 'Theme', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'Setting', value: (r) => r.key, html: (r) => breakable(r.key), cls: 'id wrap' },
    { title: 'Old', value: (r) => r.old, html: (r) => textCell(r.old), cls: 'sgm' },
    { title: 'New', value: (r) => r.new, html: (r) => textCell(r.new), cls: 'sgm' }]);

  // Files other than executables, in three subsections: images (the shell's, wallpapers, icon and cursor files) and sounds, videos and
  // Lottie animations, which are stored, shown and played old and new; and the other files, which aren't stored: each with its size and,
  // in its details, what was read from it (a task's definition, a template's policies, a module's commands, ...)
  const fileLink = (entry, label) => (entry && entry.file ? `<a href="${esc(ASSETS + entry.file)}" target="_blank" rel="noopener">${label}</a>` : '');
  const MEDIA = { wav: 'audio', mp3: 'audio', webm: 'video', mp4: 'video', mkv: 'video' };
  const sizeOf = (entry) => (entry && entry.info && entry.info.size !== undefined ? entry.info.size : null);
  const sizeText = (entry) => (sizeOf(entry) === null ? '' : `${fmt(sizeOf(entry))} bytes`);
  const mediaPreview = (entry) => {
    if (!entry) return '<span class="muted">(none)</span>';
    const size = sizeText(entry) ? `<span class="muted">${sizeText(entry)}</span>` : '';
    const media = entry.file && MEDIA[entry.file.split('.').pop().toLowerCase()];
    if (media) return `<${media} class="res-media" controls preload="none" src="${esc(ASSETS + entry.file)}"></${media}>${size ? '<br>' + size : ''}`;
    return fileLink(entry, entry.lottie ? 'animation (Lottie)' : 'file') + (size ? '<br>' + size : '');
  };
  // Which subsection a file version goes in
  const IMAGE_FILE = /\.(png|jpe?g|gif|bmp|svg|ico|jxr|webp)$/i;
  const fileSort = (e) => (!e ? null : e.kind === 'image' || ['ico', 'cursor', 'ani'].includes(e.kind) || (e.file && IMAGE_FILE.test(e.file)) ? 'image' : e.file ? 'media' : 'other');
  const sortOf = (r) => fileSort(r.new) || fileSort(r.old);
  const WHOLE = ['image', 'file', 'ico', 'cursor', 'ani'];
  const wholeRows = changes.filter((c) => WHOLE.includes((c.new || c.old || {}).kind)).map((c) => ({ ...c, group: fileGroup(c.path) }));
  // The files a .pri file holds besides its strings, images and XAML pages (sounds, scripts, web pages), each [hash, size, path] (the
  // path of one that's stored: a sound, video or Lottie animation)
  const embeddedRows = Promise.all(changes.filter((c) => partChanged(c, 'files')).map(async (c) => {
    const [o, n] = await loadBoth(c, 'files');
    const entry = (x) => x && { kind: 'file', file: x[2], info: { size: x[1] }, hash: x[0] };
    return objectDiff(o, n).map((r) => ({ change: r.change, path: `${c.path} → ${r.key}`, group: 'Files in .pri files', old: entry(r.old), new: entry(r.new) }));
  }));
  const fileRows = embeddedRows.then((rows) => [...wholeRows, ...rows.flat()].filter((r) => matchesQ(r.path, r.group)));

  // Images. An icon or cursor file's preview is its largest image (of its first frame, for an animated cursor).
  const imageFileRows = fileRows.then((rows) => Promise.all(rows.filter((r) => sortOf(r) === 'image').map(async (r) => {
    if (!['ico', 'cursor', 'ani'].includes((r.new || r.old).kind)) return r;
    const [o, n] = await loadBoth(r, 'frames');
    return { ...r, oldFrames: o, newFrames: n };
  })));
  const imageFileCell = (r, side) => {
    const e = r[side];
    if (!e) return '<span class="muted">(none)</span>';
    if (e.kind === 'image' && e.file) return imgHtml(ASSETS + e.file, e.size ? `${e.size[0]}×${e.size[1]}` : '', 64);
    const frames = side === 'old' ? r.oldFrames : r.newFrames;
    if (frames && frames.length) return imagePreview(e.kind === 'ico' ? 'icons' : 'cursors', frames[0], 64);
    return fileLink(e, 'file');
  };
  await sub('images', 'Images', imageFileRows, [changeColumn,
    { title: 'Kind', value: (r) => r.group, cls: 'mods' },
    { title: 'Path', value: (r) => r.path, html: (r) => `<span class="res-path">${esc(r.path)}</span>`, cls: 'sgm' },
    { title: 'Old', value: () => '', html: (r) => imageFileCell(r, 'old'), cls: 'res-cell' },
    { title: 'New', value: () => '', html: (r) => imageFileCell(r, 'new'), cls: 'res-cell' }]);

  // Sounds, videos and Lottie animations
  await sub('media', 'Sounds and videos', fileRows.then((rows) => rows.filter((r) => sortOf(r) === 'media')), [changeColumn,
    { title: 'Kind', value: (r) => r.group, cls: 'mods' },
    { title: 'Path', value: (r) => r.path, html: (r) => `<span class="res-path">${esc(r.path)}</span>`, cls: 'sgm' },
    { title: 'Old', value: () => '', html: (r) => mediaPreview(r.old), cls: 'res-cell' },
    { title: 'New', value: () => '', html: (r) => mediaPreview(r.new), cls: 'res-cell' }]);

  // The other files: what was read from each, by its kind
  const readFrom = (r) => {
    const e = r.new || r.old || {}, d = e.d || {}, p = r.path.toLowerCase();
    if (d.task) return 'Scheduled task';
    if (d.manifest) return 'App manifest';
    if (d.theme) return 'Theme settings';
    if (d.strings) return 'English UI text';
    if (d.xaml) return 'XAML page';
    if (p.startsWith('windows\\policydefinitions\\')) return 'Group Policy template';
    if (p.startsWith('windows\\system32\\windowspowershell\\v1.0\\modules\\')) return 'PowerShell module';
    if (/^windows\\immersivecontrolpanel\\settings\\allsystemsettings_/.test(p)) return 'Settings search index';
    if ((e.info || {}).releaseType) return `Servicing package (${e.info.releaseType})`;
    return '';
  };
  // A small table in a row's details: head, and rows of cells (HTML)
  const detailTable = (head, rows, limit = 500) => (rows.length
    ? `<table class="res-fields"><tr>${head.map((h) => `<th>${esc(h)}</th>`).join('')}</tr>` +
      rows.slice(0, limit).map((cells) => `<tr>${cells.map((x) => `<td>${x}</td>`).join('')}</tr>`).join('') + '</table>' +
      (rows.length > limit ? `<p class="muted">and ${fmt(rows.length - limit)} more</p>` : '')
    : '<p class="muted">What was read from it is the same in both builds.</p>');
  // What was read together, for a template or module: the two builds' parts of it (label: groupPolicy, powershell, settingsSearch)
  const summaryParts = (label, name) => Promise.all([ia, ib].map((ix) => ((ix[label] || {})[name] ? loadPart(ix[label][name]) : null)));
  const SEARCH_FIELDS = { description: 'Text', keywords: 'Keywords', otherKeywords: 'Other keywords', include: 'Shown with feature', exclude: 'Hidden with feature',
    page: 'Page', paths: 'Path in Settings', idPaths: 'Path (IDs)', pages: 'ms-settings: pages', pageId: 'Page ID', groupId: 'Group ID', settingId: 'Setting ID',
    hostId: 'Host ID', condition: 'Condition', environment: 'Environment', deepLink: 'Deep link', icon: 'Icon', glyph: 'Glyph', font: 'Font', in: 'Only in index files' };
  const fileDetail = async (r) => {
    const e = r.new || r.old || {}, d = e.d || {}, p = r.path.toLowerCase();
    const sizes = [r.old && `old ${sizeText(r.old) || '?'}`, r.new && `new ${sizeText(r.new) || '?'}`].filter(Boolean).join(', ');
    const head = `<p class="muted">Not stored: its size (${sizes}), its hash and what was read from it are kept.</p>`;
    let body = '';
    if (d.task) {
      const [o, n] = await loadBoth(r, 'task');
      body = o && n && taskForCompare(o) === taskForCompare(n) ? '<p class="muted">The same task in both builds.</p>'
        : await fieldsDetail(TASK_FIELDS)({ change: r.change, old: o, new: n, same: o && n && sameTaskFields(o, n) });
    } else if (d.manifest) {
      const [o, n] = await loadBoth(r, 'manifest');
      body = detailTable(['Change', 'Kind', 'Name'], manifestChanges(o, n).map((x) => [changeCell(x), esc(x.kind), `<span class="res-path">${breakable(x.name)}</span>`]));
    } else if (d.theme || d.strings) {
      const [o, n] = await loadBoth(r, d.theme ? 'theme' : 'strings');
      body = detailTable(['Change', d.theme ? 'Setting' : 'ID', 'Old', 'New'], objectDiff(o, n).map((x) => [changeCell(x), breakable(x.key), textCell(x.old), textCell(x.new)]));
    } else if (d.xaml) {
      const [o, n] = await loadBoth(r, 'xaml');
      body = detailTable(['Change', 'Page', 'Strings gained (+) and lost (−)'], objectDiff(o, n).map((x) => {
        const before = new Set(x.old ? x.old[2] : []), after = new Set(x.new ? x.new[2] : []);
        return [changeCell(x), breakable(x.key), stringsCell({ gained: [...after].filter((t) => !before.has(t)), lost: [...before].filter((t) => !after.has(t)) })];
      }));
    } else if (p.startsWith('windows\\policydefinitions\\')) {
      // (Its policies, read with the template's .admx and English .adml files together)
      const [o, n] = await summaryParts('groupPolicy', p.split('\\').pop().replace(/\.adm[xl]$/, ''));
      body = detailTable(['Change', 'Policy', 'What changed'], objectDiff(o && o.policies, n && n.policies).map((x) => [changeCell(x),
        `${esc(rec(x).displayName || x.key)}<div class="muted">${esc(x.key)}</div>`, esc(changedFields(x, GP_FIELDS).join(', '))]));
    } else if (p.startsWith('windows\\system32\\windowspowershell\\v1.0\\modules\\')) {
      const [o, n] = await summaryParts('powershell', p.split('\\')[5]);
      const rows = objectDiff(o && o.commands, n && n.commands).map((x) => [changeCell(x), esc(x.key), esc(x.new || x.old)]);
      if (o && n && o.version !== n.version) rows.push([changeCell({ change: 'changed' }), '(module version)', esc(`${o.version || '?'} → ${n.version || '?'}`)]);
      body = `<p class="muted">The commands of its module (${esc((n || o || {}).name || p.split('\\')[5])}):</p>` + detailTable(['Change', 'Command', 'Kind'], rows);
    } else if (/^windows\\immersivecontrolpanel\\settings\\allsystemsettings_/.test(p)) {
      // (The search index's three files hold the same entries, read together, by page: an entry is compared wherever its page is, the
      // page being one of its fields, so that one moved to another page is changed rather than removed and added)
      const ho = ia.settingsSearch || {}, hn = ib.settingsSearch || {};
      const names = [...new Set([...Object.keys(ho), ...Object.keys(hn)])].filter((k) => !ho[k] || !hn[k] || !sameHash(ho[k], hn[k]));
      const entries = async (map) => {
        const out = {};
        for (const [k, part] of await Promise.all(names.filter((k) => map[k]).map(async (k) => [k, await loadPart(map[k])]))) {
          for (const [id, entry] of Object.entries(part.entries || {})) out[id] = { page: part.title ? `${part.title} (${k})` : k, ...entry };
        }
        return out;
      };
      const [o, n] = await Promise.all([entries(ho), entries(hn)]);
      body = '<p class="muted">The entries of Settings\' search index (its three files, read together), with each one\'s page, its path in ' +
        'Settings and the <code>ms-settings:</code> pages it\'s on:</p>' + detailTable(['Change', 'Entry', 'Page', 'Feature', 'What changed'], objectDiff(o, n).map((x) => {
        const v = rec(x), path = (v.paths || v.idPaths || [])[0];
        return [changeCell(x), `${textCell(v.description || null)}<div class="muted">${breakable(x.key)}</div>`,
          `${esc(v.page)}${path ? `<div class="muted">${breakable(path)}</div>` : ''}${(v.pages || []).length ? `<div class="muted">${esc(v.pages.map((pg) => 'ms-settings:' + pg).join(' '))}</div>` : ''}`,
          esc([v.include && `with ${v.include}`, v.exclude && `without ${v.exclude}`].filter(Boolean).join(', ')), esc(changedFields(x, SEARCH_FIELDS).join(', '))];
      }));
    } else if ((e.info || {}).releaseType || ((r.old || {}).info || {}).releaseType) {
      body = detailTable(['', 'Old', 'New'], [['Release type', textCell(((r.old || {}).info || {}).releaseType || null), textCell(((r.new || {}).info || {}).releaseType || null)]]);
    }
    return `<div class="res-detail">${head}${body}<p class="muted">${esc(r.path)}</p></div>`;
  };
  // (Not a task file whose task is the same as compared: Windows wrote it again)
  const sameTask = (r) => r.change === 'changed' && partOf(r.old, 'task') && (!partChanged(r, 'task') || sameTasks.has(r.path));
  await sub('files', 'Files', Promise.all([fileRows, taskRows.catch(() => null)]).then(([rows]) => rows.filter((r) => sortOf(r) === 'other' && !sameTask(r))), [changeColumn,
    { title: 'Kind', value: (r) => r.group, cls: 'mods' },
    { title: 'Path', value: (r) => r.path, html: (r) => `<span class="res-path">${esc(r.path)}</span>`, cls: 'sgm' },
    { title: 'Size', value: (r) => sizeOf(r.new) ?? sizeOf(r.old), html: (r) => (r.change === 'changed' ? `${esc(sizeText(r.old))} → ${esc(sizeText(r.new))}` : esc(sizeText(r.new || r.old))), cls: 'mods' },
    { title: 'Read from it', value: readFrom, cls: 'mods' }], fileDetail);

  // A changed file that nothing read from differs in (other than a whole file, listed above): an executable whose code changed, which
  // Code-only changes lists with its version and size; or another kind of file made again with the same content (a .winmd or .pri file)
  const kindOf = (c) => (c.new || c.old || {}).kind;
  const nothingRead = (c) => c.change === 'changed' && !WHOLE.includes(kindOf(c)) &&
    ![...new Set([...Object.keys((c.old || {}).d || {}), ...Object.keys((c.new || {}).d || {})])].some((part) => partChanged(c, part));
  const versionOf = (entry) => (entry && entry.info && entry.info.version) || null;
  const oldNew = (o, n, text) => (o === n ? text(n) : `${text(o)} → ${text(n)}`);
  await sub('codeonly', 'Code-only changes', Promise.resolve(changes.filter((c) => nothingRead(c) && kindOf(c) === 'pe' && matchesQ(c.path)).map((c) => ({ ...c }))), [changeColumn,
    { title: 'File', value: (r) => fileName(r.path), html: fileCell, cls: 'name' },
    { title: 'Version', value: (r) => versionOf(r.new), html: (r) => esc(oldNew(versionOf(r.old), versionOf(r.new), (v) => v || '?')), cls: 'mods' },
    { title: 'Size', value: (r) => sizeOf(r.new), html: (r) => esc(`${oldNew(sizeOf(r.old), sizeOf(r.new), (s) => (s === null ? '?' : fmt(s)))} bytes`), cls: 'mods' },
    { title: 'Path', value: (r) => r.path, html: (r) => `<span class="res-path">${esc(r.path)}</span>`, cls: 'sgm' }], undefined,
  () => '• Files that changed, with the same icons, text, APIs and other resources\n• Their code isn\'t compared');

  // The Changed figure, once the tasks are compared: the changed files, without the task files Windows wrote again (whose task is the
  // same as compared) and the files made again with the same content (nothingRead, other than executables), which nothing lists
  taskRows.catch(() => null).then(() => {
    const figure = box.querySelector('.figures .changed');
    if (!isCurrent() || !figure) return;
    figure.innerHTML = `<b>Changed</b> ${fmt(changes.filter((c) => c.change === 'changed' && !sameTask(c) && !(nothingRead(c) && kindOf(c) !== 'pe')).length)}`;
  });

  // Registry keys
  for (const [label, title] of Object.entries(REGISTRY_TITLES)) {
    const ho = (ia.registry || {})[label], hn = (ib.registry || {})[label];
    if (!ho || !hn) continue;
    const rows = ho === hn ? Promise.resolve([]) : Promise.all([loadRegistry(ho), loadRegistry(hn)]).then(([o, n]) =>
      objectDiff(registryForCompare(label, flattenRegistry(o)), registryForCompare(label, flattenRegistry(n)), registryEqual).map((r) => ({ ...r, path: r.key, oldText: r.old && registryText(r.old), newText: r.new && registryText(r.new) }))
        .filter((r) => matchesQ(r.key, r.oldText, r.newText)));
    await sub('registry:' + label, title, rows, [changeColumn,
      { title: 'Key', value: (r) => r.key, html: (r) => `<span class="res-path">${esc(r.key)}</span>${label === 'etwProviders' && (r.new || r.old || {})[''] ? `<div class="muted">${esc((r.new || r.old)[''])}</div>` : ''}`, cls: 'sgm' },
      { title: 'Old values', value: (r) => r.oldText, html: (r) => textCell(r.oldText), cls: 'sgm' },
      { title: 'New values', value: (r) => r.newText, html: (r) => textCell(r.newText), cls: 'sgm' }]);
  }

  // Every file of the two builds (also those the scan doesn't read): which were added and removed
  if (!isCurrent()) return;
  const allNote = ['Not counted:', '• Apps that update themselves (what they have depends on when the build was scanned):',
    '◦ Edge, Copilot, OneDrive, Gaming Services', '◦ Store apps in Program Files\\WindowsApps', '◦ Windows Security and Defender platform',
    '• What Windows makes as it runs:', '◦ Caches, such as .NET\'s native images (Windows\\assembly), Windows\\rescache, precompiled INFs', '◦ Logs and traces',
    '◦ Registry hives and databases, such as Windows\\appcompat\'s', '◦ Records of installed updates: package catalogs (also in CatRoot), servicing sessions, manifests of packages named for an update',
    '• Copies of system apps\' files in Windows\\SystemApps\\Shared, where the build has the same file at another path',
    'Matched without the version, hash or number in their names:', '• Servicing packages\' manifests', '• Driver store folders', '• The servicing stack\'s folder',
    '• System apps\' folders in Windows\\SystemApps\\SxS'].join('\n');
  const [allSlot, allTag] = place();
  const allSec = section(allSlot, 'compare:res:all', 'h3', '', `All files added and removed <span class="count">(loading)</span>${noteIcon(allNote)}`, true);
  try {
    const [la, lb] = await Promise.all([loadFileList(a.key), loadFileList(b.key)]);
    if (!isCurrent()) return;
    const rows = [];
    const copyA = sharedCopies([...la].map(([k, f]) => [k, f.hash])), copyB = sharedCopies([...lb].map(([k, f]) => [k, f.hash]));
    for (const [k, f] of lb) if (!la.has(k) && !notCompared(k) && !copyB(k, f.hash)) rows.push({ change: 'added', path: f.path, size: f.size });
    for (const [k, f] of la) if (!lb.has(k) && !notCompared(k) && !copyA(k, f.hash)) rows.push({ change: 'removed', path: f.path, size: f.size });
    let changed = 0;
    for (const [k, f] of lb) if (la.has(k) && !sameHash(la.get(k).hash, f.hash) && !notCompared(k) && !packageManifest(k) && !copyB(k, f.hash)) changed++;
    const shown = rows.filter((r) => matchesQ(r.path));
    if (!shown.length) {
      showTag(allSlot, allTag, 'All files added and removed', `${fmt(changed)} changed, none added or removed\n${allNote}`);
    } else {
      allTag.remove();
      shown.forEach((r, i) => { r.id = i; });
      allSec.querySelector('.count').innerHTML = `<span class="added">${fmt(shown.filter((r) => r.change === 'added').length)} added</span>, ` +
        `<span class="removed">${fmt(shown.filter((r) => r.change === 'removed').length)} removed</span> (and ${fmt(changed)} changed)`;
      renderTable(allSec, shown, [changeColumn,
        { title: 'Path', value: (r) => r.path, html: (r) => `<span class="res-path">${esc(r.path)}</span>`, cls: 'sgm' },
        { title: 'Size', value: (r) => (r.size === '' ? null : Number(r.size)), html: (r) => (r.size === '' ? '' : fmt(r.size)), cls: 'mods' }]);
    }
  } catch (e) {
    allTag.remove();
    allSec.querySelector('.count').textContent = '(could not load: ' + e.message + ')';
  }
  await Promise.all(pending);
}
