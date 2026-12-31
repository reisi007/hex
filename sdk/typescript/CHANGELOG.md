# @kitlangton/hex

## 0.4.0

### Minor Changes

- 1843603: `transcribe()` takes `process: "global"` on the running app and returns the processed text as `processed`, when Labs › Process API transcripts is on. Without it, responses are raw transcripts as before. `capabilities()` exposes the optional `outputProcessing` flag.
- a38f6cb: `transcribe()` takes `timestamps: "segment" | "word"` and returns the speech model's own `segments` and `words` (`TimedText`: `text`, `startMs`, `endMs`, in milliseconds from the clip's start) with `timestampGranularity`, when Labs › Timestamps in API transcripts is on. The running app reads the lab live; the embedded helper loads no settings, so it reads the saved `labs.api_timestamps` once, on its first request, and a change takes effect after it restarts. `"none"` and absent send no parameter and keep the response as before. A model without that level answers `unsupported-timestamps`; the times are never estimated.
- 0861973: `hex.dictation.start()` reports the backend its capture pinned as
  `recording.backend`: `"local"`, `"console"` (OpenCode Console), `"custom"`
  (Custom API), `"opencode"` (local OpenCode server), or `"opencode_remote"`
  (remote OpenCode server). A running app with Remote Dictation selected
  transcribes SDK dictation on that backend too:
  whole-clip, audio-only, no partials, and a finish that waits out the app's
  serial remote queue without a Hex-imposed deadline. A host older than the field
  decodes as `"local"`, and no start option changes.
- fc6cd19: `client.streams.create({ sampleFormat })` transcribes your own 16 kHz mono audio live on the running app's dictation model (`/streams`): `pushSamples`, `heartbeat`, `events()` (`ready`, `partial`, `segment`, `final`, `error`, `cancelled`), `finish({ process? })`, and `cancel`, on both the Promise and Effect clients. `dictation.start({ partials: true })` adds `recording.partials`, the text so far. `capabilities()` decodes the optional `streams` and `dictationPartials` flags; older hosts omit them. `events()` throws an `invalid-response` `HexError` when the response closes before `final`, `error`, or `cancelled` (Hex quit, or a newer `events()` call replaced the subscription), so a cut-off transcript is never reported as complete.

### Patch Changes

- 20a0806: `create()` no longer rejects a valid startup handshake when the helper's later stdout arrives in the same chunk; the 16 KiB limit applies to the handshake line only. Aborting `models.prepare()` and calling `return()` on a dictation stream now end a body read that is still waiting for bytes, even with a custom `fetch` that does not tie the response body to the request signal.
- f68de58: `host.close()` can be retried after it rejects with `shutdown-failed`: the next call checks the helper again and resolves once it has exited. Calls made while a shutdown is in progress still share it.
- 5c5f0f6: `ModelId` also takes `custom-<16 hex digits>`, a model imported with Labs › Use your own speech model, and model listings keep imported models instead of dropping them.
- 4d28a69: `ModelId` gains `fluid_speech_pro`, FluidVoice's Fluid Speech Pro: a Parakeet TDT 0.6B v3 retrain for the same 25 European languages.
- 54d8f53: `ModelInfo` gains `source`: `download`, `hex`, `imported`, or `found: owner/name@abcdef1` for a model another app downloaded to the Hugging Face cache, which Hex uses where it is. It is `null` from older hosts.
- efa1aa0: `ModelId` gains `gigaam_v3`, ai-sage's GigaAM v3 e2e RNN-T: Russian only, cased and punctuated.
- 8a327aa: `ModelId` gains `granite_speech_5`, IBM's Granite Speech 5.0 470M TurboCTC: English, French, German, Spanish, Portuguese, Italian, and Japanese, cased and punctuated.
- e76afaa: `connect()` reads the macOS discovery file from `~/Library/Application Support/hex`, where Hex now keeps its data.
- d86d494: `ModelId` gains `ivrit_whisper_large_v3_turbo`, ivrit.ai's Hebrew fine-tune of Whisper large-v3-turbo.
- 002b575: `ModelId` gains `kb_whisper_medium`, the National Library of Sweden's Whisper medium fine-tune for Swedish.
- 69e2a61: `ModelId` gains `koasr_nano_450m`, minpeter's Korean and Korean-English fine-tune of Cohere Transcribe 2.0 Nano.
- 9c91096: `connect()` finds the running Hex on Linux (`$XDG_DATA_HOME/hex`) and Windows (`%APPDATA%\hex`) as well as macOS.
- 00ff25e: The README no longer says macOS never streams `recording.partials`: a running Hex on macOS now reports `capabilities().dictationPartials` and streams the text so far like Linux and Windows.
- 637b1f9: `ModelId` gains `nb_whisper_medium`, the National Library of Norway's Whisper medium fine-tune for Norwegian.
- caa2917: `ModelId` gains `nemotron_3_5_asr`, NVIDIA's Nemotron 3.5 ASR Streaming 0.6B: 27 languages, streaming, and automatic language detection.
- 62a4066: `ModelId` gains `orukeet`, Oruk AI's Orukeet: a Parakeet TDT 0.6B v3 fine-tune for the same 25 European languages.
- dff0d7e: `ModelId` gains `parakeet_ultra`, Moondream's Parakeet Ultra (Labs › Parakeet Ultra).
- dc26b83: `ModelId` gains `qwen3_asr_1_7b`, Qwen3-ASR 1.7B: Qwen's 1.7B speech model for Chinese, English, code-switching, and 28 other languages.
- 7e0f73f: `stream.pushSamples()` sends only the bytes of a Node `Buffer`, split at 256 KiB, instead of the `Buffer`'s whole backing memory.
- 779945e: `stream.events()` delivers the `final` event of long streams instead of failing with `invalid-response` once it passes 64 Ki characters. Stream events are now bounded at 16 Mi characters; other event streams keep their 64 Ki limit.
- bac78fb: Overlapping `stream.pushSamples()` calls send their audio in call order instead of interleaving requests of chunks over 256 KiB, and `heartbeat()` and `finish()` go after every push called before them, so a push that is not awaited is never overtaken or lost. `cancel()` is still sent at once, so it can stop a pending push or `finish()`. `pushSamples()` copies its samples before it returns, so the caller may reuse its buffer at once. A failed call rejects only its own promise; later calls still run.

## 0.3.1

### Patch Changes

- 04a42da: Decode model progress and dictation levels with shared bounded SSE framing. Large transport chunks containing many small level events no longer fail the event limit, and CR-delimited events dispatch without waiting for more data or EOF. Cancellation, callback failures, and bounded observation buffers remain supported.

## 0.3.0

### Minor Changes

- c5bffe3: Add a model-bound `create({ model, language, onProgress })` API that returns a
  ready transcriber for WAV bytes. The Promise transcriber provides explicit,
  idempotent cleanup; the Effect transcriber is scope-owned. Failed creation and
  in-flight transcription cancellation wait for helper cleanup. Existing low-level
  `create()` and desktop `connect()` remain available.

  Effect scope cleanup failures now surface as defects instead of being logged and
  discarded. The low-level and model-bound option types are distinct so shared
  configuration cannot accidentally change the returned resource's shape.

  Startup cleanup failures are surfaced instead of hiding a potentially live child.
  Cancellation also takes precedence over a buffered result that has not settled.

  Embedded use still requires an explicit native helper command until bundled
  platform artifacts are published.

## 0.2.2

### Patch Changes

- e163753: Support Effect 4.0.0-rc.112 and newer in the Effect client, using the current tagged-error API.

## 0.2.1

### Patch Changes

- c5ba7d4: Stop dictation heartbeat timers after terminal capture errors while preserving retries for transient failures.

## 0.2.0

### Minor Changes

- Require local API v2 for owner-scoped dictation capture, rejecting legacy HEX
  apps before a recording can start and become orphaned.
