# Dellivery NDR Rescue MVP

## Run locally (Windows / VS Code)
1. Extract the ZIP.
2. Open the `dellivery_ndr_rescue` folder in VS Code.
3. In Terminal run:
   ```powershell
   py -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   py app.py
   ```
4. Open http://127.0.0.1:5000. The local demo imports the provided 2,000 NDR events.

## TMS sandbox
Create a key using the documented endpoint:
```bash
curl -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants -H "Content-Type: application/json" -d '{"name":"Dellivery NDR Rescue"}'
```
Set `TMS_API_KEY` in the server environment. Do not put the key in browser code or commit it. Set `LOCAL_DEMO=false` for TMS-only operation. Calls are spaced to stay below 30/minute; 429 and 5xx responses are retried. Writes use `Idempotency-Key`.

## Evaluation hooks
Set `ENABLE_EVAL_HOOKS=true`.
- `POST /api/eval/conversations` with `{"awb":"...","tms_api_key":"..."}`
- `POST /api/eval/conversations/{id}/messages` with `{"text":"..."}`

## Included supplied data
- `data/ndr_events.jsonl` (2,000 NDR events)
- `data/sample_conversations.jsonl` (300 sample conversations + gold outcomes)
- client brief and kick-off transcript.

## MVP limitations to disclose
- Conversation handling uses deterministic intent rules and language templates; it is not a trained LLM. No customer PII is sent to a third-party model.
- A scheduled polling worker / timed reminder scheduler is not included; use the `/api/poll` endpoint from an external scheduler or trigger it from Ops.
- The address workflow captures the submitted address and checks pincode serviceability, but needs a dedicated structured confirmation turn before production use.
- Verify TMS response field names and payloads against the live sandbox tenant. No live TMS calls can be verified without your sandbox API key.
- Evaluation harness data is included; no accuracy score is claimed until all 300 cases are run against the agent.
