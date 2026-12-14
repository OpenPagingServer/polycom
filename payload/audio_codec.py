"""Audio adaptation for the endpoint-module PCM streaming contract."""

from collections import deque
import struct

try:
    import av
except ImportError:  # The host OpenPagingServer runtime declares PyAV.
    av = None


PCM_SAMPLE_RATE = 48000
PCM_CHANNELS = 2
PCM_SAMPLE_WIDTH = 2
# OpenPagingServer supplies canonical audio in 20 ms frames. Poly/Spectralink
# compatibility mode fixes G.726QI at 30 ms, and Poly's packet advisory uses
# 30 ms as the typical payload duration for all three multicast codecs.
PCM_FRAME_MS = 20
PCM_FRAME_BYTES = PCM_SAMPLE_RATE * PCM_CHANNELS * PCM_SAMPLE_WIDTH * PCM_FRAME_MS // 1000
PTT_FRAME_MS = 30
PTT_PCM_FRAME_BYTES = PCM_SAMPLE_RATE * PCM_CHANNELS * PCM_SAMPLE_WIDTH * PTT_FRAME_MS // 1000
RTP_CLOCK_RATE = 8000
RTP_SAMPLES_PER_FRAME = RTP_CLOCK_RATE * PTT_FRAME_MS // 1000

CODEC_G726QI = "G.726QI"
CODEC_G722 = "G.722"
CODEC_G711MU = "G.711Mu"
SUPPORTED_CODECS = (CODEC_G711MU, CODEC_G726QI, CODEC_G722)
DEFAULT_CODEC = CODEC_G722

CODEC_SAMPLE_RATES = {
    CODEC_G726QI: 8000,
    CODEC_G722: 16000,
    CODEC_G711MU: 8000,
}
CODEC_FRAME_BYTES = {
    CODEC_G726QI: 90,
    CODEC_G722: 240,
    CODEC_G711MU: 240,
}

# Backwards-compatible names used by the original G.711-only adapter.
ULAW_SAMPLE_RATE = CODEC_SAMPLE_RATES[CODEC_G711MU]
ULAW_FRAME_BYTES = ULAW_SAMPLE_RATE * PCM_FRAME_MS // 1000


def normalize_codec(value):
    codec = str(value or DEFAULT_CODEC).strip()
    aliases = {
        "g726qi": CODEC_G726QI,
        "g.726qi": CODEC_G726QI,
        "g722": CODEC_G722,
        "g.722": CODEC_G722,
        "g711mu": CODEC_G711MU,
        "g.711mu": CODEC_G711MU,
        "g711u": CODEC_G711MU,
        "g.711u": CODEC_G711MU,
    }
    normalized = aliases.get(codec.lower(), codec)
    if normalized not in SUPPORTED_CODECS:
        raise ValueError(f"Unsupported Polycom PTT codec: {codec}")
    return normalized


def _linear_to_ulaw(sample):
    sample = int(sample)
    sign = 0
    if sample < 0:
        sample = -sample
        sign = 0x80
    sample = min(sample, 32635) + 0x84
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (sample & mask):
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def _ulaw_to_linear(value):
    encoded = (~int(value)) & 0xFF
    magnitude = ((encoded & 0x0F) << 3) + 0x84
    magnitude <<= (encoded & 0x70) >> 4
    sample = magnitude - 0x84
    return -sample if encoded & 0x80 else sample


def _samples_to_s16le(samples):
    if not samples:
        return b""
    return struct.pack(f"<{len(samples)}h", *samples)


def _downmix_and_resample_48k_stereo(payload, output_rate):
    """Box-filter stereo 48 kHz s16le PCM to mono 8 or 16 kHz PCM."""
    factor = PCM_SAMPLE_RATE // int(output_rate)
    if factor not in (3, 6):
        raise ValueError(f"Unsupported output sample rate: {output_rate}")
    data = bytes(payload or b"")
    group_bytes = factor * PCM_CHANNELS * PCM_SAMPLE_WIDTH
    usable = len(data) - (len(data) % group_bytes)
    output = []
    for offset in range(0, usable, group_bytes):
        total = 0
        count = 0
        for left, right in struct.iter_unpack("<hh", data[offset:offset + group_bytes]):
            total += int(left) + int(right)
            count += 2
        sample = int(round(total / count)) if count else 0
        output.append(max(-32768, min(32767, sample)))
    return _samples_to_s16le(output)


def _ulaw_to_pcm_s16le_48k_stereo(data):
    output = []
    for value in data:
        sample = _ulaw_to_linear(value)
        for _ in range(PCM_SAMPLE_RATE // ULAW_SAMPLE_RATE):
            output.extend((sample, sample))
    return _samples_to_s16le(output)


def pcm_s16le_48k_stereo_to_ulaw(payload):
    """Downmix and encode endpoint PCM as 20 ms, 8 kHz G.711 mu-law."""
    pcm = _downmix_and_resample_48k_stereo(payload, ULAW_SAMPLE_RATE)
    return bytes(_linear_to_ulaw(sample[0]) for sample in struct.iter_unpack("<h", pcm))


class _PyAvEncoder:
    def __init__(self, codec, frame_ms):
        if av is None:
            raise RuntimeError(
                f"PyAV is required to encode {codec}; install the OpenPagingServer runtime dependencies."
            )
        self.codec = codec
        if codec == CODEC_G722:
            codec_name = "g722"
            sample_rate = 16000
            bit_rate = 64000
        elif codec == CODEC_G726QI:
            # G.726QI uses the 24 kbit/s mode: 90 bytes per 30 ms. The
            # Spectralink/Poly QI wire format uses the legacy left-aligned
            # G.726 codeword packing, not RFC 3551's right-aligned G726 RTP
            # packing. Decoding the latter as QI produces loud static.
            codec_name = "g726"
            sample_rate = 8000
            bit_rate = 24000
        else:
            raise ValueError(f"PyAV encoder is not used for {codec}")
        self.sample_rate = sample_rate
        self.frame_bytes = CODEC_FRAME_BYTES[codec] * frame_ms // PTT_FRAME_MS
        self.context = av.CodecContext.create(codec_name, "w")
        self.context.sample_rate = sample_rate
        self.context.layout = "mono"
        self.context.format = "s16"
        self.context.bit_rate = bit_rate
        self.context.open()
        # Keep the anti-aliasing filter state across transport frames.
        self.resampler = (
            av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
            if codec == CODEC_G722 else None
        )
        self.output = bytearray()
        self.closed = False

    def _collect(self, packets):
        for packet in packets:
            self.output.extend(bytes(packet))
        frames = []
        while len(self.output) >= self.frame_bytes:
            frames.append(bytes(self.output[:self.frame_bytes]))
            del self.output[:self.frame_bytes]
        return frames

    def encode(self, pcm):
        if self.closed:
            return []
        if self.resampler is not None:
            samples = len(pcm) // (PCM_SAMPLE_WIDTH * PCM_CHANNELS)
            frame = av.AudioFrame(format="s16", layout="stereo", samples=samples)
            frame.sample_rate = PCM_SAMPLE_RATE
            frame.planes[0].update(pcm)
            frames = []
            for mono_frame in self.resampler.resample(frame):
                frames.extend(self._collect(self.context.encode(mono_frame)))
            return frames
        samples = len(pcm) // PCM_SAMPLE_WIDTH
        frame = av.AudioFrame(format="s16", layout="mono", samples=samples)
        frame.sample_rate = self.sample_rate
        frame.planes[0].update(pcm)
        return self._collect(self.context.encode(frame))

    def flush(self):
        if self.closed:
            return []
        self.closed = True
        frames = []
        if self.resampler is not None:
            for mono_frame in self.resampler.resample(None):
                frames.extend(self._collect(self.context.encode(mono_frame)))
        frames.extend(self._collect(self.context.encode(None)))
        if self.output:
            raise RuntimeError(
                f"{self.codec} encoder returned an incomplete {len(self.output)}-byte transport frame."
            )
        return frames


class EndpointPcmToCodecs:
    """Buffer endpoint audio and emit synchronized Poly codec frames."""

    def __init__(self, codecs=None, accept_legacy_ulaw=True, *, frame_ms=PTT_FRAME_MS, input_mode=None):
        self.pcm_frame_bytes = PTT_PCM_FRAME_BYTES * frame_ms // PTT_FRAME_MS
        requested = codecs or (DEFAULT_CODEC,)
        self.codecs = tuple(dict.fromkeys(normalize_codec(codec) for codec in requested))
        self.accept_legacy_ulaw = bool(accept_legacy_ulaw)
        self.input_mode = input_mode
        self.pending = bytearray()
        self.encoders = {
            codec: _PyAvEncoder(codec, frame_ms)
            for codec in self.codecs
            if codec in (CODEC_G722, CODEC_G726QI)
        }
        self.frames = {codec: deque() for codec in self.codecs}
        self.closed = False

    def _drain(self):
        output = []
        while self.codecs and all(self.frames[codec] for codec in self.codecs):
            output.append({codec: self.frames[codec].popleft() for codec in self.codecs})
        return output

    def _encode_pcm(self, pcm_frame):
        pcm_by_rate = {}
        for codec in self.codecs:
            if codec == CODEC_G722:
                self.frames[codec].extend(self.encoders[codec].encode(pcm_frame))
                continue
            sample_rate = CODEC_SAMPLE_RATES[codec]
            pcm = pcm_by_rate.get(sample_rate)
            if pcm is None:
                pcm = _downmix_and_resample_48k_stereo(pcm_frame, sample_rate)
                pcm_by_rate[sample_rate] = pcm
            if codec == CODEC_G711MU:
                encoded = bytes(_linear_to_ulaw(sample[0]) for sample in struct.iter_unpack("<h", pcm))
                self.frames[codec].append(encoded)
            else:
                self.frames[codec].extend(self.encoders[codec].encode(pcm))

    def feed(self, chunk):
        if self.closed:
            return []
        data = bytes(chunk or b"")
        if not data:
            return []
        # An older endpoint manager delivered one 160-byte PCMU frame per
        # callback. Convert it to the canonical PCM timeline before forming
        # Poly's wire frames.
        if self.input_mode is None:
            self.input_mode = (
                "ulaw"
                if self.accept_legacy_ulaw and len(data) == ULAW_FRAME_BYTES
                else "pcm"
            )
        if self.input_mode == "ulaw":
            data = _ulaw_to_pcm_s16le_48k_stereo(data)
        self.pending.extend(data)
        while len(self.pending) >= self.pcm_frame_bytes:
            pcm_frame = bytes(self.pending[:self.pcm_frame_bytes])
            del self.pending[:self.pcm_frame_bytes]
            self._encode_pcm(pcm_frame)
        return self._drain()

    def feed_silence(self):
        if self.closed:
            return []
        self._encode_pcm(bytes(self.pcm_frame_bytes))
        return self._drain()

    def flush(self):
        if self.closed:
            return []
        if self.pending:
            pcm_frame = bytes(self.pending[:self.pcm_frame_bytes]).ljust(self.pcm_frame_bytes, b"\x00")
            self.pending.clear()
            self._encode_pcm(pcm_frame)
        for codec, encoder in self.encoders.items():
            self.frames[codec].extend(encoder.flush())
        self.closed = True
        output = self._drain()
        leftovers = {codec: len(frames) for codec, frames in self.frames.items() if frames}
        if leftovers:
            raise RuntimeError(f"Codec encoders produced unsynchronized frames: {leftovers}")
        return output


class EndpointPcmToUlaw:
    """Backwards-compatible single-codec G.711 mu-law adapter."""

    def __init__(self, accept_legacy_ulaw=True):
        self.converter = EndpointPcmToCodecs(
            (CODEC_G711MU,), accept_legacy_ulaw=accept_legacy_ulaw
        )

    @property
    def pending(self):
        return self.converter.pending

    def feed(self, chunk):
        return [frames[CODEC_G711MU] for frames in self.converter.feed(chunk)]

    def flush(self):
        return [frames[CODEC_G711MU] for frames in self.converter.flush()]
