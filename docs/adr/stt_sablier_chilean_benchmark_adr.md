# On-demand speech recognition and a Chilean dictation benchmark

**Status: Proposed, 2026-12-27.** Keep the [current speech decision](cluster_stt_adr.md)
in force. Whisper stays loaded on the GPU with one desired replica. This proposal
changes no service, client setting, routing, timer or model. A separate rollout
decision requires the measurements below.

## Why measure first

Interactive dictation pays for a cold start before the first words appear.
Keeping a worker warm instead occupies accelerator memory between requests.
The original GPU trial recorded 50.377 seconds for the first request and less
than a second for a later, different fixture. Those observations do not isolate
startup time. A healthy HTTP endpoint can still precede expensive first inference.

A handheld CPU trial of Parakeet Ultra produced coherent Spanish on seven short
clips from [Cloud Native Chile](https://www.youtube.com/watch?v=LVbhzwSvLxw).
Warm transcription took 0.85–1.18 seconds for 10–12 seconds of audio. It missed
some English phrases and reduced speech. One source, a client model label and
unmatched hardware cannot establish a winner for the cluster.

## Compare recognition separately from serving

Use Whisper large-v3-turbo Q5_0 via whisper.cpp on GPU as the resident control.
Test the same weights on CPU, Parakeet Ultra on CPU, Parakeet TDT 0.6B v3 INT8
as the earlier bilingual baseline, and Qwen3-ASR-1.7B as the staged challenger.
Resolve Ultra to its actual artifact before comparing it with TDT. Record any
aliases, unsupported runtimes or unavailable weights explicitly. Distinguish
client-only results from candidates that pass the gateway contract.

Record model revision, weight checksum, quantization, runtime, decoder settings,
hardware, thread count and audio preprocessing. Give every engine identical
mono 16 kHz PCM, automatic language detection, no translation, no hints and no
text correction. Score assisted configurations as separate experiments.

## Build a repeatable Chilean Spanish test

- Collect at least 200 human-transcribed clips from 20 or more speakers and
  multiple sources. Include everyday conversation, technical dictation, fast
  speech, clipped endings, Chilean slang, fillers, interruptions, background
  noise and English words inside Spanish sentences. Include clean Spanish,
  English-only and silence controls. Cover short commands and 30–60 second turns.
- Reserve at least 100 clips from unseen speakers and recordings for the final
  test, including at least 50 with language switches. Keep the seven pilot clips
  and accelerated or concatenated samples in development only. Freeze the split,
  scoring rules and latency budgets before examining held-out results.
- Use consented or appropriately licensed recordings. Keep raw audio, personal
  transcripts and speaker mappings private. Maintain a versioned manifest with
  source rights, clip bounds, hashes, pseudonymous speaker, conditions and split.
  Publish aggregate scores and reproducible scoring instructions.
- Have two fluent reviewers independently transcribe and reconcile the test
  references. Mark unintelligible spans, accepted local variants, language
  switches and exact technical terms. Preserve negations, numbers and names.
  Score raw and normalized text; normalize case, spacing and punctuation
  consistently without translating English or removing colloquial words.
- Report word and character error rates, English term recall, omissions of a
  whole language span, exact command accuracy, silence hallucinations and
  meaning-changing errors per slice. Include counts, per-speaker averages and
  paired 95% confidence intervals resampled by speaker. Review disagreements
  blind to the engine. Report timeouts as failures, never drop them silently.

## Measure cold starts before introducing Sablier

Use an isolated candidate with the production request shape and comparable
hardware. Keep the resident service available. Measure from the client through
LiteLLM to a valid transcript. Test both a direct internal backend and the
candidate wake route to distinguish scheduling from inference overhead.

1. With the image and weights present, start at zero replicas for each of at
   least 30 independent cold trials per finalist. Record image pulls, empty
   caches and post-boot scheduling delays separately. Run at least 100 warm
   requests per finalist. Randomize clip order and pair cold and warm inputs.
2. Timestamp request arrival, scheduling, container start, model load, readiness,
   first inference and client receipt. Report time after microphone release,
   end-to-end p50/p95/max, real-time factor, failures, peak and idle RAM, host
   commit and VRAM. Measure memory returned after idle shutdown. Test simultaneous
   callers, competing GPU work, cancellations and an unavailable worker.
3. Proposed interactive targets for clips up to 12 seconds: p95 after release
   at most 2 seconds warm and 5 seconds cold, within the shortest client,
   gateway and proxy deadline. Require every cold trial to deliver the first
   request exactly once without a manual retry. Report longer clips separately.
   Reject a rollout that worsens meaning-critical errors or drops English spans
   relative to the resident control. Require the upper confidence bound on
   added normalized word error rate to be at most two percentage points and the
   lower bound on English recall change to be at least minus two points.
   Expand the corpus if the comparison is inconclusive.

## Conditional migration and rollback

If the gates pass, trial a dedicated internal Traefik route with blocking
Sablier middleware and zero desired replicas. LiteLLM currently calls the
worker directly; changing replicas alone would leave no wake path. Keep the
same authenticated client alias and multipart response contract. Follow the
[on-demand routing precedent](vllm_gemma4_read_routes_adr.md): only authorized
transcription POSTs wake the worker. Keep reads, health probes and model
discovery off the wake path. Preserve the internal network boundary.

Derive the blocking timeout and idle duration from measured startup, request
lengths and gaps between dictations. Verify readiness with a real first
transcription, bounded failure on startup errors, no duplicate processing,
no shutdown during an active request, return to zero and successful reactivation.
Compare repeated cold starts with a warm CPU worker and the resident GPU control.
If no candidate meets both quality and latency targets, retain the current service.

Attach the benchmark manifest version, results, failure cases and chosen
timeouts to a follow-up ADR before changing production. Canary the candidate
separately. On regression, restore the resident Whisper replica, verify readiness
and a known bilingual fixture, point LiteLLM back to its original upstream,
verify the client and drain the candidate. Keep the original weights available.
