import asyncio
import time
from hashlib import sha256
from .decision import prepare, covered_until, hidden_speech, select_boundary
from .source import response_words
from .windows import RATE, assert_complete, assert_raw_complete, sentence_groups, suffix_diagnostics
def epoch(): return time.time_ns() / 1e6

class SegmentCommitter:
    async def apply_response(self, row):
        while True:
            async with self.decision_lock:
                start, end, index = row['input_start'], row['input_end'], row['window']
                if self.variant == 'B' and row['extension'] and index in self.normal_committed:
                    row['decision'] = 'skipped_normal_committed'
                    return 'skipped_normal_committed'
                if not start <= self.frontier < end or (self.variant != 'C' and index < self.latest):
                    row['decision'] = 'stale'
                    return 'stale'
                decision = await self.decide(row)
                self.signal.set()
                return decision

    def retry_start(self, row, start):
        """At most one repeat, only with a different input that fits the 30 s limit.

        Otherwise there is no repeat: the answer is decided as it is and flagged, so one place that cannot be
        recovered never stops the session.
        """
        long_tail = row['input_end'] - self.frontier >= 20 * RATE
        if (row.get('retry_attempt') or long_tail or start == row['input_start']
                or row['input_end'] - start > 30 * RATE):
            return None
        return start

    async def decide(self, row):
        decision_started = time.perf_counter()
        pending = self.speech_tasks.pop(row['request'], None)
        spans = await pending if pending else await self.speech(row['input_start'], row['input_end'])
        row['vad_speech_ranges'] = spans
        words, seams, rejected, missing = prepare(response_words(row), self.frontier, self.committed,
                                                  row['input_end'], spans)
        row['discarded_leading_no_speech_words'] = rejected
        row.update(missing_speech_s=missing, crossing_words=seams)
        alarm = hidden_speech(words, covered_until(self.frontier, seams), spans)
        row['hidden_speech'] = alarm
        row['suffix_diagnostics'] = suffix_diagnostics(response_words(row), self.frontier, self.committed)
        row['effective_hidden_alarm'] = alarm['alarm'] and missing < .5
        if row['effective_hidden_alarm']:
            self.gaps.append({'request': row['request'], 'hidden_speech': alarm, 'frontier': self.frontier})
            start = self.retry_start(row, self.frontier)
            if start is not None:
                row.update(decision='retry_context', retry_from=start, retry_reason='hidden_speech')
                return 'retry_context'
            row['unrecovered_hidden_speech'] = True
        if missing >= .5:
            start = self.retry_start(row, max(0, row['input_start'] - 2 * RATE))
            if start is not None:
                row.update(decision='retry_context', retry_from=start, retry_reason='missing_speech')
                self.gaps.append({'request': row['request'], 'speech_s': missing, 'crossing': False,
                                  'frontier': self.frontier})
                return 'retry_context'
            if row['input_end'] - self.frontier >= 20 * RATE:
                row['retry_suppressed_long_tail'] = True
            row['unrecovered_leading_gap'] = True
        plan, boundary = select_boundary(words, self.frontier, row['input_end'], self.total,
                                         self.quiet, row['input_start'])
        row['candidates'] = [vars(c) for c in plan['options']]
        row['decision_elapsed_s'] = time.perf_counter() - decision_started
        if boundary is None:
            row['decision'] = 'no_boundary'
            return 'no_boundary'
        # The source boundary is frozen before translation.
        self.check_background_failures()
        frozen_units = self.freeze(row, words, boundary)
        task = asyncio.create_task(self.translate_frozen(row, words, boundary, frozen_units))
        task.add_done_callback(lambda _: self.signal.set())
        self.translation_tasks.append(task)
        return boundary.kind

    def freeze(self, row, words, boundary):
        accepted = words[:boundary.count]
        assert_complete(words, boundary, boundary.text)
        row['G8_raw_accounting'] = assert_raw_complete(response_words(row), self.frontier, boundary,
               self.committed, accepted, row['input_end'], row['vad_speech_ranges'],
               row['discarded_leading_no_speech_words'])
        groups = sentence_groups(accepted)
        number = int(self.units[-1]['id'][:4]) + 1 if self.units else 1
        cursor, frozen = self.frontier, epoch()
        frozen_units = []
        for part, group in enumerate(groups, 1):
            text = ''.join(w['text'] for w in group).strip()
            end = boundary.end if part == len(groups) else max(cursor, group[-1]['end_sample'])
            unit = {'id': f'{number:04}:{part:02}', 'de_text': text,
                    'de_sha256': sha256(text.encode()).hexdigest(), 'context_de': row['response']['text'],
                    'source_start_ms': max(cursor, group[0]['start_sample']) / 16,
                    'source_end_ms': end / 16, 'owned_start': cursor, 'owned_end': end,
                    'asr_request_id': row['request'],
                    'boundary': boundary.kind if part == len(groups) else 'sentence', 'words': group,
                    'freeze_at_ms': frozen, 'translation_status': 'PENDING'}
            self.units.append(unit)
            frozen_units.append(unit)
            cursor = end
        # Commit the source boundary before the gateway requests translation.
        self.frontier = self.scheduler.frontier = boundary.end
        self.committed.extend(accepted)
        self.latest = max(self.latest, row['window'])
        if not row['extension']:
            self.normal_committed.add(row['window'])
        row.update(decision=boundary.kind, committed_end=boundary.end, frontier_applied_at_ms=epoch())
        return frozen_units

    async def request_with_retry(self, bridge, start, end, index, extension, eligible_at):
        """decide() asks for at most one repeat (retry_start), so the second answer is always decided."""
        for attempt in range(2):
            self.check_background_failures()
            row = await self.raw_transcribe(bridge, start, end, index, extension, eligible_at)
            row['retry_attempt'] = attempt
            if attempt:
                row['context_retry'] = True
            self.check_background_failures()
            outcome = await self.apply_response(row)
            if outcome != 'retry_context':
                return outcome
            start, eligible_at = row['retry_from'], epoch()
        raise RuntimeError('Retry budget exhausted')

    def check_background_failures(self):
        for task in self.translation_tasks + self.audio_tasks:
            if task.done():
                try:
                    task.result()
                except Exception:
                    self.background_failed = True
                    raise
        if self.background_failed:
            raise RuntimeError('Trial already failed')
