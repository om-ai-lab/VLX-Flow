"""Run the public VLX-Flow API on OVO-Bench's pre-cut video clips."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "examples"))
from flow_api import RealtimeSession, api_root, upload_video


TASK_GROUP = {
    **dict.fromkeys(("EPM", "ASI", "HLD"), "backward"),
    **dict.fromkeys(("OCR", "ACR", "ATR", "STU", "FPD", "OJR"), "realtime"),
    **dict.fromkeys(("REC", "SSR", "CRR"), "forward"),
}


def select_records(records, tasks, ids, limit_per_task):
    selected = []
    counts = Counter()
    for record in records:
        task = record["task"]
        if task not in tasks or (ids and record["id"] not in ids):
            continue
        if limit_per_task is None or counts[task] < limit_per_task:
            selected.append(record)
            counts[task] += 1
    return selected


def checkpoints(record, chunked_dir):
    record_id = record["id"]
    if TASK_GROUP[record["task"]] == "forward":
        return [
            (index, chunked_dir / f"{record_id}_{index}.mp4")
            for index in range(len(record["test_info"]))
        ]
    return [(None, chunked_dir / f"{record_id}.mp4")]


async def infer_clip(path, prompt, *, endpoint, api_key, model, timeout, use_proxy):
    try:
        url = await upload_video(endpoint, api_key, path, use_proxy=use_proxy)
    except Exception as exc:
        response = getattr(exc, "response", None)
        detail = f"HTTP {response.status_code}" if response is not None else type(exc).__name__
        raise RuntimeError(f"Video upload failed ({detail}).") from None

    changed = asyncio.Event()
    session = RealtimeSession(
        endpoint=endpoint, api_key=api_key, video_url=url, model=model,
        duration_seconds=timeout, max_duration_seconds=timeout, use_proxy=use_proxy,
        instruction="Observe the video so you can answer a follow-up question.",
        temperature=0, on_change=lambda _: changed.set(),
    )
    request_id = None
    session.start()
    try:
        while True:
            changed.clear()
            if request_id is not None:
                inquiry = session.state.questions[request_id]
                if inquiry["status"] == "completed":
                    return session.state.inquiries[inquiry["response_id"]]["text"]
                if inquiry["status"] in {"failed", "cancelled"}:
                    detail = session.snapshot["notice"] or inquiry["status"]
                    raise RuntimeError(f"Flow inquiry {inquiry['status']} ({detail}).")
            if not session.running:
                if session.state.closed and session.state.source_status == "completed":
                    raise RuntimeError(
                        "Flow closed after source completion before the inquiry finished. "
                        "This runner requires the endpoint to accept follow-up questions after video EOF."
                    )
                detail = session.snapshot["error"] or (
                    f"source={session.state.source_status or 'unknown'}, "
                    f"inquiry_sent={request_id is not None}"
                )
                raise RuntimeError(f"Session ended before a completed inquiry ({detail}).")
            if request_id is None and session.state.source_status == "completed" and session.can_ask:
                request_id = session.ask(prompt)
            await changed.wait()
    finally:
        await session.shutdown()


async def evaluate(plan, results, build_prompt, **settings):
    for number, (record, clips) in enumerate(plan, 1):
        task = record["task"]
        group = TASK_GROUP[task]
        print(f"[{number}/{len(plan)}] {task} id={record['id']} ({len(clips)} clip(s))", flush=True)
        answers = []
        for index, path in clips:
            prompt = build_prompt(task, record.get("question"), record.get("options"), record, index)
            try:
                answers.append(await infer_clip(path, prompt, **settings))
            except (RuntimeError, TimeoutError) as exc:
                raise RuntimeError(f"{task} clip {path.name}: {exc}") from None

        if group == "forward":
            result = {**record, "test_info": [
                {**checkpoint, "response": answer}
                for checkpoint, answer in zip(record["test_info"], answers)
            ]}
        else:
            result = {
                "id": record["id"], "video": record["video"], "task": task,
                "question": record["question"], "response": answers[0],
                "ground_truth": chr(65 + record["gt"]),
            }
        results[group].append(result)


def summarize(scorer, *, full_dataset):
    groups = {}
    for group, rows in scorer.results.items():
        if not rows:
            continue
        if group == "forward":
            _, scores = scorer.calculate_score_forward(rows)
        else:
            _, scores = scorer.calculate_score_backward_realtime(rows)
        tasks = {
            task: {"accuracy": 100 * sum(values) / len(values), "queries": len(values)}
            for task, values in sorted(scores.items())
        }
        groups[group] = {
            "accuracy": sum(task["accuracy"] for task in tasks.values()) / len(tasks),
            "tasks": tasks,
        }
    metrics = {"groups": groups}
    if full_dataset and len(groups) == 3:
        metrics["overall"] = sum(group["accuracy"] for group in groups.values()) / len(groups)
    return metrics


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ovo-root", required=True, type=Path, help="Path to the official OVO-Bench checkout.")
    parser.add_argument("--chunked-dir", type=Path, help="Defaults to OVO_ROOT/data/chunked_videos.")
    parser.add_argument("--output-dir", type=Path, default=Path("ovobench-results"), help="New directory for this run.")
    parser.add_argument("--tasks", nargs="+", choices=TASK_GROUP, default=list(TASK_GROUP))
    parser.add_argument("--ids", nargs="+", type=int, help="Evaluate only these annotation IDs.")
    parser.add_argument("--limit-per-task", type=int, help="Maximum number of records per selected task.")
    parser.add_argument("--model", default="VLX-Flow-1.5-10B")
    parser.add_argument("--timeout", type=int, default=3600, help="Session timeout in seconds (minimum 5).")
    parser.add_argument("--no-proxy", action="store_true", help="Connect directly instead of using the environment proxy.")
    parser.add_argument("--dry-run", action="store_true", help="Check annotations and list selected clips without API calls.")
    args = parser.parse_args(argv)
    if args.limit_per_task is not None and args.limit_per_task < 1:
        parser.error("--limit-per-task must be positive.")
    if args.timeout < 5:
        parser.error("--timeout must be at least 5 seconds.")
    if not args.model.strip():
        parser.error("--model must be nonempty.")

    ovo_root = args.ovo_root.resolve()
    annotation_path = ovo_root / "data" / "ovo_bench_new.json"
    try:
        records = json.loads(annotation_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        parser.error(f"Cannot read OVO-Bench annotations: {exc}")
    unknown_ids = set(args.ids or ()) - {record["id"] for record in records}
    if unknown_ids:
        parser.error(f"Annotation IDs not found: {', '.join(map(str, sorted(unknown_ids)))}")
    selected = select_records(records, args.tasks, args.ids, args.limit_per_task)
    if not selected:
        parser.error("No annotations match the selection.")
    chunked_dir = args.chunked_dir or ovo_root / "data" / "chunked_videos"
    plan = [(record, checkpoints(record, chunked_dir)) for record in selected]
    missing = [path for _, clips in plan for _, path in clips if not path.is_file()]
    if args.dry_run:
        print(f"{len(plan)} records, {sum(len(clips) for _, clips in plan)} clips, {len(missing)} missing")
        for record, clips in plan:
            print(f"{record['task']} id={record['id']}: " + ", ".join(path.name for _, path in clips))
        if missing:
            print(f"First missing clip: {missing[0]}", file=sys.stderr)
        return int(bool(missing))
    if missing:
        parser.error(f"Missing {len(missing)} clip(s), starting with {missing[0]}")

    api_key = os.environ.get("VLX_FLOW_API_KEY", "").strip()
    if not api_key or not os.environ.get("VLX_FLOW_API_BASE"):
        parser.error("Set VLX_FLOW_API_BASE and VLX_FLOW_API_KEY to run inference.")
    try:
        endpoint = api_root(os.environ["VLX_FLOW_API_BASE"])
    except ValueError as exc:
        parser.error(str(exc))

    # Load the upstream prompt builder and scorer from the same checkout as the annotations.
    sys.path.insert(0, str(ovo_root))
    try:
        from utils.OVOBench import OVOBenchOffline
        from utils.OVOBenchScore import OVOBenchOfflineScore
    except ImportError as exc:
        parser.error(f"Cannot load the OVO-Bench checkout and its dependencies: {exc}")

    try:
        args.output_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        parser.error(f"Cannot create a new output directory: {exc}")

    results = {group: [] for group in ("backward", "realtime", "forward")}
    try:
        asyncio.run(evaluate(
            plan, results, OVOBenchOffline(None).build_prompt,
            endpoint=endpoint, api_key=api_key, model=args.model, timeout=args.timeout,
            use_proxy=not args.no_proxy,
        ))
    except (RuntimeError, KeyboardInterrupt) as exc:
        print(f"Run stopped: {exc or 'interrupted'}", file=sys.stderr)
        return 1
    finally:
        write_json(args.output_dir / "predictions.json", results)

    scorer = OVOBenchOfflineScore(SimpleNamespace(model=args.model), results)
    metrics = summarize(scorer, full_dataset=len(selected) == len(records))
    write_json(args.output_dir / "metrics.json", metrics)
    print(json.dumps(metrics, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
