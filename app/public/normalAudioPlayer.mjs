import { makePlaybackPolicy } from './normalAudioRatePolicy.mjs';

export function createNormalAudioPlayer({ audio, enabled, report = () => {}, active = () => {},
    setTimer = setInterval, clearTimer = clearInterval }) {
    let session = null, pending = new Map(), next = 0, readyTotal = 0;
    let current = null, policy = makePlaybackPolicy(), failed = false, ending = null;
    const retired = new Set();
    const records = [];
    const preloads = new Map();
    let finishing = false;
    // floor: first unit this phone can still receive after a gap (language switch, reconnect).
    let floor = 0, interrupt = null, currentSource = null;
    // generation: raised by reset() (language switch); a unit started before it never touches the new state.
    let generation = 0;
    // The page shares this element with older handlers that call play() on their own (for example the
    // pause recovery, which fired at the natural end of a clip). Test 16.11.2026: 21 finished units were
    // heard again. Only pump() may start a unit; any other start of a unit clip is stopped and reported.
    audio.addEventListener?.('play', () => {
        if ((current && !finishing) || !String(audio.src || '').startsWith('data:audio/mp3')) return;
        emit({ event: 'replay_stopped', sequence: current?.sequence ?? next - 1, media_ms: audio.currentTime * 1000 });
        audio.removeAttribute('src');
        audio.load();
    });
    function prefetch() {
        if (typeof audio.cloneNode !== 'function') return;
        for (const sequence of [next, next + 1]) {
            const unit = pending.get(sequence);
            if (!unit || preloads.has(sequence)) continue;
            const element = audio.cloneNode();
            element.preload = 'auto';
            element.src = `data:audio/mp3;base64,${unit.audioBase64}`;
            element.load();
            preloads.set(sequence, element);
        }
    }
    function emit(event) {
        const value = { ...event, session, at_ms: Date.now(), perf_ms: performance.now() };
        records.push(value);
        report(value);
    }
    function fail(reason) { failed = true; emit({ event: 'error', reason }); }
    // Changing the rate mid-sentence can interrupt phone audio. Choose it at the start of each unit.
    function rate(choose = true) {
        const depth = Math.max(0, readyTotal - next - (current ? 1 : 0));
        if (choose) audio.playbackRate = policy.choose(depth);
        audio.preservesPitch = true;
        emit({ event: 'rate', sequence: current?.sequence, depth, rate: audio.playbackRate,
            media_ms: audio.currentTime * 1000 });
    }
    async function pump() {
        if (failed || current || !session || !enabled()) return;
        const unit = pending.get(next);
        if (!unit) return;
        const own = generation;
        current = unit;
        finishing = false;
        active(true);
        audio.src = `data:audio/mp3;base64,${unit.audioBase64}`;
        currentSource = audio.src;
        audio.muted = false;
        rate();
        let began = false, interrupted = false;
        let timer;
        const started = event => {
            if (began) return;
            began = true;
            emit({ event: 'playing', sequence: unit.sequence, id: unit.id, trusted: event.isTrusted,
                source_start_ms: unit.source_start_ms, sourceOriginMs: unit.sourceOriginMs,
                clockUncertaintyMs: unit.clockUncertaintyMs, media_ms: audio.currentTime * 1000 });
        };
        const stalled = () => emit({ event: 'waiting', sequence: unit.sequence, media_ms: audio.currentTime * 1000 });
        try {
            await new Promise((resolve, reject) => {
                const end = () => { finishing = true; cleanup(); resolve(); };
                // The page took the element away (language switch, audio off): stop waiting for 'ended'.
                // Test 16.11.2026: playback hung on unit 83 after a language switch until the end.
                interrupt = () => { interrupted = true; cleanup(); resolve(); };
                const error = () => { cleanup(); reject(Error('Media playback failed')); };
                const cleanup = () => {
                    audio.removeEventListener('ended', end);
                    audio.removeEventListener('error', error);
                    audio.removeEventListener('playing', started);
                    audio.removeEventListener('waiting', stalled);
                };
                audio.addEventListener('ended', end);
                audio.addEventListener('error', error);
                audio.addEventListener('playing', started);
                audio.addEventListener('waiting', stalled);
                timer = setTimer(() => { if (audio.src !== currentSource) interrupt?.(); else rate(false); }, 250);
                Promise.resolve(audio.play()).catch(error_ => { cleanup(); reject(error_); });
            });
            if (own !== generation) return;
            interrupt = null;
            if (interrupted) {
                emit({ event: 'interrupted', sequence: unit.sequence, media_ms: audio.currentTime * 1000 });
                unit.cut = true;  // already partly heard: below floor it is not started again
                if (unit.sequence < floor) { drop(unit.sequence); next = unit.sequence + 1; skipMissing(); }
            } else {
                if (!began) throw Error('Media ended without a playing event');
                emit({ event: 'ended', sequence: unit.sequence, id: unit.id,
                    media_ms: audio.currentTime * 1000, duration_ms: audio.duration * 1000 });
                drop(next++);
                skipMissing();
            }
            prefetch();
        } catch (error) {
            if (own !== generation) return;
            // No retry after a possibly audible start. A gesture may retry only a rejected autoplay.
            if (!began && error.name === 'NotAllowedError') emit({ event: 'gesture_required', sequence: unit.sequence });
            else fail(error.message);
        } finally {
            clearTimer(timer);
            if (own === generation) { interrupt = null; current = null; active(false); }
        }
        if (own !== generation) return;
        if (!failed && (began || interrupted)) void pump();
        if (ending !== null && next === ending) emit({ event: 'drained', units: next });
    }
    // Below floor the server has nothing more to send: a unit this phone never received (or one cut
    // while playing) is skipped, a received unit not yet played is still played.
    function skipMissing() {
        while (next < floor && (!pending.has(next) || pending.get(next).cut)) drop(next++);
    }
    function drop(sequence) {
        pending.delete(sequence);
        const preload = preloads.get(sequence);
        if (preload) { preload.removeAttribute('src'); preload.load(); preloads.delete(sequence); }
    }
    // The server repeats normal_audio_begin with its live position when the phone subscribes to Polish
    // again. Units emitted meanwhile never reached this phone, so playback continues from that position.
    function resync(msg) {
        const first = msg.firstSequence ?? 0;
        if (!Number.isInteger(first) || first < 0) return;
        if (Number.isInteger(msg.readyTotal) && msg.readyTotal > readyTotal) readyTotal = msg.readyTotal;
        floor = Math.max(floor, first);
        emit({ event: 'begin', baseline: msg.baseline, sequence: Math.max(next, floor) });
        if (current) { if (audio.src !== currentSource) interrupt?.(); return; }
        skipMissing();
        void pump();
    }
    return {
        handle(msg) {
            if (!msg.type?.startsWith('normal_audio_')) return false;
            if (msg.type === 'normal_audio_begin') {
                if (msg.session === session && !retired.has(msg.session)) { resync(msg); return true; }
                if (retired.has(msg.session)) return true;
                if (current || pending.size) { fail('New source arrived before playback drained'); return true; }
                if (session) retired.add(session);
                session = msg.session;
                if (!Number.isInteger(msg.firstSequence ?? 0) || (msg.firstSequence ?? 0) < 0) { fail('Invalid initial source sequence'); return true; }
                pending = new Map(); next = msg.firstSequence ?? 0; readyTotal = msg.readyTotal ?? 0; failed = false; ending = null;
                policy = makePlaybackPolicy();
                emit({ event: 'begin', baseline: msg.baseline, sequence: next });
            } else if (msg.session !== session) {
                // A listener joining mid-session does not silently skip missing source.
                emit({ event: 'unrecognized_session', receivedSession: msg.session });
            } else if (msg.type === 'normal_audio_chunk') {
                if (!Number.isInteger(msg.sequence) || msg.sequence < 0 || !msg.audioBase64) { fail('Invalid audio unit'); return true; }
                if (msg.sequence < next || pending.has(msg.sequence)) {
                    emit({ event: 'duplicate_ignored', sequence: msg.sequence });
                } else {
                    pending.set(msg.sequence, msg);
                    prefetch();
                    emit({ event: 'ready', sequence: msg.sequence, id: msg.id });
                    void pump();
                }
            } else if (msg.type === 'normal_audio_depth') {
                if (!Number.isInteger(msg.readyTotal) || msg.readyTotal < readyTotal) fail('Invalid ready occupancy');
                else readyTotal = msg.readyTotal;
            } else if (msg.type === 'normal_audio_end') {
                ending = msg.unitCount;
                emit({ event: 'source_drained', unitCount: ending, unrecoveredGaps: msg.unrecoveredGaps });
                if (next === ending) emit({ event: 'drained', units: next });
            } else if (msg.type === 'normal_audio_error') fail(msg.message);
            return true;
        },
        resume: () => {
            if (current && enabled() && audio.paused) {
                Promise.resolve(audio.play()).catch(error => emit({ event: 'resume_blocked', reason: error.name }));
            } else void pump();
        },
        // Language switch: every language has its own numbering, so nothing carries over.
        // The server then sends normal_audio_begin of the new language with its live position.
        // Also "Stop translation": waiting units are dropped and never played later.
        reset() {
            generation++;
            // Reported with the session being left, so the server logs the moment of the switch.
            emit({ event: 'reset', sequence: current?.sequence ?? null, unitCount: pending.size });
            const stopping = interrupt;
            for (const sequence of [...preloads.keys()]) drop(sequence);
            session = null; pending = new Map(); next = 0; readyTotal = 0; floor = 0;
            failed = false; ending = null; finishing = false; interrupt = null; current = null;
            policy = makePlaybackPolicy();  // retired sessions stay retired; the current one never is
            active(false);
            stopping?.();
        },
        // Source position heard now (the unit playing, else the next one), for a language switch:
        // the new language starts from the same sentence instead of the latest batch.
        position() {
            const unit = current ?? pending.get(next);
            return Number.isInteger(unit?.source_sequence) ? unit.source_sequence : null;
        },
        records: () => records.slice(),
        busy: () => Boolean(current || pending.size),
    };
}
