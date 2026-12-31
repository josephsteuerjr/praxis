"""A stdio-only test peer: local ICE, real Opus/RTP, synthetic samples in memory."""
import asyncio
import json
import math
import os
import sys
from array import array
from fractions import Fraction
from unittest.mock import patch

import av
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription


RT = 'thread/realtime/'


def event(name, **params):
    print(json.dumps({'method': RT + name, 'params': {'threadId': 't', **params}}), flush=True)


class Tone(AudioStreamTrack):
    def __init__(self, mode):
        super().__init__()
        self.trigger = asyncio.Event()
        self.mode = mode
        self.resume = False
        self.index = 0

    async def recv(self):
        await self.trigger.wait()
        await asyncio.sleep(.02)
        n = self.index
        self.index += 1
        active = (n < 20 or self.mode == 'continuous' or self.resume or
                  self.mode == 'delayed' and 85 <= n < 105)
        samples = array('h', (int(9000 * math.sin(2 * math.pi * i / 48)) if active else 0
                              for i in range(960)))
        frame = av.AudioFrame(format='s16', layout='mono', samples=960)
        frame.sample_rate = 48000
        frame.time_base = Fraction(1, 48000)
        frame.pts = 960 * n
        frame.planes[0].update(samples.tobytes())
        return frame


async def serve(mode):
    assert 'PRAXIS_VOICE_KEY' not in os.environ and 'OPENAI_API_KEY' not in os.environ
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    track = Tone(mode)
    pc.addTrack(track)

    @pc.on('datachannel')
    def started(channel):
        assert channel.label == 'oai-events'
        def send(kind, **fields):
            channel.send(json.dumps({'type': kind, **fields}))
        send('session.started')
        send('output_transcript.added', start_ms=0, end_ms=200, item={})
        turn = {'id': 'voice-1', 'role': 'assistant', 'start_ms': 0, 'end_ms': 200, 'transcript': ''}
        send('turn.created', turn=turn)
        if mode == 'handoff':
            send('handoff_request')
        # Both transcripts may be final long before the last RTP packet.
        turn.update(transcript='Other' if mode == 'wrong-turn' else text,
                    end_ms=2150 if mode == 'delayed' else 500)
        send('turn.done', turn=turn)
        track.trigger.set()

    initialized = False
    try:
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            msg = json.loads(line)
            method = msg['method']
            params = msg.get('params')
            result = {}
            if method == 'initialize':
                assert params['capabilities']['experimentalApi'] is True
                result = {'userAgent': 'fake'}
            elif method == 'initialized':
                initialized = True
                continue
            elif method == 'account/read':
                assert initialized and params == {'refreshToken': False}
                result = {'account': {'type': 'chatgpt' if mode != 'denied' else 'apiKey'}, 'userId': 'test'}
            elif method == RT + 'listVoices':
                result = {'voices': {'v3': ['cove','juniper','marin']}}
            elif method == 'account/voiceSettings/read':
                result = {'voices': [{'voice': 'Cove'}, {'voice': 'Juniper'}, {'voice':'Unavailable'}], 'selected': 'Cove'}
            elif method == 'thread/start':
                assert params['ephemeral'] and params['environments'] == []
                assert not params['allowProviderModelFallback'] and not params.get('isolatedDynamicTools')
                assert params['modelProvider'] == 'openai' and params['approvalPolicy'] == 'never'
                result = {'thread': {'id': 't', 'ephemeral': True}, 'modelProvider': 'openai',
                          'model': 'wrong' if mode == 'reroute' else params['model'],
                          'sandbox': {'type': 'readOnly'}, 'approvalPolicy': 'never'}
            elif method == RT + 'start':
                assert params['threadId'] == 't' and params['version'] == 'v3'
                assert not params['includeStartupContext'] and params['clientManagedHandoffs']
                assert params['transport']['type'] == 'webrtc' and params['outputModality'] == 'audio'
                assert 'model' not in params and 'voice' not in params
                offer = params['transport']['sdp']
                assert 'a=sendrecv' in offer and 'm=application' in offer
                initial, = params['initialItems']
                assert initial['role'] == 'user'
                prefix = 'Прочитай вслух дословно, ничего не добавляй: '
                assert initial['text'].startswith(prefix)
                text = initial['text'][len(prefix):]
                await pc.setRemoteDescription(RTCSessionDescription(sdp=offer, type='offer'))
                await pc.setLocalDescription(await pc.createAnswer())
                # Deliberately send asynchronous events BEFORE the RPC acknowledgment.
                event('started', version='v3', realtimeSessionId='s')
                event('sdp', sdp=pc.localDescription.sdp)
                # Deliberately complete text before a single RTP frame is received.
                event('transcript/done', role='assistant', text='Not the request' if mode == 'mismatch' else text)
                event('item/completed', item={'type': 'transcriptSegment', 'id': 'p',
                                               'realtimeSessionId': 's', 'role': 'assistant', 'text': text})
            elif method == RT + 'stop':
                if mode == 'late':
                    track.resume = True
                    await asyncio.sleep(.35)
                event('closed', reason='requested' if mode != 'lost' else 'transport_closed')
                event('item/completed', item={'type': 'realtimeSessionClosed', 'outcome': 'ended',
                                               'realtimeSessionId': 's', 'id': 'end'})
            else:
                raise AssertionError('unexpected RPC')
            print(json.dumps({'id': msg['id'], 'result': result}), flush=True)
        if mode == 'trailing-error':
            event('error', message='failure after catalog')
    finally:
        await pc.close()
    if mode == 'abnormal':
        sys.exit(3)


if __name__ == '__main__':
    with patch('aioice.ice.get_host_addresses', return_value=['127.0.0.1']):
        asyncio.run(serve(sys.argv[1]))
