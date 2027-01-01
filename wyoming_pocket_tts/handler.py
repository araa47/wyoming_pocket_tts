"""Wyoming event handler for Pocket TTS."""

import asyncio
import logging
from pathlib import Path

from pocket_tts import TTSModel
from sentence_stream import SentenceBoundaryDetector
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import Attribution, Describe, Info, TtsProgram, TtsVoice
from wyoming.server import AsyncEventHandler
from wyoming.tts import (
    Synthesize,
    SynthesizeChunk,
    SynthesizeStart,
    SynthesizeStop,
    SynthesizeStopped,
    SynthesizeVoice,
)

_LOGGER = logging.getLogger(__name__)

# Process-wide lock serializing generation on the shared TTS model. Pocket TTS's
# streaming generator is not thread-safe on a shared model instance, so concurrent
# requests (e.g. multiple satellites) must take turns. Created lazily on the
# running loop the first time it is needed.
_GENERATION_LOCK: "asyncio.Lock | None" = None


def _generation_lock() -> "asyncio.Lock":
    """Return the process-wide generation lock, creating it on first use."""
    global _GENERATION_LOCK
    if _GENERATION_LOCK is None:
        _GENERATION_LOCK = asyncio.Lock()
    return _GENERATION_LOCK


# Pocket TTS preset voices
PRESET_VOICES = [
    "alba",
    "giovanni",
    "lola",
    "juergen",
    "rafael",
    "estelle",
    "anna",
    "azelma",
    "bill_boerst",
    "caro_davy",
    "charles",
    "cosette",
    "eponine",
    "eve",
    "fantine",
    "george",
    "jane",
    "jean",
    "javert",
    "marius",
    "mary",
    "michael",
    "paul",
    "peter_yearsley",
    "stuart_bell",
    "vera",
]

PRESET_VOICE_LANGUAGES: dict[str, str] = {
    "alba": "english",
    "giovanni": "italian",
    "lola": "spanish",
    "juergen": "german",
    "rafael": "portuguese",
    "estelle": "french",
    "anna": "english",
    "azelma": "english",
    "bill_boerst": "english",
    "caro_davy": "english",
    "charles": "english",
    "cosette": "english",
    "eponine": "english",
    "eve": "english",
    "fantine": "english",
    "george": "english",
    "jane": "english",
    "jean": "english",
    "javert": "english",
    "marius": "english",
    "mary": "english",
    "michael": "english",
    "paul": "english",
    "peter_yearsley": "english",
    "stuart_bell": "english",
    "vera": "english",
}

DEFAULT_PRESET_BY_LANGUAGE: dict[str, str] = {
    "english": "alba",
    "french": "estelle",
    "french_24l": "estelle",
    "german": "juergen",
    "german_24l": "juergen",
    "portuguese": "rafael",
    "portuguese_24l": "rafael",
    "italian": "giovanni",
    "italian_24l": "giovanni",
    "spanish": "lola",
    "spanish_24l": "lola",
}


def preset_voices_for_language(language: "str | None") -> list[str]:
    """Return preset voices that match the selected Pocket TTS language."""
    normalized_language = normalize_language(language)
    base_language = normalized_language.removesuffix("_24l")
    return [
        voice
        for voice in PRESET_VOICES
        if PRESET_VOICE_LANGUAGES.get(voice) == base_language
    ]


def default_preset_for_language(language: "str | None") -> str:
    """Return Pocket TTS's default preset voice for the selected language."""
    return DEFAULT_PRESET_BY_LANGUAGE.get(normalize_language(language), "alba")


# Audio formats accepted for custom voice samples in the voices directory.
AUDIO_EXTENSIONS = {".wav", ".mp3", ".ogg", ".flac", ".m4a", ".safetensors"}

SUPPORTED_LANGUAGES: dict[str, str] = {
    "en": "english",
    "english": "english",
    "fr": "french",
    "french": "french",
    "fr_24l": "french_24l",
    "french_24l": "french_24l",
    "de": "german",
    "german": "german",
    "de_24l": "german_24l",
    "german_24l": "german_24l",
    "pt": "portuguese",
    "portuguese": "portuguese",
    "pt_24l": "portuguese_24l",
    "portuguese_24l": "portuguese_24l",
    "it": "italian",
    "italian": "italian",
    "it_24l": "italian_24l",
    "italian_24l": "italian_24l",
    "es": "spanish",
    "spanish": "spanish",
    "es_24l": "spanish_24l",
    "spanish_24l": "spanish_24l",
}

WYOMING_LANGUAGE_CODES: dict[str, str] = {
    "english": "en",
    "french": "fr",
    "french_24l": "fr",
    "german": "de",
    "german_24l": "de",
    "portuguese": "pt",
    "portuguese_24l": "pt",
    "italian": "it",
    "italian_24l": "it",
    "spanish": "es",
    "spanish_24l": "es",
}

DEFAULT_LANGUAGE = "en"


def normalize_language(language: "str | None") -> str:
    """Return the Pocket TTS language name for a user-supplied language value."""
    if not language:
        return SUPPORTED_LANGUAGES[DEFAULT_LANGUAGE]
    normalized = language.strip().lower().replace("-", "_")
    return SUPPORTED_LANGUAGES.get(normalized, normalized)


def wyoming_language_code(language: str) -> str:
    """Return the Wyoming/Home Assistant language code for a Pocket TTS language."""
    return WYOMING_LANGUAGE_CODES.get(normalize_language(language), DEFAULT_LANGUAGE)


def find_custom_voice_file(voices_dir: str, name: str) -> "Path | None":
    """Return the custom voice sample file for ``name`` in ``voices_dir``, if any."""
    voices_path = Path(voices_dir)
    if not voices_path.exists():
        return None
    for audio_file in voices_path.iterdir():
        if audio_file.suffix.lower() in AUDIO_EXTENSIONS and audio_file.stem == name:
            return audio_file
    return None


def list_custom_voice_names(voices_dir: str) -> list[str]:
    """List custom voice names (file stems) available in ``voices_dir`` (no loading)."""
    voices_path = Path(voices_dir)
    if not voices_path.exists():
        return []
    return [
        f.stem for f in voices_path.iterdir() if f.suffix.lower() in AUDIO_EXTENSIONS
    ]


def plan_voices(
    configured: list[str],
    custom_voice_names: list[str],
    language: "str | None",
) -> tuple[list[str], list[str], str]:
    """Decide which voices to preload, which to advertise, and the default.

    Returns ``(to_preload, to_advertise, default_voice)``.

    When ``configured`` is non-empty the add-on operates in the simple, explicit
    mode the config UI promotes: exactly those voices are preloaded (fast first
    response) and they are the only ones advertised to Home Assistant. The first
    one is the default used when a request does not name a voice.

    When ``configured`` is empty we keep the original behaviour: advertise every
    built-in preset plus any custom files (loaded on demand), preloading only the
    default preset for the language.
    """
    fallback = default_preset_for_language(language)

    # De-dup while preserving order.
    configured = list(dict.fromkeys(v.strip() for v in configured if v.strip()))

    if configured:
        return configured, configured, configured[0]

    advertise = list(dict.fromkeys(PRESET_VOICES + custom_voice_names))
    return [fallback], advertise, fallback


def load_voice(model: TTSModel, name: str, voices_dir: str):
    """Load a single voice state by name (preset or custom file). Returns state or None.

    Each loaded voice holds a sizeable state in memory, so callers preload only the
    voices they need and rely on this for on-demand loading of the rest.
    """
    if name in PRESET_VOICES:
        try:
            # Preset voice name is passed directly (no HF auth required).
            return model.get_state_for_audio_prompt(name)  # type: ignore[arg-type]
        except Exception as e:
            _LOGGER.error("Failed to load preset voice %s: %s", name, e)
            return None
    custom_file = find_custom_voice_file(voices_dir, name)
    if custom_file is not None:
        if getattr(model, "has_voice_cloning", True) is False:
            _LOGGER.warning(
                "Custom voice '%s' requires Pocket TTS voice cloning weights, but "
                "the loaded language model does not have them available. Accept the "
                "Kyutai Pocket TTS model terms and configure HF_TOKEN, or use a preset voice.",
                name,
            )
            return None
        try:
            return model.get_state_for_audio_prompt(str(custom_file))  # type: ignore[arg-type]
        except Exception as e:
            _LOGGER.error("Failed to load custom voice %s: %s", name, e)
    return None


class PocketTTSEventHandler(AsyncEventHandler):
    """Handle Wyoming TTS events with Pocket TTS."""

    # Streaming text input (synthesize-start / -chunk / -stop). The detector is
    # set only while a text stream is open.
    _sentences: "SentenceBoundaryDetector | None" = None
    _stream_voice: "SynthesizeVoice | None" = None

    def __init__(
        self,
        wyoming_info: Info,
        cli_args,
        model: TTSModel,
        voice_states: dict,
        *args,
        **kwargs,
    ) -> None:
        """Initialize handler."""
        super().__init__(*args, **kwargs)
        self.wyoming_info = wyoming_info
        self.cli_args = cli_args
        self.model = model
        self.voice_states = voice_states

    def _load_voice(self, voice_name: str):
        """Load a voice (preset or custom) on-demand."""
        return load_voice(self.model, voice_name, self.cli_args.voices_dir)

    async def _get_or_load_voice(self, voice_name: str):
        """Return a cached voice state, loading it in a worker thread if needed.

        The generation lock is held while loading because
        ``get_state_for_audio_prompt`` runs the model, which is not safe for
        concurrent use with generation on another connection. Holding the lock
        also serializes duplicate concurrent loads of the same voice; the
        re-check after acquiring lets the second request reuse the first one's
        result. The lock is released before ``handle_event`` later acquires it
        again for generation, so there is no deadlock.
        """
        voice_state = self.voice_states.get(voice_name)
        if voice_state is not None:
            return voice_state
        async with _generation_lock():
            # Re-check: another request may have loaded it while we waited.
            voice_state = self.voice_states.get(voice_name)
            if voice_state is None:
                _LOGGER.info("Loading voice on-demand: %s", voice_name)
                voice_state = await asyncio.to_thread(self._load_voice, voice_name)
                if voice_state is not None:
                    self.voice_states[voice_name] = voice_state
        return voice_state

    def _resolve_voice_name(self, synthesize: Synthesize) -> str:
        voice_name = self.cli_args.voice
        if synthesize.voice and synthesize.voice.name:
            voice_name = synthesize.voice.name
        elif synthesize.voice and synthesize.voice.speaker:
            voice_name = synthesize.voice.speaker

        return voice_name

    def _fallback_voice_name(self) -> str:
        if self.cli_args.voice in PRESET_VOICES:
            return self.cli_args.voice
        return default_preset_for_language(self.cli_args.language)

    async def handle_event(self, event: Event) -> bool:
        """Handle Wyoming events."""
        if Describe.is_type(event.type):
            await self.write_event(self.wyoming_info.event())
            _LOGGER.debug("Sent info in response to describe")
            return True

        if SynthesizeStart.is_type(event.type):
            self._sentences = SentenceBoundaryDetector()
            self._stream_voice = SynthesizeStart.from_event(event).voice
            await self._write_audio_start()
            return True

        if SynthesizeChunk.is_type(event.type):
            if self._sentences is not None:
                chunk = SynthesizeChunk.from_event(event)
                for sentence in self._sentences.add_chunk(chunk.text):
                    await self._speak_sentence(sentence)
            return True

        if SynthesizeStop.is_type(event.type):
            if self._sentences is not None:
                await self._speak_sentence(self._sentences.finish())
                self._sentences = None
                await self.write_event(AudioStop().event())
                await self.write_event(SynthesizeStopped().event())
            return True

        if Synthesize.is_type(event.type):
            # Inside a text stream this is a copy of the whole message, sent for
            # servers without streaming support. It has been spoken already.
            if self._sentences is None:
                await self._synthesize(Synthesize.from_event(event))
            return True

        return True

    async def _write_audio_start(self) -> None:
        await self.write_event(
            AudioStart(rate=self.model.sample_rate, width=2, channels=1).event()
        )

    async def _speak_sentence(self, sentence: str) -> None:
        """Speak one sentence of an open text stream."""
        if sentence.strip():
            await self._synthesize(
                Synthesize(text=sentence, voice=self._stream_voice), framed=False
            )

    async def _synthesize(self, synthesize: Synthesize, framed: bool = True) -> None:
        """Generate audio for one piece of text.

        ``framed`` sends AudioStart/AudioStop around the audio. A text stream
        sends one pair around all of its sentences instead.
        """
        _LOGGER.debug(
            "Synthesize request: text=%s, voice=%s",
            synthesize.text,
            synthesize.voice,
        )

        voice_name = self._resolve_voice_name(synthesize)

        _LOGGER.info(
            "Generating speech with voice: %s, language: %s",
            voice_name,
            self.cli_args.language,
        )

        # Get voice state (preset or custom), loading on-demand if not
        # preloaded. The load runs in a worker thread so the event loop
        # stays free to serve other connections (including the Docker
        # healthcheck's describe probe) while a slow custom-voice load or
        # gated HF weights download is in progress.
        voice_state = await self._get_or_load_voice(voice_name)
        if voice_state is None:
            fallback_voice = self._fallback_voice_name()
            if voice_name != fallback_voice:
                _LOGGER.warning(
                    "Voice '%s' not found or unavailable, using fallback preset: %s",
                    voice_name,
                    fallback_voice,
                )
                voice_name = fallback_voice
                voice_state = await self._get_or_load_voice(voice_name)

        if voice_state is None:
            _LOGGER.error(
                "No voice state available! Make sure voice files exist in %s",
                self.cli_args.voices_dir,
            )
            return

        text = (synthesize.text or "").strip()
        sample_rate = self.model.sample_rate
        sample_width = 2  # 16-bit
        channels = 1  # mono

        if not text:
            # Nothing to say: still send a well-formed (empty) audio response
            # so Home Assistant's pipeline completes cleanly.
            await self.write_event(
                AudioStart(
                    rate=sample_rate, width=sample_width, channels=channels
                ).event()
            )
            await self.write_event(AudioStop().event())
            return

        # Stream audio as it is produced, so Home Assistant can begin playback
        # while the rest is still being synthesized. Pocket TTS runs at ~real
        # time on CPU, so buffering the whole clip first delayed all audio by
        # its full duration and could trip HA's TTS timeout on long replies.
        #
        # The streaming loop is inlined here (rather than in a separate async
        # generator) so that on early exit -- cancellation or a mid-stream
        # error -- the worker thread's in-flight model step and the generator
        # itself are cleaned up *before* the generation lock is released. An
        # async generator's ``finally`` does not run synchronously on
        # consumer cancellation (PEP 525 finalization is deferred to GC), so
        # by the time it ran the lock would already be free and a second
        # request could start using the shared model concurrently.
        stream = self.model.generate_audio_stream(voice_state, text)

        def next_chunk_bytes() -> "bytes | None":
            # Pull and convert one chunk; runs in a worker thread. Returns
            # None when the generator is exhausted. chunk is a torch.Tensor
            # of float samples in [-1, 1] -> 16-bit PCM bytes.
            chunk = next(stream, None)
            if chunk is None:
                return None
            return (
                (chunk.clamp(-1.0, 1.0).cpu().numpy() * 32767).astype("int16").tobytes()
            )

        audio_started = False
        try:
            async with _generation_lock():
                pending: "asyncio.Task[bytes | None] | None" = None
                try:
                    if framed:
                        await self._write_audio_start()
                        audio_started = True
                    chunk_count = 0
                    while True:
                        # Shielded so that if this handler is cancelled, the
                        # task keeps running and we can still await its
                        # completion in the finally below -- an un-shielded
                        # cancelled future can never tell us when the worker
                        # thread has actually left the model.
                        pending = asyncio.ensure_future(
                            asyncio.to_thread(next_chunk_bytes)
                        )
                        audio_bytes = await asyncio.shield(pending)
                        pending = None
                        if audio_bytes is None:
                            break
                        await self.write_event(
                            AudioChunk(
                                audio=audio_bytes,
                                rate=sample_rate,
                                width=sample_width,
                                channels=channels,
                            ).event()
                        )
                        chunk_count += 1
                    if framed:
                        await self.write_event(AudioStop().event())
                    _LOGGER.info("Streamed %d audio chunk(s)", chunk_count)
                finally:
                    # Must finish BEFORE the lock is released: a worker
                    # thread may still be inside the model's generator.
                    if pending is not None:
                        await asyncio.shield(asyncio.wait({pending}))
                        if not pending.cancelled() and pending.exception() is not None:
                            _LOGGER.debug(
                                "Generator step failed during cleanup: %s",
                                pending.exception(),
                            )
                    # pocket-tts annotates the stream as a plain Iterator,
                    # but it is a generator at runtime and needs closing.
                    close = getattr(stream, "close", None)
                    if close is not None:
                        await asyncio.shield(asyncio.to_thread(close))
        except Exception as e:
            _LOGGER.exception("Error generating audio: %s", e)
            if audio_started:
                # Best-effort: complete the Wyoming audio framing so HA's
                # pipeline ends now instead of waiting for its TTS timeout.
                try:
                    await self.write_event(AudioStop().event())
                except Exception:
                    _LOGGER.debug("Could not send AudioStop after error", exc_info=True)


def get_wyoming_info(voices: list[str], language: str = DEFAULT_LANGUAGE) -> Info:
    """Create Wyoming info describing available TTS voices."""
    tts_voices = []
    language_code = wyoming_language_code(language)

    kyutai_attribution = Attribution(
        name="Kyutai",
        url="https://kyutai.org/",
    )

    for voice in voices:
        tts_voices.append(
            TtsVoice(
                name=voice,
                attribution=kyutai_attribution,
                installed=True,
                description=f"Pocket TTS voice: {voice}",
                version=None,
                languages=[language_code],
            )
        )

    from . import __version__

    return Info(
        tts=[
            TtsProgram(
                name="pocket-tts",
                attribution=kyutai_attribution,
                installed=True,
                description="Pocket TTS - Fast CPU-based TTS with voice cloning",
                version=__version__,
                voices=tts_voices,
                supports_synthesize_streaming=True,
            )
        ]
    )
