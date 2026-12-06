import asyncio
import unittest

import numpy as np

from normal_audio.session import LiveSession
from normal_audio.windows import RATE


def runs(mask):
    edges = np.flatnonzero(np.diff(
        np.r_[False, mask, False].astype(np.int8)
    ))
    return list(zip(edges[::2], edges[1::2]))


class SessionVADTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, voices):
        clock = 0
        finished = False
        tick = asyncio.Condition()
        requests = []
        emissions = []
        seen = 0

        async def detect(pcm, offset):
            end = offset + len(pcm) // 2
            # Silero reports each real onset 400 ms late.
            return [
                (max(offset, round((a + .4) * RATE)), min(end, b * RATE))
                for a, b in voices
                if min(end, b * RATE) >
                   max(offset, round((a + .4) * RATE))
            ]

        async def recognize(pcm):
            samples = np.frombuffer(pcm, dtype="<i2")
            regions = runs(samples < 0)
            self.assertTrue(regions, "Silence/music reached Whisper")
            requests.append(len(samples) / RATE)

            deadline = clock + .5 * len(samples) / RATE + .5
            async with tick:
                await tick.wait_for(lambda: finished or clock >= deadline)

            segments = []
            for a, b in regions:
                for start in range(a, b, RATE // 4):
                    segments.append({
                        "text": " Amen.",
                        "start": start / RATE,
                        "end": min(start + RATE // 4, b) / RATE,
                    })
            return {
                "text": "".join(s["text"] for s in segments),
                "segments": segments,
            }

        session = LiveSession(
            recognize, detect
        )
        total = max(b for _, b in voices) + 30
        try:
            for second in range(total):
                clock = second + 1
                speaking = any(a <= second < b for a, b in voices)
                pcm = np.full(
                    RATE, -2000 if speaking else 2000, dtype="<i2"
                ).tobytes()
                await session.push(pcm)
                async with tick:
                    tick.notify_all()

                for _ in range(50):
                    await asyncio.sleep(0)

                session.status()  # Surface worker failures immediately.
                for batch in session.outbox[seen:]:
                    for unit in batch["units"]:
                        emissions.append((clock, unit))
                seen = len(session.outbox)

            finished = True
            async with tick:
                tick.notify_all()
            await session.push(b"", final=True)
            await asyncio.wait_for(session.worker, 5)

            self.assertEqual(session.result_status, "GENERATED")
            self.assertEqual(session.remaining_speech_s, 0)
            self.assertLessEqual(max(requests), 30)
            self.assertTrue(session.gaps)

            for onset, stop in voices:
                emitted, unit = next(
                    (at, unit) for at, unit in emissions
                    if onset <= unit["source_start_ms"] / 1000 < stop
                )
                self.assertLessEqual(emitted - onset, 18)
                # The first word must survive late VAD onset.
                self.assertEqual(
                    unit["words"][0]["start_sample"], onset * RATE
                )
                self.assertGreaterEqual(
                    unit["owned_start"], (onset - 1) * RATE
                )
                self.assertLessEqual(
                    unit["owned_start"],
                    unit["words"][0]["start_sample"],
                )

            for row in session.calls:
                if "committed_end" in row:
                    self.assertIn("G8_raw_accounting", row)
        finally:
            if session.worker and not session.worker.done():
                session.worker.cancel()
                await asyncio.gather(
                    session.worker, return_exceptions=True
                )

    async def test_music_before_sermon(self):
        for seconds in (11, 120, 300):
            with self.subTest(seconds=seconds):
                await self.exercise([(seconds, seconds + 2)])

    async def test_music_between_speech(self):
        await self.exercise([(2, 4), (44, 46)])

    async def test_only_music_never_calls_whisper(self):
        async def recognize(_):
            self.fail("Whisper must not receive music")

        async def detect(_, offset):
            return []

        session = LiveSession(
            recognize, detect
        )
        pcm = np.full(300 * RATE, 2000, dtype="<i2").tobytes()
        await session.push(pcm, final=True)
        await asyncio.wait_for(session.worker, 5)
        self.assertEqual(session.calls, [])
        self.assertEqual(session.result_status, "GENERATED")
        self.assertEqual(session.remaining_speech_s, 0)

    async def test_unrecognized_speech_is_not_discarded(self):
        async def recognize(_):
            return {"text": "", "segments": []}

        async def detect(pcm, offset):
            end = offset + len(pcm) // 2
            a, b = max(offset, RATE), min(end, 2 * RATE)
            return [(a, b)] if b > a else []

        session = LiveSession(
            recognize, detect
        )
        await session.push(bytes(4 * RATE * 2), final=True)
        await asyncio.wait_for(session.worker, 5)
        self.assertEqual(
            session.result_status, "FAILED_UNRECOVERED_GAP"
        )
        self.assertAlmostEqual(session.remaining_speech_s, 1)
        self.assertLessEqual(session.frontier, RATE)

    async def test_speech_from_start_is_not_gated(self):
        # Case of the 19:44 test: speech almost immediately, nothing may be skipped.
        requests = []

        async def recognize(pcm):
            requests.append(len(pcm) // 2)
            return {"text": "", "segments": []}

        async def detect(pcm, offset):
            end = offset + len(pcm) // 2
            return [(offset, end)] if end > offset else []

        session = LiveSession(recognize, detect)
        await session.push(bytes(16 * RATE * 2), final=True)
        await asyncio.wait_for(session.worker, 5)
        self.assertEqual(session.gaps, [])
        self.assertEqual(session.calls[0]["input_start"], 0)


if __name__ == "__main__":
    unittest.main()
