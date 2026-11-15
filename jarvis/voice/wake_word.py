"""Wake-word detection with openWakeWord ("Hey JARVIS").

Design
------
* openWakeWord ships a pretrained ``hey_jarvis`` model — exactly what we need.
* The detector runs on the same 16 kHz mono int16 stream as the recogniser.
* If openWakeWord is not installed, :class:`WakeWordDetector.available` stays
  False and the voice manager falls back to push-to-talk / always-listen,
  telling the user why rather than failing silently.

Pure detection logic is separated from the audio loop (``process_frame``) so it
can be unit tested without a microphone.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict

import numpy as np

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
FRAME_SAMPLES = 1280        # 80 ms — openWakeWord's native chunk size
DEFAULT_THRESHOLD = 0.55
COOLDOWN_SECONDS = 2.0      # ignore repeat detections right after one fires


class WakeWordDetector:
    def __init__(self, phrase: str = "hey jarvis", threshold: float = DEFAULT_THRESHOLD) -> None:
        self.phrase = (phrase or "hey jarvis").lower()
        self.threshold = threshold
        self._model = None
        self._last_detection = 0.0
        self.available = False
        self.detail = ""
        self._load()

    # -- model loading -----------------------------------------------------
    def _load(self) -> None:
        try:
            import openwakeword  # type: ignore
            from openwakeword.model import Model  # type: ignore
        except ImportError:
            self.detail = ("Wake word needs the 'openwakeword' package "
                           "(pip install openwakeword). Push-to-talk still works.")
            log.info(self.detail)
            return

        # openWakeWord keys its bundled models without a version suffix
        # ("hey_jarvis", "alexa", ...); download_models() needs the same key.
        model_key = self.phrase.replace(" ", "_").removesuffix("_v0.1")
        if "jarvis" not in self.phrase:
            self.detail = (f"openWakeWord has no pretrained model for '{self.phrase}'. "
                           "The bundled models cover 'hey jarvis', 'alexa', 'hey mycroft', "
                           "'hey rhasspy' and 'timer'.")
            log.warning(self.detail)
        try:
            # Ensure the pretrained models are downloaded once.
            known = set(getattr(openwakeword, "MODELS", {}).keys())
            if known and model_key not in known:
                self.detail = (f"openWakeWord has no bundled model '{model_key}'. "
                               f"Available: {', '.join(sorted(known))}.")
                log.warning(self.detail)
                return
            self._download_models(openwakeword, model_key)
            self._model = self._build_model(Model, model_key)
            self.available = True
            self.detail = f"Wake word '{self.phrase}' ready."
            log.info(self.detail)
        except Exception as exc:
            text = str(exc)
            if "NO_SUCHFILE" in text or "File doesn't exist" in text:
                self.detail = (
                    "Wake word model is not downloaded yet. It fetches ~2 MB on "
                    "first use — check your internet connection, then press "
                    "WAKE WORD again. Push-to-talk works without it."
                )
            else:
                self.detail = f"Could not initialise openWakeWord: {text}"
            log.warning(self.detail)
            self._model = None

    # -- detection ---------------------------------------------------------
    def process_frame(self, frame: np.ndarray) -> Dict[str, Any]:
        """Feed one int16 frame; returns scores and whether it triggered."""
        if self._model is None:
            return {"detected": False, "scores": {}, "available": False}
        audio = frame.astype(np.int16, copy=False)
        try:
            scores = self._model.predict(audio)
        except Exception as exc:  # malformed frame
            log.debug("Wake-word predict failed: %s", exc)
            return {"detected": False, "scores": {}, "available": True}

        best_name, best_score = "", 0.0
        for name, score in scores.items():
            if float(score) > best_score:
                best_name, best_score = name, float(score)

        now = time.time()
        detected = best_score >= self.threshold and now - self._last_detection > COOLDOWN_SECONDS
        if detected:
            self._last_detection = now
            log.info("Wake word detected (%s, score %.2f)", best_name, best_score)
        return {"detected": detected, "scores": {k: round(float(v), 3) for k, v in scores.items()},
                "best": best_name, "score": round(best_score, 3), "available": True}

    # -- compatibility across openWakeWord releases ------------------------
    @staticmethod
    def _download_models(openwakeword, model_key: str) -> None:
        """Fetch pretrained models, tolerating older openWakeWord releases.

        0.4.x/0.5.x expose no ``utils.download_models``; they ship the models
        with the package instead, so there is nothing to do.
        """
        utils = getattr(openwakeword, "utils", None)
        downloader = getattr(utils, "download_models", None)
        if downloader is None:
            log.info("openWakeWord has no download_models(); assuming models are bundled.")
            return
        try:
            downloader(model_names=[model_key])
        except Exception as exc:  # first-run download needs internet
            log.info("Wake-word model download skipped (%s); will retry on use.", exc)

    @staticmethod
    def _build_model(model_cls, model_key: str):
        """Construct Model() using whichever keyword this version accepts.

        The argument was renamed across releases (``wakeword_model_paths`` ->
        ``wakeword_models``). Introspection is not reliable because some
        releases wrap ``__init__`` in a decorator that exposes only
        ``(*args, **kwargs)``, so try the modern name first and fall back.
        """
        attempts = (
            {"wakeword_models": [model_key], "inference_framework": "onnx"},
            {"wakeword_model_paths": [model_key], "inference_framework": "onnx"},
            {"wakeword_models": [model_key]},
        )
        last: Exception | None = None
        for kwargs in attempts:
            try:
                return model_cls(**kwargs)
            except TypeError as exc:
                # Wrong keyword for this release - try the next spelling.
                last = exc
                continue
        raise TypeError(f"No supported Model() signature ({last})")

    def retry_load(self) -> bool:
        """Try loading models again (e.g. after the first-run download failed)."""
        if self.available:
            return True
        self._model = None
        self.available = False
        self.detail = ""
        self._load()
        return self.available

    def reset(self) -> None:
        if self._model is not None and hasattr(self._model, "reset"):
            try:
                self._model.reset()
            except Exception:
                pass

    def status(self) -> Dict[str, Any]:
        return {"available": self.available, "phrase": self.phrase,
                "threshold": self.threshold, "detail": self.detail}
