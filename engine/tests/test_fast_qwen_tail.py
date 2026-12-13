"""Short continuations after forced cuts in the default Qwen path."""
from dataclasses import replace

import pytest

from engine import fast_qwen_session
from engine.fast_qwen import FastSnapshot
from engine.fast_qwen_session import _ForcedCut
from engine.settings import EngineError
from engine.tests.test_fast_qwen_preview import wait_event
from engine.tests.test_fast_qwen_session import Runtime, pcm, session_for


def cut_after(*sentences):
    head = FastSnapshot(1, 0, 64000, pcm(4), True, False, "maximum_window", 200, False)
    return _ForcedCut(head, "zh", "", tuple(enumerate(sentences, 1)))


def test_exact_limit_overlap_and_direct_successor_only():
    cut = cut_after("等一下。")
    tail = FastSnapshot(2, 60800, 84800, pcm(.2) + pcm(1.3, 2000),
                        True, False, "rms_silence", 40, True)
    assert cut.audio(tail) == pcm(4) + pcm(1.3, 2000)
    assert cut.audio(replace(tail, pcm=tail.pcm + pcm(.02), end_sample=85120)) is None
    assert cut.audio(replace(tail, pcm=pcm(.2), end_sample=64000)) is None
    assert cut.audio(replace(tail, window_id=3)) is None
    assert cut.audio(replace(tail, is_final=False)) is None
    assert cut.audio(replace(tail, overlaps_previous=False)) is None
    assert cut.audio(replace(tail, start_sample=61120)) is None


@pytest.mark.parametrize("head,tail,joined", [
    ("这个小说。", "说。", "这个小说。"),
    ("我们明天去。", "不去。", "我们明天再去。"),
    ("我们明天不。", "出发。", "我们明天出发。"),
    ("花了三百。", "十元。", "花了三十元。"),
    ("需要五十。", "五元。", "需要五五元。"),
    ("Pay 10.", "2.", "Pay 102."),
    ("我们要。", "回家。", "我们要一起回家。"),
    ("我知道了。", "好。", "我知道了。好。"),
    ("我们先去。", "不啊。", "我们先去啊。"),
])
def test_never_drop_replies_numbers_or_negation(head, tail, joined):
    assert cut_after(head).correction(joined, tail) is None


def test_only_last_sentence_can_extend():
    cut = cut_after("你好！", "今天最年轻。")
    assert cut.correction("再见！今天最年轻的老师。", "年轻的老师。") is None
    assert cut.correction("你好！今天最年轻的老师。", "年轻的老师。") == "今天最年轻的老师。"
    assert cut_after("女人你错。").correction("女人你昨晚做了什么？", "昨晚做了什么？") == "女人你昨晚做了什么？"
    assert cut_after("真好。").correction("真好呀！", "号呀。") == "真好呀！"


class TailRuntime(Runtime):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        if mode == "cohere":
            self.asr_backend = "cohere_asr_v2"

    def transcribe(self, audio, language):
        self.calls.append((bytes(audio), language))
        if len(audio) > 128000:
            if self.mode == "invalid":
                raise EngineError("asr_invalid_output", "invalid")
            if self.mode == "changed":
                return "大家最年轻的老师。", "zh"
            return "今天最年轻的老师。", "zh"
        if len(audio) == 128000:
            return "今天最年轻。", "zh"
        if audio[-6400:] == pcm(.2, 0):
            return "年轻的老师。", "ja" if self.mode == "switched" else "zh"
        return "今天。", "zh"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected_rechecks", [
    ("correct", 1), ("cohere", 0), ("long", 0), ("switched", 0),
    ("changed", 1), ("invalid", 1),
])
async def test_first_final_is_immediate_and_only_verified_tail_revises_it(mode, expected_rechecks):
    runtime = TailRuntime(mode)
    session, socket = session_for(runtime)
    await session.start()
    try:
        for _ in range(4):
            await session.feed(pcm(1))
        first = await wait_event(socket, lambda e: e["type"] == "caption" and e["is_final"])
        assert first["source_text"] == "今天最年轻。"
        extra = pcm(.9 if mode == "long" else .4, 2100) + pcm(.5, 0)
        for pos in range(0, len(extra), 32000):
            await session.feed(extra[pos:pos + 32000])
        last = await wait_event(socket, lambda e: e["type"] == "caption"
                                and e["is_final"] and e["source_text"] != first["source_text"])
        combined = [audio for audio, _ in runtime.calls if len(audio) > 128000]
        assert combined == [pcm(4) + extra] * expected_rechecks
        if mode == "correct":
            assert last["segment_id"] == first["segment_id"] and last["revision"] > first["revision"]
            assert last["source_text"] == "今天最年轻的老师。"
            assert list(session._context.values()) == [last["source_text"]]
        else:
            assert last["segment_id"] != first["segment_id"]
            assert last["source_text"] == "年轻的老师。"
        assert not socket.error.is_set()
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_gap_discards_head_before_new_short_utterance():
    runtime = TailRuntime("correct")
    session, socket = session_for(runtime)
    await session.start()
    try:
        for _ in range(4):
            await session.feed(pcm(1))
        first = await wait_event(socket, lambda e: e["type"] == "caption" and e["is_final"])
        session.input_gap(320)
        await session.feed(pcm(.4, 2100) + pcm(.5, 0))
        last = await wait_event(socket, lambda e: e["type"] == "caption"
                                and e["is_final"] and e["segment_id"] != first["segment_id"])
        assert last["source_text"] == "年轻的老师。"
        assert not any(len(audio) > 128000 for audio, _ in runtime.calls)
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_cached_tail_does_not_trigger_recheck_until_endpoint_and_draft_is_removed():
    runtime = TailRuntime("correct")
    session, socket = session_for(runtime)
    await session.start()
    try:
        for _ in range(4):
            await session.feed(pcm(1))
        first = await wait_event(socket, lambda e: e["type"] == "caption" and e["is_final"])
        await session.feed(pcm(.4, 2100) + pcm(.2, 0))
        draft = await wait_event(socket, lambda e: e["type"] == "caption" and not e["is_final"]
                                 and e["segment_id"] != first["segment_id"])
        assert not any(len(audio) > 128000 for audio, _ in runtime.calls)
        count = len(runtime.calls)
        await session.feed(pcm(.3, 0))
        revised = await wait_event(socket, lambda e: e["type"] == "caption" and e["is_final"]
                                   and e["source_text"] == "今天最年轻的老师。")
        await wait_event(socket, lambda e: e["type"] == "caption_remove"
                         and e["segment_id"] == draft["segment_id"])
        assert revised["segment_id"] == first["segment_id"]
        assert len(runtime.calls) == count + 1
        assert runtime.calls[-1][0] == pcm(4) + pcm(.4, 2100) + pcm(.5, 0)
        assert list(session._context.values()) == [revised["source_text"]]
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_two_fast_decodes_do_not_suppress_next_speech_preview(monkeypatch):
    original_drive = fast_qwen_session.drive

    async def timed_drive(session, controller, next_snapshot, recognize, accept, **kwargs):
        async def accept_with_total(snapshot, recognized, duration):
            # The two passes together took longer than the single-pass limit.
            if snapshot.overlaps_previous and snapshot.is_final:
                duration = 1.15
            await accept(snapshot, recognized, duration)

        await original_drive(session, controller, next_snapshot, recognize, accept_with_total, **kwargs)

    monkeypatch.setattr(fast_qwen_session, "drive", timed_drive)
    session, socket = session_for(TailRuntime("changed"))
    await session.start()
    try:
        for _ in range(4):
            await session.feed(pcm(1))
        await wait_event(socket, lambda e: e["type"] == "caption" and e["is_final"])
        await session.feed(pcm(.4, 2100) + pcm(.5, 0))
        tail = await wait_event(socket, lambda e: e["type"] == "caption"
                                and e["source_text"] == "年轻的老师。")
        await session.feed(pcm(1))
        preview = await wait_event(socket, lambda e: e["type"] == "caption" and not e["is_final"]
                                   and e["segment_id"] > tail["segment_id"])
        assert preview["source_text"] == "今天。"
    finally:
        await session.stop()
