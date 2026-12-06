import { test } from 'vitest';
import assert from 'node:assert/strict';
import { createNormalAudioGateway, normalAudioConfig, decodeSourceFrame, SourceBusyError } from '../normalAudioGateway.js';
import { createNormalAudioPlayer } from '../public/normalAudioPlayer.mjs';
const tick = () => new Promise(resolve => setImmediate(resolve));
const config = { enabled: true, church: 'test', url: 'http://localhost:8000' };
const frame = (value, final = false) => {
    const out = Buffer.alloc(12); out.writeUInt32LE(final ? 1 : 0); out.writeUInt32LE(16000, 4); out.writeFloatLE(value, 8); return out;
};

test('live audio uses the configured HTTPS service or loopback', () => {
    assert.deepEqual(normalAudioConfig({}), {enabled:false});
    assert.throws(() => normalAudioConfig({BARNABA_AUDIO_VARIANT:'B',WHISPER_SERVICE_URL:'http://example.org'}));
    assert.throws(() => normalAudioConfig({BARNABA_AUDIO_VARIANT:'B',WHISPER_SERVICE_URL:'https://user@example.org'}));
    assert.equal(normalAudioConfig({BARNABA_AUDIO_VARIANT:'B',WHISPER_SERVICE_URL:'https://whisper.example.org'}).enabled,true);
});
test('binary format rejects truncated and non-finite audio', () => {
    assert.deepEqual(decodeSourceFrame(frame(.5)).audio, [.5]);
    assert.throws(() => decodeSourceFrame(Buffer.alloc(3)));
    assert.throws(() => decodeSourceFrame(frame(NaN)));
    assert.throws(() => decodeSourceFrame(Buffer.alloc(8)));
});

// Every target language uses the same rule for embedded English phrases.
const ENGLISH = 'Translate English words and phrases (for example "all in all", "happy", "cool", "that\'s it") like the rest of the text, except proper names and song titles.\n';
const FRAGMENTS = 'For mode=OPEN_CLAUSE, preserve the unfinished clause and do not complete it.\n';
function fakeTransport() {
    const packets = [], messages = [];
    let final = false, delivered = false, deleted = false;
    const units = [0, 1, 2].map(i => ({ id: String(i), de_text: `DE${i}`, source_start_ms: i * 1000, source_end_ms: (i + 1) * 1000 }));
    const fetchImpl = async (url, init) => {
        let result = {};
        if (url.endsWith('/create')) {
            result = { session: JSON.parse(init.body).source_session_id, scheduler: 'A', baseline: 'barnaba-2.0' };
            final = false; delivered = false;
        }
        else if (url.endsWith('/packet')) {
            const packet = JSON.parse(init.body); packets.push(packet); final = packet.final;
            result = { accepted_sequence: packet.sequence };
        } else if (init.method === 'DELETE') { deleted = true; }
        else if (url.includes('/status?')) {
            result = { batches: final && !delivered ? [{ sequence: 0, units,
                request: { candidates: [{ count: 3 }], segments: ['DE0', 'DE1', 'DE2'] } }] : [],
                drained: final, unrecovered_gaps: [] };
            if (final) delivered = true;
        }
        return new Response(JSON.stringify(result));
    };
    return { fetchImpl, packets, messages, deleted: () => deleted };
}

test('normal source serialization, one MT, two TTS, ordered exactly-once emission and disconnect drain', async () => {
    const remote = fakeTransport(); let running = 0, maximum = 0, mt = 0;
    const gateway = createNormalAudioGateway({ config, fetchImpl: remote.fetchImpl, wait: tick,
        publish: (_church, message) => remote.messages.push(message),
        translate: async () => { mt++; return { selected_count: 3, translations: ['PL0', 'PL1', 'PL2'] }; },
        synthesize: async text => { running++; maximum = Math.max(maximum, running); await tick(); if (text === 'PL0') await tick(); running--; return Buffer.from(text).toString('base64'); } });
    const owner = {};
    await Promise.all([gateway.feed('test', owner, frame(.1)), gateway.feed('test', owner, frame(.2))]);
    await gateway.close('test', owner);
    assert.deepEqual(remote.packets.map(p => p.sequence), [0, 1, 2]);
    assert.ok(remote.packets[0].audio[0] < remote.packets[1].audio[0]);
    assert.equal(remote.packets[2].final, true);
    assert.equal(mt, 1); assert.equal(maximum, 2);
    assert.deepEqual(remote.messages.filter(m => m.type === 'normal_audio_chunk').map(m => m.sequence), [0, 1, 2]);
    assert.equal(remote.messages.at(-1).type, 'normal_audio_end');
    assert.ok(remote.deleted());
});

test('another broadcaster cannot append to an owned source', async () => {
    const remote = fakeTransport();
    const gateway = createNormalAudioGateway({ config, fetchImpl: remote.fetchImpl, wait: tick,
        publish: () => {}, translate: async () => ({ selected_count: 3, translations: ['a', 'b', 'c'] }), synthesize: async () => 'YQ==' });
    const owner = {};
    await gateway.feed('test', owner, frame(.1));
    await assert.rejects(gateway.feed('test', {}, frame(.2)), /still draining/);
    await gateway.close('test', owner);
});

test('explicit final drains and releases the source without disconnecting its WebSocket', async () => {
    const remote = fakeTransport();
    const gateway = createNormalAudioGateway({ config, fetchImpl: remote.fetchImpl, wait: tick,
        publish: (_church, event) => remote.messages.push(event),
        translate: async () => ({ selected_count: 3, translations: ['a', 'b', 'c'] }), synthesize: async () => 'YQ==' });
    const owner = {};
    await gateway.feed('test', owner, frame(.1, true));
    for (let i = 0; i < 50 && gateway.listenerHandshake('test'); i++) await tick();
    assert.equal(gateway.listenerHandshake('test'), null);
    await gateway.feed('test', owner, frame(.2, true));
    await gateway.close('test', owner);
    assert.equal(remote.messages.filter(m => m.type === 'normal_audio_begin').length, 2);
});

test('bad first PCM never creates a remote session', async () => {
    let calls = 0;
    const gateway = createNormalAudioGateway({ config, fetchImpl: async () => { calls++; throw Error('must not call'); },
        publish: () => {}, translate: () => {}, synthesize: () => {} });
    await assert.rejects(gateway.feed('test', {}, Buffer.alloc(1)));
    assert.equal(calls, 0);
});

class FakeAudio extends EventTarget {
    currentTime = 0; duration = 1; paused = true; playbackRate = 1; sources = [];
    play() { this.paused = false; this.sources.push(this.src); queueMicrotask(() => this.dispatchEvent(new Event('playing'))); return Promise.resolve(); }
    finish() { this.currentTime = 1; this.paused = true; this.dispatchEvent(new Event('ended')); }
}

test('phone queue waits for earlier unit, ignores duplicates, preserves order and finishes', async () => {
    const audio = new FakeAudio(), events = [];
    const player = createNormalAudioPlayer({ audio, enabled: () => true, report: event => events.push(event), setTimer: () => 1, clearTimer: () => {} });
    player.handle({ type: 'normal_audio_begin', session: 's' });
    player.handle({ type: 'normal_audio_depth', session: 's', readyTotal: 2 });
    const chunk = sequence => ({ type: 'normal_audio_chunk', session: 's', sequence, id: String(sequence), audioBase64: Buffer.from(String(sequence)).toString('base64') });
    player.handle(chunk(1)); await tick(); assert.equal(audio.sources.length, 0);
    player.handle(chunk(0)); player.handle(chunk(0)); await tick();
    audio.finish(); await tick();
    player.handle(chunk(0)); audio.finish(); await tick();
    player.handle({ type: 'normal_audio_end', session: 's', unitCount: 2 });
    assert.deepEqual(events.filter(e => e.event === 'playing').map(e => e.sequence), [0, 1]);
    assert.equal(audio.sources.length, 2);
    assert.ok(events.some(e => e.event === 'drained'));
    assert.equal(audio.preservesPitch, true);
});

test('phone retries a blocked autoplay only before any audible start', async () => {
    const audio = new FakeAudio(); let attempts = 0;
    audio.play = function () { if (++attempts === 1) return Promise.reject(Object.assign(Error('tap required'), { name: 'NotAllowedError' })); return FakeAudio.prototype.play.call(this); };
    const player = createNormalAudioPlayer({ audio, enabled: () => true, setTimer: () => 1, clearTimer: () => {} });
    player.handle({ type: 'normal_audio_begin', session: 's' });
    player.handle({ type: 'normal_audio_chunk', session: 's', sequence: 0, id: '0', audioBase64: 'YQ==' });
    await tick(); player.resume(); await tick(); audio.finish(); await tick();
    assert.equal(audio.sources.length, 1);
});

test('late listener starts at the explicit live sequence instead of skipping an unannounced gap', async () => {
    const audio = new FakeAudio(), events = [];
    const player = createNormalAudioPlayer({ audio, enabled: () => true, report: e => events.push(e), setTimer: () => 1, clearTimer: () => {} });
    player.handle({ type: 'normal_audio_begin', session: 's', firstSequence: 12, readyTotal: 12 });
    player.handle({ type: 'normal_audio_chunk', session: 's', sequence: 12, id: '12', audioBase64: 'YQ==' });
    await tick(); audio.finish(); await tick();
    assert.deepEqual(events.filter(e => e.event === 'playing').map(e => e.sequence), [12]);
});

//  DEMO 24.11, audio after the final of the previous recording failed the
// session and blocked the panel until its WebSocket closed.
const quietGateway = (remote, messages = []) => createNormalAudioGateway({ config, fetchImpl: remote.fetchImpl, wait: tick,
    publish: (_church, message) => messages.push(message),
    translate: async () => ({ selected_count: 3, translations: ['a', 'b', 'c'] }), synthesize: async () => 'YQ==' });
function slowDrain() {
    // Whisper keeps the source draining until finish() is called.
    const remote = fakeTransport(); let open = true;
    const fetchImpl = async (url, init) => {
        if (url.includes('/status?') && open) return new Response(JSON.stringify({ batches: [], drained: false, unrecovered_gaps: [] }));
        return remote.fetchImpl(url, init);
    };
    return { ...remote, fetchImpl, finish: () => { open = false; } };
}

test('audio after the final is refused without failing the finishing recording', async () => {
    const remote = slowDrain(), messages = [];
    const gateway = quietGateway(remote, messages);
    const owner = {};
    await gateway.feed('test', owner, frame(.1, true));
    await assert.rejects(gateway.feed('test', owner, frame(.2)), SourceBusyError);
    assert.equal(gateway.recordingState('test', owner), 'busy');
    await gateway.feed('test', owner, frame(0, true).subarray(0, 8)); // repeated empty final: ignored
    assert.equal(messages.filter(m => m.type === 'normal_audio_error').length, 0);
    remote.finish();
    for (let i = 0; i < 50 && gateway.recordingState('test', owner) !== 'ready'; i++) await tick();
    assert.equal(gateway.recordingState('test', owner), 'ready');
    assert.equal(messages.at(-1).type, 'normal_audio_end');
    assert.deepEqual(remote.packets.map(p => p.audio[0]), [Math.fround(.1)]);
    await gateway.close('test', owner);
});

test('a failed source does not block the next recording of the same panel', async () => {
    const remote = fakeTransport(); let broken = true;
    const fetchImpl = async (url, init) => {
        if (broken && url.endsWith('/packet')) return new Response('{}', { status: 500 });
        return remote.fetchImpl(url, init);
    };
    const messages = [];
    const gateway = createNormalAudioGateway({ config, fetchImpl, wait: tick, publish: (_c, m) => messages.push(m),
        translate: async () => ({ selected_count: 3, translations: ['a', 'b', 'c'] }), synthesize: async () => 'YQ==' });
    const owner = {};
    await assert.rejects(gateway.feed('test', owner, frame(.1)));
    assert.equal(messages.filter(m => m.type === 'normal_audio_error').length, 1);
    broken = false;
    assert.equal(gateway.recordingState('test', owner), 'ready');
    await gateway.feed('test', owner, frame(.3, true));
    for (let i = 0; i < 50 && gateway.listenerHandshake('test'); i++) await tick();
    assert.equal(messages.filter(m => m.type === 'normal_audio_begin').length, 2);
    assert.equal(messages.at(-1).type, 'normal_audio_end');
    assert.deepEqual(remote.packets.map(p => p.audio[0]), [Math.fround(.3)]);
    await gateway.close('test', owner);
});

test('a failed source is replaced when the panel sends audio without asking first', async () => {
    const remote = fakeTransport(); let broken = true;
    const fetchImpl = async (url, init) => broken && url.endsWith('/packet')
        ? new Response('{}', { status: 500 }) : remote.fetchImpl(url, init);
    const gateway = createNormalAudioGateway({ config, fetchImpl, wait: tick, publish: () => {},
        translate: async () => ({ selected_count: 3, translations: ['a', 'b', 'c'] }), synthesize: async () => 'YQ==' });
    const owner = {};
    await assert.rejects(gateway.feed('test', owner, frame(.1)));
    broken = false;
    await gateway.feed('test', owner, frame(.4));
    await gateway.close('test', owner);
    assert.deepEqual(remote.packets.map(p => p.audio[0] ?? null), [Math.fround(.4), null]);
});

test('another broadcaster sees busy while a source is live', async () => {
    const remote = slowDrain();
    const gateway = quietGateway(remote);
    const owner = {};
    await gateway.feed('test', owner, frame(.1));
    assert.equal(gateway.recordingState('test', owner), 'ready');
    assert.equal(gateway.recordingState('test', {}), 'busy');
    remote.finish();
    await gateway.close('test', owner);
    assert.equal(gateway.recordingState('test', {}), 'ready');
});
