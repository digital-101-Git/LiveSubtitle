"""Offline Cohere Transcribe 2 recognition for open and finalized audio windows."""
from __future__ import annotations

from pathlib import Path

from .asr_qwen import clear_cuda_cache
from .asr_warmup import SAMPLE_RATE, WARMUP_TOKENS
from .settings import EngineError, normalize_language


class CohereASR:
    def __init__(self, path: Path):
        self.model = self.processor = None
        try:
            import torch
            from transformers import CohereAsrV2ForConditionalGeneration, CohereAsrV2Processor
        except ImportError as exc:
            raise EngineError("asr_runtime_missing", "Cohere Transcribe 2용 PyTorch CUDA와 Transformers 5.27 이상을 설치해 주세요.", 409) from exc
        self.torch = torch
        if not torch.cuda.is_available():
            raise EngineError("asr_gpu_missing", "Cohere Transcribe 2에 사용할 CUDA GPU를 찾지 못했습니다.", 503)
        try:
            self.processor = CohereAsrV2Processor.from_pretrained(path, local_files_only=True, trust_remote_code=False)
            self.model = CohereAsrV2ForConditionalGeneration.from_pretrained(
                path, local_files_only=True, use_safetensors=True, dtype=torch.bfloat16)
            self.model.to("cuda").eval()
        except Exception as exc:
            exc.__traceback__ = None
            self.close()
            raise EngineError("asr_load_failed", "Cohere Transcribe 2 GPU 로딩에 실패했습니다. 모델 파일과 GPU 여유 메모리를 확인해 주세요.", 503) from exc

    def _generate(self, samples, language, **generation_options):
        if self.model is None or self.processor is None:
            raise EngineError("asr_not_ready", "음성 인식 모델이 준비되지 않았습니다.", 409)
        with self.torch.inference_mode():
            inputs = self.processor.apply_transcription_request(
                samples, language=None if language == "auto" else language, transcript_mode="verbatim",
            ).to(self.model.device, dtype=self.model.dtype)
            tokens = self.model.generate(**inputs, do_sample=False, num_beams=1, **generation_options)
            return self.processor.decode(tokens, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"])

    def transcribe(self, samples, language: str | None) -> tuple[str, str]:
        selected = normalize_language(language)
        if self.model is None or self.processor is None:
            raise EngineError("asr_not_ready", "음성 인식 모델이 준비되지 않았습니다.", 409)
        if samples.ndim != 1 or samples.size == 0:
            raise EngineError("invalid_audio", "음성은 비어 있지 않은 16 kHz 모노 PCM이어야 합니다.")
        from faster_whisper.vad import get_speech_timestamps
        # RMS can open a window for music or noise. Gate the whole window like Qwen,
        # then pass its original, untrimmed audio to the model.
        if not get_speech_timestamps(samples, sampling_rate=SAMPLE_RATE):
            return "", selected
        texts = self._generate(samples, selected)
        if not isinstance(texts, list) or len(texts) != 1 or not isinstance(texts[0], str):
            raise EngineError("asr_invalid_output", "Cohere Transcribe 2에서 원문 텍스트를 받지 못했습니다.", 503)
        # The decoder transcribes auto input without returning a detected language code.
        return texts[0].strip(), selected

    def warmup(self) -> None:
        import numpy as np
        from faster_whisper.vad import get_speech_timestamps
        silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
        get_speech_timestamps(silence, sampling_rate=SAMPLE_RATE)
        self._generate(silence, "en", max_new_tokens=WARMUP_TOKENS)
        self.torch.cuda.synchronize(self.model.device)

    def close(self) -> None:
        self.model = self.processor = None
        clear_cuda_cache()
