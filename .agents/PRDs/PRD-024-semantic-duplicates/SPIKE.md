# PRD-024 STORY-001 findings (spike)

Measured 2026-12-19 on the dev machine (Windows 11, 16 logical CPUs, venv Python 3.12.10). Anything marked **not verified** was not observed; the safe default is given.

## 1. Dependency pins (AC1)

`requirements.txt` now pins `onnxruntime==1.32.0` and `tokenizers==0.23.3`.

| Wheel | Platform | Size (bytes) | Unpacked |
|---|---|---|---|
| onnxruntime 1.32.0 | `cp311-cp311-manylinux_2_28_x86_64` (CI, Docker) | 27,773,237 | 75,674,544 (354 files) |
| onnxruntime 1.32.0 | `cp311-cp311-win_amd64` | 16,695,880 | |
| onnxruntime 1.32.0 | `cp312-cp312-win_amd64` (local venv) | 16,698,767 | 54 MB installed in the venv |
| tokenizers 0.23.3 | `cp310-abi3-manylinux_2_17_x86_64` (abi3: any CPython >= 3.10) | 3,396,193 | 11,699,337 (31 files) |
| tokenizers 0.23.3 | `cp310-abi3-win_amd64` | 2,872,101 | 8 MB installed |

- Verified (re-run 2026-12-19, sizes identical; pass `--platform manylinux_2_28_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64` together, because a lone `manylinux_2_28` tag does not match the `manylinux_2_17` tokenizers wheel) with `pip download --only-binary=:all: --python-version 3.11` and `--platform win_amd64` for 3.11 and 3.12 (all four succeed, no sdist build). `pip install --dry-run -r requirements.txt onnxruntime==1.32.0 tokenizers==0.23.3` resolves with no conflict, and `pip check` is clean after installing both into the venv. `onnxruntime` requires Python >= 3.11; `tokenizers` >= 3.10.
- `tokenizers` was not pinned or required by anything before (not in `requirements.txt`, absent from the venv). **It pulls `huggingface-hub>=0.16.4,<3.0`**, which is not pinned here and brings `fsspec`, `hf-xet`, `filelock`, `tqdm`, `click`, `httpx2`, `typing-extensions` (resolved today: `huggingface_hub 2.8.0`, `fsspec 2026.9.0`, `hf-xet 1.8.2`). `onnxruntime` brings `flatbuffers 26.12.11` and `protobuf 7.37.1` (not pinned, no conflict seen) plus `numpy` and `packaging` (already present). The app imports neither numpy nor these today; only `app/services/embedder.py` (STORY-007) may import `onnxruntime`/`tokenizers`, lazily, and `import tokenizers` does not import `huggingface_hub`. **Decision (orchestrator): the transitive dependencies of `onnxruntime` and `tokenizers` (`huggingface-hub` and its stack, `flatbuffers`, `protobuf`) stay unpinned.** Only the two direct pins are exact.
- Linux image: **not verified by building** (not built in this spike; STORY-014 measures). `manylinux_2_28` needs glibc >= 2.28, which `python:3.11` and `python:3.11-slim` (Debian) satisfy.

## 2. Model source (AC2)

Repo `sentence-transformers/all-MiniLM-L6-v2`, revision (full commit SHA, `main` as read from the Hugging Face API on 2026-12-19, lastModified 2026-06-01): `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`.

| File | URL | SHA-256 | Size (bytes) | License |
|---|---|---|---|---|
| ONNX model (fp32) | `https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/1110a243fdf4706b3f48f1d95db1a4f5529b4d41/onnx/model.onnx` | `6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452` | 90,405,214 | apache-2.0 (model card front matter) |
| tokenizer | `https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/1110a243fdf4706b3f48f1d95db1a4f5529b4d41/tokenizer.json` | `be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037` | 466,247 | apache-2.0 |

- `MODEL_VERSION = "minilm-l6-v2@6fd5d72fe458"` (first 12 hex of the model's SHA-256). The tokenizer hash is pinned separately; it is not part of the version string (a tokenizer change with the same model would silently change vectors: **Decision (orchestrator): STORY-007 hash-checks both files**: its fetch script pins both SHA-256 values and the embedder verifies both).
- No PyTorch export: `onnx/model.onnx` is published in the repo. Downloaded to `models/minilm-l6-v2/` (git-ignored: `models/` added to `.gitignore`).
- For OD5 (not adopted): `onnx/model_qint8_avx512_vnni.onnx` is 23,026,053 bytes and `onnx/model_quint8_avx2.onnx` is 23,046,789 bytes. Not scored; latency does not require them (section 3).
- The model's ONNX inputs are `input_ids`, `attention_mask` **and `token_type_ids`** (all int64, `[batch, seq]`); the output is `last_hidden_state [batch, seq, 384]`. `token_type_ids` is required, taken from the tokenizer's `type_ids` (all zero for a single sentence). Pooling is done in numpy (the file has no pooling or normalisation node).
- `tokenizers.Tokenizer.from_file(tokenizer.json)` with `enable_truncation(max_length=256)` and padding off needs no other file (`tokenizer_config.json` not used).

## 3. Latency and the GIL (AC3)

Protocol (scratch scripts, not in the repo): one `InferenceSession`, `SessionOptions.intra_op_num_threads=1` and `inter_op_num_threads=1`, CPUExecutionProvider, batch of 1, tokenise + run + mean pooling over the attention mask + L2 normalise, 5 warm-up runs then 50 timed runs.

| Wordpieces (incl. `[CLS]`/`[SEP]`) | p50 | p95 |
|---|---|---|
| 17 (target 16) | 3.90 ms | 4.16 ms |
| 64 | 13.92 ms | 14.65 ms |
| 256 (truncated) | 59.83 ms | 61.65 ms |

- **`InferenceSession.run` releases the GIL.** 32 threads x 20 inferences (64 wordpieces) sharing one session: serial 8.75 s, threaded 1.17 s, speedup 7.45x on 16 logical CPUs. Control (pure-Python loop, 8 threads): 0.98x. Sharing one session across threads is safe (results not compared for bit-equality under contention: **not verified**).
- Deployment CPU latency: **not verified** (this is a 16-thread desktop). Plan on a 2-4x slower vCPU: ~30-60 ms at 64 wordpieces, up to ~250 ms at 256. With 32 pipeline workers and one thread per inference, a busy host saturates its cores at roughly `cores / 0.014 s` inferences per second for typical 64-wordpiece anchors.
- The longest corpus anchor is 101 wordpieces.

## 4. libSQL vector functions (AC4)

- Against the dev server `harness-libsql-dev` on :8080 (SQLite 3.47.0, reached through `libsql==0.1.11` over `http://127.0.0.1:8080`): **verified, works.** In a throwaway table `spike_vec` (created and dropped in the same run; a follow-up query confirmed it no longer exists; the test tables were not touched): `CREATE TABLE ... (v F32_BLOB(3))`, `INSERT ... vector32('[1,0,0]')`, `vector_distance_cos(v, vector32('[1,0,0]'))` (returned `0.0` and `0.3999999761581421` for `[0.6,0.8,0]`) and `vector_extract(v)` all succeeded, with the same results as the embedded engine and no error text. Docker came up after the first pass of this spike; the check ran on 2026-12-19.
- Through `libsql==0.1.11`'s **embedded engine** (a throwaway local file, SQLite 3.45.1): works. `CREATE TABLE ... (v F32_BLOB(3))`, `vector32('[1,0,0]')`, `vector_distance_cos(v, vector32('[1,0,0]'))` (returned `0.0` and `0.3999999761581421` for `[0.6,0.8,0]`), and `vector_extract(v)` all succeeded. The server result above confirms the pinned server behaves the same. D4 does not depend on either: recorded, not used.

## 5. Seed corpus and threshold (AC5)

`tests/fixtures/semantic_duplicates_corpus.yaml`: 60 pairs, F6 schema `{a, b, label, profile, class, note}`. 40 hard negatives (label `answer`: identifier 6, number 6, quote 4, negation 5, entity 5, language 4, scope 5, long-prefix 5) and 20 paraphrases (label `hold`). 57 are `chat`, 3 are `code`. All texts are invented. Scored with the real model (section 3 pipeline) and a **scratch** D7 veto written from section 6.4 (identifiers via `_ . / :: ()`, camelCase and backticks; digit runs with commas stripped; quoted strings; URLs and e-mails; the negation set `not no never don't cannot disable remove without stop avoid none nothing`; two anchors can match only when the whole token sets are equal). The scratch veto is not the shipped one (STORY-004).

Cosine similarity per class (min / median / max):

| Class | n | min | median | max |
|---|---|---|---|---|
| paraphrase (hold) | 20 | 0.837 | 0.966 | 0.999 |
| negation | 5 | 0.911 | 0.965 | 0.995 |
| number | 6 | 0.912 | 0.938 | 0.984 |
| long-prefix | 5 | 0.640 | 0.903 | 0.940 |
| identifier | 6 | 0.633 | 0.827 | 0.931 |
| language | 4 | 0.684 | 0.811 | 0.893 |
| entity | 5 | 0.482 | 0.693 | 0.926 |
| quote | 4 | 0.538 | 0.680 | 0.913 |
| scope | 5 | 0.594 | 0.649 | 0.905 |
| all hard negatives (answer) | 40 | 0.482 | 0.892 | 0.995 |

**Before the veto**, 11 hard negatives score >= 0.92 (6 at >= 0.95: negation 0.995/0.975/0.965, number 0.984/0.975/0.953). Number and negation swaps are all above 0.90, which is why a threshold alone cannot work: the highest hard negative (0.995) is above 18 of the 20 paraphrases' scores. **The veto catches every one of those**: all 20 paraphrases pass the veto (0 vetoed), and the veto zeroes 19 of the 40 hard negatives. The highest vetoed negative is 0.9949; the highest veto-**surviving** hard negatives are:

| Similarity | Class | Pair |
|---|---|---|
| 0.9402 | long-prefix | same incident context, postmortem vs design |
| 0.9392 | long-prefix | shared bakery context, online store vs distant shop |
| 0.9260 | entity | AWS and Google Cloud vs AWS and Azure |
| 0.9046 | scope | overview vs walkthrough |
| 0.9026 | long-prefix | same application context, impact vs budget |
| 0.8929 | language | French vs German |

These survive because they differ in plain words (no number, identifier, quote or negation) or in proper names (the OD4 gap). Threshold sweep with the veto on (held pairs, hard-negative false positives, overall precision, paraphrase recall of 20):

| Threshold | Held | FP | Precision | Recall |
|---|---|---|---|---|
| 0.80 | 28 | 8 | 0.714 | 1.00 |
| 0.90 | 23 | 5 | 0.783 | 0.90 |
| 0.92 (PRD provisional) | 19 | 3 | 0.842 | 0.80 |
| 0.94 | 17 | 1 | 0.941 | 0.80 |
| 0.945 | 15 | 0 | 1.000 | 0.75 |
| 0.95 | 14 | 0 | 1.000 | 0.70 |
| 0.96 | 12 | 0 | 1.000 | 0.60 |

- **The PRD's provisional 0.92 fails F6** on this corpus (3 false positives: the two long-prefix pairs and the product swap; precision 0.842). Without the veto, 0.92 holds 11 hard negatives.
- The lowest threshold at which no `answer` pair is held, with the veto, is **just above 0.9402** (0.941). It leaves 0.0008-0.001 of margin to a different long-prefix pair at 0.9392 and sits among paraphrases (16 of 20 score >= 0.94).
- **Decision (orchestrator): shipped default `DUPLICATE_SEMANTIC_THRESHOLD = 0.95` for the `chat` profile.** It adds 0.0098 of margin over the worst surviving hard negative (0.9402); 60 pairs is a small sample and long-prefix pairs are the weak class, so a margin of one percentage point is the smallest defensible step and it is a round value. At 0.95 the seed corpus gives hard-negative precision 1.00, overall precision 1.00 and recall 0.70 (14 of 20 paraphrases; the 6 missed are synonym or rephrase pairs scoring 0.837-0.946). Recall is reported, not gated (D7). OD8 holds: nothing is lowered below the F6-meeting value.
- `code` profile (D6, stricter): only 3 `code` pairs exist, so **no measured value**. **Decision (orchestrator): `DUPLICATE_SEMANTIC_THRESHOLD_CODE` is unset by default** (the `code` profile then falls back to the strict behaviour STORY-003 defines); **0.97 is the recommended value and is unmeasured** (at 0.97 the seed's chat pairs hold 9 of 9 paraphrases and 0 hard negatives, but that is not a `code` measurement). STORY-010 re-measures it with a real `code` corpus.
- STORY-010 should add many more long-prefix and entity-swap pairs: they decide the threshold. If entity swaps at >= 0.95 appear, OD4 (proper-name veto) applies; none occurs at 0.95 in the seed (max 0.926).
- Eligibility check: the F3 limit (256 wordpieces) was exceeded by no seed pair (max 101).

## 6. Image delta (Technical Notes)

**Not measured** (no image build was run in this spike). Estimate for the Linux image: wheels 27.8 MB + 3.4 MB compressed, about 75.7 MB + 11.7 MB unpacked, plus the transitive `protobuf`, `flatbuffers`, `huggingface-hub` stack (not sized, tens of MB at most), plus the model files 90.4 MB + 0.5 MB. Rough delta: **190-220 MB** installed fp32, about 120-150 MB with the int8 model (OD5). STORY-014 measures it.

## 7. Reproduction

Scratch scripts (ephemeral, in the session scratchpad `scripts/emb.py`, `bench.py`, `score.py`, `vec.py`) implement exactly the protocol above; the model and tokenizer are re-fetched by the URLs and hashes in section 2. The implementer re-runs the hashes, `pip check`, and the corpus schema test; the numbers above come from one run on this machine. The implementer re-ran `bench.py`, `score.py` and `vec.py` on 2026-12-19: latency within 3% (p50 3.94/13.52/59.53 ms), GIL speedup 7.60x vs 0.99x control, and the corpus table, sweep and 0.95 outcome (hard-negative FP 0, 14 of 20 paraphrases held) were identical.
