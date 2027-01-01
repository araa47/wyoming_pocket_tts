"""Tests for streaming text input (synthesize-start / -chunk / -stop)."""

from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.tts import (
    Synthesize,
    SynthesizeChunk,
    SynthesizeStart,
    SynthesizeStop,
    SynthesizeStopped,
    SynthesizeVoice,
)
from wyoming_pocket_tts.handler import get_wyoming_info

from tests.test_handler import _FakeModel, _RecordingHandler, _run


class _TextModel(_FakeModel):
    def __init__(self, fail_on=None):
        super().__init__(num_chunks=2)
        self.texts = []
        self.fail_on = fail_on

    def generate_audio_stream(self, voice_state, text, **kwargs):
        self.texts.append(text)
        if text == self.fail_on:
            raise RuntimeError("boom")
        yield from super().generate_audio_stream(voice_state, text)


def _send(handler, *events):
    async def go():
        for event in events:
            assert await handler.handle_event(event.event()) is True

    _run(go())


def _types(handler):
    return [e.type for e in handler.written]


AUDIO = "audio-chunk"
START, STOP, STOPPED = "audio-start", "audio-stop", "synthesize-stopped"


def test_info_advertises_streaming():
    assert get_wyoming_info(["alba"]).tts[0].supports_synthesize_streaming is True


def test_first_sentence_is_spoken_before_the_text_ends():
    handler = _RecordingHandler(_TextModel())
    _send(
        handler,
        SynthesizeStart(voice=SynthesizeVoice(name="alba")),
        SynthesizeChunk(text="It is sunny today. Tomorrow "),
        SynthesizeChunk(text="looks colder"),
    )
    assert handler.model.texts == ["It is sunny today."]
    assert _types(handler) == [START, AUDIO, AUDIO]


def test_whole_stream_has_one_audio_frame_and_ignores_the_full_copy():
    handler = _RecordingHandler(_TextModel())
    _send(
        handler,
        SynthesizeStart(),
        SynthesizeChunk(text="It is sunny today. Tomorrow "),
        SynthesizeChunk(text="looks colder."),
        Synthesize(text="It is sunny today. Tomorrow looks colder."),
        SynthesizeStop(),
    )
    assert handler.model.texts == ["It is sunny today.", "Tomorrow looks colder."]
    assert _types(handler) == [START] + [AUDIO] * 4 + [STOP, STOPPED]


def test_empty_stream_is_well_formed():
    handler = _RecordingHandler(_TextModel())
    _send(handler, SynthesizeStart(), SynthesizeStop())
    assert _types(handler) == [START, STOP, STOPPED]


def test_failed_sentence_still_ends_the_stream():
    handler = _RecordingHandler(_TextModel(fail_on="It is sunny today."))
    _send(
        handler,
        SynthesizeStart(),
        SynthesizeChunk(text="It is sunny today. Tomorrow looks colder."),
        SynthesizeStop(),
    )
    assert _types(handler) == [START, AUDIO, AUDIO, STOP, STOPPED]


def test_plain_synthesize_works_after_a_stream():
    handler = _RecordingHandler(_TextModel())
    _send(handler, SynthesizeStart(), SynthesizeStop())
    handler.written.clear()
    _send(handler, Synthesize(text="Hello there."))
    assert _types(handler) == [START, AUDIO, AUDIO, STOP]
    assert AudioStart.is_type(START) and AudioChunk.is_type(AUDIO)
    assert AudioStop.is_type(STOP) and SynthesizeStopped.is_type(STOPPED)
