"""The tinyasr engine (tinyasr/, see PROVENANCE.md): ctypes around the library
that tinyasr/build.sh builds. German and/or English; with both, which of the two
a clip is in is detected for every dictation."""
import ctypes as C
import json
import re
from pathlib import Path

import numpy as np

LIBRARY = Path.home() / ".local" / "share" / "dictate" / "lib" / "libtinyasr.so"
PACKS = {"de": "fr-de.tzf", "en": "en-es-it-pt.tzf"}

def _plain_stops(text: str) -> str:
    """The model ends a sentence it takes to be cut off with "..."; a full stop will do
    (or nothing, where other punctuation is already there)."""
    return re.sub(r"([.,:;?!]?)(?:\.{3}|\u2026)", lambda m: m[1] or ".", text)


_P, _S, _Z, _F = C.c_void_p, C.c_char_p, C.c_size_t, C.POINTER(C.c_float)


def _library():
    lib = C.CDLL(str(LIBRARY))
    for name, res, args in (
            ("tinyasr_load_file", _P, (_S, _S, _S, _Z)),
            ("tinyasr_set_threads", None, (_P, C.c_uint32)),
            ("tinyasr_free", None, (_P,)),
            ("tinyasr_file_new", _P, (_P, _S, C.c_uint32, _S, _Z)),
            ("tinyasr_file_push", None, (_P, _F, _Z)),
            ("tinyasr_file_finish", None, (_P,)),
            ("tinyasr_file_next", _S, (_P,)),
            ("tinyasr_file_free", None, (_P,)),
            ("tinylid_load", _P, (_S, _Z)),
            ("tinylid_set_vad", C.c_int32, (_P, _S, _Z)),
            ("tinylid_set_threads", None, (_P, C.c_uint32)),
            ("tinylid_detect", C.c_int32, (_P, _F, _Z, _S, _S, _Z, _F)),
            ("tinylid_free", None, (_P,))):
        f = getattr(lib, name)
        f.restype, f.argtypes = res, list(args)
    return lib


class Engine:
    """Not thread-safe: the caller serializes decode()."""
    _last_lang = None   # for a clip the detector cannot place

    def __init__(self, model_dir: Path, num_threads: int, languages: tuple):
        self._lib = _library()
        self._dir = model_dir
        self._threads = num_threads
        self._languages = languages
        self._models = {}   # language -> loaded model, each on first use
        self._lid = None
        if len(languages) == 1:
            self._model(languages[0])   # load now, not at the first decode
            return
        lid = (model_dir / "tinylid.bin").read_bytes()
        vad = (model_dir / "silero_vad.onnx").read_bytes()
        self._lid = self._lib.tinylid_load(lid, len(lid))
        if not self._lid or self._lib.tinylid_set_vad(self._lid, vad, len(vad)) != 0:
            raise RuntimeError("tinyasr: could not load the language detector")
        self._lib.tinylid_set_threads(self._lid, num_threads)

    def __del__(self):
        lib = getattr(self, "_lib", None)
        if lib is None:
            return
        for m in self._models.values():
            lib.tinyasr_free(m)
        if self._lid:
            lib.tinylid_free(self._lid)

    def _model(self, lang: str):
        if lang not in self._models:
            err = C.create_string_buffer(512)
            m = self._lib.tinyasr_load_file(str(self._dir / PACKS[lang]).encode(),
                                            str(self._dir / "silero_vad.onnx").encode(), err, len(err))
            if not m:
                raise RuntimeError(f"tinyasr: {err.value.decode(errors='replace')}")
            self._lib.tinyasr_set_threads(m, self._threads)
            self._models[lang] = m
        return self._models[lang]

    def decode(self, audio: np.ndarray) -> str:
        """float32 mono 16 kHz in [-1, 1] -> text."""
        audio = np.ascontiguousarray(audio, np.float32)
        ptr = audio.ctypes.data_as(_F)
        if len(self._languages) == 1:
            return self._transcribe(self._languages[0], ptr, len(audio))
        out, p = C.create_string_buffer(32), C.c_float()
        if self._lib.tinylid_detect(self._lid, ptr, len(audio), b"de,en", out, len(out), C.byref(p)) == 1:
            lang = Engine._last_lang = out.value.decode()
        else:
            lang = Engine._last_lang or "en"
        text = self._transcribe(lang, ptr, len(audio))
        if not text:
            # The detector takes some English for German, and that model then returns
            # nothing. Its confidence does not tell (real German scores as low as 0.1).
            other = "en" if lang == "de" else "de"
            text = self._transcribe(other, ptr, len(audio))
            if text:
                Engine._last_lang = other
        return text

    def _transcribe(self, lang: str, ptr, n: int) -> str:
        model = self._model(lang)
        err = C.create_string_buffer(512)
        h = self._lib.tinyasr_file_new(model, lang.encode(), 0, err, len(err))
        if not h:
            raise RuntimeError(f"tinyasr: {err.value.decode(errors='replace')}")
        words = []

        def drain():
            while (r := self._lib.tinyasr_file_next(h)) is not None:
                j = json.loads(r)
                words.extend(x["text"] for x in (j if isinstance(j, list) else [j]))

        try:
            self._lib.tinyasr_file_push(h, ptr, n)
            drain()
            self._lib.tinyasr_file_finish(h)
            drain()
        finally:
            self._lib.tinyasr_file_free(h)
        return _plain_stops(" ".join(words).strip())
