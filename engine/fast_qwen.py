"""Qwen chunks with provisional previews, conservative endpoints and VAD hints.

PCM ownership follows the legacy four-second/200-ms-overlap policy. Sustained
Silero confidence can admit soft speech in quiet input without attenuating or
amplifying the audio. All mutable methods run on the caller's event loop.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import struct

from .settings import EngineError


@dataclass(frozen=True, slots=True)
class FastSnapshot:
    window_id: int
    start_sample: int
    end_sample: int
    pcm: bytes
    is_final: bool
    speculative: bool
    reason: str
    speech_revision: int
    overlaps_previous: bool
    cached_text: str | None = None
    cached_language: str = "auto"


@dataclass(frozen=True, slots=True)
class FastResult:
    text: str = ""
    language: str = "auto"
    is_final: bool = False
    overlaps_previous: bool = False
    reason: str = ""
    warnings: tuple[str, ...] = ()


@dataclass(slots=True)
class _Window:
    identifier: int
    start: int
    pcm: bytearray = field(default_factory=bytearray)
    overlaps_previous: bool = False
    continuation: bool = False
    voiced: int = 0
    silent: int = 0
    rms_silent: int = 0
    neural_seen: bool = False
    speech_revision: int = 0
    pause_id: int = 0
    last_spec_pause: int = -1
    closed: bool = False
    reason: str = ""
    cached: tuple[FastSnapshot, str, str] | None = None
    had_early_text: bool = False
    sent_speech_preview: bool = False

    @property
    def end(self):
        return self.start + len(self.pcm) // 2


class FastQwenController:
    frame_bytes = 640
    # Durations count 20 ms of input, not independent Silero predictions.
    quiet_onset_frames = 5
    quiet_holdoff_frames = 50
    maximum_window_seconds = 4.0
    speculative_silence_seconds = .2
    final_silence_seconds = .5
    # A four-second in-flight window plus at most about six seconds queued.
    maximum_buffer_seconds = 10.0
    maximum_windows = 8

    def __init__(self, *, threshold=.002, voiced_detector=None):
        self.threshold = threshold
        self.voiced_detector = voiced_detector
        self._quiet_holdoff = self._quiet_frames = 0
        self._pending = bytearray()
        self._prefix = deque(maxlen=20)
        self._windows = deque()
        self._active = None
        self._request = None
        self._sample = 0
        self._next_id = 1
        self._stopped = False
        self._finished = False
        self._pending_continuation = False
        self.generation = 0
        self._discard_request = False
        self._gap_before_next = False
        # Coalesce by the two bounds so an unconsumed diagnostic queue cannot
        # itself grow while a recognition worker is blocked.
        self._recoveries = {}
        self.statistics = {"speculative_requests": 0, "cache_reuses": 0,
                           "stale_speculation": 0, "rms_endpoints": 0,
                           "neural_endpoints": 0, "maximum_endpoints": 0}

    @property
    def buffered_seconds(self):
        return (len(self._pending) + sum(len(w.pcm) for w in self._windows)
                + sum(len(frame) for _, frame in self._prefix)) / 32000

    @property
    def recognition_pending(self):
        return self._request is not None

    def pop_recoveries(self):
        recoveries = list(self._recoveries.values())
        self._recoveries.clear()
        return recoveries

    @staticmethod
    def _range_samples(ranges):
        total, frontier = 0, -1
        for start, end in sorted(ranges):
            total += max(0, end - max(start, frontier))
            frontier = max(frontier, end)
        return total

    def _record_recovery(self, stage, removed, *, extra_samples=0):
        if not removed and not extra_samples:
            return
        lost = [(window.start, window.end) for window in removed]
        kept = [(window.start, window.end) for window in self._windows]
        kept.extend((start, start + len(frame)//2) for start, frame in self._prefix)
        # Forced-cut overlap is one original audio interval, not two losses.
        intersections = [(max(a, c), min(b, d)) for a, b in lost for c, d in kept
                         if max(a, c) < min(b, d)]
        samples = self._range_samples(lost) - self._range_samples(intersections) + extra_samples
        event = self._recoveries.setdefault(stage, {
            "stage": stage, "dropped_audio_seconds": 0.0,
            "dropped_items": 0, "buffer_seconds": 0.0})
        event["dropped_audio_seconds"] += samples / 16000
        event["dropped_items"] += len(removed)
        event["buffer_seconds"] = self.buffered_seconds

    def _drop_oldest(self):
        window = self._windows.popleft()
        if self._request is not None and self._request.window_id == window.identifier:
            # Keep the outstanding slot occupied until its worker returns.
            self._discard_request = True
        if self._active is window:
            self._active = None
            self._pending_continuation = False
        return window

    def _recover(self, stage, *, incoming_bytes=0):
        removed = []
        while self._windows and (
                len(self._windows) > self.maximum_windows
                or self.buffered_seconds + incoming_bytes / 32000 > self.maximum_buffer_seconds):
            removed.append(self._drop_oldest())
        if not removed:
            return
        self.generation += 1
        if self._windows:
            self._windows[0].overlaps_previous = False
        else:
            self._gap_before_next = True
        self._record_recovery(stage, removed)

    def reset_for_gap(self, dropped_samples=0):
        """Forget pre-gap audio without rewinding the original input clock."""
        if not isinstance(dropped_samples, int) or dropped_samples < 0:
            raise ValueError("Expected a nonnegative number of dropped samples.")
        pending_samples = len(self._pending) // 2
        removed = list(self._windows)
        prefix_samples = self._range_samples((start, start + len(frame)//2)
                                            for start, frame in self._prefix)
        # Prefix can duplicate the final silence of a waiting window.
        overlap = self._range_samples((max(w.start, start), min(w.end, start + len(frame)//2))
            for w in removed for start, frame in self._prefix
            if max(w.start, start) < min(w.end, start + len(frame)//2))
        self._windows.clear()
        self._active = None
        self._prefix.clear()
        self._pending.clear()
        self._pending_continuation = False
        self._gap_before_next = True
        self._discard_request = self._request is not None
        self._sample += dropped_samples + pending_samples
        self.generation += 1
        self._quiet_holdoff = self._quiet_frames = 0
        reset = getattr(self.voiced_detector, "reset", None)
        if reset is not None:
            reset()
        self._record_recovery("fast_qwen_buffer", removed,
                              extra_samples=prefix_samples - overlap + pending_samples)

    def _frame_activity(self, pcm):
        """Return input activity and the endpoint hint from one detector call."""
        samples = struct.unpack(f"<{len(pcm)//2}h", pcm)
        rms = math.sqrt(sum(value * value for value in samples) / len(samples)) / 32768
        voiced = rms >= self.threshold
        if self.voiced_detector is None:
            return voiced, False
        neural = bool(self.voiced_detector(pcm))
        # OnlineSpeechGate keeps the raw probability even when its RMS floor
        # vetoes a frame. Boolean-only detectors retain their original behavior.
        probability = getattr(self.voiced_detector, "probability", 0.0)
        if rms >= .004:
            self._quiet_holdoff = self.quiet_holdoff_frames
        elif self._quiet_holdoff:
            self._quiet_holdoff -= 1
        # After normal-level audio, do not promote its soft tail or background.
        # Actual silence always clears the latch, including between model frames.
        if self._quiet_holdoff or rms < .0001 or not .50 <= probability <= 1:
            self._quiet_frames = 0
        elif self._quiet_frames < self.quiet_onset_frames:
            if probability < .90:
                self._quiet_frames = 0
            elif len(pcm) == self.frame_bytes:
                self._quiet_frames += 1
        if not voiced and self._quiet_frames >= self.quiet_onset_frames:
            return True, True
        return voiced, neural

    def _new_window(self, start, pcm=b"", overlaps_previous=False, *, continuation=False):
        if self._gap_before_next:
            overlaps_previous = False
            self._gap_before_next = False
        window = _Window(self._next_id, start, bytearray(pcm), overlaps_previous,
                         continuation=continuation)
        self._next_id += 1
        self._windows.append(window)
        self._active = window
        stage = "fast_qwen_windows" if len(self._windows) > self.maximum_windows else "fast_qwen_buffer"
        self._recover(stage)
        return window

    def feed(self, pcm):
        if self._stopped:
            return
        if self._finished:
            raise RuntimeError("Audio has already ended.")
        if not isinstance(pcm, (bytes, bytearray)) or len(pcm) % 2 or len(pcm) > 32000:
            raise ValueError("Expected at most one second of complete PCM16 samples.")
        self._recover("fast_qwen_buffer", incoming_bytes=len(pcm))
        self._pending.extend(pcm)
        while len(self._pending) >= self.frame_bytes:
            frame = bytes(self._pending[:self.frame_bytes])
            del self._pending[:self.frame_bytes]
            start = self._sample
            self._sample += 320
            voiced, neural_voice = self._frame_activity(frame)
            if self._active is None:
                if not voiced:
                    self._pending_continuation = False
                    self._prefix.append((start, frame))
                    continue
                prefix_start = self._prefix[0][0] if self._prefix else start
                prefix = b"".join(item for _, item in self._prefix)
                self._prefix.clear()
                self._new_window(prefix_start, prefix, continuation=self._pending_continuation)
                self._pending_continuation = False
            window = self._active
            # A forced carry is a continuation only if new speech directly
            # follows the cut. Preserve a captured short tail through its
            # ending silence, but do not relax the minimum for a new burst.
            if not voiced and window.voiced == 0:
                window.continuation = False
            window.pcm.extend(frame)
            window.voiced += int(voiced)
            window.rms_silent = 0 if voiced else window.rms_silent + 1
            window.neural_seen |= neural_voice
            endpoint_voice = voiced and (not window.neural_seen or neural_voice)
            if endpoint_voice:
                window.silent = 0
            else:
                if not window.silent:
                    window.pause_id += 1
                window.silent += 1
            if voiced:
                # Both RMS-positive input and newly admitted quiet speech
                # invalidate any transcript computed before this frame.
                window.speech_revision += 1
                window.cached = None
            if window.silent * .02 >= self.final_silence_seconds:
                reason = "rms_silence" if window.rms_silent >= 25 else "neural_silence"
                self._close(window, reason)
            elif len(window.pcm) / 32000 >= self.maximum_window_seconds:
                self._close(window, "maximum_window")
        # A silence endpoint can add a copied prefix after the admission check.
        self._recover("fast_qwen_buffer")

    def _close(self, window, reason):
        window.closed, window.reason = True, reason
        self._active = None
        # A neural hint can cut continuous speech. The immediately following
        # positive-RMS tail belongs to that utterance even when shorter than
        # the usual 200-ms minimum. Actual RMS silence breaks this continuity.
        self._pending_continuation = reason == "neural_silence" and window.rms_silent == 0
        if reason == "maximum_window":
            self.statistics["maximum_endpoints"] += 1
            # Exactly the legacy 200-ms forced-cut overlap; no text timing.
            tail = bytes(window.pcm[-6400:])
            self._new_window(window.end - len(tail)//2, tail, True,
                             continuation=(window.rms_silent == 0 and
                                           window.voiced >= (1 if window.continuation else 10)))
        elif reason in {"rms_silence", "neural_silence"}:
            self.statistics["rms_endpoints" if reason == "rms_silence" else "neural_endpoints"] += 1
            # Copy only actual low-RMS silence. A neural endpoint may contain
            # real speech in its tail, which must not be replayed as a new line.
            count = min(20, window.rms_silent)
            if count:
                tail = bytes(window.pcm[-count*self.frame_bytes:])
                first = window.end - len(tail)//2
                self._prefix.extend((first+i//2, tail[i:i+self.frame_bytes])
                                    for i in range(0, len(tail), self.frame_bytes))

    def next_snapshot(self, *, allow_speech_preview=False):
        if self._stopped or self._request is not None:
            return None
        while self._windows:
            window = self._windows[0]
            has_speech = window.voiced >= (1 if window.continuation else 10)
            if window.closed and not has_speech:
                self._windows.popleft()
                continue
            # Neural-only quiet can still contain music or missed speech. Any
            # positive-RMS continuation invalidates early text, so decoding it
            # early would usually just add a second full model call. Precompute
            # only during actual RMS quiet; neural final endpoints stay active.
            speculative = (not window.closed and window.silent*.02 >= self.speculative_silence_seconds
                           and window.rms_silent*.02 >= self.speculative_silence_seconds
                           and window.last_spec_pause != window.pause_id)
            # One mid-speech decode per window. Skip the opportunity if the
            # worker only catches up near the hard cut or the endpoint is forming.
            # A preview never consumes PCM or becomes an authoritative ASR result.
            speech_preview = (allow_speech_preview and not window.closed
                              and not window.sent_speech_preview and not window.silent
                              and 1.4 <= len(window.pcm) / 32000 <= 2.4)
            if not has_speech or not (window.closed or speculative or speech_preview):
                return None
            cached = window.cached if window.closed else None
            if cached and (cached[0].speech_revision != window.speech_revision or not cached[1]):
                cached = None
            reason = window.reason if window.closed else ("speech_preview" if speech_preview else "early_silence")
            snapshot = FastSnapshot(window.identifier, window.start, window.end, bytes(window.pcm),
                                    window.closed, speculative, reason,
                                    window.speech_revision, window.overlaps_previous,
                                    cached[1] if cached else None, cached[2] if cached else "auto")
            if speculative:
                window.last_spec_pause = window.pause_id
                self.statistics["speculative_requests"] += 1
            if speech_preview:
                window.sent_speech_preview = True
            if cached:
                self.statistics["cache_reuses"] += 1
            self._request = snapshot
            return snapshot
        return None

    def accept(self, snapshot, text, language="auto"):
        if self._stopped:
            return FastResult()
        if snapshot is not self._request:
            raise RuntimeError("Recognition does not belong to the outstanding snapshot.")
        self._request = None
        if self._discard_request:
            self._discard_request = False
            return FastResult()
        if not isinstance(text, str) or len(text) > 6000:
            raise EngineError("transcript_too_long", "음성 인식 결과의 길이가 올바르지 않습니다.")
        window = self._windows[0]
        if window.identifier != snapshot.window_id:
            raise RuntimeError("The audio window changed before recognition completed.")
        text = text.strip()
        if snapshot.reason == "speech_preview":
            if window.closed:
                return FastResult()  # Decode the authoritative window immediately.
            window.had_early_text |= bool(text)
            return FastResult(text, language, overlaps_previous=window.overlaps_previous, reason=snapshot.reason)
        if snapshot.speculative:
            window.had_early_text |= bool(text)
            if snapshot.speech_revision != window.speech_revision:
                self.statistics["stale_speculation"] += 1
                return FastResult()
            if not window.closed:
                window.cached = (snapshot, text, language)
                return FastResult(text, language, overlaps_previous=window.overlaps_previous, reason=snapshot.reason)
            if not text:
                return FastResult()  # Empty early ASR cannot replace final ASR.
            self.statistics["cache_reuses"] += 1
        self._windows.popleft()
        warnings = ("fast_qwen_empty_final",) if not text and window.had_early_text else ()
        return FastResult(text, language, True, window.overlaps_previous, window.reason, warnings)

    def finish(self):
        if self._stopped or self._finished:
            return
        self._finished = True
        if self._active is not None:
            if self._pending:
                voiced, _ = self._frame_activity(bytes(self._pending))
                if voiced:
                    self._active.speech_revision += 1
                    self._active.cached = None
                self._active.pcm.extend(self._pending)
                self._pending.clear()
            self._close(self._active, "end_of_stream")

    def stop(self):
        self._stopped = True
        self._request = self._active = None
        self._pending_continuation = False
        self._windows.clear()
        self._prefix.clear()
        self._pending.clear()
        self._recoveries.clear()
        self._discard_request = False
