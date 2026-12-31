"""Interactive operator-only account preference change. Never imported by the HTTP service."""
import asyncio
import sys

from .codex import VoiceError, catalog, connect


async def choose(rpc, ask=input):
    owner = await rpc.account()
    user = owner.get('userId')
    if not user:
        raise VoiceError('chatgpt_required')
    current, ids = await catalog(rpc)
    print('Current account voice:', current['selected'] or '(unavailable)')
    print('Available:', ', '.join(ids))
    voice = ask('Voice ID (blank to cancel): ').strip()
    if not voice or voice == current['selected']:
        print('No change.')
        return
    if voice not in ids:
        raise VoiceError('voice_unavailable')
    print('WARNING: changes the saved voice across this entire ChatGPT account, not just Praxis.')
    confirm = 'CHANGE DEDICATED ACCOUNT VOICE TO ' + voice
    if ask(f'Only for a dedicated account. Type {confirm!r} to confirm: ') != confirm:
        print('Cancelled without writing.')
        return
    if (await rpc.account()).get('userId') != user or (await catalog(rpc)) != (current, ids):
        raise VoiceError('voice_unavailable')
    print('Submitting account preference. If interrupted, check ChatGPT before retrying.')
    await rpc.call('account/voiceSettings/write', {'voice': ids[voice]})
    if (await rpc.account()).get('userId') != user or (await catalog(rpc))[0]['selected'] != voice:
        raise VoiceError('voice_not_selected')
    print('Verified account setting:', voice)


async def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit('Interactive terminal required.')
    try:
        async with connect() as rpc:
            await choose(rpc)
    except (VoiceError, OSError, EOFError) as exc:
        code = exc.code if isinstance(exc, VoiceError) else 'bridge_error'
        raise SystemExit('Voice change not confirmed: ' + code) from None


if __name__ == '__main__':
    asyncio.run(main())
