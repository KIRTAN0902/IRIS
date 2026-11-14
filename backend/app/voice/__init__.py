"""Local voice activation and wake-word package for IRIS."""

from app.voice.wake_word import WakeWordService, WakeWordState, wake_word_service

__all__ = ["WakeWordService", "WakeWordState", "wake_word_service"]
