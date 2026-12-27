const $ = id => document.getElementById(id);
const VOICE_RATE = 24000;
const FIELD = {first_name: 'first name', last_name: 'last name', email: 'email', phone: 'phone'};
let live = null; // the running conversation: {ws, ctx, mic, playing, nextAt}

// Averages the microphone signal down to 16 kHz and packs it as 16-bit samples, 40 ms at a time.
const WORKLET = `registerProcessor('mic', class extends AudioWorkletProcessor {
  constructor() { super(); this.step = sampleRate / 16000; this.need = this.step; this.sum = 0; this.n = 0; this.out = new Int16Array(640); this.at = 0; }
  process([input]) {
    for (const s of input[0] || []) {
      this.sum += s; this.n++;
      if (--this.need <= 0) {
        this.out[this.at++] = Math.max(-1, Math.min(1, this.sum / this.n)) * 32767;
        this.need += this.step; this.sum = this.n = 0;
        if (this.at === this.out.length) { this.port.postMessage(this.out.slice().buffer); this.at = 0; }
      }
    }
    return true;
  }
});`;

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
  live.nextAt = Math.max(live.nextAt, ctx.currentTime + 0.05);
  source.start(live.nextAt);
  live.nextAt += buffer.duration;
  live.playing.add(source);
  state('speaking');
  source.onended = () => { if (live?.playing.delete(source) && !live.playing.size) state('listening'); };
}

function hush() {
  if (!live.playing.size) return;
  for (const source of live.playing) { source.onended = null; source.stop(); }
  live.playing.clear(); live.nextAt = 0;
  const last = $('words').lastElementChild;
  if (last?.classList.contains('assistant')) last.classList.add('cut');
  state('listening');
}

let drawing = false;
async function draw(jpeg) {
  if (drawing) return;
  drawing = true;
  try { const image = await createImageBitmap(new Blob([jpeg], {type: 'image/jpeg'})); $('view').getContext('2d').drawImage(image, 0, 0, 1280, 720); image.close(); $('intro').hidden = true; }
  finally { drawing = false; }
}

function receive({data}) {
  if (!live) return;
  if (typeof data !== 'string') { new Uint8Array(data, 0, 1)[0] ? draw(data.slice(1)) : play(data.slice(1)); return; }
  const message = JSON.parse(data);
  if (message.type === 'interrupt') hush();
  else if (message.type === 'text') say(message.role, message.content);
  else if (message.type === 'busy') { if (!live.playing.size) state(message.on ? 'working' : 'listening'); }
  else if (message.type === 'action') step(message);
  else if (message.type === 'error') notice(message.text);
  else if (message.type === 'end') stop(message.text);
}

const MIC_ERRORS = {
  NotAllowedError: 'The browser blocked the microphone. Allow it for this site in the address bar and press Start again.',
  NotFoundError: 'No microphone was found. Connect one and press Start again.',
  NotReadableError: 'Another program is using the microphone. Close it and press Start again.',
};

async function start() {
  notice(''); state('starting'); $('toggle').disabled = true;
  if (!navigator.mediaDevices) { stop('This page needs a secure (https) address to use the microphone.'); return; }
  let mic, ctx;
  try {
    ctx = new AudioContext();
    mic = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true, noiseSuppression: false}});
    await ctx.resume();
    const code = URL.createObjectURL(new Blob([WORKLET], {type: 'text/javascript'}));
    await ctx.audioWorklet.addModule(code);
    URL.revokeObjectURL(code);
  } catch (error) {
    mic?.getTracks().forEach(t => t.stop()); ctx?.close();
    stop(MIC_ERRORS[error.name] || 'The microphone could not be started: ' + error.message);
    return;
  }
  for (const list of [$('words'), $('steps')]) { list.replaceChildren(); list.previousElementSibling.hidden = false; }
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.binaryType = 'arraybuffer';
  live = {ws, ctx, mic, playing: new Set(), nextAt: 0};
  const capture = new AudioWorkletNode(ctx, 'mic', {numberOfOutputs: 0});
  capture.port.onmessage = ({data}) => { if (ws.readyState === WebSocket.OPEN) ws.send(data); };
  ctx.createMediaStreamSource(mic).connect(capture);
  ws.onmessage = receive;
  ws.onopen = () => { $('toggle').disabled = false; $('toggle').textContent = 'End'; };
  ws.onclose = () => { if (live?.ws === ws) stop('The connection was lost. Press Start to begin again.'); };
}

function stop(text) {
  if (live) {
    const {ws, ctx, mic} = live;
    live = null;
    if (ws.readyState === WebSocket.OPEN) { ws.send('stop'); ws.close(); }
    mic.getTracks().forEach(t => t.stop()); ctx.close();
  }
  state('idle'); $('toggle').disabled = false; $('toggle').textContent = 'Start talking';
  notice(text);
}

$('toggle').onclick = () => live ? stop('') : start();
