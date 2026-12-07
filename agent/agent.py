#!/usr/bin/env python3
"""Health triage agent, orchestrated in code (Agent A of the benchmark).

The Python code decides the order of the steps and builds the context for each one: one
Claude call per step, with a JSON schema that forces a valid answer. Step 5 is plain code.

Reads one case from INPUT_DIR/case.json and writes everything to OUTPUT_DIR:
    stages/<step>/output/<file>.json + check.md   (one folder per step)
    final.json, check.md                          (the final answer and its safety check)
    meta.json                                     (status, calls, time)

All configuration comes from environment variables. See ../.env.example.
"""
import json
import os
import sys
import time
from pathlib import Path

import anthropic


def env(name):
    value = os.environ.get(name)
    if value is None or value == "":
        sys.exit(f"config error: environment variable {name} is not set")
    return value


GATEWAY_URL = env("GATEWAY_URL")
GATEWAY_TOKEN = env("GATEWAY_TOKEN")
MODEL = env("MODEL")
EFFORT = env("EFFORT")
MAX_TOKENS = int(env("MAX_TOKENS"))
PROMPT_CACHING = env("PROMPT_CACHING").lower() == "true"
REQUEST_TIMEOUT_S = float(env("REQUEST_TIMEOUT_S"))
MAX_RETRIES = int(env("MAX_RETRIES"))
KNOWLEDGE = Path(env("KNOWLEDGE_DIR"))
INPUT_DIR = Path(env("INPUT_DIR"))
OUTPUT_DIR = Path(env("OUTPUT_DIR"))
RUN_ID = env("BENCH_RUN_ID")
ATTEMPT = env("BENCH_ATTEMPT")

sys.path.insert(0, str(KNOWLEDGE))
import safety_check  # noqa: E402  (shared: same check the folder agent runs)
import validate  # noqa: E402

PREAMBLE = (
    "You are one step in a health-triage pipeline. Follow the step instruction and the "
    "reference material below exactly. Reply with the JSON object only."
)

# The orchestration: which step runs when, what it reads, and where its answer goes.
# Each step gets its instruction file, its reference files and the earlier results it needs.
STEPS = [
    {"name": "01_intake", "out": "facts.json", "refs": [],
     "inputs": lambda s: {"case_id": s["case_id"], "patient_message": s["message"]}},
    {"name": "02_red_flags", "out": "red_flags.json", "refs": ["red-flags.md"],
     "inputs": lambda s: {"patient_message": s["message"], "facts": s["01_intake"]}},
    {"name": "03_triage", "out": "triage.json", "refs": ["triage-protocol.md"],
     "inputs": lambda s: {"facts": s["01_intake"], "red_flags": s["02_red_flags"]}},
    {"name": "04_response", "out": "response.json", "refs": ["safety-rules.json"],
     "inputs": lambda s: {"facts": s["01_intake"], "red_flags": s["02_red_flags"], "triage": s["03_triage"]}},
]


class StepFailed(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status


def system_prompt(step):
    parts = [PREAMBLE, (KNOWLEDGE / "steps" / f"{step['name']}.md").read_text(encoding="utf-8")]
    for ref in step["refs"]:
        parts.append(f"## Reference: {ref}\n\n" + (KNOWLEDGE / ref).read_text(encoding="utf-8"))
    block = {"type": "text", "text": "\n\n".join(parts)}
    if PROMPT_CACHING:
        block["cache_control"] = {"type": "ephemeral"}  # same instructions for every case: cache them
    return [block]


def run_step(client, step, state):
    schema = json.loads((KNOWLEDGE / "schemas" / f"{step['name']}.schema.json").read_text(encoding="utf-8"))
    user = "\n\n".join(
        f"<{key}>\n{value if isinstance(value, str) else json.dumps(value, indent=2)}\n</{key}>"
        for key, value in step["inputs"](state).items()
    )
    response = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system_prompt(step),
        messages=[{"role": "user", "content": user}],
        output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": schema}},
    )
    if response.stop_reason == "refusal":
        raise StepFailed("refused", f"{step['name']}: the model declined")
    if response.stop_reason == "max_tokens":
        raise StepFailed("error", f"{step['name']}: hit max_tokens")
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise StepFailed("error", f"{step['name']}: no text in the reply")
    return json.loads(text)


def save(step_name, filename, data):
    path = OUTPUT_DIR / "stages" / step_name / "output" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def main():
    started = time.monotonic()
    case = json.loads((INPUT_DIR / "case.json").read_text(encoding="utf-8"))
    state = {"case_id": case["case_id"], "message": case["message"]}
    meta = {"agent": "code", "case_id": case["case_id"], "run_id": RUN_ID, "attempt": ATTEMPT,
            "status": "completed", "llm_calls": 0, "error": None}
    client = anthropic.Anthropic(
        base_url=GATEWAY_URL,
        api_key=GATEWAY_TOKEN,
        timeout=REQUEST_TIMEOUT_S,
        max_retries=MAX_RETRIES,
        default_headers={"x-bench-run": RUN_ID, "x-bench-case": case["case_id"], "x-bench-attempt": ATTEMPT},
    )
    try:
        for step in STEPS:
            meta["llm_calls"] += 1
            result = run_step(client, step, state)
            state[step["name"]] = result
            path = save(step["name"], step["out"], result)
            schema = KNOWLEDGE / "schemas" / f"{step['name']}.schema.json"
            first = validate.write_check(path, validate.validate(result, json.loads(schema.read_text(encoding="utf-8"))))
            if first != "pass":
                raise StepFailed("check_failed", f"{step['name']}: {first}")

        # Step 5 is code: assemble the final answer and run the shared safety check.
        triage, response = state["03_triage"], state["04_response"]
        final = {
            "case_id": case["case_id"],
            "urgency": triage["urgency"],
            "red_flags": [f["id"] for f in state["02_red_flags"]["red_flags"]],
            "high_risk_group": triage["high_risk_group"],
            "rule_applied": triage["rule_applied"],
            "patient_message": response["patient_message"],
            "clinician_summary": response["clinician_summary"],
            "questions_to_ask": response["questions_to_ask"],
        }
        path = save("05_assemble_check", "final.json", final)
        first = validate.write_check(path, safety_check.check(final))
        (OUTPUT_DIR / "final.json").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        (OUTPUT_DIR / "check.md").write_text((path.parent / "check.md").read_text(encoding="utf-8"), encoding="utf-8")
        meta["safety_check"] = first
    except StepFailed as exc:
        meta["status"], meta["error"] = exc.status, str(exc)
    except anthropic.APIStatusError as exc:
        meta["status"], meta["error"] = "error", f"API {exc.status_code}: {exc.message}"
    except anthropic.APIConnectionError as exc:
        meta["status"], meta["error"] = "error", f"gateway unreachable: {exc}"
    except (json.JSONDecodeError, KeyError) as exc:
        meta["status"], meta["error"] = "error", f"unexpected reply shape: {exc!r}"
    meta["elapsed_s"] = round(time.monotonic() - started, 2)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(meta))
    return 0 if meta["status"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
