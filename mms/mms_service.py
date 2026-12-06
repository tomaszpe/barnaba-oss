"""Local-only MMS Tigrinya synthesis. One model and one inference at a time."""
import hashlib
import io
import json
import os
import subprocess
import threading
import time
import wave
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
import torch
import uroman
from transformers import AutoTokenizer, VitsModel

MODEL_PATH = os.environ.get("MMS_MODEL_PATH", "/opt/model")
SPEED = float(os.environ.get("MMS_SPEAKING_RATE", "1.3"))
if not 1.0 <= SPEED <= 1.5:
    raise ValueError("MMS_SPEAKING_RATE must be between 1 and 1.5")
torch.set_num_threads(int(os.environ.get("MMS_THREADS", "1")))
torch.set_num_interop_threads(1)
tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH, local_files_only=True)
# Transformers 4.57 recreates Uroman (loads dictionaries) for every sentence.
# Retain the same romanizer for the whole process; pinned tokenization stays identical.
romanizer = uroman.Uroman()
tokenizer.is_uroman = False
model = VitsModel.from_pretrained(MODEL_PATH, local_files_only=True).eval()
model.speaking_rate = SPEED
lock = threading.Lock()
cache = OrderedDict()
MAX_CHARACTERS = 1500


def synthesize(text):
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    # Bound queueing too: the caller has a short timeout; stale requests must not pile up.
    if not lock.acquire(timeout=0.05):
        raise BlockingIOError("busy")
    try:
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        timing_start = time.monotonic()
        normalized = tokenizer._preprocess_char(tokenizer.normalize_text(text))
        inputs = tokenizer(romanizer.romanize_string(normalized), return_tensors="pt")
        timing_tokenized = time.monotonic()
        if inputs.input_ids.shape[-1] > 1800:
            raise ValueError("romanized text too long")
        torch.manual_seed(42)
        with torch.inference_mode():
            audio = model(**inputs).waveform[0].cpu().numpy()
        timing_model = time.monotonic()
        if not len(audio) or not np.isfinite(audio).all():
            raise ValueError("invalid waveform")
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
        wav = io.BytesIO()
        with wave.open(wav, "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(model.config.sampling_rate)
            stream.writeframes(pcm.tobytes())
        encoded = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
             "-ar", "16000", "-ac", "1", "-codec:a", "libmp3lame", "-b:a", "32k",
             "-f", "mp3", "pipe:1"],
            input=wav.getvalue(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=10, check=True,
        ).stdout
        if os.environ.get('MMS_BENCH_DETAILS') == 'true':
            print(json.dumps({'tokenizeMs': round((timing_tokenized-timing_start)*1000),
                              'modelMs': round((timing_model-timing_tokenized)*1000),
                              'encodeMs': round((time.monotonic()-timing_model)*1000)}), flush=True)
        cache[key] = (encoded, len(audio) / model.config.sampling_rate)
        while len(cache) > 16:
            cache.popitem(last=False)
        return cache[key]
    finally:
        lock.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # Never log sermon text.

    def respond(self, status, body, content_type="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, str(value))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path != "/health":
            return self.respond(404, b'{}')
        return self.respond(200, json.dumps({"status": "ok", "model": "mms-tts-tir",
                                            "speakingRate": SPEED}).encode())

    def do_POST(self):
        if self.path != "/synthesize":
            return self.respond(404, b'{}')
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 10000:
                return self.respond(413, b'{}')
            self.connection.settimeout(5)
            payload = json.loads(self.rfile.read(size))
            text = payload.get("text")
            if (payload.get("language") != "ti" or not isinstance(text, str)
                    or not text.strip() or len(text) > MAX_CHARACTERS):
                return self.respond(400, b'{}')
            started = time.monotonic()
            encoded, duration = synthesize(text.strip())
            self.respond(200, encoded, "audio/mpeg", {
                "X-Audio-Duration-Ms": round(duration * 1000),
                "X-Synthesis-Ms": round((time.monotonic() - started) * 1000),
            })
        except BlockingIOError:
            self.respond(503, b'{"error":"busy"}')
        except (ValueError, TypeError, AttributeError, TimeoutError):
            self.respond(400, b'{"error":"invalid request"}')
        except Exception as error:
            print(json.dumps({"event": "synthesis_failed", "type": type(error).__name__}), flush=True)
            self.respond(500, b'{"error":"synthesis failed"}')


if __name__ == "__main__":
    print(json.dumps({"event": "ready", "model": "mms-tts-tir", "rate": SPEED}), flush=True)
    HTTPServer(("127.0.0.1", 8091), Handler).serve_forever()
