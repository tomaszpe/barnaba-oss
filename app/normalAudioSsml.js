const VOICE_MAP = {pl:{female:'pl-PL-ZofiaNeural',male:'pl-PL-MarekNeural'}};
const normalizeNumeralsForSpeech = text => text; // PL: unchanged in the accepted formatter.
export function buildSsml(text, language, gender) {
    const voiceName = VOICE_MAP[language]?.[gender] || VOICE_MAP[language]?.male || 'en-US-GuyNeural';

    // Replace sentence punctuation with placeholders (before XML escaping)
    // Prevents TTS from reading "." as "kropka", "punkt", "period" etc.
    // Also fixes short words before "." being treated as abbreviations (e.g., "co." → "Ce O")
    let processed = normalizeNumeralsForSpeech(text, language)
        .replace(/\.\s*/g, ' {{BREAK300}} ')
        .replace(/\?\s*/g, ' {{BREAK200}} ')
        .replace(/!\s*/g, ' {{BREAK200}} ');

    // Escape XML special characters
    processed = processed
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&apos;');

    // Replace placeholders with SSML break tags (after escaping)
    processed = processed
        .replace(/\{\{BREAK300\}\}/g, '<break time="300ms"/>')
        .replace(/\{\{BREAK200\}\}/g, '<break time="200ms"/>');

    return `<speak version='1.0' xml:lang='${language}'>` +
           `<voice name='${voiceName}'>${processed}</voice>` +
           `</speak>`;
}
