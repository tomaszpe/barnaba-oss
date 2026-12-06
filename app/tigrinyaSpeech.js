export async function synthesizeTigrinya(text) {
    if (process.env.MMS_TTS_ENABLED !== 'true') throw Error('Tigrinya synthesis is disabled');
    const response = await fetch('http://127.0.0.1:8091/synthesize', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ language: 'ti', text }), redirect: 'error', signal: AbortSignal.timeout(30000),
    });
    if (!response.ok) throw Error('Tigrinya synthesis returned HTTP ' + response.status);
    return Buffer.from(await response.arrayBuffer()).toString('base64');
}
