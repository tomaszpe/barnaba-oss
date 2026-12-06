"""Select the last safe word boundary using aligned words, pauses and speech spans."""
from .source import speech_between
from .windows import (choose_boundary, discard_silent_intro, eligible_words, end_of_source_boundary, forced_boundary,
                     plan_boundary)


def covered_until(frontier, seams):
    """Speech under a skipped re-read of a committed word is already accounted for."""
    return max([frontier] + [s['end_sample'] for s in seams if s['reason'] == 'crossing_repeat_skipped'])


def prepare(raw_words, frontier, committed, input_end, spans):
    words, seams = eligible_words(raw_words, frontier, committed, input_end)
    words, rejected = discard_silent_intro(words, spans)
    first = words[0]['start_sample'] if words else input_end
    return words, seams, rejected, speech_between(spans, covered_until(frontier, seams), first)


def select_boundary(words, frontier, input_end, total, quiet, input_start=0):
    """Freeze a boundary before a translation is requested."""
    final = input_end == total
    plan = plan_boundary(words, frontier, input_end, quiet, final, input_start=input_start)
    boundary = (end_of_source_boundary(words) if final else
                choose_boundary(plan['options'], frontier, input_end, deterministic=True))
    if boundary is None:
        boundary = forced_boundary(words, frontier, input_end, quiet)
    return plan, boundary


def hidden_speech(words, covered, spans):
    """Heuristic alarm, never proof that a word is wrong or permission to delete it.

    Counts speech under the first new word only: from its start, but not before `covered` (the frontier, or the
    end of a skipped re-read of a committed word). Speech before the word is the gap that prepare() measures.
    """
    if not words:
        return {'speech_s': 0., 'allowance_s': 0., 'excess_s': 0., 'alarm': False}
    from .windows import raw_times
    word = words[0]
    start, end = raw_times(word)
    speech = speech_between(spans, max(covered, start), end)
    allowance = .35 + .09 * sum(c.isalnum() for c in word['text'])
    return {'text': word['text'], 'speech_s': speech, 'allowance_s': allowance,
            'excess_s': speech - allowance, 'alarm': speech - allowance >= .5}

