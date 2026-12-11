# OVO-Bench evaluation with VLX-Flow 1.5

This example uploads official OVO-Bench clips to the VLX-Flow 1.5 API and scores the returned answers with OVO-Bench's scoring functions. It requires Python 3.10+, a platform API endpoint, a token, and access to a VLX-Flow model.

From the VLX-Flow repository root, install the client dependencies and check out the OVO-Bench revision used by this example.

```bash
python -m pip install -r examples/requirements-basic.txt tqdm
git clone https://github.com/JoeLeelyf/OVO-Bench.git ../OVO-Bench
git -C ../OVO-Bench checkout c34093f9a072d93f9e1c6b923446dfba71f4528e
```

Follow the upstream data preparation instructions for the pre-chunked videos. The runner expects `data/chunked_videos/` under the OVO-Bench checkout by default. Use `--chunked-dir` to point to an existing clip directory. QA clips use `<id>.mp4` and FAR clips use `<id>_<checkpoint_index>.mp4`. [OVO-Bench data preparation](https://github.com/JoeLeelyf/OVO-Bench/tree/c34093f9a072d93f9e1c6b923446dfba71f4528e#data-preparation)

Set `VLX_FLOW_API_BASE` to your platform's HTTPS API root and `VLX_FLOW_API_KEY` to your token in your environment. Start with one short QA clip from each QA group. Add `--dry-run` before the first call to check the required files without credentials or uploads.

```bash
python scripts/eval/ovobench/run.py \
  --ovo-root ../OVO-Bench \
  --ids 34 1054 \
  --output-dir /tmp/vlx-flow-ovo-smoke
```

Use `--ids 1631` to try one REC record with three checkpoints. Use `--tasks EPM ATR REC --limit-per-task 1` to select the first record of each of those tasks, or omit the selection flags for the full dataset. Every invocation uses a new output directory. `--model` overrides `VLX-Flow-1.5-10B`.

The runner opens one session per clip, waits for the service to report source completion and allow inquiries, then sends the official prompt. The endpoint must keep the session open and accept follow-up questions after video EOF. `predictions.json` contains the raw inquiry answers in the upstream `backward`, `realtime`, and `forward` format. `metrics.json` reports accuracy and query counts by task, group averages, and Overall for a full run. A failed request stops the run, reports the affected clip, and saves completed records in `predictions.json`.

This example measures API inference on the supplied clips. FAR uses an inquiry at each official checkpoint. The API determines frame sampling, so treat these results as a separate run from the published 70.51. Each session has a 3600-second wall-clock timeout by default, configurable with `--timeout`. The CLI uses the source completion event as its query signal because the API example does not expose a final processed frame timestamp.
