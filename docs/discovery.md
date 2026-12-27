# Discovery — Dellivery NDR Rescue

## Users and current workflow

- **Customer:** COD shipment recipient whose first delivery attempt failed. Needs a simple way to clarify the delivery issue and request a valid re-attempt, correct an address, or switch to prepaid.
- **NDR desk:** 40-person operations team in Gurugram. Today the team works from a spreadsheet and calls customers manually. The client brief says the desk reaches about 35% of customers, often after a shipment is already marked for return.
- **Last-mile courier:** Needs the final confirmed action visible in the transport management system (TMS) before the next delivery run.
- **Operations head / brand:** Needs visibility into rescued shipments, RTO reduction, re-attempt success and resolution time.

Current flow: courier records a failed attempt (NDR) → desk finds the record in a spreadsheet → agent calls the customer → agent tries to resolve the reason → outcome is manually communicated to delivery operations. The pilot replaces the manual customer contact and follow-up with a multilingual chat workflow, while preserving human takeover.

## Success metrics

- Contact every NDR customer within 30 minutes of the failed attempt.
- Four-week target: pilot-brand RTO rate from 31% to below 24%.
- Re-attempt success above 70%.
- Median time to resolve below 2 hours.
- Operational measures: contacted, resolved, rescued, re-attempt success, median/average resolution time, and cost per rescued shipment (target discussion threshold: ₹10).

## Scope

- Ingest NDR events from TMS by paginated polling; webhooks may supplement but must not replace polling because the feed can drop events.
- Contact customers through a WhatsApp-style web chat in English, Hindi, Hinglish and Tamil.
- Resolve supported reasons with a valid re-attempt (today through 3 days ahead, excluding Sunday; morning/afternoon/evening), corrected address (house/flat number, landmark, city and serviceable pincode), or COD-to-prepaid switch.
- Confirm the customer's choice, write the result to TMS, and maintain a per-shipment timeline.
- Provide an operations console with conversation visibility, human takeover and rescue metrics.
- Send only one reminder after no response; honor STOP and close abusive conversations politely.

## Non-scope

- Refund, discount or free-delivery promises.
- Repeated reminders or messaging customers after STOP.
- Re-attempts outside the allowed date/slot policy.
- Sending customer phone numbers or addresses to third-party AI logs.
- Replacing the TMS or courier application.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| TMS is slow, rate-limited or intermittently returns 5xx | Keep requests below 30/minute, use bounded retries/backoff and respect Retry-After. |
| A successful write response is lost | Use a stable Idempotency-Key for every write so retries do not double-book. |
| Webhook drops an NDR | Poll the paginated NDR feed as the reliable ingestion path. |
| Invalid / unsupported pincode | Call the TMS pincode serviceability endpoint before writing an address. |
| Customer asks to stop | Call the TMS opt-out endpoint and block further messages. |
| Abusive customer or firm refusal | End politely; route to operations or confirm RTO where appropriate. |
| Customer PII leaks to AI provider or logs | Do not send phone/address to a third-party model; mask phone in the ops UI and avoid request-body logging. |
| Customer does not respond | Send one reminder only, then hand over to operations. |
