"""Offline inventory, lifecycle and session contracts for the Cohere ASR v2 adapter."""
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from engine.asr_cohere import CohereASR
from engine.models import COHERE_ASR_FILES, asr_backend, inventory
from engine.runtime import Runtime
from engine.sessions import StreamSession
from engine.settings import EngineError
from engine.tests.test_qwen_asr import safetensors


@pytest.fixture
def checkpoint(tmp_path):
    path = tmp_path / "models/asr/cohere-transcribe-2.0"
    (path / "alignment_tokenizer").mkdir(parents=True)
    for name in (*COHERE_ASR_FILES, "alignment_tokenizer/tokenizer.json", "alignment_tokenizer/tokenizer_config.json"):
        (path / name).write_text("{}", encoding="utf-8")
    (path / "config.json").write_text(json.dumps({"model_type": "cohere_asr_v2",
        "architectures": ["CohereAsrV2ForConditionalGeneration"]}), encoding="utf-8")
    safetensors(path / "model.safetensors")
    return path


@pytest.mark.parametrize("missing", ["alignment_tokenizer/tokenizer.json", "model.safetensors", "processor_config.json"])
def test_inventory_requires_cohere_processor_and_weights(tmp_path, checkpoint, missing):
    assert inventory(tmp_path)["asr"] == [{"name": "Cohere Transcribe 2 (2B)",
        "path": "models/asr/cohere-transcribe-2.0", "backend": "cohere_asr_v2"}]
    (checkpoint / missing).unlink()
    assert inventory(tmp_path)["asr"] == []
    with pytest.raises(EngineError) as caught:
        asr_backend(checkpoint)
    assert caught.value.code == "asr_incomplete"


@pytest.mark.parametrize("language,requested,reported", [("zh", "zh", "zh"), (None, None, "auto")])
def test_offline_transcript_mode_language_and_chunk_decode(language, requested, reported, monkeypatch):
    monkeypatch.setattr("faster_whisper.vad.get_speech_timestamps", lambda samples, sampling_rate: [1])
    adapter = CohereASR.__new__(CohereASR)
    adapter.torch = SimpleNamespace(inference_mode=nullcontext)
    inputs = {"audio_chunk_index": [(0, None)], "decoder_input_ids": [1]}
    adapter.model = Mock(device="cuda", dtype="bf16")
    adapter.processor = Mock()
    adapter.processor.apply_transcription_request.return_value.to.return_value = inputs
    adapter.processor.decode.return_value = [" 测试 "]
    audio = np.zeros(16000, dtype=np.float32)
    assert adapter.transcribe(audio, language) == ("测试", reported)
    adapter.processor.apply_transcription_request.assert_called_once_with(audio, language=requested, transcript_mode="verbatim")
    adapter.model.generate.assert_called_once_with(**inputs, do_sample=False, num_beams=1)
    adapter.processor.decode.assert_called_once_with(adapter.model.generate.return_value,
        skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"])
    adapter.processor.decode.return_value = []
    with pytest.raises(EngineError) as caught:
        adapter.transcribe(audio, language)
    assert caught.value.code == "asr_invalid_output"


def test_noise_without_silero_speech_never_reaches_decoder():
    adapter = CohereASR.__new__(CohereASR)
    adapter.model, adapter.processor = Mock(), Mock()
    # RMS above the live controller's .002 threshold opens a full raw-noise window.
    noise = np.random.default_rng(42).normal(0, .02, 64000).astype(np.float32)
    assert adapter.transcribe(noise, "auto") == ("", "auto")
    adapter.processor.apply_transcription_request.assert_not_called()
    adapter.model.generate.assert_not_called()


@pytest.mark.asyncio
async def test_prepare_reuses_cohere_and_releases_on_switch(tmp_path, checkpoint, monkeypatch):
    runtime = Runtime(tmp_path)
    translator = tmp_path / "models/translation/test.gguf"
    translator.parent.mkdir(parents=True)
    translator.write_bytes(b"GGUF")
    monkeypatch.setattr(runtime, "_start_llama", AsyncMock())
    monkeypatch.setattr("engine.asr_cohere.CohereASR", factory := Mock())
    settings = {"translation_model": "models/translation/test.gguf", "mode": "local",
                "asr_model": "models/asr/cohere-transcribe-2.0", "asr_hints": ["明朝"]}
    await runtime.prepare(settings)
    await runtime.prepare(settings)
    factory.assert_called_once_with(checkpoint)
    adapter = factory.return_value
    adapter.warmup.assert_called_once_with()
    assert runtime.asr_backend == "cohere_asr_v2"
    adapter.transcribe.return_value = ("发言", "auto")
    assert runtime.transcribe(b"\x00\x00", "auto") == ("发言", "auto")
    # Saved Qwen hints cannot be forwarded to Cohere's language-only prompt.
    assert len(adapter.transcribe.call_args.args) == 2 and adapter.transcribe.call_args.kwargs == {}
    with pytest.raises(EngineError) as caught:
        runtime.transcribe_stream(b"\x00\x00")
    assert caught.value.code == "asr_streaming_unsupported"
    for unsupported in ("alignatt", "stable"):
        with pytest.raises(EngineError) as caught:
            await runtime.prepare({**settings, "asr_profile": unsupported})
        assert caught.value.code == "asr_profile_unsupported" and runtime.asr is adapter
    await runtime.prepare({**settings, "mode": "gemini"})
    adapter.close.assert_called_once_with()
    assert runtime.asr is None and runtime.asr_backend is None


@pytest.mark.asyncio
async def test_cohere_does_not_inherit_saved_qwen_recheck(monkeypatch):
    session = SimpleNamespace(runtime=SimpleNamespace(asr_backend="cohere_asr_v2"),
        settings=SimpleNamespace(data={"asr_profile": "legacy", "qwen_boundary_recheck": True}))
    run = AsyncMock()
    monkeypatch.setattr("engine.fast_qwen_session.run", run)
    await StreamSession._local_once(session)
    run.assert_awaited_once_with(session)
