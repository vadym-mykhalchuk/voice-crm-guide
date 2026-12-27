const $ = id => document.getElementById(id);
const VOICE_RATE = 24000;
const FIELD = {first_name: 'first name', last_name: 'last name', email: 'email', phone: 'phone'};
let live = null; // the running conversation: {ws, ctx, mic, playing, nextAt, busy, silent, heard}
let screenLock = null;

const STATES = {idle: 'Not started', starting: 'Starting', listening: 'Listening', speaking: 'Speaking', working: 'Working in the CRM'};
function state(name) { if (document.body.dataset.state !== name) { document.body.dataset.state = name; $('state').textContent = STATES[name]; } }
function notice(text) { $('notice').textContent = text || ''; $('notice').hidden = !text; }

function row(list, node) {
  list.previousElementSibling.hidden = true;
  const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
  list.append(node);
  if (atEnd) list.scrollTop = list.scrollHeight;
  return node;
}

function say(role, text) {
  const last = $('words').lastElementChild;
  if (last && last.className === role) last.textContent += ' ' + text;
  else { const li = document.createElement('li'); li.className = role; li.textContent = text; row($('words'), li); }
  $('words').scrollTop = $('words').scrollHeight;
}

function describe({action, arguments: given = {}, result}) {
  const values = Object.entries(given).filter(([k]) => FIELD[k]).map(([k, v]) => v ? `${FIELD[k]} “${v}”` : `cleared ${FIELD[k]}`).join(', ');
  if (action === 'save_contact' && result.form) return ['bad', 'Save refused by the server: you have not confirmed these exact values yet'];
  if (result.error) return ['bad', result.error];
  if (result.possible_duplicates) return ['bad', 'Not saved yet: EspoCRM found a possible duplicate, ' + result.possible_duplicates.join('; ')];
  if (result.problems) return ['bad', 'Not saved: ' + result.problems.join('; ')];
  if (action === 'save_contact') return result.verified
    ? ['good', `Saved, reopened and matched: ${Object.values(result.stored).filter(Boolean).join(', ')}`]
    : ['bad', 'Saved, but these differ: ' + Object.entries(result.mismatches).map(([k, m]) => `${k.replace('_', ' ')} is “${m.stored}”, expected “${m.wanted}”`).join('; ')];
  if (action === 'set_fields') return ['', `Typed ${values}` + (result.interrupted_before ? `. Stopped before ${result.interrupted_before.map(k => FIELD[k]).join(', ')}` : '')];
  return ['', {open_contact_form: 'Opened a new contact form', edit_saved_contact: 'Opened the saved contact for editing', read_form: 'Read the form'}[action] || action];
}

function step(entry) {
  const li = document.createElement('li'), time = document.createElement('time'), text = document.createElement('span');
  const [mood, words] = describe(entry);
  time.textContent = `${Math.floor(entry.at_second / 60)}:${String(entry.at_second % 60).padStart(2, '0')}`;
  text.className = mood; text.textContent = words;
  if (entry.result.saved && entry.result.url?.startsWith('https://demo.us.espocrm.com/')) {
    const a = document.createElement('a');
    a.href = entry.result.url; a.target = '_blank'; a.rel = 'noopener'; a.textContent = 'Open the record yourself';
    text.append(document.createElement('br'), a);
  }
  li.append(time, text);
  row($('steps'), li);
}

function play(pcm) {
  const {ctx} = live, samples = new Int16Array(pcm);
  if (!samples.length) return;
  const buffer = ctx.createBuffer(1, samples.length, VOICE_RATE), out = buffer.getChannelData(0);
  for (let i = 0; i < samples.length; i++) out[i] = samples[i] / 32768;
  const source = ctx.createBufferSource();
  source.buffer = buffer; source.connect(ctx.destination);
  // Only wait again after running dry. The odd fraction keeps starts off whole samples, where Chrome drops one at 44.1 kHz.
  if (live.nextAt <= ctx.currentTime) live.nextAt = ctx.currentTime + 0.0503;
  source.start(live.nextAt);
  live.nextAt += buffer.duration;
  live.playing.add(source);
  settle();
  source.onended = () => { if (live?.playing.delete(source)) settle(); };
}

function settle() { state(live.playing.size ? 'speaking' : live.busy ? 'working' : 'listening'); }

function hush() {
  if (live.playing.size) {
    for (const source of live.playing) { source.onended = null; source.stop(); }
    live.playing.clear(); live.nextAt = 0;
    const last = $('words').lastElementChild;
    if (last?.classList.contains('assistant')) last.classList.add('cut');
  }
  settle();
}

let drawing = false, newest = null;
async function draw(jpeg) {
  newest = jpeg;
  if (drawing) return;
  drawing = true;
  try {
    while (newest) {
      const blob = new Blob([newest], {type: 'image/jpeg'});
      newest = null;
      const image = await createImageBitmap(blob);
      $('view').getContext('2d').drawImage(image, 0, 0, 1280, 720); image.close(); $('intro').hidden = true;
    }
  } finally { drawing = false; }
}

function receive({data}) {
  if (!live) return;
  if (typeof data !== 'string') { new Uint8Array(data, 0, 1)[0] ? draw(data.slice(1)) : play(data.slice(1)); return; }
  const message = JSON.parse(data);
  if (message.type === 'interrupt') { heard(); hush(); }
  else if (message.type === 'text') say(message.role, message.content);
  else if (message.type === 'busy') { live.busy = message.on; settle(); }
  else if (message.type === 'action') step(message);
  else if (message.type === 'error') notice(message.text);
  else if (message.type === 'end') stop(message.text);
}

const MIC_ERRORS = {
  NotAllowedError: 'The microphone is blocked. Allow it for this site in the address bar, or for the browser in the system settings, and press Start again.',
  NotFoundError: 'No microphone was found. Connect one and press Start again.',
  NotReadableError: 'Another program is using the microphone. Close it and press Start again.',
};

// A muted or wrong microphone looks like a person who says nothing, so say it after ten seconds without any sound.
function listen(samples) {
  if (live.heard || document.body.dataset.state !== 'listening') return;
  if (samples.some(s => Math.abs(s) > 300)) heard();
  else if (++live.silent === 250) notice('I cannot hear you yet. If you are talking, check that the microphone is not muted and that the browser uses the right one.');
}

function heard() {
  if (live.silent >= 250 && !live.heard) notice('');
  live.heard = true;
}

// A phone that locks its screen stops the microphone, and a call can leave the sound paused.
function keepAwake() { screenLock = navigator.wakeLock?.request('screen').catch(() => null); }
document.onvisibilitychange = () => { if (live && !document.hidden) { live.ctx.resume(); keepAwake(); } };

async function start() {
  notice(''); state('starting'); $('toggle').disabled = true;
  if (!navigator.mediaDevices) { stop('This page needs a secure (https) address to use the microphone.'); return; }
  keepAwake();
  const hint = setTimeout(() => notice('Choose Allow when the browser asks to use the microphone.'), 1500);
  let mic, ctx;
  try {
    ctx = new AudioContext();
    mic = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true, noiseSuppression: false}});
    clearTimeout(hint); notice('');
    await ctx.resume();
    await ctx.audioWorklet.addModule('/static/mic.js');
  } catch (error) {
    clearTimeout(hint); mic?.getTracks().forEach(t => t.stop()); ctx?.close();
    stop(MIC_ERRORS[error.name] || 'The microphone could not be started: ' + error.message);
    return;
  }
  for (const list of [$('words'), $('steps')]) { list.replaceChildren(); list.previousElementSibling.hidden = false; }
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.binaryType = 'arraybuffer';
  live = {ws, ctx, mic, playing: new Set(), nextAt: 0, busy: false, silent: 0, heard: false};
  const capture = new AudioWorkletNode(ctx, 'mic', {numberOfOutputs: 0});
  capture.port.onmessage = ({data}) => { if (live?.ws === ws && ws.readyState === WebSocket.OPEN) { ws.send(data); listen(new Int16Array(data)); } };
  ctx.createMediaStreamSource(mic).connect(capture);
  mic.getAudioTracks()[0].onended = () => { if (live?.ws === ws) stop('The microphone was disconnected. Connect one and press Start again.'); };
  ws.onmessage = receive;
  ws.onclose = () => { if (live?.ws === ws) stop('The connection was lost. Press Start to begin again.'); };
  $('toggle').disabled = false; $('toggle').textContent = 'End';
}

function stop(text) {
  if (live) {
    const {ws, ctx, mic} = live;
    live = null;
    if (ws.readyState === WebSocket.OPEN) ws.send('stop');
    ws.close();
    mic.getTracks().forEach(t => t.stop()); ctx.close();
  }
  screenLock?.then(lock => lock?.release()); screenLock = null;
  state('idle'); $('toggle').disabled = false; $('toggle').textContent = 'Start talking';
  notice(text);
}

// The second click of a double click must not end what the first one started.
$('toggle').onclick = event => { if (event.detail < 2) live ? stop('') : start(); };
