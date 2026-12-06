"""Single-source streaming recognition endpoints."""
import asyncio
import os
from pathlib import Path
import time
import uuid

import numpy as np
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from config import SILERO_VAD_REF
from .session import LiveSession


class Packet(BaseModel):
    sequence: int = Field(ge=0)
    audio: list[float] = Field(max_length=64000)
    sample_rate: int = Field(ge=8000, le=192000)
    final: bool = False


class Create(BaseModel):
    source_session_id: uuid.UUID


def router(recognize, *, vad_factory=None):
    routes = APIRouter(prefix="/normal-audio")
    sessions = {}

    def enabled():
        if os.environ.get("BARNABA_AUDIO_VARIANT", "B") != "B":
            raise HTTPException(404, "Streaming recognition is disabled")

    def get(id_):
        enabled()
        if id_ not in sessions:
            raise HTTPException(404, "Unknown source session")
        return sessions[id_]

    @routes.post("/create")
    async def create(request: Create):
        enabled()
        id_ = str(request.source_session_id)
        if id_ in sessions:
            return {"session": id_, "scheduler": "A", "baseline": "barnaba-2.0"}
        if sessions:
            raise HTTPException(409, "Close the previous source session first")
        if vad_factory:
            detector = vad_factory()
        else:
            # Same revision and utility defaults as the accepted CPU detector, never download at runtime.
            import torch
            # The base image preloads this exact Silero revision under TORCH_HOME.
            root = Path(torch.hub.get_dir()) / ("snakers4_silero-vad_" + SILERO_VAD_REF)
            if not root.is_dir():
                raise HTTPException(503, "Pinned VAD cache missing; build verification required")
            model, utils = torch.hub.load(str(root), "silero_vad", source="local", onnx=False)
            def detector(pcm, offset):
                values = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
                with torch.inference_mode():
                    spans = utils[0](torch.from_numpy(values), model, sampling_rate=16000, threshold=.5)
                return [(offset + int(s["start"]), offset + int(s["end"])) for s in spans] if len(values) else []
        async def detect(pcm, offset):
            return await asyncio.to_thread(detector, pcm, offset)
        session = LiveSession(recognize, detect)
        sessions[id_] = {"session": session, "sequence": 0, "lock": asyncio.Lock(), "created": time.monotonic()}
        return {"session": id_, "scheduler": "A", "baseline": "barnaba-2.0"}

    @routes.post("/{id_}/packet")
    async def packet(id_: str, packet: Packet):
        entry = get(id_)
        async with entry["lock"]:
            if packet.sequence != entry["sequence"]:
                raise HTTPException(409, "Out-of-order or repeated source packet")
            samples = np.asarray(packet.audio, dtype=np.float32)
            if packet.sample_rate != 16000:
                raise HTTPException(400, "Variant B requires the registered 16 kHz capture path")
            if not np.isfinite(samples).all():
                raise HTTPException(400, "Non-finite PCM")
            if len(samples) / packet.sample_rate > 4:
                raise HTTPException(400, "Source packet exceeds 4 s")
            pcm = np.clip(samples * 32768, -32768, 32767).astype("<i2").tobytes()
            await entry["session"].push(pcm, packet.final)
            entry["sequence"] += 1
            return {"accepted_sequence": packet.sequence}

    @routes.get("/{id_}/status")
    async def status(id_: str, after: int = -1):
        return get(id_)["session"].status(after)

    @routes.delete("/{id_}")
    async def delete(id_: str):
        entry = get(id_)
        session = entry["session"]
        async def shutdown():
            if session.worker and not session.worker.done():
                if not session.background_failed:
                    session.worker.cancel()  # Never interrupt the error handler draining a GPU executor.
                await asyncio.gather(session.worker, return_exceptions=True)
            await session.drain_jobs()
            if sessions.get(id_) is entry:
                del sessions[id_]
        if "closing_task" not in entry:
            entry["closing_task"] = asyncio.create_task(shutdown())
        await asyncio.shield(entry["closing_task"])
        return {"closed": True}

    return routes
