"""Verify native HTTP/WebSocket trajectory evidence without provider credentials.

Arguments: compiled game binary, fresh private output directory, source commit.
"""

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from websockets.sync.client import connect

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("binary")
parser.add_argument("output")
parser.add_argument("revision")
parser.add_argument("--variant", choices=("euchre", "spades", "hearts", "oh-hell"), default="oh-hell")
parser.add_argument("--wording", default="canonical")
parser.add_argument("--prompt-seed", type=int, default=0)
parser.add_argument(
    "--mode",
    choices=("accepted", "invalid_output", "ambiguous", "greedy", "refusal", "invalid_model", "missing_backend", "sampled"),
)
args = parser.parse_args()
binary, output, revision = args.binary, args.output, args.revision
manifest = json.loads((Path(__file__).resolve().parents[1] / "coworld_manifest_template.json").read_text())
variant_config = next(v["game_config"] for v in manifest["variants"] if v["id"] == args.variant)
root = Path(output)
root.mkdir(mode=0o700, parents=True, exist_ok=False)
reports = []
all_modes = (
    [args.mode]
    if args.mode
    else ["accepted", "invalid_output", "ambiguous", "greedy", "refusal", "invalid_model", "missing_backend", "sampled"]
)
for mode in all_modes:
    folder = root / mode
    folder.mkdir(mode=0o700)
    requests = []

    class Native(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path == "/v1/messages"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            user = body["messages"][0]["content"]
            call_id = str(uuid.uuid4())
            if mode == "invalid_model":
                err = json.dumps({"error": {"type": "invalid_request_error", "message": "model not found"}}).encode()
                requests.append(
                    {
                        "platform_call_id": call_id,
                        "caller_request": body,
                        "caller_slot": self.headers["X-Coworld-Player-Slot"],
                        "provider_response": {"status": 400, "body": err.decode()},
                    }
                )
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Softmax-Llm-Call-Id", call_id)
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

            action = {"notes": "PRIVATE NOTE SENTINEL"}
            if "YOUR LEGAL CARDS" in user:
                legal_line = user.split("YOUR LEGAL CARDS (pick one): ", 1)[1].split("\n", 1)[0]
                action["card"] = legal_line.split(",")[0].strip()
            elif "Legal bids: " in user:
                action["bid"] = int(re.search(r"Legal bids: (\d+)", user).group(1))
            elif "Choose 3 distinct cards" in user:
                action["cards"] = user.split("YOUR HAND: ", 1)[1].split("\n", 1)[0].split()[:3]
            elif "must discard one card" in user:
                action["card"] = user.split("Your hand: ", 1)[1].split("\n", 1)[0].split()[0]
            elif "with a legal suit (" in user:
                suit = user.split("with a legal suit (", 1)[1].split(")", 1)[0].split(",")[0].strip()
                action.update(action="name", suit=suit)
            elif '"order" (make ' in user:
                action["action"] = "order"
            elif "Bid a whole number of tricks" in user:
                action["bid"] = 0
            else:
                raise AssertionError(user)
            raw = json.dumps(action, separators=(",", ":"))
            if mode == "accepted" and len(requests) % 3 == 1:
                raw = "Analyzing trick.\n```text\nTracking trumps\n```\n```json\n" + raw + "\n```"
            elif mode == "accepted" and len(requests) % 3 == 2:
                raw = "Choosing legal option.\n```json\n" + raw + "\n```"
            if mode == "invalid_output":
                raw = "PRIVATE INVALID RESPONSE SENTINEL"
            elif mode == "ambiguous":
                raw = "```json\n" + raw + "\n```\n```json\n" + raw + "\n```"
            response = {
                "id": call_id,
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": raw}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 100, "output_tokens": 20},
            }
            if mode == "refusal":
                response["stop_reason"] = "refusal"
            if mode in {"greedy", "sampled"}:
                response["sampling_evidence"] = {
                    "prompt_token_ids": [1],
                    "completion_token_ids": [2],
                    "behavior_log_probs": [-0.25] if mode == "sampled" else None,
                    "stop_reason": "eos",
                }
            response["model"] = "fixture/actual-served"
            requests.append(
                {
                    "platform_call_id": call_id,
                    "caller_request": body,
                    "caller_slot": self.headers["X-Coworld-Player-Slot"],
                    "provider_response": response,
                }
            )
            payload = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Softmax-Llm-Call-Id", call_id)
            self.send_header("X-Coworld-Checkpoint-Sha256", "a" * 64)
            self.send_header("X-Coworld-Tokenizer-Sha256", "b" * 64)
            self.send_header("X-Coworld-Chat-Template-Sha256", "c" * 64)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Native)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    config = {
        **{
            key: prop["default"]
            for key, prop in manifest["game"]["config_schema"]["properties"].items()
            if "default" in prop
        },
        **variant_config,
        "seed": 17,
        "num_agents": 4,
        "tokens": [str(i) for i in range(4)],
        "players": [{"name": "fixture-" + str(i)} for i in range(4)],
        "promptVariant": args.wording,
        "promptSeed": args.prompt_seed,
    }
    config.pop("model", None)
    if mode == "invalid_model":
        config["model"] = "invalid/nonexistent-model"
    config_path = folder / "config.json"
    config_path.write_text(json.dumps(config))
    environment = dict(os.environ)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_URI", "AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "AWS_BEARER_TOKEN_BEDROCK", "COWORLD_LLM_ENDPOINT", "COWORLD_LLM_MODEL"):
        environment.pop(key, None)
    environment.update(
        COGAME_HOST="127.0.0.1",
        COGAME_PORT=str(port),
        COGAME_CONFIG_URI=config_path.as_uri(),
        COGAME_RESULTS_URI=(folder / "results.json").as_uri(),
        COGAME_SAVE_REPLAY_URI=(folder / "replay.json").as_uri(),
        COGAME_SAVE_TRAJECTORY_URI=(folder / "trajectory.jsonl").as_uri(),
        COGAME_PLAYER_FAILURE_URI=(folder / "player_failure.json").as_uri(),
        COWORLD_LLM_TEMPERATURE="1" if mode == "sampled" else "0",
        COWORLD_EPISODE_ID="fixture-" + mode,
        COWORLD_GAME_VERSION="source-fixture",
        COWORLD_SOURCE_REVISION=revision,
    )
    if mode != "missing_backend":
        environment["COWORLD_LLM_ENDPOINT"] = f"http://127.0.0.1:{server.server_port}"
        environment["COWORLD_LLM_MODEL"] = "fixture/native"
    failure_modes = {"invalid_output", "ambiguous", "refusal", "invalid_model", "missing_backend"}
    with (folder / "game.log").open("w") as log:
        process = subprocess.Popen([binary], env=environment, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 10
            while True:
                probe = socket.socket()
                ready = probe.connect_ex(("127.0.0.1", port)) == 0
                probe.close()
                if ready:
                    break
                assert process.poll() is None, (folder / "game.log").read_text()
                assert time.monotonic() < deadline
                threading.Event().wait(0.01)
            sockets = [
                connect(
                    f"ws://127.0.0.1:{port}/player?slot={slot}&token={slot}",
                    max_queue=None,
                    ping_interval=None,
                )
                for slot in range(4)
            ]
            try:
                for seat in sockets:
                    seat.send(json.dumps({"type": "prompt", "prompt": "PRIVATE OPERATOR SENTINEL"}))
                exit_code = process.wait(timeout=config["episodeTimeoutSeconds"] + 60)
                if mode in failure_modes:
                    assert exit_code != 0, f"expected non-zero exit in {mode}, got 0"
                else:
                    assert exit_code == 0, (folder / "game.log").read_text()
            finally:
                for seat in sockets:
                    seat.close()
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            server.shutdown()
            server.server_close()

    if mode in failure_modes:
        assert not (folder / "results.json").exists(), f"{mode} must not write default results.json"
        failure_doc = json.loads((folder / "player_failure.json").read_text())
        assert set(failure_doc.keys()) == {"message", "failed_policy_index", "kind"}
        expected_kind = "player_error" if mode in {"invalid_output", "ambiguous"} else "episode_inconclusive"
        assert failure_doc["kind"] == expected_kind, failure_doc
        assert isinstance(failure_doc["failed_policy_index"], int) and 0 <= failure_doc["failed_policy_index"] < 4
        assert len(failure_doc["message"]) >= 1
        replay_doc = json.loads((folder / "replay.json").read_text())
        assert replay_doc["failure"]["kind"] == expected_kind
        events = [json.loads(line) for line in (folder / "trajectory.jsonl").read_text().splitlines()]
        assert events[-1]["status"] == "failed"
        if mode == "invalid_model":
            assert requests and requests[0]["caller_request"]["model"] == "invalid/nonexistent-model"
        if mode == "invalid_output":
            assert "PRIVATE INVALID RESPONSE SENTINEL" in replay_doc["failure"]["rawOutput"]
        if mode == "ambiguous":
            assert "```json" in replay_doc["failure"]["rawOutput"]
        reports.append(
            {
                "mode": mode,
                "failed_honestly": True,
                "failure_kind": failure_doc["kind"],
                "native_call_joins": len(requests),
                "source_revision": revision,
            }
        )
        continue

    assert not (folder / "player_failure.json").exists()
    events = [json.loads(line) for line in (folder / "trajectory.jsonl").read_text().splitlines()]
    decisions = events[:-1]
    assert decisions and events[-1]["status"] == "completed"
    assert events[-1]["outcome"]["reason"] == "complete"
    calls = {record["platform_call_id"]: record for record in requests}
    systems = {}
    for decision in decisions:
        metadata = decision["observation"]["prompt_template"]
        assert metadata["bank"] == "trick-taking-rules-v2"
        assert metadata["selection"] == args.wording and metadata["seed"] == args.prompt_seed
        for attempt in decision["attempts"]:
            if attempt["origin"] != "model":
                continue
            system, user = [message["content"] for message in attempt["prompt"]]
            assert metadata["system_sha256"] == hashlib.sha256(system.encode()).hexdigest()
            assert metadata["user_sha256"] == hashlib.sha256(user.encode()).hexdigest()
            systems.setdefault(decision["seat"], system)
            assert systems[decision["seat"]] == system
            archive = calls[attempt["platform_call_id"]]
            assert decision["seat"] == archive["caller_slot"]
            assert attempt["request"] == archive["caller_request"]
            assert attempt["request"]["model"] == "fixture/native"
            assert attempt["model"] == archive["provider_response"]["model"] == "fixture/actual-served"
            assert attempt["decoder"] == {
                "max_tokens": archive["caller_request"]["max_tokens"],
                "temperature": 1 if mode == "sampled" else 0,
                "timeout_ms": config["llmTimeoutSeconds"] * 1000,
            }
            assert attempt["model_identity"] == "a" * 64
            assert attempt["tokenizer_identity"] == "b" * 64
            assert attempt["chat_template_sha256"] == "c" * 64
            if mode == "greedy":
                assert attempt["prompt_token_ids"] == [1]
                assert attempt["sampled_token_ids"] == [2]
                assert attempt["behavior_logprobs"] is None
            if mode == "sampled":
                assert attempt["sampled_token_ids"] == [2]
                assert attempt["behavior_logprobs"] == [-0.25]
            assert attempt["raw_response"] == archive["provider_response"]
        assert decision["action_status"] == "accepted", f"unexpected non-accepted status: {decision['action_status']} ({decision.get('fallback_origin')})"
        assert decision.get("fallback_origin") is None, f"unexpected fallback_origin: {decision.get('fallback_origin')}"
        selected = next(a for a in decision["attempts"] if a["attempt_id"] == decision["selected_attempt_id"])
        assert selected["accepted"] and selected["parsed_action"] == decision["executed_action"]
    assert len(calls) == sum(a["origin"] == "model" for d in decisions for a in d["attempts"])
    for private_text in ["PRIVATE NOTE SENTINEL", "PRIVATE INVALID RESPONSE SENTINEL"]:
        assert private_text not in (folder / "replay.json").read_text()
        assert private_text not in (folder / "game.log").read_text()
    assert "PRIVATE OPERATOR SENTINEL" not in (folder / "replay.json").read_text()
    assert "PRIVATE OPERATOR SENTINEL" not in (folder / "game.log").read_text()
    assert "PRIVATE OPERATOR SENTINEL" in (folder / "trajectory.jsonl").read_text()
    assert (folder / "trajectory.jsonl").stat().st_mode & 0o777 == 0o600
    (folder / "requests.json").write_text(json.dumps(requests) + "\n")
    reports.append(
        {
            "mode": mode,
            "complete_episodes": 1,
            "decisions": len(decisions),
            "native_call_joins": len(requests),
            "source_revision": revision,
            "cohort": "native HTTP fixture; no platform hosted claim",
        }
    )
(root / "report.json").write_text(json.dumps(reports, indent=2) + "\n")
print(json.dumps(reports))
