"""Lossless punctuation formatting, with coalesced identical-time separators.

The old adapter split a single punctuation chunk into direction-dependent
pieces and could leave several EOF pieces with the same positive interval.
This adapter joins adjacent pending punctuation pieces only when their
original model intervals are exactly identical. It changes neither their
concatenated text nor that interval. Lexical timestamps are never repaired.
"""
import math

SAMPLE_RATE = 16000
PUNCTUATION = frozenset('.,!?;:\"\'\u201e\u201c\u201d\u2018\u2019\u00ab\u00bb\u2039\u203a()[]{}-\u2013\u2014\u2026')
OPENING = frozenset('([{\u00ab\u2039\u201e\u201c\u2018-\u2013\u2014')


def _sample(value, source_start):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return source_start + round(value * SAMPLE_RATE)
    return None


def _real_range(word):
    a, b = word['start_sample'], word['end_sample']
    return isinstance(a, int) and isinstance(b, int) and 0 <= a < b


def _parts(text):
    """Split a mixed closing/opening separator without changing its bytes."""
    current, direction = '', None
    for character in text:
        if character.isspace():
            current += character
            continue
        forward = character in OPENING
        if direction is not None and forward != direction:
            yield current, direction
            current = ''
        current += character
        direction = forward
    if current:
        yield current, bool(direction)


def _pending_separator(pending, word, text):
    if pending and _real_range(word) and all(pending[-1][key] == word[key] for key in ('start_sample', 'end_sample')):
        pending[-1]['text'] += text
    else:
        pending.append({**word, 'text': text})


def words_from_chunks(chunks, source_start):
    if not isinstance(source_start, int) or source_start < 0:
        raise ValueError('Invalid absolute source start')
    output, pending = [], []
    original_text = []
    for chunk in chunks:
        text = chunk.get('text', '')
        if not isinstance(text, str):
            raise ValueError('Chunk text must be a string')
        original_text.append(text)
        pair = chunk.get('timestamp')
        a, b = pair if isinstance(pair, (tuple, list)) and len(pair) == 2 else (None, None)
        word = {'text': text, 'start_sample': _sample(a, source_start), 'end_sample': _sample(b, source_start)}
        separator = bool(text.strip()) and all(c.isspace() or c in PUNCTUATION for c in text)
        if not separator:
            if pending and _real_range(word):
                word['text'] = ''.join(w['text'] for w in pending) + text
                pending = []
            else:
                output.extend(pending)
                pending = []
            output.append(word)
            continue
        for part, forward in _parts(text):
            if not forward and not pending and output and _real_range(output[-1]):
                output[-1]['text'] += part
            else:
                _pending_separator(pending, word, part)
    output.extend(pending)
    if ''.join(w['text'] for w in output) != ''.join(original_text):
        raise AssertionError('Punctuation adapter changed text concatenation')
    return output

