def fixed_request(boundary, words, context, ident, mode):
    from .windows import sentence_groups
    segments = [''.join(w['text'] for w in group).strip() for group in sentence_groups(words[:boundary.count])]
    return {'op': 'decide', 'id': ident, 'mode': mode,
            'candidates': [{'count': boundary.count, 'text': boundary.text, 'kind': boundary.kind}],
            'segments': segments, 'context': context}
