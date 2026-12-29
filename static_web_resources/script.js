'use strict';

const $ = (id) => document.getElementById(id);
const show = (id, vis = true) => $(id).classList.toggle('hidden', !vis);
const setText = (id, val) => { $(id).textContent = val ?? 'N/A'; };
const setLoading = (on) => { $('loading-bar').style.width = on ? '100%' : '0'; };
const toB64 = (s) => btoa(Array.from(new TextEncoder().encode(s), b => String.fromCharCode(b)).join(''));
const fmtDn = (dn) => dn ? [['CN', dn.CommonName], ['O', dn.Organization], ['OU', dn.OrganizationalUnit], ['L', dn.City], ['ST', dn.State], ['C', dn.Country]]
	.filter(([, v]) => v).map(([k, v]) => `${k}=${v}`).join(', ') : null;

function toast(msg, type = '') {
	const el = document.createElement('div');
	el.className = `toast ${type}`;
	el.textContent = msg;
	$('toasts').appendChild(el);
	setTimeout(() => el.remove(), 4500);
}

function bindAction(id, event, fn) {
	$(id).addEventListener(event, async (e) => {
		if (event === 'submit')
			e.preventDefault();
		const btn = e.submitter || e.target.closest('button');
		if (!btn || btn.disabled)
			return;
		btn.disabled = true;
		try {
			await fn(e, btn);
		} catch (err) {
			if (!(err instanceof PollStopped))
				toast(err.message, 'danger');
		} finally {
			btn.disabled = false;
		}
	});
}

// --- Declarative Field Definitions ---
const SYS_FIELDS = [
	['sys-name', 'Board', d => d.Name],
	['sys-mfg', 'Manufacturer', d => d.Manufacturer],
	['sys-model', 'Model', d => d.Model],
	['sys-serial', 'Serial', d => d.SerialNumber],
	['sys-cpu-mod', 'CPU', d => d.ProcessorSummary?.Model],
	['sys-cpu-cnt', 'CPU Count', d => d.ProcessorSummary?.Count],
	['sys-mem', 'Memory', d => d.MemorySummary?.TotalSystemMemoryGiB ? `${d.MemorySummary.TotalSystemMemoryGiB} GiB` : null],
];
const BMC_FIELDS = [
	['bmc-name', 'Name', d => d.Name],
	['bmc-fw', 'WallaBMC Version', d => d.FirmwareVersion],
	['bmc-zephyr', 'Zephyr Version', d => d.Oem?.WallaBMC?.ZephyrVersion],
];
const NET_FIELDS = [
	['net-type', 'Active Address Type', d => d?.AddressOrigin],
	['net-ip', 'Active IP Address', d => d?.Address],
	['net-mask', 'Active Subnet Mask', d => d?.SubnetMask],
	['net-gw', 'Active Gateway', d => d?.Gateway],
];
const CERT_FIELDS = [
	['cert-sub', 'Subject', c => fmtDn(c.Subject)],
	['cert-iss', 'Issuer', c => fmtDn(c.Issuer)],
	['cert-type', 'Type', c => fmtDn(c.Subject) === fmtDn(c.Issuer) ? 'Self-signed' : 'CA-signed'],
	['cert-exp', 'Valid Until', c => {
		if (!c.ValidNotAfter)
			return null;
		if (c.ValidNotAfter.startsWith('9999'))
			return 'No expiry';
		const t = Date.parse(c.ValidNotAfter);
		return Number.isNaN(t) ? null : new Date(t).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
	}],
];
const CSR_SCHEMA = [
	['CommonName', 'Common Name', 'bmc.example.com', ''],
	['AlternativeNames', 'Alternative Names', 'Current names', 'DNS names (no wildcards) or IPv4 addresses, comma-separated'],
	['Organization', 'Organization', '', ''],
	['OrganizationalUnit', 'Organizational Unit', '', ''],
	['City', 'City', '', ''],
	['State', 'State', '', ''],
	['Country', 'Country', '2-letter code', '', 2],
];
// Network form: [input id, current value from the Redfish data, record a changed value in the patch set]
const staticAddr = (d) => d.eth?.IPv4StaticAddresses?.[0] || {};
const NET_CFG = [
	['cfg-hostname', d => d.eth?.HostName || '', (p, v) => {
		if (v)
			p.eth.HostName = v;
	}],
	['cfg-dhcp', d => String(Boolean(d.eth?.DHCPv4?.DHCPEnabled)), (p, v) => { p.eth.DHCPv4 = { DHCPEnabled: v === 'true' }; }],
	['cfg-static-ip', d => staticAddr(d).Address || '', (p) => { p.static = true; }],
	['cfg-static-netmask', d => staticAddr(d).SubnetMask || '', (p) => { p.static = true; }],
	['cfg-static-gateway', d => staticAddr(d).Gateway || '', (p) => { p.static = true; }],
	['cfg-ntp', d => String(Boolean(d.netProto?.NTP?.ProtocolEnabled)), (p, v) => { p.ntp.ProtocolEnabled = v === 'true'; }],
	['cfg-ntp-server', d => d.netProto?.NTP?.NTPServers?.[0] || '', (p, v) => { p.ntp.NTPServers = [v]; }], // the BMC takes NTPServers[0]; "" clears it
];
const SECTIONS = ['general', 'network', 'https', 'firmware', 'system', 'sensors', 'password', 'terminal'];

function buildReadGrid(containerId, defs) {
	$(containerId).innerHTML = defs.map(([id, label]) =>
		`<div class="field"><span class="label">${label}</span><span class="val" id="${id}">Loading...</span></div>`
	).join('');
}
buildReadGrid('sys-grid', SYS_FIELDS);
buildReadGrid('bmc-info-grid', BMC_FIELDS);
buildReadGrid('net-info-grid', NET_FIELDS);
buildReadGrid('cert-info-grid', CERT_FIELDS);

$('csr-inputs').innerHTML = CSR_SCHEMA.map(([key, label, ph, title, max]) => `
	<div class="field">
		<label for="csr-${key}">${label}</label>
		<input type="text" id="csr-${key}" placeholder="${ph}" ${title ? `title="${title}"` : ''} ${max ? `maxlength="${max}"` : ''}>
	</div>`).join('');

const updateReadGrid = (defs, data) => defs.forEach(([id, , fn]) => setText(id, fn(data)));

function setPowerBadge(stateStr) {
	const pwr = stateStr || 'Unknown';
	setText('power-badge', pwr);
	$('power-badge').className = `badge ${pwr.replace(/\s+/g, '')}`;
}

// --- Application State ---
const state = {
	auth: null, wsAuth: null, activeSec: 'general',
	paths: {}, data: {}, netForm: [],
	samples: [], terms: {},
	polling: false,
	timers: { sys: null, sensor: null },
	polls: { sys: null, sensor: null },
	fwUploading: false,
};

const SENSORS_INTERVAL = 10000;
const SENSORS_WINDOW = 5 * 60 * 1000;
class PollStopped extends Error {}

// --- Serialized Redfish Queue (prevents HTTP/2 concurrent HPACK issue on Zephyr) ---
let queue = Promise.resolve();
function enqueue(fn) {
	const task = queue.then(fn);
	queue = task.catch(() => {});
	return task;
}

function isLoggedIn() {
	return Boolean(state.auth && !$('dashboard-section').classList.contains('hidden'));
}

function isPollingActive() {
	return state.polling && isLoggedIn() && !document.hidden;
}

// The body of api(), without the queue
async function request(path, method = 'GET', body = null, signal = null) {
	setLoading(true);
	try {
		const headers = { 'authorization': state.auth, 'x-auth-code': 'webui', 'accept': 'application/json' };
		const opts = { method, headers, signal };
		if (body) {
			headers['content-type'] = 'application/json';
			opts.body = JSON.stringify(body);
		}
		const res = await fetch(path, opts);
		if (!res.ok) {
			if (res.status === 401) {
				if (isLoggedIn())
					logout('Session expired. Please log in again.');
				throw new Error('Authentication Failed');
			}
			const err = await res.json().catch(() => ({}));
			throw new Error(err.error?.message || `Redfish Error: ${res.status}`);
		}
		if (res.status === 204)
			return null;
		// An empty body is fine, a malformed one is an error
		const text = await res.text();
		return text ? JSON.parse(text) : null;
	} finally {
		setLoading(false);
	}
}

function api(path, method = 'GET', body = null, isPoll = false) {
	return enqueue(async () => {
		if (isPoll && !isPollingActive())
			throw new PollStopped();
		return request(path, method, body);
	});
}

// A file is uploaded in pieces, each a POST with a Content-Range
// header saying where it goes. This tries to avoid TLS records
// exceeding the server's CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN and
// failing. Headers are included here, so it has to be < 4096.
const UPLOAD_CHUNK_MAX = 3584;

async function uploadPiece(path, piece, range) {
	setLoading(true);
	try {
		const headers = {
			'authorization': state.auth, 'x-auth-code': 'webui',
			'content-type': 'application/octet-stream', 'content-range': range,
		};
		let res;
		try {
			res = await fetch(path, { method: 'POST', headers, body: piece });
		} catch (err) {
			throw new Error('Network error during upload');
		}
		if (res.status === 401) {
			if (isLoggedIn())
				logout('Session expired. Please log in again.');
			throw new Error('Authentication Failed');
		}
		if (!res.ok)
			throw new Error(`Upload failed (status ${res.status})`);
	} finally {
		setLoading(false);
	}
}

async function uploadBinary(path, file, onProgress) {
	if (!file.size)
		throw new Error('The file is empty');
	for (let start = 0; start < file.size; start += UPLOAD_CHUNK_MAX) {
		const end = Math.min(start + UPLOAD_CHUNK_MAX, file.size);
		const range = `bytes ${start}-${end - 1}/${file.size}`;
		await enqueue(() => uploadPiece(path, file.slice(start, end), range));
		onProgress(Math.round((end / file.size) * 100));
	}
}

// --- Theme & Terminal ---
const TERM_THEMES = {
	dark: {
		background: '#000000', foreground: '#f8f8f2', cursor: '#f8f8f2',
		black: '#000000', brightBlack: '#555555', red: '#ff5555', brightRed: '#ff6e6e',
		green: '#50fa7b', brightGreen: '#69ff94', yellow: '#f1fa8c', brightYellow: '#ffffa5',
		blue: '#bd93f9', brightBlue: '#d6acff', magenta: '#ff79c6', brightMagenta: '#ff92df',
		cyan: '#8be9fd', brightCyan: '#a4ffff', white: '#bfbfbf', brightWhite: '#ffffff',
	},
	light: {
		background: '#fafafa', foreground: '#383a42', cursor: '#383a42',
		black: '#383a42', brightBlack: '#4f525e', red: '#e45649', brightRed: '#e45649',
		green: '#50a14f', brightGreen: '#50a14f', yellow: '#c18401', brightYellow: '#c18401',
		blue: '#0184bc', brightBlue: '#0184bc', magenta: '#a626a4', brightMagenta: '#a626a4',
		cyan: '#0997b3', brightCyan: '#0997b3', white: '#fafafa', brightWhite: '#ffffff',
	}
};

function setDarkMode(on) {
	document.body.classList.toggle('dark', on);
	localStorage.setItem('dark-mode', on ? '1' : '0');
	$('cfg-dark').checked = on;
	for (const t of Object.values(state.terms))
		t.term.options.theme = on ? TERM_THEMES.dark : TERM_THEMES.light;
}
setDarkMode(localStorage.getItem('dark-mode') === '1');
$('cfg-dark').onchange = (e) => setDarkMode(e.target.checked);

(function initTermFonts() {
	const candidates = [
		'Andale Mono', 'Anonymous Pro', 'Cascadia Code', 'Consolas', 'Courier New',
		'DejaVu Sans Mono', 'Droid Sans Mono', 'Fira Code', 'Hack', 'IBM Plex Mono',
		'Inconsolata', 'Input Mono', 'JetBrains Mono', 'Lucida Console', 'Menlo',
		'Monaco', 'Noto Mono', 'Oxygen Mono', 'Roboto Mono', 'SF Mono', 'Source Code Pro',
		'Ubuntu Mono',
	];
	const ctx = document.createElement('canvas').getContext('2d');
	const widths = new Set(['serif', 'sans-serif', 'monospace'].map(f => {
		ctx.font = `16px ${f}`;
		return ctx.measureText('mmmmmmmmmmlli').width;
	}));
	const avail = candidates.filter(f => {
		ctx.font = `16px "${f}"`;
		return !widths.has(ctx.measureText('mmmmmmmmmmlli').width);
	});

	$('term-font').innerHTML = '<option value="monospace">System monospace</option>' +
		avail.map(f => `<option value="${f}">${f}</option>`).join('');
	$('term-font').value = localStorage.getItem('term-font-family') || 'monospace';
	$('term-size').value = Math.min(32, Math.max(8, parseInt(localStorage.getItem('term-font-size'), 10) || 14));

	const updateFont = () => {
		const family = $('term-font').value;
		const size = Math.min(32, Math.max(8, parseInt($('term-size').value, 10) || 14));
		$('term-size').value = size;
		localStorage.setItem('term-font-family', family);
		localStorage.setItem('term-font-size', String(size));
		for (const t of Object.values(state.terms)) {
			t.term.options.fontFamily = family;
			t.term.options.fontSize = size;
			t.fit.fit();
		}
	};
	$('term-font').onchange = updateFont;
	$('term-size').onchange = updateFont;
})();

class WSConsole {
	constructor(endpoint, container, title, prompt = '') {
		this.container = container;
		container.innerHTML = '';

		this.term = new Terminal({
			convertEol: true, cursorBlink: true,
			theme: document.body.classList.contains('dark') ? TERM_THEMES.dark : TERM_THEMES.light,
			fontFamily: $('term-font').value,
			fontSize: Number($('term-size').value),
		});
		this.fit = new FitAddon.FitAddon();
		this.term.loadAddon(this.fit);
		this.term.open(container);
		this.fit.fit();

		this.ro = new ResizeObserver(() => this.fit.fit());
		this.ro.observe($('term-win'));

		this.term.write(`Connecting to ${title}...`);
		const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
		this.ws = new WebSocket(`${proto}//${location.host}${endpoint}`);
		let opened = false;

		this.ws.onopen = () => {
			opened = true;
			this.ws.send(state.wsAuth);
			this.term.write('\x1b[1;32mConnected!\x1b[0m\n' + prompt);
			this.term.loadAddon(new AttachAddon.AttachAddon(this.ws));
		};
		this.ws.onclose = (e) => {
			this.term.write(opened
				? `\r\n\x1b[1;31mConnection closed! (code ${e.code})\x1b[0m\n`
				: `\x1b[1;31mFailed! (code ${e.code})\x1b[0m\n`);
			if (!opened && location.protocol === 'https:' && (e.code === 1006 || e.code === 1015))
				this.term.write('\x1b[33mPossible websocket TLS/SSL error.\x1b[0m\n');
			if (e.code === 1005)
				this.term.write('\x1b[33mPossible authentication error.\x1b[0m\n');
		};
		this.term.focus();
	}
	// A line in yellow, for something the BMC knows about the console
	note(text) {
		this.term.write(`\r\n\x1b[33m${text}\x1b[0m\n`);
	}
	destroy() {
		this.ro.disconnect();
		this.ws.onclose = null;
		this.ws.close();
		this.term.dispose();
		this.container.innerHTML = '';
	}
}

// The host consoles are added at login, from the Manager's SerialInterfaces
const CONSOLES = {
	'bmc-console': { path: '/console/bmc', title: 'BMC Console', prompt: '\x1b[1;32mWelcome to WallaBMC 🦘\x1b[0m\n\x1b[1;32mbmc:~$\x1b[0m ' },
};

function closeTerm(sec) {
	if (state.terms[sec]) {
		state.terms[sec].destroy();
		delete state.terms[sec];
	}
}

function openTerm(sec) {
	closeTerm(sec);
	const { path, title, prompt } = CONSOLES[sec];
	const container = $(`term-${sec}`);
	if (typeof Terminal === 'undefined' || typeof FitAddon === 'undefined' || typeof AttachAddon === 'undefined') {
		container.innerHTML = '<p class="err">Terminal library unavailable (offline).</p>';
		return;
	}
	const t = new WSConsole(path, container, title, prompt);
	state.terms[sec] = t;
	t.keep = $('term-keep').checked;
	refreshConsole(sec, t).catch(() => {});
}

// The console's SerialInterface again when its terminal opens, while the
// terminal is this one: the rate may have been set from the shell or
// wallabmctl since the page loaded, and the selector shows the BMC's; and
// a host console behind a board mux that is routed elsewhere shows nothing,
// which is said, from its mux
async function refreshConsole(sec, t) {
	const c = CONSOLES[sec];
	if (!c.res)
		return;
	const s = await api(c.res);
	const baud = Number(s?.BitRate), w = s?.Oem?.WallaBMC;
	if (state.terms[sec] !== t)
		return;
	if (baud && baud !== c.baud) {
		c.baud = baud;
		if (state.activeSec === sec)
			showBaud(sec);
	}
	if (w?.Connected !== false || !w.Mux?.['@odata.id'])
		return;
	const m = await api(w.Mux['@odata.id']);
	// Nothing to say when it was routed back between the two reads
	if (state.terms[sec] !== t || m.ActiveRoute === w.MuxRoute)
		return;
	t.note((m.ActiveRoute ? `The BMC has this UART routed to "${m.ActiveRoute}", not to itself: `
			      : `The BMC has this UART's mux on no route: `) +
	       `nothing arrives until mux ${m.Id} is on "${w.MuxRoute}".`);
}

function removeConsoles() {
	for (const [sec, c] of Object.entries(CONSOLES)) {
		if (!c.host)
			continue;
		closeTerm(sec);
		$(`term-${sec}`).remove();
		document.querySelector(`.nav-item[data-sec="${sec}"]`).remove();
		delete CONSOLES[sec];
	}
}

// A nav item and a terminal per host console: the Manager's SerialInterfaces
// that started and have a websocket, Oem.WallaBMC.WebSocketUri
async function loadConsoles() {
	removeConsoles();
	const list = await api(`${state.paths.mgr}/SerialInterfaces`).catch(() => null);
	for (const [i, m] of (list?.Members || []).entries()) {
		const s = await api(m['@odata.id']).catch(() => null);
		const uri = s?.Oem?.WallaBMC?.WebSocketUri;
		if (s?.InterfaceEnabled !== true || typeof uri !== 'string')
			continue;
		const path = uri + '?history=1';
		const sec = `console-${i}`;
		CONSOLES[sec] = { path, title: `${s.Name} Serial Console`, prompt: '', host: true,
				  res: m['@odata.id'], baud: Number(s.BitRate) || undefined };
		const btn = document.createElement('button');
		btn.type = 'button';
		btn.className = 'nav-item';
		btn.dataset.sec = sec;
		btn.textContent = `${s.Name} Console`;
		$('nav-bmc-console').before(btn);
		const body = document.createElement('div');
		body.id = `term-${sec}`;
		body.className = 'term-body hidden';
		$('term-bmc-console').before(body);
	}
}

// The baud rate selector: a host console's UART rate, which the BMC keeps
// across reboots; hidden on the BMC console. The usual rates, and the
// current one when it is not among them.
const BAUDS = [9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1500000, 3000000];
function showBaud(sec) {
	const c = CONSOLES[sec], sel = $('term-baud');
	show('term-baud', Boolean(c.res));
	if (!c.res)
		return;
	const rates = c.baud && !BAUDS.includes(c.baud) ? [...BAUDS, c.baud].sort((a, b) => a - b) : BAUDS;
	sel.innerHTML = rates.map(r => `<option value="${r}">${r} baud</option>`).join('');
	sel.value = c.baud || 115200;
}
$('term-baud').onchange = async (e) => {
	const sec = state.activeSec, c = CONSOLES[sec];
	const rate = Number(e.target.value);
	try {
		await api(c.res, 'PATCH', { BitRate: String(rate) });
		c.baud = rate;
		toast(`${c.title}: ${rate} baud`, 'ok');
	} catch (err) {
		toast(err.message, 'danger');
	}
	// The BMC's rate again either way: a refresh on opening the terminal, or
	// a visit to another console and back, may have redrawn it meanwhile
	if (state.activeSec === sec && CONSOLES[sec])  // still shown, and not logged out meanwhile
		showBaud(sec);
};

$('term-reconnect').onclick = () => openTerm(state.activeSec);
$('term-keep').onchange = (e) => {
	if (state.terms[state.activeSec])
		state.terms[state.activeSec].keep = e.target.checked;
};

// --- Navigation ---
function toggleMenu(open) {
	$('sidebar').classList.toggle('open', open);
	$('overlay').classList.toggle('open', open);
}
$('menu-btn').onclick = () => toggleMenu(!$('sidebar').classList.contains('open'));
$('overlay').onclick = () => toggleMenu(false);

function showSection(sec) {
	toggleMenu(false);
	if (sec === state.activeSec)
		return;
	const prev = state.activeSec;
	state.activeSec = sec;
	// Leaving a console closes it unless it was asked to stay connected
	if (state.terms[prev] && !state.terms[prev].keep)
		closeTerm(prev);
	document.querySelectorAll('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.sec === sec));
	const isTerm = sec in CONSOLES;
	SECTIONS.forEach(s => show(`sec-${s}`, s === sec || (s === 'terminal' && isTerm)));
	refreshSection(sec).catch(err => toast(err.message, 'danger'));
	if (!isTerm)
		return;
	Object.keys(CONSOLES).forEach(c => show(`term-${c}`, c === sec));
	$('term-title').textContent = CONSOLES[sec].title;
	$('term-keep').checked = Boolean(state.terms[sec]?.keep);
	showBaud(sec);
	const t = state.terms[sec];
	if (t) {
		// Kept connected: the rate may have changed since it was last shown
		refreshConsole(sec, t).catch(() => {});
		t.fit.fit();
		t.term.focus();
	} else {
		openTerm(sec);
	}
}

// NetworkProtocol and the certificate are not polled, so they are re-read
// when their section is opened in case they were changed from the BMC shell
async function refreshSection(sec) {
	if (sec === 'network') {
		// Only refill a form that has not been edited, before or during the request
		const untouched = () => NET_CFG.every(([id], i) => $(id).value === state.netForm[i]);
		if (!untouched())
			return;
		const netProto = await api(state.paths.netProto);
		if (!untouched())
			return;
		state.data.netProto = netProto;
		refreshConfig();
	} else if (sec === 'https') {
		await refreshCert();
	} else if (sec === 'system') {
		await refreshMuxes();
	}
}
$('sidebar').onclick = (e) => {
	if (e.target.dataset.sec)
		showSection(e.target.dataset.sec);
};

// --- Authentication & Discovery ---
async function authenticate() {
	const pass = $('password').value;
	state.auth = 'Basic ' + toB64(`admin:${pass}`);
	state.wsAuth = `Auth:admin_${pass}`;

	const root = await api('/redfish/v1');
	if (!root.AccountService)
		throw new Error('No redfish AccountService found.');
	state.paths.accountSvc = root.AccountService['@odata.id'];
	state.paths.certSvc = root.CertificateService?.['@odata.id'] || null;

	const accSvc = await api(state.paths.accountSvc);
	if (!accSvc.Accounts)
		throw new Error('No redfish Accounts found.');
}

$('login-form').addEventListener('submit', async (e) => {
	e.preventDefault();
	const pass = $('password').value;
	if (!pass)
		return;
	const btn = e.submitter;
	btn.disabled = true;
	show('login-error', false);

	try {
		await authenticate();
		const p = state.paths;

		const sysRoot = await api('/redfish/v1/Systems');
		if (!sysRoot.Members?.length)
			throw new Error('No ComputerSystem found.');
		p.sys = sysRoot.Members[0]['@odata.id'];

		const chasRoot = await api('/redfish/v1/Chassis');
		if (!chasRoot.Members?.length)
			throw new Error('No Chassis found.');
		p.chassis = chasRoot.Members[0]['@odata.id'];

		p.sensorTemp = null;
		const sensors = await api(`${p.chassis}/Sensors`);
		for (const m of sensors.Members || []) {
			const s = await api(m['@odata.id']);
			if (s.PhysicalContext === 'Manager' && s.ReadingType === 'Temperature') {
				p.sensorTemp = m['@odata.id'];
				break;
			}
		}

		const mgrRoot = await api('/redfish/v1/Managers');
		if (!mgrRoot.Members?.length)
			throw new Error('No Manager found.');
		p.mgr = mgrRoot.Members[0]['@odata.id'];
		p.netProto = `${p.mgr}/NetworkProtocol`;

		const ethRoot = await api(`${p.mgr}/EthernetInterfaces`);
		p.eth = ethRoot.Members?.[0]?.['@odata.id'] || null;

		p.account = null;
		const accRoot = await api(`${p.accountSvc}/Accounts`);
		for (const m of accRoot.Members || []) {
			if ((await api(m['@odata.id'])).UserName === 'admin') {
				p.account = m['@odata.id'];
				break;
			}
		}
		if (!p.account)
			throw new Error('No user account found.');

		const upd = await api('/redfish/v1/UpdateService').catch(() => null);
		p.fwPush = typeof upd?.HttpPushUri === 'string' ? upd.HttpPushUri : null;
		show('nav-firmware', Boolean(p.fwPush));

		show('nav-sensors', Boolean(p.sensorTemp));

		state.data.netProto = await api(p.netProto);
		await loadConsoles();

		show('login-section', false);
		show('dashboard-section', true);
		state.polling = true;

		const err = await refreshSystem();
		if (err)
			throw err;
		$('cfg-power-policy').value = state.data.sys.PowerRestorePolicy;
		refreshConfig();
		await refreshCert();
		if (p.sensorTemp)
			await refreshSensors();
	} catch (err) {
		if (isLoggedIn()) {
			logout(err.message);
		} else {
			setText('login-error', err.message);
			show('login-error', true);
			state.auth = state.wsAuth = null;
		}
	} finally {
		btn.disabled = false;
	}
});

function logout(errMsg = '') {
	stopPolling();
	Object.keys(CONSOLES).forEach(closeTerm);
	removeConsoles();
	$('term-keep').checked = false;
	state.samples = [];
	state.auth = state.wsAuth = null;
	state.paths = {};
	state.data = {};
	resetFwUI(true);
	['nav-sensors', 'nav-https', 'nav-firmware', 'cert-csr', 'copy-csr-btn'].forEach(id => show(id, false));
	$('cert-csr').value = $('cert-install').value = '';
	$('cfg-password').value = $('cfg-password-confirm').value = $('password').value = '';
	showSection('general');
	show('dashboard-section', false);
	show('login-section', true);
	if (typeof errMsg === 'string' && errMsg) {
		setText('login-error', errMsg);
		show('login-error', true);
	} else {
		show('login-error', false);
	}
	$('password').focus();
}
$('logout-btn').onclick = () => logout();

// --- Polling & Data Refresh ---
function stopPolling() {
	clearTimeout(state.timers.sys);
	clearTimeout(state.timers.sensor);
	state.timers.sys = state.timers.sensor = null;
	state.polling = false; // a poll in flight stops at its next request
}

function startPolling() {
	state.polling = true;
	schedule('sys', refreshSystem, 0);
	if (state.paths.sensorTemp)
		schedule('sensor', refreshSensors, 0);
}

// Reschedules only while polling is on: a poll finishing after stopPolling() must not restart it
function schedule(key, fn, ms) {
	clearTimeout(state.timers[key]);
	state.timers[key] = isPollingActive() ? setTimeout(() => {
		state.polls[key] ??= fn(true).finally(() => { state.polls[key] = null; });
	}, ms) : null;
}

document.addEventListener('visibilitychange', () => {
	if (document.hidden)
		stopPolling();
	else if (isLoggedIn())
		startPolling();
});

async function refreshSystem(isPoll = false) {
	clearTimeout(state.timers.sys);
	try {
		const { sys, mgr, eth } = state.paths;
		state.data.sys = await api(sys, 'GET', null, isPoll);
		state.data.bmc = await api(mgr, 'GET', null, isPoll);
		if (eth)
			state.data.eth = await api(eth, 'GET', null, isPoll);
	} catch (err) {
		// Retry shortly. The error is returned rather than thrown so the
		// handlers that refresh after a PATCH report the PATCH's outcome.
		if (!(err instanceof PollStopped) && isLoggedIn())
			schedule('sys', refreshSystem, 3000);
		return err;
	}

	const { sys, bmc, eth } = state.data;
	setText('sys-uuid', sys.UUID);
	updateReadGrid(SYS_FIELDS, sys);
	setPowerBadge(sys.PowerState);
	// Offer only the reset types this BMC lists, eg. the graceful ones need host control
	const resetTypes = sys.Actions?.['#ComputerSystem.Reset']?.['ResetType@Redfish.AllowableValues'];
	if (Array.isArray(resetTypes))
		document.querySelectorAll('#power-actions [data-pwr]').forEach(b =>
			b.classList.toggle('hidden', !resetTypes.includes(b.dataset.pwr)));

	setText('bmc-uuid', bmc.UUID);
	updateReadGrid(BMC_FIELDS, bmc);
	const dt = bmc.DateTime ? Date.parse(bmc.DateTime) : NaN;
	setText('bmc-time', Number.isNaN(dt) ? null : new Date(dt).toLocaleString(undefined, {
		year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false
	}));

	if (eth)
		updateReadGrid(NET_FIELDS, eth.IPv4Addresses?.[0]);
	if (state.activeSec === 'system')
		await refreshMuxes(isPoll).catch(() => {});
	schedule('sys', refreshSystem, 10000);
}

function refreshConfig() {
	NET_CFG.forEach(([id, get]) => { $(id).value = get(state.data); });
	// What the form was filled with, so Apply sends only what the user changed
	state.netForm = NET_CFG.map(([id]) => $(id).value);
}

// --- System (Power Actions & Restore Policy) ---
bindAction('power-actions', 'click', async (e) => {
	const resetType = e.target.closest('button')?.dataset.pwr;
	if (!resetType)
		return;
	const knownOff = state.data.sys?.PowerState === 'Off';
	if (!(resetType === 'On' && knownOff) && !confirm(`Confirm power action: ${resetType}?`))
		return;

	clearTimeout(state.timers.sys);
	try {
		await api(`${state.paths.sys}/Actions/ComputerSystem.Reset`, 'POST', { ResetType: resetType });
		if (state.data.sys)
			state.data.sys.PowerState = null;
		setPowerBadge(null);
		toast(`Power action sent: ${resetType}`, 'ok');
	} catch (err) {
		throw new Error(err.message.endsWith('503')
			? 'Another power operation is in progress; try again shortly.'
			: err.message.endsWith('409')
			? 'The host is off.'
			: `Failed: ${err.message}`);
	} finally {
		schedule('sys', refreshSystem, 3000);
	}
});

bindAction('save-policy-btn', 'click', async () => {
	const policy = $('cfg-power-policy').value;
	if (policy === state.data.sys?.PowerRestorePolicy) {
		toast('Power policy unchanged.');
		return;
	}
	clearTimeout(state.timers.sys);
	try {
		await api(state.paths.sys, 'PATCH', { PowerRestorePolicy: policy });
	} finally {
		await refreshSystem();
	}
	toast('Power restore policy updated.', 'ok');
});

// --- Board Muxes ---
// The board's muxes, the manager's Oem.WallaBMC.Muxes collection: a row
// each, with its routes in a selector, the chosen one selected and the
// board's default marked. A choice is confirmed, the keyboard's arrows
// changing a selector without opening it, then PATCHed, and the BMC
// keeps it. A mux a subsystem holds, for a JTAG session say, shows the
// holder and is not moved. Read when the section is opened and on the
// system poll while it shows, as a hold comes and goes with its session
// and another client may route a mux: a poll puts what it read into a
// table with a selector in use rather than replacing it, for its open
// list and its focus. Read again after a change, when the selector that
// made it keeps its focus, for the keyboard. Hidden on a BMC with no
// muxes.
async function refreshMuxes(isPoll = false) {
	const link = state.data.bmc?.Oem?.WallaBMC?.Muxes?.['@odata.id'];
	const list = link ? await api(link, 'GET', null, isPoll) : null;
	const rows = [];
	for (const m of list?.Members || []) {
		const mux = await api(m['@odata.id'], 'GET', null, isPoll).catch(() => null);
		if (typeof mux?.Id !== 'string' || !Array.isArray(mux.Routes))
			return;  // a member not read: the table stays as it was until the next poll
		rows.push(muxRow(mux, m['@odata.id']));
	}
	const focused = $('mux-rows').contains(document.activeElement) ? document.activeElement : null;
	show('muxes', rows.length > 0);
	if (focused && isPoll && updateMuxRows(rows))
		return;
	$('mux-rows').replaceChildren(...rows);
	if (focused) {
		const label = focused.getAttribute('aria-label');
		for (const sel of $('mux-rows').querySelectorAll('select'))
			if (sel.getAttribute('aria-label') === label)
				sel.focus();
	}
}

// What was read into the rows shown, in place, their selectors left as
// they are: false when the muxes or their routes are not the same
function updateMuxRows(rows) {
	const shown = [...$('mux-rows').children];
	const key = row => {
		const sel = row.querySelector('select');
		return [sel.getAttribute('aria-label'), ...[...sel.options].map(o => o.value)].join('\n');
	};

	if (shown.length !== rows.length || shown.some((row, i) => key(row) !== key(rows[i])))
		return false;
	shown.forEach((row, i) => {
		const sel = row.querySelector('select'), read = rows[i].querySelector('select');

		sel.value = read.value;
		sel.dataset.route = read.dataset.route;
		sel.disabled = read.disabled;
		sel.title = read.title;
		row.querySelector('small').textContent = rows[i].querySelector('small').textContent;
	});
	return true;
}

function muxRow(mux, res) {
	const sel = document.createElement('select');
	for (const r of mux.Routes)
		sel.add(new Option(r === mux.DefaultRoute ? `${r} (board default)` : r, r));
	if (!mux.Routes.includes(mux.Route))
		sel.add(new Option('', ''), 0);
	sel.value = mux.Route ?? '';
	const held = typeof mux.Owner === 'string', fixed = mux.HeldOnly === true;
	sel.disabled = held || fixed;
	sel.title = held ? `Held by ${mux.Owner} for now`
		  : fixed ? 'Routed only by the BMC subsystem that holds it'
		  : 'Routes the mux now; the BMC keeps the route across reboots';
	sel.setAttribute('aria-label', `${mux.Id} route`);  // the name is in another cell
	sel.dataset.route = sel.value;  // to go back to when a change is not confirmed
	sel.onchange = () => {
		if (!confirm(`Route ${mux.Id} to ${sel.value}?`)) {
			sel.value = sel.dataset.route;
			return;
		}
		routeMux(mux.Id, res, sel.value);
	};
	// Where the lines are, when that is not the chosen route: a failed change leaves ActiveRoute out
	const note = document.createElement('small'), where = mux.ActiveRoute ?? 'no route';
	if (held)
		note.textContent = `on ${where} for ${mux.Owner}`;
	else if (mux.ActiveRoute !== mux.Route)
		note.textContent = `lines on ${where}`;
	else if (fixed)
		note.textContent = 'not routed by hand';
	const tr = document.createElement('tr');
	for (const cell of [mux.Id, sel, note]) {
		const td = document.createElement('td');
		td.append(cell);
		tr.append(td);
	}
	return tr;
}

async function routeMux(id, res, route) {
	try {
		await api(res, 'PATCH', { Route: route });
		toast(`${id}: ${route}`, 'ok');
	} catch (err) {
		// A 409 names the holder: the mux was taken since the table was read
		toast(err.message, 'danger');
	}
	await refreshMuxes().catch(err => toast(err.message, 'danger'));
}

// --- BMC Reboot & Time Sync ---
// The BMC reboots without answering, and the request may not fail for
// minutes, so no answer within 2s means it's rebooting. A refusal is
// answered at once. The abort also keeps the queue from waiting.
async function rebootBmc() {
	if (!confirm('Reboot the BMC? The web interface will log out while it reboots.'))
		return;
	stopPolling();
	try {
		await enqueue(async () => {
			const ctl = new AbortController();
			const timer = setTimeout(() => ctl.abort(), 2000);
			try {
				await request(`${state.paths.mgr}/Actions/Manager.Reset`, 'POST',
					      { ResetType: 'ForceRestart' }, ctl.signal);
			} finally {
				clearTimeout(timer);
			}
		});
	} catch (err) {
		if (err.name !== 'AbortError' && !(err instanceof TypeError)) {
			if (isLoggedIn())
				startPolling();
			throw err;
		}
	}
	logout('The BMC is rebooting. Log in again once it is back.');
}
bindAction('reboot-bmc-btn', 'click', rebootBmc);
bindAction('fw-reboot-btn', 'click', rebootBmc);

bindAction('sync-time-btn', 'click', async () => {
	clearTimeout(state.timers.sys);
	try {
		await api(state.paths.mgr, 'PATCH', { DateTime: new Date().toISOString() });
	} finally {
		schedule('sys', refreshSystem, 3000);
	}
	toast('Time synced to browser.', 'ok');
});

// --- Network (Hostname, IPv4 & NTP) ---
bindAction('discard-cfg-btn', 'click', async () => {
	state.data.netProto = await api(state.paths.netProto);
	refreshConfig();
	toast('Changes discarded.');
});

bindAction('network-form', 'submit', async () => {
	if (!confirm('Apply network settings? Changes may disrupt connection.'))
		return;

	const p = { eth: {}, ntp: {} };
	clearTimeout(state.timers.sys);
	try {
		// PATCH only what the user changed
		NET_CFG.forEach(([id, , set], i) => {
			const v = $(id).value;
			if (v !== state.netForm[i])
				set(p, v);
		});
		if (p.static) {
			const ip = $('cfg-static-ip').value;
			if (ip)
				p.eth.IPv4StaticAddresses = [{ Address: ip, SubnetMask: $('cfg-static-netmask').value, Gateway: $('cfg-static-gateway').value }];
			else if (staticAddr(state.data).Address)
				p.eth.IPv4StaticAddresses = [];
		}
		// NTP first: an address change can cut the connection the browser is using
		if (Object.keys(p.ntp).length) {
			await api(state.paths.netProto, 'PATCH', { NTP: p.ntp });
			state.data.netProto = await api(state.paths.netProto);
		}
		if (state.paths.eth && Object.keys(p.eth).length)
			await api(state.paths.eth, 'PATCH', p.eth);
	} finally {
		await refreshSystem();
	}
	refreshConfig();
	// The self-signed certificate is reissued for a new hostname or static address
	if (p.eth.HostName || p.eth.IPv4StaticAddresses)
		await refreshCert();
	toast('Network settings applied.', 'ok');
});

// --- Change Password ---
bindAction('password-form', 'submit', async () => {
	const newPass = $('cfg-password').value;
	if (!newPass || newPass.length > 15)
		throw new Error('Password must be 1–15 characters.');
	if (newPass !== $('cfg-password-confirm').value)
		throw new Error('Passwords do not match.');
	if (!confirm('Change admin password?'))
		return;

	await api(state.paths.account, 'PATCH', { Password: newPass });
	$('cfg-password').value = $('cfg-password-confirm').value = '';
	$('password').value = newPass;
	await authenticate();
	toast('Password updated.', 'ok');
});

// --- Firmware Update ---
function resetFwUI(clearMsg = false) {
	$('fw-file').value = '';
	$('fw-btn').disabled = true;
	if (clearMsg) {
		$('fw-status').className = 'fw-status';
		$('fw-status').textContent = '';
		show('fw-reboot-row', false);
	}
}

$('fw-file').onchange = () => { $('fw-btn').disabled = !$('fw-file').files.length || state.fwUploading; };

$('fw-btn').onclick = async () => {
	const file = $('fw-file').files[0];
	if (state.fwUploading || !state.paths.fwPush || !file)
		return;
	if (!confirm(`Upload and update firmware ${file.name}?`))
		return;

	state.fwUploading = true;
	$('fw-btn').disabled = true;
	show('fw-reboot-row', false);
	$('fw-status').className = 'fw-status';
	$('fw-status').textContent = 'Uploading... 0% — please keep this page open.';
	try {
		await uploadBinary(state.paths.fwPush, file, (pct) => {
			$('fw-status').textContent = `Uploading... ${pct}% — please keep this page open.`;
		});
		$('fw-status').className = 'fw-status ok';
		$('fw-status').textContent = 'Firmware uploaded. Reboot BMC to apply update.';
		show('fw-reboot-row', true);
		toast('Firmware uploaded.', 'ok');
	} catch (err) {
		$('fw-status').className = 'fw-status err';
		$('fw-status').textContent = `Error: ${err.message}`;
	} finally {
		state.fwUploading = false;
		resetFwUI(false);
	}
};

// --- HTTPS Certificate ---
async function refreshCert() {
	const certsObj = state.data.netProto?.HTTPS?.Certificates;
	if (!state.paths.certSvc || !certsObj)
		return;
	try {
		state.data.certSvc = await api(state.paths.certSvc);
		const certs = await api(certsObj['@odata.id']);
		if (!certs.Members?.length)
			return;
		state.paths.cert = certs.Members[0]['@odata.id'];
		const cert = await api(state.paths.cert);

		updateReadGrid(CERT_FIELDS, cert);
		setText('cert-fp', cert.Fingerprint);

		if (!$('csr-CommonName').value && state.data.eth?.HostName)
			$('csr-CommonName').value = state.data.eth.HostName;
		show('nav-https', true);
	} catch (err) {
		console.error('Certificate refresh failed', err);
	}
}

bindAction('gen-csr-btn', 'click', async () => {
	const body = {
		CertificateCollection: state.data.netProto.HTTPS.Certificates,
		KeyPairAlgorithm: 'TPM_ALG_ECDSA',
		KeyCurveId: 'TPM_ECC_NIST_P256',
	};
	CSR_SCHEMA.forEach(([key]) => {
		const val = $(`csr-${key}`).value.trim();
		if (!val)
			return;
		body[key] = key === 'AlternativeNames' ? val.split(/[\s,]+/).filter(Boolean) : val;
	});
	const target = state.data.certSvc.Actions['#CertificateService.GenerateCSR'].target;
	const res = await api(target, 'POST', body);
	$('cert-csr').value = res.CSRString;
	show('cert-csr', true);
	show('copy-csr-btn', true);
	toast('CSR generated.', 'ok');
});

$('copy-csr-btn').onclick = async () => {
	try {
		await navigator.clipboard.writeText($('cert-csr').value);
	} catch {
		$('cert-csr').select();
		document.execCommand('copy');
	}
	toast('CSR copied to clipboard.', 'ok');
};

bindAction('install-cert-btn', 'click', async () => {
	const pem = $('cert-install').value.trim();
	if (!pem)
		throw new Error('Paste a PEM certificate first.');
	if (!confirm('Install this certificate? New HTTPS connections will use it.'))
		return;

	const target = state.data.certSvc.Actions['#CertificateService.ReplaceCertificate'].target;
	await api(target, 'POST', {
		CertificateUri: { '@odata.id': state.paths.cert },
		CertificateType: 'PEM',
		CertificateString: pem + '\n',
	});
	$('cert-install').value = '';
	await refreshCert();
	toast('Certificate installed. Reload the page to connect with it.', 'ok');
});

// --- Sensors Chart ---
const fmtTime = (t) => new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

function drawChart() {
	const W = 800, H = 300, L = 44, R = 8, T = 8, B = 24;
	const now = Date.now(), t0 = now - SENSORS_WINDOW, pts = state.samples;
	const ys = pts.map(p => p.y);
	const yMin = Math.min(0, ...ys), yMax = Math.max(60, ...ys);
	const x = (t) => (L + (t - t0) / SENSORS_WINDOW * (W - L - R)).toFixed(1);
	const y = (v) => (H - B - (v - yMin) / (yMax - yMin) * (H - T - B)).toFixed(1);

	let svg = `<text transform="rotate(-90)" x="${-H / 2}" y="12" text-anchor="middle">Celsius</text>`;
	for (let i = 0; i <= 4; i++) {
		const v = yMin + (yMax - yMin) * i / 4;
		svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 6}" y="${+y(v) + 4}" text-anchor="end">${Math.round(v)}</text>`;
	}
	for (let t = Math.ceil(t0 / 60000) * 60000; t <= now; t += 60000)
		svg += `<line x1="${x(t)}" x2="${x(t)}" y1="${T}" y2="${H - B}"/><text x="${x(t)}" y="${H - 6}" text-anchor="middle">${fmtTime(t)}</text>`;

	// Break the line where readings are missing, eg. while the tab was hidden
	let d = '', prev = 0;
	for (const p of pts) {
		d += `${p.x - prev > SENSORS_INTERVAL * 1.5 ? 'M' : 'L'}${x(p.x)} ${y(p.y)}`;
		prev = p.x;
	}
	svg += `<path d="${d}"/>` + pts.map(p =>
		`<circle cx="${x(p.x)}" cy="${y(p.y)}" r="3"><title>${new Date(p.x).toLocaleTimeString()}: ${p.y} °C</title></circle>`
	).join('');
	$('temp-chart').innerHTML = svg;
}

async function refreshSensors(isPoll = false) {
	clearTimeout(state.timers.sensor);
	try {
		const res = await api(state.paths.sensorTemp, 'GET', null, isPoll);
		if (res.Reading === undefined)
			throw new Error('Missing Reading');
		const now = Date.now(), pts = state.samples;
		pts.push({ x: now, y: res.Reading });
		while (pts.length && pts[0].x < now - SENSORS_WINDOW)
			pts.shift();
		drawChart();
		$('sensor-err').textContent = '';
	} catch (err) {
		if (err instanceof PollStopped || !isLoggedIn())
			return;
		$('sensor-err').textContent = `Error fetching data: ${err.message}`;
	}
	schedule('sensor', refreshSensors, SENSORS_INTERVAL);
}
