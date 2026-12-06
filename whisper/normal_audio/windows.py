"""Choose sentence boundaries from source samples and aligned words."""
from dataclasses import dataclass
from difflib import SequenceMatcher
import re

RATE = 16000
FRAME = 320
PACKET = 2 * RATE
OPEN_END = re.compile(r'\b(und|oder|aber|weil|wenn|dass|denn|der|die|das|dem|den|ein|eine|einen|einem|einer|zu|im|in|mit|von|auf|für|am|an|als|wie|ob|ich|du|wir|ihr|sie|er|es|sich|mein|meine|dein|seine|unser)$', re.I)
ABBREVIATION = re.compile(r'(?:\b(?:z|b|d|h|usw|bzw|ca|vgl|nr)\.|\d\.)$', re.I)
RELATIVE = {'der', 'die', 'das', 'dass', 'weil', 'wenn', 'ob', 'bis', 'um'}
SPEAKING = {'sagte', 'gesagt', 'sagt', 'fragt', 'heisst', 'steht'}


@dataclass(frozen=True)
class Candidate:
    count: int
    end: int
    kind: str
    silence: float
    text: str
    allowed_weak: bool
    comma: bool


def lexical_key(text):
    return ''.join(c.casefold() for c in text if c.isalnum())


def raw_times(word):
    return word.get('raw_start_sample', word['start_sample']), word.get('raw_end_sample', word['end_sample'])


def discard_silent_intro(words, speech):
    if not speech:
        return [], list(words)
    first_speech = speech[0][0]
    count = 0
    # Silero can place the speech onset late. Do not discard an adjacent word.
    while count < len(words) and words[count]['end_sample'] <= first_speech - round(.5 * RATE):
        count += 1
    return words[count:], words[:count]


def crossing_repeat(word, frontier, committed):
    """A word crossing the frontier is a re-read of committed text, or a new word. No retry."""
    if not committed:
        return False
    key = lexical_key(word['text'])
    if key == lexical_key(committed[-1]['text']):
        return True
    middle = (word['start_sample'] + word['end_sample']) / 2
    return middle < frontier and any(SequenceMatcher(None, key, lexical_key(previous['text'])).ratio() >= .6
                                     for previous in committed[-3:])


def eligible_words(words, frontier, committed, input_end):
    output, seams = [], []
    for word in words:
        start, end = word['start_sample'], word['end_sample']
        if start is None or end is None or end < start or not lexical_key(word['text']):
            continue
        if start == end and end >= input_end - round(.10 * RATE):
            break
        if end < frontier or (end == frontier and start < end):
            continue
        if start < frontier:
            repeat = crossing_repeat(word, frontier, committed)
            seams.append({**word, 'reason': 'crossing_repeat_skipped' if repeat else 'crossing_new_word_accepted'})
            if repeat:
                continue
        elif (start != end or start <= frontier) and any(is_duplicate(word, previous) for previous in committed[-6:]):
            continue
        output.append(dict(word))
    for index, word in enumerate(output):
        if word['start_sample'] == word['end_sample']:
            neighbors = output[max(0, index - 1):index] + output[index + 1:index + 2]
            neighbor = next((w for w in neighbors if w['end_sample'] > w['start_sample']), None)
            if neighbor:
                word['raw_start_sample'], word['raw_end_sample'] = word['start_sample'], word['end_sample']
                word['neighbor_timing'] = [neighbor['start_sample'], neighbor['end_sample']]
                word['start_sample'], word['end_sample'] = word['neighbor_timing']
    return output, seams


def is_duplicate(word, previous):
    if lexical_key(word['text']) != lexical_key(previous['text']):
        return False
    a, b = raw_times(word)
    c, d = raw_times(previous)
    if a == b or c == d:
        return min(abs(a - c), abs(b - d)) <= round(.4 * RATE)
    return max(a, c) < min(b, d) and abs(a + b - c - d) <= round(.7 * RATE)


def quiet_after(end, limit, quiet):
    first = (end + FRAME - 1) // FRAME
    stop = min(len(quiet), limit // FRAME)
    last = first
    while last < stop and quiet[last]:
        last += 1
    return (last - first) * FRAME / RATE


def silence_near(end, input_end, quiet, reach=.3):
    """Longest run of quiet audio touching the word end (+/- reach), measured in the audio only.

    The recognition model starts every word exactly where the previous one ends, so the gap between word
    timestamps is always 0 and cannot show a pause. A run may extend past the window but not past input_end.
    """
    stop = min(len(quiet), input_end // FRAME)
    lo, hi = max(0, (end - round(reach * RATE)) // FRAME), min(stop, (end + round(reach * RATE)) // FRAME + 1)
    best, frame = 0, lo
    while frame < hi:
        if not quiet[frame]:
            frame += 1
            continue
        start = frame
        while start > 0 and quiet[start - 1] and start > lo:
            start -= 1
        last = frame
        while last < stop and quiet[last]:
            last += 1
        best = max(best, last - start)
        frame = last + 1
    return best * FRAME / RATE


def has_open_quote(text):
    stack = []
    closing = {'«': '»', '„': '“', '“': '”', '‘': '’', '"': '"'}
    for character in text:
        if stack and character == stack[-1]:
            stack.pop()
        elif character in closing:
            stack.append(closing[character])
    return bool(stack)


def weak_allowed(words, count, text):
    if count < 5 or OPEN_END.search(re.sub(r'[^\w]+$', '', text)) or has_open_quote(text):
        return False
    last = lexical_key(words[count - 1]['text'])
    following = lexical_key(words[count]['text']) if count < len(words) else ''
    return following not in RELATIVE or last in SPEAKING


def sentence_end(text):
    terminal = text.rstrip('»”’\"\')]').strip()
    if terminal.endswith(('…', '...')):
        return False
    return terminal.endswith(('.', '?', '!')) and not ABBREVIATION.search(terminal)


def sentence_groups(words):
    """Split accepted words into sentences; the unfinished remainder is the last group."""
    groups, current = [], []
    for word in words:
        current.append(word)
        if sentence_end(word['text']):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def candidates(words, input_end, quiet, frontier, final=False, input_start=0):
    result = []
    for index, word in enumerate(words):
        end = word['end_sample']
        if not frontier < end <= input_end:
            continue
        silence = silence_near(end, input_end, quiet)
        tail_silence = quiet_after(end, input_end, quiet)
        trailing_quiet = tail_silence >= .6 and end + round(tail_silence * RATE) >= input_end - FRAME
        if input_end - end < RATE and not trailing_quiet and not final:
            continue
        text = ''.join(w['text'] for w in words[:index + 1]).strip()
        terminal = word['text'].rstrip('»”’\"\')]').strip()
        if terminal.endswith(('…', '...')):
            continue
        strong = terminal.endswith(('.', '?', '!')) and not ABBREVIATION.search(terminal)
        punctuation = terminal.endswith((',', ';', ':'))
        if not strong and not punctuation and silence < .30:
            continue
        result.append(Candidate(index + 1, end, 'sentence' if strong else 'weak',
                                silence, text, weak_allowed(words, index + 1, text), terminal.endswith(',')))
    return result


def choose_boundary(options, frontier, input_end, selected_weak=None, open_after=8, deterministic=False):
    accepted = [c for c in options if c.kind == 'sentence']
    weak = [c for c in options if c.kind == 'weak' and c.allowed_weak]
    if deterministic:
        accepted.extend(c for c in weak if c.silence >= .6)
    elif selected_weak is not None:
        if selected_weak not in [c.count for c in weak]:
            raise ValueError('Model selected a forbidden boundary')
        accepted.extend(c for c in weak if c.count == selected_weak)
    if accepted:
        return max(accepted, key=lambda c: (c.end, c.count))
    if input_end - frontier < open_after * RATE:
        return None
    commas = [c for c in options if c.comma and c.count >= 5]
    preferred = [c for c in commas if c.allowed_weak]
    if not commas:
        return None
    chosen = max(preferred or commas, key=lambda c: c.end)
    return Candidate(chosen.count, chosen.end, 'open_clause', chosen.silence, chosen.text, chosen.allowed_weak, True)


def plan_boundary(words, frontier, input_end, quiet, final=False, open_after=8, input_start=0):
    """One model call gets everything: BASE (last strong), weak candidates after it and the fallback."""
    options = candidates(words, input_end, quiet, frontier, final, input_start)
    strong = [c for c in options if c.kind == 'sentence']
    base = max(strong, key=lambda c: c.end) if strong else None
    weak = [c for c in options if c.kind == 'weak' and c.allowed_weak and (base is None or c.count > base.count)]
    fallback = choose_boundary(options, frontier, input_end, open_after=open_after) if base is None else None
    last = max([c.count for c in weak] + [c.count for c in (base, fallback) if c], default=0)
    segments = [''.join(w['text'] for w in group).strip() for group in sentence_groups(words[:last])]
    return {'options': options, 'base': base, 'weak': weak, 'fallback': fallback, 'segments': segments}


def resolve_boundary(plan, frontier, input_end, model, open_after=8):
    """The code, not the model, picks the boundary from the per-candidate judgements."""
    # The fallback can end on the same word as a refused weak candidate; only a positive judgement counts.
    selected_weak = model['selected_count'] if model.get('selected_kind') == 'weak' else None
    return choose_boundary(plan['options'], frontier, input_end, selected_weak=selected_weak, open_after=open_after)


def forced_boundary(words, frontier, input_end, quiet):
    if input_end - frontier <= 20 * RATE:
        return None
    runs, start = [], None
    first, stop = (frontier + FRAME - 1) // FRAME, min(len(quiet), input_end // FRAME)
    for frame in range(first, stop + 1):
        silent = frame < stop and quiet[frame]
        if silent and start is None:
            start = frame
        elif not silent and start is not None:
            before = [(i, w) for i, w in enumerate(words) if frontier < w['end_sample'] <= start * FRAME]
            if before:
                i, word = before[-1]
                runs.append((frame - start, word['end_sample'], i + 1))
            start = None
    if not runs:
        return None
    duration, end, count = max(runs)
    return Candidate(count, end, 'forced_silence', duration * FRAME / RATE,
                     ''.join(w['text'] for w in words[:count]).strip(), False, False)


def end_of_source_boundary(words):
    """At the end of the source every remaining word is handed over."""
    if not words:
        return None
    text = ''.join(w['text'] for w in words).strip()
    kind = 'sentence' if sentence_end(words[-1]['text']) else 'end_of_source'
    return Candidate(len(words), words[-1]['end_sample'], kind, 0.0, text, False, False)


def assert_complete(words, candidate, emitted):
    expected = ''.join(w['text'] for w in words[:candidate.count]).strip()
    if expected != emitted or any(w['end_sample'] > candidate.end for w in words[:candidate.count]):
        raise AssertionError('emitted text does not cover accepted words in order')


def assert_raw_complete(raw, frontier, candidate, committed, accepted, input_end, speech, rejected):
    def key(word):
        return word['text'], *raw_times(word)

    last = key(accepted[-1])
    stop = max(i for i, word in enumerate(raw) if key(word) == last)
    rejected_keys = {key(word) for word in rejected}
    expected, reasons = [], {}
    for word in raw[:stop + 1]:
        start, end = word['start_sample'], word['end_sample']
        reason = None
        if start is None or end is None or end < start or not lexical_key(word['text']):
            reason = 'not_a_timed_word'
        elif start == end and end >= input_end - round(.1 * RATE):
            raise AssertionError('accepted material reaches hallucinated suffix')
        elif end < frontier or (end == frontier and start < end):
            reason = 'previous_source'
        elif start < frontier:
            if crossing_repeat(word, frontier, committed):
                reason = 'crossing_repeat_of_committed_word'
            else:
                expected.append(key(word))
                continue
        elif (start != end or start <= frontier) and any(is_duplicate(word, previous) for previous in committed[-6:]):
            reason = 'same_word_same_source'
        elif key(word) in rejected_keys:
            if speech and end > speech[0][0] - round(.5 * RATE):
                raise AssertionError('VAD discarded a word adjacent to speech')
            reason = 'clear_no_speech_intro'
        else:
            expected.append(key(word))
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    if expected != [key(word) for word in accepted]:
        raise AssertionError('a raw source word disappeared or changed order')
    return {'raw_prefix_words': stop + 1, 'emitted_words': len(expected), 'excluded': reasons, 'pass': True}


def suffix_diagnostics(words, frontier, committed):
    """Word timing and text alone cannot distinguish a genuine short sentence."""
    if not committed or not sentence_end(committed[-1]['text']):
        return []
    result = []
    for word in words:
        start, end = raw_times(word)
        if end <= frontier:
            continue
        crossing_terminal = start < frontier and sentence_end(word['text'])
        adjacent_same = (frontier <= start <= frontier + round(.4 * RATE) and
                         lexical_key(word['text']) == lexical_key(committed[-1]['text']))
        if crossing_terminal or adjacent_same:
            result.append({**word, 'reason': 'possible_committed_suffix', 'action': 'diagnostic_only'})
        if start > frontier + round(.4 * RATE):
            break
    return result

