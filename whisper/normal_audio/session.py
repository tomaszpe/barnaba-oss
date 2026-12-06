"""Accumulate 16 kHz PCM and publish stable source segments for translation."""
import asyncio
from hashlib import sha256
import time
from types import SimpleNamespace

import numpy as np

from .frozen import SegmentCommitter, epoch
from .provider import fixed_request
from .source import quiet_frames, speech_between
from .windows import PACKET, RATE

SKIP_PAD = RATE  # Audio kept before the first VAD speech when music or silence is skipped.
NO_TEXT_LIMIT = 10 * RATE  # Longest input kept for VAD speech that Whisper already returned empty.
NO_TEXT_MARGIN = 2 * RATE  # Audio Whisper must have heard after such speech before it is dropped.


class LiveSession(SegmentCommitter):
    def __init__(self, recognize, detect, *, maximum_samples=3600 * RATE):
        self.recognize, self.detect = recognize, detect
        self.maximum_samples = maximum_samples
        self.variant = "A"  # Source windows are processed in arrival order.
        self.pcm, self.quiet = bytearray(), np.array([], dtype=bool)
        self.total = maximum_samples + 1  # Only an explicit end of input may flush the tail.
        self.arrived = self.frontier = self.active = 0
        self.latest = -1
        self.scheduler = SimpleNamespace(frontier=0)
        self.calls, self.units, self.committed, self.gaps = [], [], [], []
        self.translation_tasks, self.audio_tasks = [], []
        self.speech_tasks, self.normal_committed = {}, set()
        self.background_failed = False
        self.condition, self.decision_lock, self.vad_lock = asyncio.Condition(), asyncio.Lock(), asyncio.Lock()
        self.signal = asyncio.Event()
        self.closed = False
        self.outbox = []
        self.origin_ms = epoch()
        self.worker = None
        self.recognition_jobs, self.detector_jobs, self.speech_jobs = [], [], []
        self.remaining_speech_s, self.result_status = None, 'RUNNING'
        # First Whisper text of the session: the phone shows the countdown bar only from here on.
        self.speech_heard = None
        # Whisper inputs that returned no text at all: VAD speech inside them was a cough or a sung word.
        self.no_text = []

    async def push(self, pcm, final=False):
        if self.closed or self.background_failed:
            raise RuntimeError("Session closed or failed; source was not appended")
        if len(pcm) % 2 or len(self.pcm) + len(pcm) > 2 * self.maximum_samples:
            raise ValueError("Invalid PCM16 or session duration limit")
        self.pcm.extend(pcm)
        complete_frames = len(self.pcm) // 640
        old_frames = len(self.quiet)
        if complete_frames > old_frames:
            self.quiet = np.concatenate((self.quiet,
                quiet_frames(bytes(self.pcm[old_frames * 640:complete_frames * 640]))))
        async with self.condition:
            self.closed = final
            self.arrived = len(self.pcm) // 2 if final else len(self.pcm) // (2 * PACKET) * PACKET
            if final:
                self.total = len(self.pcm) // 2
            self.condition.notify_all()
        if self.worker is None:
            self.worker = asyncio.create_task(self.run())

    async def wait_audio(self, end):
        packet = ((end + PACKET - 1) // PACKET) * PACKET
        async with self.condition:
            await self.condition.wait_for(lambda: self.arrived >= packet or self.closed or self.background_failed)

    async def speech(self, start, end):
        async with self.vad_lock:
            job = asyncio.create_task(self.detect(bytes(self.pcm[2 * start:2 * end]), start))
            self.detector_jobs.append(job)
            return await asyncio.shield(job)

    async def raw_transcribe(self, _bridge, start, end, index, extension=False, eligible_at=None):
        if not 0 < end - start <= 30 * RATE:
            raise RuntimeError("Input outside 30 s; unresolved source is retained")
        data = bytes(self.pcm[2 * start:2 * end])
        row = {"request": len(self.calls) + 1, "input_start": start, "input_end": end,
               "frontier_at_send": self.frontier, "window": index, "extension": extension,
               "input_sha256": sha256(data).hexdigest(), "sent_at_ms": epoch()}
        self.calls.append(row)
        speech = asyncio.create_task(self.speech(start, end))
        self.speech_tasks[row["request"]] = speech
        self.speech_jobs.append(speech)
        job = asyncio.create_task(self.recognize(data))
        self.recognition_jobs.append(job)
        row["response"] = await asyncio.shield(job)
        row["received_at_ms"] = epoch()
        if not str(row["response"].get("text") or "").strip():
            self.no_text.append((start, end))
        if self.speech_heard is None and str(row["response"].get("text") or "").strip():
            # Speech start = first recognized word (Whisper time within this input), not earlier music.
            words = [s["start"] for s in row["response"].get("segments") or [] if str(s.get("text") or "").strip()]
            speech = start + round(min(words, default=0) * RATE)
            self.speech_heard = {"request": row["request"], "speech_start_sample": min(speech, end),
                                 "arrived_sample": self.arrived, "at_ms": row["received_at_ms"]}

        return row

    async def translate_frozen(self, row, words, boundary, units):
        # Gateway performs the accepted fixed translation; this outbox is never destructively polled.
        mode = "OPEN_CLAUSE" if boundary.kind in ("open_clause", "end_of_source") else "FIXED"
        self.outbox.append({"sequence": len(self.outbox), "units": units,
            "request": fixed_request(boundary, words, row["response"]["text"],
                                     f"A-{row['request']}-fixed", mode)})

    async def gated_request(self, end, index, extension=False):
        """Send [start, end] to Whisper only when VAD finds speech after the frontier.

        Audio without VAD speech (music before the sermon, a song, a long pause) moves the
        frontier forward instead of growing the next window; Whisper never receives it.
        """
        while True:
            async with self.decision_lock:
                self.check_background_failures()
                if end <= self.frontier or index < self.latest:
                    return "stale"
                previous = self.frontier
            # VAD runs outside decision_lock so the other lane can keep committing.
            spans = await self.speech(previous, end)
            async with self.decision_lock:
                self.check_background_failures()
                if end <= self.frontier or index < self.latest:
                    return "stale"
                if self.frontier != previous:
                    continue  # The other lane froze a boundary meanwhile; evaluate again.
                live = [(max(previous, a), b) for a, b in spans if b > previous and a < end and b > a]
                first = min((a for a, _ in live), default=None)
                self.no_text = [(s, e) for s, e in self.no_text if e > previous]
                ignored = []
                if first is not None and end - (first - SKIP_PAD) > NO_TEXT_LIMIT:
                    # A cough or one sung word in the music: Whisper heard it with 2 s after it and returned
                    # nothing. Keeping it would grow the input past 30 s and stop the session.
                    ignored = [(a, b) for a, b in live
                               if any(s <= a and b <= e - NO_TEXT_MARGIN for s, e in self.no_text)]
                    first = min((a for a, b in live if (a, b) not in ignored), default=None)
                # Keep 1 s before the first VAD speech: Silero can place the onset late.
                safe = max(previous, (end if first is None else first) - SKIP_PAD)
                if safe > previous:
                    gap = {"kind": "vad_no_text" if ignored else "vad_silence", "start": previous, "end": safe}
                    if ignored:
                        gap["ignored_speech"] = [[int(a), int(b)] for a, b in ignored]
                    self.gaps.append(gap)
                    self.frontier = self.scheduler.frontier = safe

                if first is None:
                    return "vad_silence"
                start = self.frontier if safe > previous else min(index * 7 * RATE, self.frontier)
                break
        # decision_lock is released here: apply_response acquires it.
        return await self.request_with_retry(None, start, end, index, extension, epoch())

    async def lane(self, parity):
        index = parity
        while True:
            nominal_end = (index * 7 + 8) * RATE
            await self.wait_audio(nominal_end)
            self.check_background_failures()
            if self.closed and index * 7 * RATE >= self.total:
                return
            end = min(self.total, nominal_end)
            outcome = await self.gated_request(end, index)
            if outcome == "no_boundary" and end < self.total:
                extended = end + RATE
                await self.wait_audio(extended)
                extended = min(self.total, extended)
                if extended > end:
                    await self.gated_request(extended, index, True)
            index += 2

    async def run(self):
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self.lane(0))
                tasks.create_task(self.lane(1))
            await asyncio.gather(*self.translation_tasks)
            await self.drain_jobs()
            # Check for unprocessed speech after the last packet.
            self.remaining_speech_s = speech_between(await self.speech(0, self.total), self.frontier, self.total)
            unresolved = any(row.get('unrecovered_leading_gap') for row in self.calls)
            self.result_status = ('FAILED_UNRECOVERED_GAP' if unresolved else
                                  ('GENERATED' if self.remaining_speech_s < .5 else 'FAILED_REMAINING_SPEECH'))

        except BaseException:
            self.background_failed = True
            async with self.condition:
                self.condition.notify_all()
            # Cancellation must not release the session while a GPU executor call is still running.
            await self.drain_jobs()
            await asyncio.gather(*self.translation_tasks, return_exceptions=True)

            raise

    async def drain_jobs(self):
        # A speech task waiting for vad_lock may not have created its detector job yet.
        await asyncio.gather(*self.speech_jobs, return_exceptions=True)
        await asyncio.gather(*self.recognition_jobs, *self.detector_jobs, return_exceptions=True)

    def status(self, after=-1):
        if self.worker and self.worker.done() and not self.worker.cancelled():
            # Retrieve errors so failure cannot masquerade as an empty, healthy queue.
            self.worker.result()
        return {"batches": [batch for batch in self.outbox if batch["sequence"] > after],
                "source_closed": self.closed, "drained": bool(self.worker and self.worker.done()),
                "frontier_sample": self.frontier,
                "result_status": self.result_status, "remaining_speech_s": self.remaining_speech_s, "speech_heard": self.speech_heard,
                "unrecovered_gaps": [row["request"] for row in self.calls
                    if row.get("unrecovered_leading_gap") or row.get("unrecovered_hidden_speech")]}
