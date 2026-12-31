# Spasta Studio: when each word is said

For captions with real times, cutting a video by its transcript, and shortening pauses. Code:
`app/studio/speech.py`, `app/studio/speech_main.py`, `app/api/v1/studio_speech.py`.

## What is kept

The words stand with the file they belong to (`meta.speech`), not with a project revision: cutting,
moving or slowing a clip changes where a word is on the timeline, never where it is in the file. The
editor works that out itself.

`GET .../assets/{asset_id}/words` gives `[text, begins, ends, how sure]` in seconds, `null` when nobody
listened yet, and in `hears` the languages this server can listen to (`any`: it recognises the
language). An empty list means it cannot, and the editor offers nothing then.

Two ways in:

- `POST .../words` queues a `speech` job in the `media` lane.
- `PUT .../words` takes the words from whoever made the narration and knows them already. This needs no
  recogniser and is better than listening, because nothing is guessed.

## A script corrects spelling, never time

With `script`, each heard word takes the spelling of the word it matches: names, Telugu, numbers. A
word that was said without standing in the script stays as it was heard. A word of the script that was
not heard is left out: its time would be a guess.

## The recogniser

faster-whisper with Whisper small (both MIT), 8-bit on the processor. It uses no service, no key and no
tokens, and it has no network. It is a program of its own, started for one recording and ended after it
(about 650 MB of memory meanwhile, at most 1.9 GB); it gets the samples and nothing of the app. A file
may be 10 minutes long. Recognition is wrong at times, above all in names and over music. `how sure` below
0.5 is shown in the editor as not heard clearly.

Measured on 31 December 2026 with a finished narration of 30 seconds on one busy core: 89 of 90 words
as in the word times the production itself had, their beginnings 0.02 s apart in the middle case and
at most 0.08 s; 79 s of work, 631 MB.

**Only English is set up.** The same model was tried on a Telugu narration and wrote one syllable over
and over. So Telugu is not offered: its words come through `PUT`, from the production that made the
narration. A model that is good at a language can be added at any time (below).

## Switching it on

    scripts/ops/studio_speech_disk.sh <folder on the media disk>

fetches packages and model once, by version and checksum, and tries them without network. Then
`deploy/compose.studio-speech-disk.yaml` in `COMPOSE_FILE` and `STUDIO_SPEECH_DIR` and
`STUDIO_SPEECH_HOST_DIR` in `.env`. The images do not change. The worker writes what it hears into
`.speech.json` in the Studio folder, because the API does not see the mounted folder.

Off (`STUDIO_SPEECH_DIR` empty): words that are known stay and `PUT` works; `POST` answers
`speech_disabled`.

A model for one more language goes to `<folder>/models/<language>` in the CTranslate2 format, one that
is good at all of them to `models/any`. Try it on a real recording first.
