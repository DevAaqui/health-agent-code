# health-agent-code

Agent A of the health triage benchmark: a Claude agent **orchestrated in code**.

`agent/agent.py` runs a fixed pipeline. Each step is one Claude call with its own instruction file, its own reference files and the earlier results it needs, and a JSON schema forces a valid answer:

| Step | Reads | Writes |
|---|---|---|
| 01_intake | the patient message | `facts.json` |
| 02_red_flags | message, facts, `red-flags.md` | `red_flags.json` |
| 03_triage | facts, red flags, `triage-protocol.md` | `triage.json` |
| 04_response | facts, red flags, triage, `safety-rules.json` | `response.json` |
| 05_assemble_check | (plain code, no Claude call) | `final.json` + safety check |

The instruction, reference and schema files are not in this repo. They come from `health-agent-benchmark/shared-knowledge/`, mounted read-only at `KNOWLEDGE_DIR`, so that this agent and the folder agent use exactly the same text.

## Running it

It is meant to run inside the benchmark's sandbox. See `health-agent-benchmark/README.md`:

```bash
cd ../health-agent-benchmark && CASE_IDS=case-02 AGENTS=code python3 benchmark/run.py
```

The agent talks only to the benchmark's LLM gateway, which looks exactly like the Claude Messages API. It holds a gateway token, never an API key.

## Configuration

All configuration comes from environment variables; `.env.example` lists them. The benchmark's `docker-compose.yml` sets them from the benchmark's `.env`, so you never set them by hand for a benchmark run.

Input: `INPUT_DIR/case.json` with `case_id` and `message`. Output in `OUTPUT_DIR`: `stages/<step>/output/*` with a `check.md` per step, then `final.json`, `check.md` and `meta.json` (status, Claude calls, time).
