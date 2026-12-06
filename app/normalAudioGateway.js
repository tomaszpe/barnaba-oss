import { randomUUID } from 'node:crypto';

export function normalAudioConfig(env = process.env) {
    const variant = env.BARNABA_AUDIO_VARIANT ?? 'A';
    if (!['A', 'B'].includes(variant)) throw Error('BARNABA_AUDIO_VARIANT must be A or B');
    const enabled = variant === 'B';
    if (!enabled) return { enabled: false };
    const target = new URL(env.WHISPER_SERVICE_URL || 'http://invalid');
    const local = ['localhost', '127.0.0.1'].includes(target.hostname);
    const service = target.protocol === 'https:' && Boolean(env.WHISPER_SERVICE_URL);
    if (target.username || target.password || !(service || (local && target.protocol === 'http:'))) {
        throw Error('Normal audio requires an HTTPS Whisper service URL or HTTP loopback');
    }
    return { enabled, url: env.WHISPER_SERVICE_URL.replace(/\/$/, '') };
}

export function decodeSourceFrame(data) {
    if (data.length < 8) throw Error('Truncated PCM header');
    const flags = data.readUInt32LE(0), rate = data.readUInt32LE(4);
    if (rate < 8000 || rate > 192000) throw Error('Normal audio requires PCM v2/v3');
    const header = flags & 2 ? 16 : 8;
    if (data.length < header || (data.length - header) % 4) throw Error('Truncated PCM samples');
    const audio = [];
    for (let offset = header; offset < data.length; offset += 4) {
        const sample = data.readFloatLE(offset);
        if (!Number.isFinite(sample)) throw Error('Non-finite PCM');
        audio.push(sample);
    }
    if (audio.length / rate > 4) throw Error('Source packet exceeds 4 s');
    return { audio, sample_rate: rate, final: Boolean(flags & 1),
        capturedEndMs: flags & 2 ? data.readDoubleLE(8) : null };
}

// Shown on the phone when a language lost 5 batches in a row, in the language of that phone.
export const UNAVAILABLE = {
    'pl': 'Tłumaczenie na ten język jest chwilowo niedostępne.',
    'en': 'Translation into this language is temporarily unavailable.',
    'de': 'Die Übersetzung in diese Sprache ist vorübergehend nicht verfügbar.',
    'fr': 'La traduction dans cette langue est temporairement indisponible.',
    'it': 'La traduzione in questa lingua è temporaneamente non disponibile.',
    'es': 'La traducción a este idioma no está disponible temporalmente.',
    'pt': 'A tradução para esta língua está temporariamente indisponível.',
    'pt-BR': 'A tradução para este idioma está temporariamente indisponível.',
    'ru': 'Перевод на этот язык временно недоступен.',
    'uk': 'Переклад цією мовою тимчасово недоступний.',
    'tr': 'Bu dile çeviri geçici olarak kullanılamıyor.',
    'ar': 'الترجمة إلى هذه اللغة غير متاحة مؤقتًا.',
    'fa': 'ترجمه به این زبان موقتاً در دسترس نیست.',
    'zh': '该语言的翻译暂时不可用。',
    'sw': 'Tafsiri kwa lugha hii haipatikani kwa muda.',
    'ti': 'ትርጉም ናብዚ ቋንቋ ንግዚኡ ኣይርከብን።',
};

// A lane step that must not be repeated: the next attempt would fail the same way (wrong unit count).
export class FinalStepError extends Error {}
// a packet from the panel that already sent its final, while that recording is
// still being translated. The packet is refused; the finishing recording is not failed.
export class SourceBusyError extends Error {}
// A language that starts listening takes the latest frozen batch only while it is this fresh.
const CATCH_UP_MS = 10000;
// After a language switch the new language starts from the sentence the phone was playing,
// at most this far back.
const RESUME_MS = 20000;
// The phone bar counts down to the first sentence: about 18 s after the start of speech.
export const FIRST_SENTENCE_MS = 18000;
// Time left until the first sentence, from Whisper's first recognized speech (16 samples per ms).
export function speechRemainingMs(heard) {
    const elapsed = (heard.arrived_sample - heard.speech_start_sample) / 16;
    return Number.isFinite(elapsed) ? Math.round(Math.min(FIRST_SENTENCE_MS, Math.max(0, FIRST_SENTENCE_MS - elapsed))) : null;
}

export function createNormalAudioGateway({ config, translate, synthesize, publish,
    log = () => {}, fetchImpl = fetch, identityHeaders = async () => ({}), record = null,
    voices = () => [], languages = () => ['pl'], liturgy = () => null, latency = () => {},
    wait = ms => new Promise(resolve => setTimeout(resolve, ms)) }) {
    const sessions = new Map();
    const known = new Map();
    // Optional test evidence (source PCM, texts, MP3). A recorder failure must never change the session.
    const evidence = action => { if (record) try { action(record); } catch (error) {
        log({ stage: 'normal_audio_evidence_error', reason: String(error.message) }); } };
    async function api(route, body, method = 'POST') {
        const url = config.url + '/normal-audio' + route;
        const response = await fetchImpl(url, {
            method, headers: { 'Content-Type': 'application/json', ...await identityHeaders(url) }, redirect: 'error',
            ...(body === undefined ? {} : { body: JSON.stringify(body) }), signal: AbortSignal.timeout(45000),
        });
        if (!response.ok) throw Error(`Normal audio HTTP ${response.status}`);
        return response.json();
    }
    function dispose(entry, release = false) {
        entry.disposing ??= entry.remote ? api(`/${entry.remote}`, undefined, 'DELETE').catch(error => {
            log({ stage: 'normal_audio_cleanup_error', session: entry.id, reason: error.message });
        }) : Promise.resolve();
        return entry.disposing.then(() => {
            if (release && sessions.get(entry.church) === entry) sessions.delete(entry.church);
        });
    }
    // Shared failure (Whisper, source order): no language has a source any more.
    function fail(entry, error) {
        if (entry.failed) return;
        entry.failed = true;
        log({ stage: 'normal_audio_error', session: entry.id, reason: String(error.message) });
        publish(entry.church, { type: 'normal_audio_error', session: entry.id,
            message: 'Próba przerwana. Nie ponawiaj sesji bez kontroli zapisu.' });
        void dispose(entry); // Retain failed logical owner until an explicit source close.
    }
    // a failed source is given up when its panel starts a new recording; without this the
    // panel stayed blocked until its WebSocket closed.
    function release(entry) {
        if (sessions.get(entry.church) === entry) sessions.delete(entry.church);
        void dispose(entry);
    }
    function start(church, owner) {
        const entry = { church, owner, id: randomUUID(), remote: null, packet: 0, nextBatch: 0,
            nextUnit: 0, lanes: new Map(), recent: [], failed: false, final: false, finalQueued: false,
            input: Promise.resolve(), sourceReceivedMs: 0,
            originMs: null, originUncertaintyMs: null,
            // server arrival of each source packet and units already measured (admin chart).
            arrivals: [], measured: new Set() };
        sessions.set(church, entry); // Reserve synchronously, before any await.
        known.set(entry.id, church);
        if (known.size > 64) known.delete(known.keys().next().value);
        entry.remote = entry.id; // Known even when a create response is lost; no blind replacement session.
        entry.created = api('/create', { source_session_id: entry.id }).then(result => {
            if (result.scheduler !== 'A' || result.baseline !== 'barnaba-2.0') throw Error('Unexpected runtime');
            entry.remote = result.session;
            publish(church, { type: 'normal_audio_begin', session: entry.id, baseline: result.baseline });
            entry.poll = poll(entry).catch(error => fail(entry, error));
        }).catch(error => { fail(entry, error); throw error; });
        return entry;
    }
    // One lane per listened language: own order, phone numbering, translation queue and ready audio.
    // Phone numbering is given at emission, so a skipped unit leaves no hole for the player.
    function lane(entry, language) {
        let value = entry.lanes.get(language);
        if (!value) {
            value = { language, order: 0, nextOrder: 0, nextEmit: 0, readyTotal: 0, slots: new Map(),
                batch: null, batchAudio: false, batchSeen: 0, lastBatch: -1,
                mt: new Set(), runningMt: 0, mtWaiters: [],
                tts: new Set(), runningTts: 0, ttsWaiters: [], failedBatches: 0, notified: false };
            entry.lanes.set(language, value);
            log({ stage: 'normal_audio_lane', session: entry.id, language, from_unit: entry.nextUnit });
        }
        return value;
    }
    // Up to 3 attempts (pauses 0.5 s and 1.5 s). A repeated paid request may cost twice;
    // the phone still receives one result.
    async function attempt(entry, language, step, detail, action) {
        for (let number = 1; ; number++) {
            try { return await action(); }
            catch (error) {
                if (error instanceof FinalStepError || error.name === 'FinalStepError' || number >= 3 || entry.failed) throw error;
                log({ stage: 'normal_audio_retry', session: entry.id, language, step, attempt: number,
                    reason: String(error.message), ...detail });
                await wait(number === 1 ? 500 : 1500);
            }
        }
    }
    function lost(entry, current) {
        current.failedBatches++;
        if (current.failedBatches < 5 || current.notified) return;
        current.notified = true;
        publish(entry.church, { type: 'normal_audio_notice', session: entry.id, language: current.language,
            message: UNAVAILABLE[current.language] ?? UNAVAILABLE.en });
        log({ stage: 'normal_audio_lane_unavailable', session: entry.id, language: current.language });
    }
    function settle(entry, current, order, unit) {
        current.slots.set(order, unit);
        if (unit && !unit.skipped) {
            current.readyTotal++;
            publish(entry.church, { type: 'normal_audio_depth', session: entry.id, language: current.language,
                readyTotal: current.readyTotal });
        }
        while (current.slots.has(current.nextOrder)) {
            const ready = current.slots.get(current.nextOrder);
            current.slots.delete(current.nextOrder++);
            if (ready.batch !== current.batch) { current.batch = ready.batch; current.batchAudio = false; current.batchSeen = 0; }
            current.batchSeen++;
            if (!ready.skipped && !entry.failed) { current.batchAudio = true; current.failedBatches = 0; current.notified = false; }
            if (current.batchSeen === ready.batch_size && !current.batchAudio) lost(entry, current);
            if (ready.skipped || entry.failed) continue; // Skipped unit: the next one plays.
            const { audio: byVoice, ...rest } = ready;
            const sequence = current.nextEmit++;
            // The message carries the first voice; a voice-aware publish picks each phone's voice from byVoice.
            const [first] = Object.keys(byVoice);
            publish(entry.church, { type: 'normal_audio_chunk', session: entry.id, ...rest, sequence,
                language: current.language, voice: first, audioBase64: byVoice[first],
                sourceOriginMs: entry.originMs, clockUncertaintyMs: entry.originUncertaintyMs }, byVoice);
            log({ stage: 'normal_audio_emitted', session: entry.id, language: current.language, unit: rest.id,
                sequence, source_sequence: rest.source_sequence, source_start_ms: rest.source_start_ms,
                voices: Object.keys(byVoice), at_ms: Date.now() });
            measure(entry, rest);
        }
    }
    // one latency sample per source unit, at its first emission in any language.
    // Later languages and catch-up replays of the same unit are not measured again.
    // Received = arrival of the packet holding the sentence end; captured = needs broadcaster clock sync.
    function measure(entry, unit) {
        try {
            const end = unit.source_end_ms;
            if (!Number.isFinite(end) || entry.measured.has(unit.id)) return;
            const packet = entry.arrivals.find(item => end > item.fromMs && end <= item.toMs);
            if (!packet) return;
            entry.measured.add(unit.id);
            Promise.resolve(latency(entry.church, { session: entry.id, unit: unit.id,
                receivedAtMs: packet.receivedAtMs,
                capturedAtMs: entry.originMs !== null ? entry.originMs + end : null })).catch(() => {});
        } catch { /* Latency telemetry must never change the session. */ }
    }
    function skip(entry, current, order, unit, step, error) {
        log({ stage: 'normal_audio_skip', session: entry.id, language: current.language, step,
            unit: unit.id, source_sequence: unit.source_sequence, reason: String(error.message) });
        if (!current.slots.has(order) && order >= current.nextOrder) {
            settle(entry, current, order, { skipped: true, batch: unit.batch, batch_size: unit.batch_size });
        }
    }
    function synth(entry, current, order, unit) {
        const job = (async () => {
            while (current.runningTts >= 2) await new Promise(resolve => current.ttsWaiters.push(resolve));
            if (entry.failed) return;
            current.runningTts++;
            try {
                // As in the existing path: one synthesis per voice chosen by the listening phones,
                // each phone receives its own voice. Nobody listening: the existing default voice (male).
                const chosen = [...new Set(voices(entry.church, current.language))].filter(v => v === 'male' || v === 'female');
                const genders = chosen.length ? chosen : ['male'];
                const audio = {};
                await Promise.all(genders.map(async gender => {
                    try {
                        audio[gender] = await attempt(entry, current.language, 'tts', { unit: unit.id, voice: gender }, async () => {
                            const result = await synthesize(unit.translation_text, gender, current.language);
                            if (typeof result !== 'string' || !result) throw Error('Empty synthesized audio');
                            return result;
                        });
                        evidence(r => r.mp3(entry.id, unit.id, audio[gender], gender, current.language));
                    } catch (error) {
                        log({ stage: 'normal_audio_skip', session: entry.id, language: current.language, step: 'tts',
                            unit: unit.id, voice: gender, reason: String(error.message) });
                    }
                }));
                if (entry.failed) return;
                const byVoice = Object.fromEntries(genders.filter(gender => audio[gender]).map(gender => [gender, audio[gender]]));
                settle(entry, current, order, Object.keys(byVoice).length ? { ...unit, audio: byVoice }
                    : { skipped: true, batch: unit.batch, batch_size: unit.batch_size });
            } finally {
                current.runningTts--;
                current.ttsWaiters.shift()?.();
            }
        })();
        current.tts.add(job);
        job.catch(error => skip(entry, current, order, unit, 'tts', error)).finally(() => current.tts.delete(job));
    }
    // Up to 2 batches of one language are translated at the same time (16.11.2026): one batch waiting
    // for a repeat no longer holds back the following ones. The phone order is kept by settle().
    // from: source sentence the phone was playing before a language switch; earlier units of the batch
    // were already heard in the old language and are not spoken again.
    function translateBatch(entry, current, batch, units, from = null) {
        const orders = units.map(() => current.order++);
        current.lastBatch = batch.sequence;
        const job = (async () => {
            while (current.runningMt >= 2) await new Promise(resolve => current.mtWaiters.push(resolve));
            current.runningMt++;
            try { await translateUnits(entry, current, batch, units, orders, from); }
            finally { current.runningMt--; current.mtWaiters.shift()?.(); }
        })().catch(error => {
            log({ stage: 'normal_audio_lane_error', session: entry.id, language: current.language,
                batch: batch.sequence, reason: String(error?.message ?? error) });
            units.forEach((unit, i) => skip(entry, current, orders[i], unit, 'lane', error));
        });
        current.mt.add(job);
        job.finally(() => current.mt.delete(job));
    }
    async function translateUnits(entry, current, batch, units, orders, from) {
        if (entry.failed) return;
        // Approved liturgical phrases (existing path memory): a whole unit is replaced by the approved
        // translation; a phrase inside a longer unit is required in the translation request.
        const matches = units.map(unit => { try { return liturgy(unit.de_text, current.language); }
            catch (error) { log({ stage: 'normal_audio_liturgy_error', session: entry.id, reason: String(error.message) }); return null; } });
        const hints = matches.filter(match => match && !match.whole);
        let result;
        try {
            // A repetition loop (answer cut at the limit) is repeated once with temperature 0.3:
            // the same request at temperature 0 loops again. A second loop skips the batch.
            let loops = 0;
            result = await attempt(entry, current.language, 'mt', { batch: batch.sequence }, async () => {
                let value;
                try { value = await translate(batch.request, current.language, hints,
                    { church: entry.church, ...(loops ? { varied: true } : {}) }); }
                catch (error) {
                    if (error?.name === 'ModelLoopError' && ++loops >= 2) throw new FinalStepError(error.message);
                    throw error;
                }
                if (value.selected_count !== batch.request.candidates[0].count ||
                    !Array.isArray(value.translations) || value.translations.length !== units.length ||
                    value.translations.some(text => typeof text !== 'string' || !text.trim())) {
                    throw new FinalStepError('Translation differs from frozen source');
                }
                return value;
            });
        } catch (error) {
            units.forEach((unit, i) => skip(entry, current, orders[i], unit, 'mt', error));
            return;
        }
        for (let i = 0; i < units.length; i++) {
            if (from !== null && units[i].source_sequence < from) {
                settle(entry, current, orders[i], { skipped: true, heard: true, batch: units[i].batch, batch_size: units[i].batch_size });
                continue;
            }
            let text = result.translations[i];
            if (matches[i]) log({ stage: 'normal_audio_liturgy_hit', session: entry.id, language: current.language,
                unit: units[i].id, phrase: matches[i].phrase, match: matches[i].match, whole: Boolean(matches[i].whole) });
            if (matches[i]?.whole) text = matches[i].translation;
            if (record) log({ stage: 'normal_audio_unit_text', session: entry.id, language: current.language,
                unit: units[i].id, sequence: units[i].source_sequence, boundary: units[i].boundary,
                source_start_ms: units[i].source_start_ms, source_end_ms: units[i].source_end_ms,
                asr_request_id: units[i].asr_request_id, de_text: units[i].de_text,
                text, model_text: result.translations[i], ...(current.language === 'pl' ? { pl_text: text } : {}) });
            synth(entry, current, orders[i], { ...units[i], translation_text: text });
        }
    }
    function acceptBatch(entry, batch) {
        if (batch.sequence !== entry.nextBatch++) throw Error('Non-contiguous frozen batches');
        const units = batch.units.map(unit => ({ ...unit, source_sequence: entry.nextUnit++,
            batch: batch.sequence, batch_size: batch.units.length }));
        entry.recent.push({ batch, units, at: Date.now() });
        if (entry.recent.length > 12) entry.recent.shift();
        // Only languages somebody listens to now. A language that joins later starts with the latest batch
        // when it is recent (catchUp), otherwise with the next one.
        for (const language of new Set(languages(entry.church))) translateBatch(entry, lane(entry, language), batch, units);
    }
    // When switching languages,
    // a language that has not translated the latest batch starts at once. With a position from the phone
    // it starts from the batch holding that sentence, at most 20 s back; without it from the
    // latest batch, if it is at most 10 s old. Batches this language already has are never repeated.
    function catchUp(entry, language, from = null) {
        if (entry.failed || !entry.recent.length) return;
        if (!new Set(languages(entry.church)).has(language)) return;
        const now = Date.now();
        const latest = entry.recent.at(-1);
        let start = now - latest.at <= CATCH_UP_MS ? latest : null;
        if (Number.isSafeInteger(from)) {
            const holding = entry.recent.find(item => now - item.at <= RESUME_MS &&
                item.units.some(unit => unit.source_sequence >= from));
            if (holding) start = holding;
        }
        if (!start) return;
        const current = lane(entry, language);
        const chosen = entry.recent.filter(item => item.batch.sequence >= start.batch.sequence &&
            item.batch.sequence > current.lastBatch);
        if (!chosen.length) return;
        log({ stage: 'normal_audio_catch_up', session: entry.id, language, from,
            batches: chosen.map(item => item.batch.sequence), age_ms: now - chosen[0].at });
        for (const item of chosen) translateBatch(entry, current, item.batch, item.units, Number.isSafeInteger(from) ? from : null);
    }
    async function poll(entry) {
        while (!entry.failed) {
            const result = await api(`/${entry.remote}/status?after=${entry.nextBatch - 1}`, undefined, 'GET');
            for (const batch of result.batches) acceptBatch(entry, batch);
            if (result.speech_heard && !entry.speech) {
                const remainingMs = speechRemainingMs(result.speech_heard);
                entry.speech = { at: Date.now(), remainingMs };
                log({ stage: 'normal_audio_speech', session: entry.id, remaining_ms: remainingMs,
                    speech_start_sample: result.speech_heard.speech_start_sample });
                if (remainingMs !== null) publish(entry.church, { type: 'normal_audio_speech', session: entry.id, remainingMs });
            }
            if (result.drained) {
                for (const current of entry.lanes.values()) await Promise.all([...current.mt]);
                for (const current of entry.lanes.values()) await Promise.all([...current.tts]);
                log({ stage: 'normal_audio_tail_audit', session: entry.id,
                    status: result.result_status, remaining_speech_s: result.remaining_speech_s,
                    unrecovered_gap_requests: result.unrecovered_gaps });
                if (!entry.failed) for (const current of entry.lanes.values()) publish(entry.church, {
                    type: 'normal_audio_end', session: entry.id, language: current.language,
                    unitCount: current.nextEmit, unrecoveredGaps: result.unrecovered_gaps,
                    resultStatus: result.result_status, remainingSpeechS: result.remaining_speech_s });
                await dispose(entry, true);
                return;
            }
            await wait(100);
        }
    }
    return {
        handles: church => config.enabled && typeof church === 'string' && church.length > 0,
        acceptsTelemetry: (church, id) => known.get(id) === church,
        // Called when a phone or the panel recorder subscribes to a language.
        listenerHandshake(church, language = 'pl', from = null) {
            const entry = sessions.get(church);
            const current = entry?.lanes.get(language);
            const position = { firstSequence: current?.nextEmit ?? 0, readyTotal: current?.readyTotal ?? 0 };
            // A phone subscribing after the first speech still gets the bar with the time left.
            if (entry?.speech && entry.speech.remainingMs !== null)
                position.speechRemainingMs = Math.max(0, entry.speech.remainingMs - (Date.now() - entry.speech.at));
            if (entry) catchUp(entry, language, from);
            return entry && !entry.failed ? { type: 'normal_audio_begin', language, session: entry.id,
                baseline: 'barnaba-2.0', ...position } : null;
        },
        async feed(church, owner, data, clockSync) {
            const receivedAtMs = Date.now(); // before any wait (Whisper create, earlier packets).
            let entry = sessions.get(church);
            if (entry && entry.owner !== owner) throw Error('Previous source is still draining');
            if (entry?.failed) { release(entry); entry = null; }
            if (entry?.finalQueued) {
                // A repeated empty final changes nothing; any audio is refused without failing the drain.
                if (data.length <= 16 && data.length >= 4 && data.readUInt32LE(0) & 1) return;
                throw new SourceBusyError('Previous recording is still finishing');
            }
            let packet;
            try { packet = decodeSourceFrame(data); }
            catch (error) { if (entry) fail(entry, error); throw error; }
            if (!entry) entry = start(church, owner);
            if (packet.final) entry.finalQueued = true; // Synchronous: the next packet sees it before any await.
            entry.input = entry.input.then(async () => {
                await entry.created;
                if (entry.failed || entry.final) throw Error('Source already closed or failed');
                const fromMs = entry.sourceReceivedMs;
                entry.sourceReceivedMs += packet.audio.length / packet.sample_rate * 1000;
                if (entry.sourceReceivedMs > fromMs) entry.arrivals.push({ fromMs, toMs: entry.sourceReceivedMs, receivedAtMs });
                if (entry.originMs === null && packet.audio.length && clockSync?.synced &&
                    Number.isFinite(packet.capturedEndMs)) {
                    entry.originMs = packet.capturedEndMs - clockSync.offset - entry.sourceReceivedMs;
                    // Includes batching, main-thread and device latency: this is an estimate only.
                    entry.originUncertaintyMs = null;
                }
                entry.final = packet.final;
                await api(`/${entry.remote}/packet`, { sequence: entry.packet++, ...packet });
                evidence(r => r.pcm(entry.id, packet.audio));
            });
            try { await entry.input; } catch (error) { fail(entry, error); throw error; }
        },
        // asked by the panel before each recording. 'busy' = the previous recording of this
        // church is still being translated; the panel keeps the new audio and asks again.
        recordingState(church, owner) {
            const entry = sessions.get(church);
            if (!entry) return 'ready';
            if (entry.failed) { release(entry); return 'ready'; }
            if (entry.owner !== owner || entry.finalQueued) return 'busy';
            return 'ready';
        },
        async close(church, owner) {
            const entry = sessions.get(church);
            if (!entry || entry.owner !== owner) return;
            try {
                await entry.input;
                await entry.created;
                if (!entry.final && !entry.failed) {
                    entry.final = true;
                    await api(`/${entry.remote}/packet`, { sequence: entry.packet++, audio: [], sample_rate: 16000, final: true });
                }
                await entry.poll;
            } catch (error) { fail(entry, error); }
            finally {
                await dispose(entry, true);
            }
        },
    };
}
