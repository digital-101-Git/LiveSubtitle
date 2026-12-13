"""Fast Qwen's bounded speech previews and independently fed final recognition."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .audio import remove_forced_overlap
from .fast_qwen import FastQwenController, FastSnapshot
from .qwen_streaming import _key
from .revisable_captions import RevisableCaptions
from .sentences import split_sentences
from .settings import EngineError
from .stable_sessions import drive
from .streaming_sentences import SentenceUpdate


def _replaceable_han(char: str) -> bool:
    return "一" <= char <= "鿿" and not char.isnumeric() and char not in "不没无非否未莫别勿"


@dataclass(frozen=True, slots=True)
class _ForcedCut:
    """One already published four-second window, valid only for its direct successor."""
    head: FastSnapshot
    language: str
    left_context: str
    published: tuple[tuple[int, str], ...]

    def audio(self, tail: FastSnapshot) -> bytes | None:
        overlap = self.head.end_sample - tail.start_sample
        if (not tail.is_final or not tail.overlaps_previous or tail.window_id != self.head.window_id + 1
                or overlap != 3200 or not overlap < len(tail.pcm) // 2 <= 24000):
            return None
        # The controller copied 200 ms into the next window. Decode it once.
        return self.head.pcm + tail.pcm[2 * overlap:]

    def correction(self, joined: str, tail: str) -> str | None:
        if self.head.overlaps_previous:
            joined = remove_forced_overlap(self.left_context, joined, self.language)
        parts = split_sentences(joined)
        if len(parts) != len(self.published):
            return None
        # Never reassign earlier sentences or change their translation context.
        if any(_key(old) != _key(new) for (_, old), new in zip(self.published[:-1], parts[:-1])):
            return None
        original = self.published[-1][1]
        old, new, end = _key(original), _key(parts[-1]), _key(tail)
        if len(old) < 2 or not end or len(new) <= len(old):
            return None
        if new.startswith(old):
            added = new[len(old):].lstrip()
            if not added or (old[-1].isascii() and old[-1].isalnum() and new[len(old)].isalnum()):
                return None
            if new.endswith(end) and len(added) <= len(end):
                return parts[-1]
            # The repeated syllable in the overlap can be misheard in isolation.
            if (len(end) == 2 and added == end[-1] and _replaceable_han(end[0])
                    and added in "呀啊吗呢啦嘛吧哟呐哦"):
                return parts[-1]
            return None
        # Only replace a single non-numeric, non-negative Han at the cut
        # when the entire short decode independently supports the new ending.
        if (len(old) >= 4 and new == old[:-1] + end
                and _replaceable_han(old[-1]) and _replaceable_han(end[0])):
            return parts[-1]
        return None


async def run(session):
    detector = (await asyncio.to_thread(session.runtime.create_voice_detector)
                if hasattr(session.runtime, "create_voice_detector") else None)
    controller = FastQwenController(voiced_detector=detector)
    recheck = getattr(session.runtime, "asr_backend", None) == "qwen3_asr"
    cut = None
    previous = ""
    previous_generation = controller.generation
    captions = RevisableCaptions()
    last_decode_seconds = 0.0
    clock = asyncio.get_running_loop().time

    async def drain_recoveries():
        nonlocal previous, previous_generation, captions, cut
        if previous_generation != controller.generation:
            cut = None
            previous = ""
            previous_generation = controller.generation
            session.break_audio_context()
            retired, captions = captions, RevisableCaptions()
            if retired.captions:
                await retired.publish(session, "", "", session.language, True, clock())
        for event in controller.pop_recoveries():
            session.report_overload(event["stage"],
                dropped_audio_seconds=event["dropped_audio_seconds"],
                dropped_items=event["dropped_items"],
                buffer_seconds=controller.buffered_seconds)

    def audio_gap(dropped_samples):
        controller.reset_for_gap(dropped_samples)

    def next_snapshot():
        # Closed windows and the near-endpoint ASR cache remain available even
        # on a slow GPU. Extra prefix inference uses an idle queue only.
        allow_preview = session.audio.bytes == 0 and session.texts.empty() and last_decode_seconds < 0.8
        return controller.next_snapshot(allow_speech_preview=allow_preview)

    async def decode(snapshot):
        if snapshot.cached_text is not None:
            return snapshot.cached_text, snapshot.cached_language
        try:
            return await asyncio.to_thread(session.runtime.transcribe, snapshot.pcm, session.language)
        except EngineError as exc:
            if snapshot.is_final or exc.code not in {"asr_truncated", "asr_invalid_output"}:
                raise
            return "", session.language

    async def recognize(snapshot):
        nonlocal last_decode_seconds
        began = clock()
        text, language = await decode(snapshot)
        # The preview budget tracks one ordinary decode. Adding the optional
        # second pass here can suppress the entire next utterance's preview.
        if snapshot.cached_text is None:
            last_decode_seconds = clock() - began
        candidate = cut
        if (candidate is None or not text.strip() or controller.buffered_seconds > 4.0
                or last_decode_seconds >= 0.8
                or not session.active or session.audio.bytes or session.texts.full()
                or (session.language == "auto" and language != candidate.language)):
            return text, language, None
        pcm = candidate.audio(snapshot)
        if pcm is None:
            return text, language, None
        try:
            joined, detected = await asyncio.to_thread(session.runtime.transcribe, pcm, session.language)
        except EngineError as exc:
            if exc.code not in {"asr_truncated", "asr_invalid_output"}:
                raise
            return text, language, None
        if candidate is not cut or (session.language == "auto" and detected != candidate.language):
            return text, language, None
        return text, language, candidate.correction(joined, text)

    async def accept(snapshot, recognized, _duration):
        nonlocal previous, captions, cut
        await drain_recoveries()
        text, language, correction = recognized
        result = controller.accept(snapshot, text, language)
        if not result.is_final and not result.text:
            return
        current = captions
        if result.is_final:
            # Once ASR accepts a window, its pending finals must survive a gap
            # even if it occurs while sending the first sentence in this batch.
            captions = RevisableCaptions()
        for code in result.warnings:
            await session.emit({"type": "warning", "code": code,
                "message": "최종 음성 인식 결과가 비어 이전 잠정 문구를 표시하지 않았습니다. 다음 음성을 계속 처리합니다."})
        language = result.language if session.language == "auto" else session.language
        text = remove_forced_overlap(previous, result.text, language) if result.overlaps_previous else result.text
        head = cut
        generation = controller.generation
        left_context = previous
        if result.is_final:
            cut = None
            previous = result.text
            if correction is not None and head is not None:
                identifier, original = head.published[-1]
                if identifier not in session._removed_segments:
                    if correction != original:
                        await session._apply_sentences([SentenceUpdate(identifier, correction, True)], language)
                    # Retract any pending tail preview. The revised final owns it.
                    await current.publish(session, "", "", language, True, clock())
                    return
        published = await current.publish(session, text, text, language, result.is_final, clock())
        if (recheck and result.is_final and snapshot.reason == "maximum_window"
                and published and generation == controller.generation):
            cut = _ForcedCut(snapshot, language, left_context, published)

    await drive(session, controller, next_snapshot, recognize, accept,
                on_audio_gap=audio_gap, on_feed=drain_recoveries)
