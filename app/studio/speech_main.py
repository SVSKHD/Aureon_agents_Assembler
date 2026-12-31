"""Runs on its own, not as part of the app: hears 16 kHz samples and writes the words with their
times. python -I speech_main.py <packages> <model> <samples> <language or -> <threads> <out>

Its memory goes back when it ends, and nothing of the app (settings, keys, database) is in it."""

import json
import os
import sys


def main() -> None:
    packages, model, samples, language, threads, out = sys.argv[1:]
    os.environ["HF_HUB_OFFLINE"] = "1"
    sys.path.insert(0, packages)
    import numpy as np
    from faster_whisper import WhisperModel  # type: ignore[import-not-found,unused-ignore]

    pcm = np.fromfile(samples, "<i2").astype(np.float32) / 32768
    heard, info = WhisperModel(
        model, device="cpu", compute_type="int8", cpu_threads=int(threads), local_files_only=True
    ).transcribe(
        pcm, language=None if language == "-" else language, beam_size=5, word_timestamps=True,
        condition_on_previous_text=False,
        # Without the default's further tries: on speech it does not understand they take many times
        # as long, more memory than there is, and end in invented words.
        temperature=0.0, max_new_tokens=200,
    )  # fmt: skip
    words = []
    for part in heard:  # it listens while this runs
        for w in part.words or []:
            if w.word.strip():
                words.append([w.word.strip(), round(w.start, 3), round(w.end, 3),
                              round(w.probability, 2)])  # fmt: skip
        print(f"out_time_us={int(part.end * 1e6)}\nprogress=continue", flush=True)
    with open(out, "w") as f:
        json.dump({"language": info.language, "words": words}, f)


if __name__ == "__main__":
    main()
