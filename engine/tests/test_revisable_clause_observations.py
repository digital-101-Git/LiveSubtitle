"""The public raw preview can contain several clauses; outstanding MT belongs to one."""
import asyncio
from types import SimpleNamespace

import pytest

from engine.revisable_captions import RevisableCaptions
from engine.sessions import SessionManager, StreamSession


@pytest.mark.asyncio
async def test_unstable_negative_tail_can_veto_but_never_supply_the_translation():
    from engine.tests.test_shared_caption_policy import make, drain

    session, runtime, socket = make()
    captions = RevisableCaptions()
    await captions.publish(session, "听着。我去不了", "听着。我去", "zh", False, 0)
    await drain(session)
    assert [source for source, _ in runtime.calls] == ["听着。"]
    await captions.publish(session, "听着。我去不了。", "听着。我去不了", "zh", False, 1)
    await drain(session)
    assert runtime.calls[-1][0] == "我去不了"
    await captions.publish(session, "听着。我去不了。", "", "zh", True, 2)
    await drain(session)
    assert [e["source_text"] for e in socket.events if e["type"] == "caption" and e["is_final"]] == [
        "听着。", "我去不了。"]


@pytest.mark.asyncio
@pytest.mark.parametrize("new_tail,expect_old", [
    ("I cannot swim", False), ("I can not swim", False), ("I can swim", True)])
async def test_throttled_multisentence_observation_rechecks_only_its_clause(new_tail, expect_old):
    entered = asyncio.Event()
    release = asyncio.Event()
    events = []

    async def send_json(event):
        events.append(event)

    async def translate(source, language, context, *, target_language):
        if source == "I can":
            entered.set()
            await release.wait()
        return "번역 " + source

    session = StreamSession(SimpleNamespace(send_json=send_json), SimpleNamespace(translate=translate),
                            SessionManager(), SimpleNamespace(data={}), "local", "en")
    session.active = True
    captions = RevisableCaptions()
    worker = asyncio.create_task(session._translate())
    try:
        source = "Listen. I can"
        await captions.publish(session, source, source, "en", False, 10.0)
        await asyncio.wait_for(entered.wait(), 3)
        source = "Listen. " + new_tail
        await captions.publish(session, source, source, "en", False, 10.1)
        release.set()
        await asyncio.wait_for(session.texts.join(), 3)
        heard = [e["source_text"] for e in events if e["type"] == "caption"]
        assert ("I can" in heard) == expect_old
        await captions.publish(session, source, source, "en", True, 11.0)
        await asyncio.wait_for(session.texts.join(), 3)
        assert any(e.get("source_text") == new_tail and e["is_final"] for e in events)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
