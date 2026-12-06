import re
import numpy as np
from .word_adapter import words_from_chunks
LEADING_CLOSING = re.compile(r'^\s*([?!.»“”]+)(\s+)(?=\S)')
LEADING_DASH = re.compile(r'^(\s*)–\s*(?=\S)')

def detach_leading_punctuation(words):
    """Closing punctuation glued to the next word ('?». Wir') belongs to the previous word."""
    output = []
    for word in words:
        word = dict(word)
        match = LEADING_CLOSING.match(word['text'])
        if match:
            if output:
                output[-1]['text'] += match.group(1)
            word['text'] = match.group(2) + word['text'][match.end():]
        dash = LEADING_DASH.match(word['text'])
        if dash:
            word['text'] = (dash.group(1) or ' ') + word['text'][dash.end():]
        output.append(word)
    return output

def response_words(call):
    chunks = [{'text': s['text'], 'timestamp': [s['start'], s['end']]} for s in call['response']['segments']]
    return detach_leading_punctuation(words_from_chunks(chunks, call['input_start']))

def quiet_frames(pcm):
    frames = np.frombuffer(pcm, dtype='<i2').reshape(-1, 320).astype(np.float64)
    return np.sqrt(np.mean(frames ** 2, axis=1)) < 32768 * 10 ** (-45 / 20)

def speech_between(ranges, start, end):
    return sum(max(0, min(b, end) - max(a, start)) for a, b in ranges) / 16000
