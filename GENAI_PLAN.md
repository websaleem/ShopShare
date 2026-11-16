# AWS GenAI (Bedrock) Implementation Notes

This document describes how ShopShare uses AWS services (Textract + Bedrock) to extract line items from a photo or PDF of a receipt, the design decisions behind the integration, and what could come next. The implementation is `backend/lambda/extract.py`; the infrastructure is `infra/shopshare-backend.yml`.

## Goal

Given an uploaded image or PDF, return a list of `{Item: str, Price: float}` rows that the user can review and assign to people. Receipt parsing uses Textract for OCR and Bedrock for structured parsing.

## AWS approach: Textract + Bedrock

An AWS-native pipeline, which replaced an earlier external LLM call:

- Textract: synchronous `detect_document_text` for images (fast, returns lines).
- Textract: asynchronous `StartDocumentTextDetection` for PDFs (multi-page). Job is polled by the frontend via `/extract/status`.
- Bedrock: a chosen model (configured by `BEDROCK_MODEL_ID`) parses OCR text to a JSON object `{"shopName", "purchaseDate", "items": [{Item, Price}, ...]}`.

Benefits:

1. Avoids external API keys per-user and centralises billing/monitoring.
2. Keeps data within AWS (S3 → Textract → Bedrock), simplifying compliance.
3. Allows a low-latency synchronous path for images and robust async processing for PDFs.

### Component design

The Lambda sits behind an API Gateway HTTP API with a Cognito JWT authorizer, and exposes these extraction endpoints (it matches on the end of the path):

- `POST /api/extract` — accepts `{mime_type, data_b64}`. For images returns items; for PDFs returns a `jobId` with HTTP 202.
- `GET /api/extract/status?jobId=...` — polls the Textract job, and when it has SUCCEEDED returns parsed `items`. The job's owner is recorded in DynamoDB, and only that user may poll it.

Internals:

- Images: `detect_document_text` → collect `LINE` blocks → build OCR text → call Bedrock `invoke_model` → parse JSON.
- PDFs: upload to S3, `StartDocumentTextDetection` → return JobId → frontend polls `/extract/status` → on SUCCEEDED run Bedrock parsing.

Failure modes are surfaced as structured JSON (400, 401, 413, 429, 500, 502) and the frontend keeps the result in a pending array for user confirmation.

### The Bedrock call

```python
# 1) Build the prompt from the OCR text
prompt = PROMPT + "\n\nOCR_TEXT:\n" + ocr_text

# 2) Invoke the model with the messages format
body = json.dumps({
    "messages": [{"role": "user", "content": [{"text": prompt}]}],
    "inferenceConfig": {"maxTokens": 1500},
})
response = bedrock.invoke_model(modelId=BEDROCK_MODEL_ID, contentType="application/json",
                                accept="application/json", body=body)

# 3) Unwrap the reply, strip any markdown fence, and parse
wrapper = json.loads(response["body"].read())
text = wrapper["output"]["message"]["content"][0]["text"]
parsed = json.loads(strip_fences(text))
if not isinstance(parsed, dict) or "items" not in parsed:
    raise ValueError("Expected a JSON object with 'items'")
```

Three layers of defensive parsing:

1. **Unwrapping.** The model's text is taken from `output.message.content[0].text`, falling back to the raw body.
2. **Fence stripping.** Model responses sometimes wrap JSON in ``` fences; a leading ```` ```json ```` and a trailing ```` ``` ```` are trimmed before parsing.
3. **Type validation.** The result must be an object with an `items` list; rows that are not valid items are dropped.

### Bedrock model

The model is set by the stack's `BedrockModelId` parameter, which becomes the Lambda's `BEDROCK_MODEL_ID` environment variable. The template defaults to `amazon.nova-lite-v1:0`; the pipeline deploys with `amazon.nova-pro-v1:0`. The request and response shapes above are the Amazon Nova messages format, so a model from another family would need the call adapted.

## Integration with Frontend SPA

```
Frontend (app.js)
  ├── Extract Items Button
    │     └── fetch(<API>/api/extract, { body })
  │           └── state.pending = result
  └── per-row review UI
        ├── editable Item, Price, Belongs To inputs
        ├── "Add All"  → extends state.items
        └── "Discard"  → empties state.pending
```

The result of the Lambda API lands in a pending state array rather than going straight into the confirmed items array, so the user always confirms before anything is added to the split. PDFs return a `jobId` immediately; the frontend polls `/api/extract/status` until the job completes and then presents `items` in the pending array.

## Verification

1. Deploy the backend stack and the website (see `backend/DEPLOY.md`). The stack defines the Lambda's role; `backend/iam/lambda-policy.json` is a reference copy of the permissions it needs.
2. Sign in on the site.
3. Sanity tests:
    - JPG receipt → synchronous items appear in the pending list (HTTP 200).
    - PDF receipt → initial call returns HTTP 202 with `jobId`; poll `/extract/status` until HTTP 200 items returned.
    - Bedrock permission errors → 500 with a helpful message (check CloudWatch logs).
4. Edit a row's Item / Price / Belongs To, click **Add All**, confirm rows land in the main list with the edits intact.

## Next improvements

Already done since the first version: the model id is stack configuration, and there are per-user hourly rate limits in the Lambda plus stage throttling on the API.

1. Use Bedrock structured output features (where supported) to avoid fragile fence-stripping and gain schema validation.
2. Add WAF rules in front of the API as a further cost guardrail.
3. Add a small processor Lambda (optional) that runs on Textract SNS notifications and writes parsed results to a `ShopShareResults` DynamoDB table; this offloads parsing from the polling path.
4. Per-call cost tracking, and alarms specific to failed Bedrock or Textract calls (the stack already alarms on Lambda errors and duration).

## IAM policy

The Lambda's role is defined in `infra/shopshare-backend.yml`. `backend/iam/lambda-policy.json` is a standalone reference copy of the Textract, S3, Bedrock and DynamoDB permissions.

## Deployment notes

- `BEDROCK_MODEL_ID` and `UPLOAD_BUCKET` are set on the Lambda by the stack.
- Model access must be enabled for the chosen model in the Bedrock console.
- Deploy with the pipeline, or by hand as described in `backend/DEPLOY.md`.

## Rollout checklist

1. Deploy to staging and run 10-20 sample receipts (images + PDFs).
2. Verify costs and latency, tune model selection if necessary.
3. Confirm the upload bucket's lifecycle rule is in place (the stack sets a 3-day expiry).
4. Promote to production once satisfied.
