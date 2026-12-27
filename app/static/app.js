const $ = id => document.getElementById(id);
const VOICE_RATE = 24000;
const FIELD = {first_name: 'First name', last_name: 'Last name', email: 'Email', phone: 'Phone'};
let live = null; // the running conversation: {ws, ctx, mic, playing, nextAt, busy, silent, heard}
let screenLock = null;

const STATES = {
  idle: ['Not started', 'Your browser will ask for the microphone.'],
  starting: ['Starting', 'Allow the microphone if your browser asks. The guide will say hello first.'],
  listening: ['Your turn', 'The guide is listening. Just speak.'],
  thinking: ['One moment', 'The guide is thinking. You can keep talking.'],
  speaking: ['The guide is speaking', 'You can interrupt at any time.'],
  working: ['Working in the CRM', 'The orange outline shows where the guide clicks.'],
  ended: ['Conversation ended', 'The results stay here until you start again.'],
};
function state(name) {
  if (name === 'idle' && $('intro').hidden) name = 'ended';
  if (document.body.dataset.state === name) return;
  if (name === 'starting') { // the old picture is not live any more, so the introduction stays until a new one comes
    $('intro').hidden = false;
    $('record').hidden = true;
    contact('', 'No contact yet', 'What the CRM form shows will appear here.', {});
  }
  document.body.dataset.state = name;
  [$('state').textContent, $('hint').textContent] = STATES[name];
  if (name === 'starting' || name === 'ended') $('announce').textContent = STATES[name][0]; // the guide speaks all the rest aloud
}
function notice(text) { $('notice').textContent = text || ''; $('notice').hidden = !text; }

// Changes a list and keeps its end in view, unless the reader has scrolled back.
function follow(list, change) {
  const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
  change();
  if (atEnd) list.scrollTop = list.scrollHeight;
}

function row(list, node) {
  list.previousElementSibling.hidden = true;
  follow(list, () => list.append(node));
}

function say(role, text) {
  const last = $('words').lastElementChild;
  if (last && last.className === role) follow($('words'), () => last.append(' ' + text));
  else {
    const li = document.createElement('li'), who = document.createElement('b');
    li.className = role; who.className = 'unseen'; who.textContent = role === 'user' ? 'You: ' : 'Guide: ';
    li.append(who, text); row($('words'), li);
  }
  if (role === 'user' && document.body.dataset.state === 'listening') state('thinking');
}

// What happened, as [mood, title, detail]. Values come from what the page showed afterwards, not from what was asked for.
function describe({action, arguments: given = {}, result}) {
  if (action === 'save_contact') {
    if (result.verified) return ['good', 'Saved and checked', Object.values(result.stored).filter(Boolean).join('\n')];
    if (result.saved && result.error) return ['hold', 'Saved, but I could not check the record', 'Please open the record and look.'];
    if (result.saved) return ['bad', 'Saved, but not as expected', Object.values(result.mismatches).map(m => `Expected “${m.wanted}”, the record shows “${m.stored}”`).join('\n')];
    if (result.possible_duplicates) return ['hold', 'Not saved: possible duplicate', 'Already in the CRM: ' + result.possible_duplicates.join('\n')];
    if (result.problems) return ['bad', 'Not saved', result.problems.join('\n')];
    if (result.form) return ['hold', 'Not saved: waiting for your yes', 'Only values that you heard and confirmed are saved.'];
    return ['bad', 'The save was not confirmed', result.error];
  }
  if (result.error) return ['bad', 'That did not work', result.error];
  if (action === 'set_fields') {
    const missed = result.interrupted_before || [], done = Object.keys(given).filter(k => FIELD[k] && !missed.includes(k));
    return ['', done.length ? 'Filled in the form' : 'Nothing was typed', [...done.map(k => `${FIELD[k]}: ${result.form[k] || 'empty'}`),
      ...(missed.length ? ['Not typed, because you started talking: ' + missed.map(k => FIELD[k].toLowerCase()).join(', ')] : [])].join('\n')];
  }
  return ['', {open_contact_form: 'Opened a new contact form', edit_saved_contact: 'Opened the saved contact for editing', read_form: 'Read the form'}[action] || action, ''];
}

function contact(mood, title, detail, values) { // without values the last known ones stay
  $('contact').dataset.mood = mood;
  [$('verdict').querySelector('h2').textContent, $('verdict').querySelector('p').textContent] = [title, detail];
  for (const key of ['full_name', 'email', 'phone']) {
    if (!values || $(key).textContent === (values[key] || '')) continue;
    const value = document.createElement('span'); value.textContent = values[key] || '';
    $(key).replaceChildren(...(values[key] ? [value] : []));
  }
}

function step(entry) {
  const {action, result} = entry, [mood, title, detail] = describe(entry), url = result.saved && result.url;
  const li = document.createElement('li'), time = document.createElement('time'), text = document.createElement('div');
  const head = document.createElement('b'), more = document.createElement('p');
  time.textContent = `${Math.floor(entry.at_second / 60)}:${String(entry.at_second % 60).padStart(2, '0')}`;
  li.className = mood; head.textContent = title; more.textContent = detail;
  text.append(head, more); li.append(time, text);

  if (action === 'open_contact_form') $('record').hidden = true;
  if (url && url.startsWith('https://demo.us.espocrm.com/')) {
    $('record').href = url; $('record').hidden = false;
    const link = $('record').cloneNode(true); link.removeAttribute('id'); text.append(link);
  }
  row($('steps'), li);
  if (result.error && !$('intro').hidden) notice(result.error); // the list is not on the screen yet

  const form = result.form && {...result.form, full_name: `${result.form.first_name} ${result.form.last_name}`.trim()};
  if (action === 'save_contact') contact(mood, title, result.verified ? 'The guide opened the record again and every value matches.' : detail, result.stored?.full_name ? result.stored : form);
  else if (form) contact('', $('record').hidden ? 'Not saved yet' : 'Change not saved yet', 'This is what the CRM form shows now.', form);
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
      if ($('view').width !== image.width || $('view').height !== image.height) [$('view').width, $('view').height] = [image.width, image.height];
      $('view').getContext('2d').drawImage(image, 0, 0); image.close(); $('intro').hidden = true;
      if (live?.ws.readyState === WebSocket.OPEN) live.ws.send('seen'); // the server sends the next frame after this
    }
  } finally { drawing = false; }
}

function receive({data}) {
  if (!live) return;
  if (typeof data !== 'string') { new Uint8Array(data, 0, 1)[0] ? draw(data.slice(1)) : play(data.slice(1)); return; }
  const message = JSON.parse(data);
  if (message.type === 'interrupt') { heard(); hush(); }
  else if (message.type === 'text') say(message.role, message.content);
  else if (message.type === 'busy') { live.busy = message.on; settle(); if (!live.busy && !live.playing.size) state('thinking'); }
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
  notice(''); state('starting'); $('toggle').ariaDisabled = 'true';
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
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws${innerWidth < 600 ? '?view=phone' : ''}`);
  ws.binaryType = 'arraybuffer';
  live = {ws, ctx, mic, playing: new Set(), nextAt: 0, busy: false, silent: 0, heard: false};
  const capture = new AudioWorkletNode(ctx, 'mic', {numberOfOutputs: 0});
  capture.port.onmessage = ({data}) => { if (live?.ws === ws && ws.readyState === WebSocket.OPEN) { ws.send(data); listen(new Int16Array(data)); } };
  ctx.createMediaStreamSource(mic).connect(capture);
  mic.getAudioTracks()[0].onended = () => { if (live?.ws === ws) stop('The microphone was disconnected. Connect one and press Start again.'); };
  ws.onmessage = receive;
  ws.onclose = () => { if (live?.ws === ws) stop('The connection was lost. Press Start to begin again.'); };
  $('toggle').ariaDisabled = null; $('toggle').textContent = 'End';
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
  state('idle'); $('toggle').ariaDisabled = null; $('toggle').textContent = 'Start talking';
  notice(text);
}

$('view').onclick = () => { if (live) $('hint').textContent = 'The view is only for watching. Say what you want and the guide clicks.'; };
// The second click of a double click must not end what the first one started.
$('toggle').onclick = event => { if (event.detail < 2 && !$('toggle').ariaDisabled) live ? stop('') : start(); };
