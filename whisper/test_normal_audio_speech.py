import asyncio
import unittest

import numpy as np

from normal_audio.session import LiveSession
from normal_audio.windows import RATE


def runs(mask):
    edges = np.flatnonzero(np.diff(np.r_[False, mask, False].astype(np.int8)))
    return list(zip(edges[::2], edges[1::2]))


class SpeechHeardTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, voices, noise=()):
        """voices: speech the recognizer turns into text; noise: VAD speech without text."""
        clock, finished, seen = 0, False, 0
        tick = asyncio.Condition()
        emissions, heard_at = [], None

        async def detect(pcm, offset):
            end = offset + len(pcm) // 2
            return [(max(offset, round((a + .4) * RATE)), min(end, b * RATE))
                    for a, b in [*voices, *noise] if min(end, b * RATE) > max(offset, round((a + .4) * RATE))]

        async def recognize(pcm):
            samples = np.frombuffer(pcm, dtype="<i2")
            deadline = clock + .5 * len(samples) / RATE + .5
            async with tick:
                await tick.wait_for(lambda: finished or clock >= deadline)
            segments = [{"text": " Amen.", "start": s / RATE, "end": min(s + RATE // 4, b) / RATE}
                        for a, b in runs(samples < 0) for s in range(a, b, RATE // 4)]
            return {"text": "".join(s["text"] for s in segments), "segments": segments}

        session = LiveSession(recognize, detect)
        total = max(b for _, b in [*voices, *noise]) + 30
        try:
            for second in range(total):
                clock = second + 1
                speaking = any(a <= second < b for a, b in voices)
                await session.push(np.full(RATE, -2000 if speaking else 2000, dtype="<i2").tobytes())
                async with tick:
                    tick.notify_all()
                for _ in range(50):
                    await asyncio.sleep(0)
                status = session.status()
                if heard_at is None and status["speech_heard"]:
                    heard_at = clock
                for batch in session.outbox[seen:]:
                    emissions.extend((clock, unit) for unit in batch["units"])
                seen = len(session.outbox)
            finished = True
            async with tick:
                tick.notify_all()
            await session.push(b"", final=True)
            await asyncio.wait_for(session.worker, 5)
        finally:
            if session.worker and not session.worker.done():
                session.worker.cancel()
                await asyncio.gather(session.worker, return_exceptions=True)
        return session, heard_at, emissions

    async def test_music_then_speech(self):
        for music in (11, 120):
            with self.subTest(music=music):
                session, heard_at, emissions = await self.exercise([(music, music + 4)])
                heard = session.speech_heard
                self.assertIsNotNone(heard)
                # Not during music: start of the detected speech, at most the 400 ms VAD delay late.
                self.assertGreaterEqual(heard["speech_start_sample"], music * RATE)
                self.assertLessEqual(heard["speech_start_sample"], (music + 1) * RATE)
                self.assertGreaterEqual(heard["arrived_sample"], heard["speech_start_sample"])
                # Known before the first sentence is emitted, and the remainder of 18 s is not negative.
                first_emission = emissions[0][0]
                self.assertLessEqual(heard_at, first_emission)
                elapsed = (heard["arrived_sample"] - heard["speech_start_sample"]) / RATE
                self.assertLess(elapsed, 18)
                self.assertGreater(heard_at, music)

    async def test_vad_noise_without_text_does_not_move_speech_start_back(self):
        # A cough at 30 s gives VAD speech but no text; the bar must count from the sermon at 40 s.
        session, heard_at, _ = await self.exercise([(40, 44)], noise=[(30, 31)])
        self.assertGreaterEqual(session.speech_heard["speech_start_sample"], 40 * RATE)
        self.assertGreater(heard_at, 40)

    async def test_cough_in_music_does_not_stop_the_session(self):
        # vg1 gap: a cough at 5 s (VAD speech, no text), music until 40 s. Before the fix every input
        # started at 4 s and the session stopped with "Input outside 30 s"; a cough 10-25 s before the sermon
        # delayed the first sentence to 21-29 s.
        for cough, sermon in ((5, 40), (5, 120), (20, 40), (25, 40), (30, 40), (35, 40)):
            with self.subTest(cough=cough, sermon=sermon):
                session, heard_at, emissions = await self.exercise([(sermon, sermon + 4)], noise=[(cough, cough + 1)])
                # The session ends normally (a cough Whisper never heard in full may stay in the evidence
                # as unrecognized speech: FAILED_UNRECOVERED_GAP is a label, not a stopped session).
                self.assertIn(session.result_status, ("GENERATED", "FAILED_UNRECOVERED_GAP"))
                self.assertTrue(any(sermon * 1000 <= u["source_start_ms"] for _, u in emissions))
                self.assertLessEqual(max(r["input_end"] - r["input_start"] for r in session.calls), 30 * RATE)
                self.assertGreaterEqual(session.speech_heard["speech_start_sample"], sermon * RATE)
                self.assertLessEqual(emissions[0][0] - sermon, 18)
                if sermon - cough > 10:
                    self.assertTrue(any(g.get("kind") == "vad_no_text" for g in session.gaps))

    async def test_only_music_reports_nothing(self):
        async def recognize(_):
            self.fail("Whisper must not receive music")

        async def detect(_, offset):
            return []

        session = LiveSession(recognize, detect)
        await session.push(np.full(120 * RATE, 2000, dtype="<i2").tobytes(), final=True)
        await asyncio.wait_for(session.worker, 5)
        self.assertIsNone(session.status()["speech_heard"])


if __name__ == "__main__":
    unittest.main()
