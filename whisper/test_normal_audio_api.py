import asyncio
import os
import unittest
import uuid
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from normal_audio.api import router


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):

        self.env = patch.dict(os.environ, {'BARNABA_AUDIO_VARIANT': 'B'})
        self.env.start()
        self.app = FastAPI()
        async def recognize(_): return {'text': '', 'segments': []}
        self.app.include_router(router(recognize, vad_factory=lambda: lambda _pcm, _offset: []))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://local')
        self.id = str(uuid.uuid4())

    async def asyncTearDown(self):
        await self.client.delete('/normal-audio/' + self.id)
        await self.client.aclose()
        self.env.stop()


    async def test_variant_a_disables_streaming_api(self):
        with patch.dict(os.environ, {'BARNABA_AUDIO_VARIANT': 'A'}):
            response = await self.client.post('/normal-audio/create', json={'source_session_id': self.id})
        self.assertEqual(response.status_code, 404)

    async def test_known_create_id_repeat_and_reject_second_source(self):
        request = {'source_session_id': self.id}
        first = await self.client.post('/normal-audio/create', json=request)
        second = await self.client.post('/normal-audio/create', json=request)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(first.json()['session'], self.id)
        third = await self.client.post('/normal-audio/create', json={'source_session_id': str(uuid.uuid4())})
        self.assertEqual(third.status_code, 409)

    async def test_packet_sequence_isolation_and_actual_eof(self):
        await self.client.post('/normal-audio/create', json={'source_session_id': self.id})
        request = {'sequence': 0, 'audio': [0.] * 3200, 'sample_rate': 16000, 'final': False}
        self.assertEqual((await self.client.post(f'/normal-audio/{self.id}/packet', json=request)).status_code, 200)
        self.assertEqual((await self.client.post(f'/normal-audio/{self.id}/packet', json=request)).status_code, 409)
        status = (await self.client.get(f'/normal-audio/{self.id}/status')).json()
        self.assertFalse(status['source_closed'])
        self.assertFalse(status['drained'])
        request.update(sequence=1, audio=[], final=True)
        await self.client.post(f'/normal-audio/{self.id}/packet', json=request)
        for _ in range(20):
            await asyncio.sleep(.001)
            status = (await self.client.get(f'/normal-audio/{self.id}/status')).json()
            if status['drained']: break
        self.assertTrue(status['drained'])

    async def test_non16k_packet_rejected_without_advancing_sequence(self):
        await self.client.post('/normal-audio/create', json={'source_session_id': self.id})
        request = {'sequence': 0, 'audio': [0.] * 3200, 'sample_rate': 48000, 'final': False}
        self.assertEqual((await self.client.post(f'/normal-audio/{self.id}/packet', json=request)).status_code, 400)
        request.update(sample_rate=16000, final=True)
        self.assertEqual((await self.client.post(f'/normal-audio/{self.id}/packet', json=request)).status_code, 200)

    async def test_two_deletes_wait_for_single_non_cancelable_inference(self):
        import threading
        started, release = threading.Event(), threading.Event()
        def blocking():
            started.set(); release.wait(3)
            return {'text': '', 'segments': []}
        async def recognize(_): return await asyncio.to_thread(blocking)
        app = FastAPI()
        app.include_router(router(recognize, vad_factory=lambda: lambda pcm, offset: [(offset, offset + len(pcm) // 2)]))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local') as client:
            await client.post('/normal-audio/create', json={'source_session_id': self.id})
            await client.post(f'/normal-audio/{self.id}/packet', json={
                'sequence': 0, 'audio': [0.] * (8 * 16000 // 2), 'sample_rate': 16000, 'final': False})
            await client.post(f'/normal-audio/{self.id}/packet', json={
                'sequence': 1, 'audio': [0.] * (8 * 16000 // 2), 'sample_rate': 16000, 'final': True})
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            one = asyncio.create_task(client.delete(f'/normal-audio/{self.id}'))
            two = asyncio.create_task(client.delete(f'/normal-audio/{self.id}'))
            await asyncio.sleep(.03)
            self.assertFalse(one.done()); self.assertFalse(two.done())
            blocked = await client.post('/normal-audio/create', json={'source_session_id': str(uuid.uuid4())})
            self.assertEqual(blocked.status_code, 409)
            release.set()
            results = await asyncio.gather(one, two)
            self.assertTrue(all(response.status_code == 200 for response in results))

    async def test_delete_during_error_cleanup_does_not_release_running_inference(self):
        import threading
        started, release = threading.Event(), threading.Event()
        failed = asyncio.Event()
        calls = 0
        def blocking():
            started.set(); release.wait(3)
            return {'text': '', 'segments': []}
        async def recognize(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.to_thread(started.wait, 2)
                failed.set()
                raise RuntimeError('first lane failed')
            return await asyncio.to_thread(blocking)
        app = FastAPI()
        app.include_router(router(recognize, vad_factory=lambda: lambda pcm, offset: [(offset, offset + len(pcm) // 2)]))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local') as client:
            await client.post('/normal-audio/create', json={'source_session_id': self.id})
            for index in range(4):
                response = await client.post(f'/normal-audio/{self.id}/packet', json={
                    'sequence': index, 'audio': [0.] * (4 * 16000), 'sample_rate': 16000, 'final': index == 3})
                self.assertEqual(response.status_code, 200)
            await asyncio.wait_for(failed.wait(), 2)
            await asyncio.sleep(.03)
            closing = asyncio.create_task(client.delete(f'/normal-audio/{self.id}'))
            await asyncio.sleep(.03)
            self.assertFalse(closing.done())
            blocked = await client.post('/normal-audio/create', json={'source_session_id': str(uuid.uuid4())})
            self.assertEqual(blocked.status_code, 409)
            release.set()
            self.assertEqual((await closing).status_code, 200)


if __name__ == '__main__': unittest.main()
