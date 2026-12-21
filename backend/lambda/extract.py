"""
Lambda handler for ShopShare's API.

Sits behind a Lambda Function URL fronted by CloudFront at /shopshare/api/*.
Two endpoints, dispatched on the rawPath:

  POST /shopshare/api/extract
      Body:    {"mime_type": "...", "data_b64": "<base64>"}
    Headers: (none required)
      Returns: JSON array of {Item, Price}

  POST /shopshare/api/upload-url
      Body:    {"filename": "...", "content_type": "..."}
      Returns: {"url": "<presigned PUT URL>", "key": "<S3 key>", "expires_in": 300}
"""

import base64
import json
import decimal
import logging
import os
import re
import uuid
from html import escape as html_escape

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError  # H-1: needed for optimistic locking retry

import time

# Use AWS Textract for OCR and Bedrock (via bedrock-runtime) for LLM parsing
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")

# Create service clients after AWS_REGION is known
_textract = boto3.client("textract", region_name=AWS_REGION)
try:
    _bedrock = boto3.client("bedrock-runtime", region_name=AWS_REGION)
except Exception:
    # If the SDK in the environment does not yet expose a named Bedrock runtime
    # client, attempts to construct it later will surface a clearer error.
    _bedrock = None

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ALLOWED_MIMES = {"image/png", "image/jpeg", "image/jpg", "application/pdf"}
MAX_BYTES = 5 * 1024 * 1024  # stay under Lambda's 6 MB sync invoke limit
UPLOAD_BUCKET = os.environ.get("UPLOAD_BUCKET", "")
UPLOAD_PREFIX = os.environ.get("UPLOAD_PREFIX", "uploads/")
UPLOAD_TTL = int(os.environ.get("UPLOAD_TTL_SECONDS", "300"))
STATE_TABLE_NAME = os.environ.get("STATE_TABLE", "ShopShareState")
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "")
# L-1: No hardcoded fallback — must be set via CloudFormation env var
USER_POOL_ID = os.environ.get("USER_POOL_ID", "")

# Security: allowed CORS origins — do NOT include localhost in production
_extra_origins = {o.strip() for o in os.environ.get("ALLOWED_ORIGINS_EXTRA", "").split(",") if o.strip()}
ALLOWED_ORIGINS = {
    "https://shopshare.websaleem.com",
    "https://dev.shopshare.websaleem.com",
} | _extra_origins

# Security: per-user rate limiting (extract/share endpoints)
RATE_LIMIT_TABLE = os.environ.get("RATE_LIMIT_TABLE", STATE_TABLE_NAME)
RATE_LIMIT_WINDOW = 3600  # 1 hour in seconds
RATE_LIMIT_MAX_EXTRACT = 30  # max extract calls per hour per user
RATE_LIMIT_MAX_SHARE = 10    # max share calls per hour per user
RATE_LIMIT_MAX_STATE = 60    # max state read/write calls per hour per user
RATE_LIMIT_MAX_ACCOUNT = 5   # max account deletion attempts per hour per user
# /share sends email to an address the caller picks, so cap it per day too,
# and across all users, so that throwaway accounts cannot turn it into a
# spam relay for the SES sender.
SHARE_USER_MAX_PER_DAY = int(os.environ.get("SHARE_USER_MAX_PER_DAY", "30"))
SHARE_GLOBAL_MAX_PER_DAY = int(os.environ.get("SHARE_GLOBAL_MAX_PER_DAY", "300"))
STATE_MAX_BYTES = 350_000

_EMAIL_RE = re.compile(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$')

# sigv4 is required for buckets created in regions other than us-east-1, and
# is harmless everywhere else.
_s3 = boto3.client("s3", region_name=AWS_REGION, config=BotoConfig(signature_version="s3v4"))
_dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
_cognito = boto3.client("cognito-idp", region_name=AWS_REGION)

PROMPT = (
    "Extract the shop name, the date and time of purchase, and all the line items and their prices from this invoice/receipt. "
    "Return ONLY a valid JSON object. "
    'The object must have exactly three keys: "shopName" (string), "purchaseDate" (ISO 8601 string, e.g. "2023-10-25T14:30:00Z", use your best guess if time is missing), and "items" (array of objects). '
    'Each object in the "items" array must have exactly two keys: "Item" (string) and "Price" (number). '
    "Do not include any other text, markdown formatting, or explanation."
)


def lambda_handler(event, _context):
    raw_path = event.get("rawPath") or _http(event).get("path", "")
    method = _http(event).get("method", "POST").upper()
    request_id = (_context.aws_request_id if _context else "local")
    origin = _headers(event).get("origin", "")

    logger.info("[REQ] %s %s  request_id=%s  origin=%s", method, raw_path, request_id, origin)

    # Pre-flight CORS
    if method == "OPTIONS":
        logger.info("[CORS] Preflight OPTIONS → 200")
        return _resp(200, {}, origin=origin)

    if raw_path.endswith("/extract") and method == "POST":
        resp = _handle_extract(event)
        logger.info("[RESP] /extract → %s", resp["statusCode"])
        return _with_origin(resp, origin)
    if raw_path.endswith("/extract/status"):
        if method == "GET":
            resp = _handle_extract_status(event)
            logger.info("[RESP] /extract/status → %s", resp["statusCode"])
            return _with_origin(resp, origin)
    if raw_path.endswith("/upload-url") and method == "POST":
        resp = _handle_upload_url(event)
        logger.info("[RESP] /upload-url → %s", resp["statusCode"])
        return _with_origin(resp, origin)
    if raw_path.endswith("/state"):
        if method == "GET":
            resp = _handle_get_state(event)
            logger.info("[RESP] GET /state → %s", resp["statusCode"])
            return _with_origin(resp, origin)
        elif method == "POST":
            resp = _handle_post_state(event)
            logger.info("[RESP] POST /state → %s", resp["statusCode"])
            return _with_origin(resp, origin)
    if raw_path.endswith("/share") and method == "POST":
        resp = _handle_share(event)
        logger.info("[RESP] POST /share → %s", resp["statusCode"])
        return _with_origin(resp, origin)
    if raw_path.endswith("/account") and method == "DELETE":
        resp = _handle_delete_account(event)
        logger.info("[RESP] DELETE /account → %s", resp["statusCode"])
        return _with_origin(resp, origin)

    logger.warning("[404] No route matched: %s %s", method, raw_path)
    return _with_origin(_resp(404, {"error": "Not found"}), origin)

def _authenticate(event):
    auth_header = _headers(event).get("authorization", "")
    if not auth_header.startswith("Bearer "):
        logger.warning("[AUTH] Missing or invalid Authorization header")
        raise ValueError("Missing or invalid Authorization header")
    token = auth_header.split(" ")[1]
    logger.info("[AUTH] Verifying token via Cognito (token length=%d)", len(token))
    
    t0 = time.time()
    # Verify via Cognito API (a bit slower than local JWT validation, but simple and robust)
    user = _cognito.get_user(AccessToken=token)
    elapsed = (time.time() - t0) * 1000
    logger.info("[AUTH] Cognito get_user completed in %.0fms", elapsed)
    for attr in user.get('UserAttributes', []):
        if attr['Name'] == 'sub':
            logger.info("[AUTH] Authenticated user sub=%s", attr['Value'])
            return attr['Value']
    logger.warning("[AUTH] Token valid but no 'sub' attribute found")
    raise ValueError("No sub in token")

# ───────── /state ─────────
def _handle_get_state(event):
    logger.info("[STATE] GET handler entered")
    try:
        user_id = _authenticate(event)
    except Exception as e:
        logger.warning("[STATE] GET auth failed: %s", e)
        return _resp(401, {"error": "Unauthorized"})

    # Fix #5: Rate limit /state reads
    try:
        if not _check_rate_limit(user_id, "state_read", RATE_LIMIT_MAX_STATE):
            return _resp(429, {"error": "Rate limit exceeded. Please try again later."})
    except Exception:
        logger.exception("[STATE] Rate limit check failed, denying request")
        return _resp(429, {"error": "Service temporarily unavailable."})

    try:
        table = _dynamodb.Table(STATE_TABLE_NAME)
        t0 = time.time()
        resp = table.get_item(Key={"userId": user_id})
        elapsed = (time.time() - t0) * 1000
        has_state = "Item" in resp
        logger.info("[STATE] DynamoDB get_item in %.0fms, found=%s, table=%s", elapsed, has_state, STATE_TABLE_NAME)
        state = resp.get("Item", {}).get("state", {})
        return _resp(200, {"state": state})
    except Exception:
        logger.exception("[STATE] DynamoDB GET failed")
        return _resp(500, {"error": "Failed to load state"})

def _handle_post_state(event):
    logger.info("[STATE] POST handler entered")
    try:
        user_id = _authenticate(event)
    except Exception as e:
        logger.warning("[STATE] POST auth failed: %s", e)
        return _resp(401, {"error": "Unauthorized"})

    # Fix #5: Rate limit /state writes
    try:
        if not _check_rate_limit(user_id, "state_write", RATE_LIMIT_MAX_STATE):
            return _resp(429, {"error": "Rate limit exceeded. Please try again later."})
    except Exception:
        logger.exception("[STATE] Rate limit check failed, denying request")
        return _resp(429, {"error": "Service temporarily unavailable."})

    try:
        payload = _read_json_body(event)
        state = payload.get("state", {})
        # M-1 fix: state from frontend is already a JSON string — measure it directly, not double-encoded
        # Fix #6: Measure in bytes (not characters) to handle multi-byte Unicode
        state_size = len(state.encode('utf-8')) if isinstance(state, str) else len(json.dumps(state).encode('utf-8'))
        if state_size > STATE_MAX_BYTES:
            logger.warning("[STATE] State too large: %d bytes, user=%s", state_size, user_id)
            return _resp(413, {"error": "State too large. Please clear some history or items."})
        table = _dynamodb.Table(STATE_TABLE_NAME)
        t0 = time.time()
        table.put_item(Item={"userId": user_id, "state": state})
        elapsed = (time.time() - t0) * 1000
        logger.info("[STATE] DynamoDB put_item in %.0fms, user=%s, state_keys=%s", elapsed, user_id, list(state.keys()) if isinstance(state, dict) else type(state).__name__)
        return _resp(200, {"success": True})
    except Exception:
        logger.exception("[STATE] DynamoDB POST failed")
        return _resp(500, {"error": "Failed to save state"})

def _handle_delete_account(event):
    logger.info("[ACCOUNT] DELETE handler entered")
    try:
        user_id = _authenticate(event)
    except Exception as e:
        logger.warning("[ACCOUNT] DELETE auth failed: %s", e)
        return _resp(401, {"error": "Unauthorized"})

    # Fix #5: Rate limit account deletion
    try:
        if not _check_rate_limit(user_id, "account_delete", RATE_LIMIT_MAX_ACCOUNT):
            return _resp(429, {"error": "Rate limit exceeded. Please try again later."})
    except Exception:
        logger.exception("[ACCOUNT] Rate limit check failed, denying request")
        return _resp(429, {"error": "Service temporarily unavailable."})

    try:
        table = _dynamodb.Table(STATE_TABLE_NAME)
        table.delete_item(Key={"userId": user_id})
        logger.info("[ACCOUNT] DynamoDB delete_item succeeded, user=%s", user_id)

        # Fix #9: Clean up S3 uploads for this user (GDPR / privacy compliance)
        if UPLOAD_BUCKET and UPLOAD_PREFIX:
            try:
                prefix = f"{UPLOAD_PREFIX}{user_id}/"
                s3_resp = _s3.list_objects_v2(Bucket=UPLOAD_BUCKET, Prefix=prefix)
                objects = s3_resp.get("Contents", [])
                if objects:
                    _s3.delete_objects(
                        Bucket=UPLOAD_BUCKET,
                        Delete={"Objects": [{"Key": obj["Key"]} for obj in objects]}
                    )
                    logger.info("[ACCOUNT] Deleted %d S3 objects for user=%s", len(objects), user_id)
            except Exception:
                logger.exception("[ACCOUNT] Failed to clean up S3 uploads for user=%s", user_id)

        return _resp(200, {"success": True, "message": "Account data deleted."})
    except Exception:
        logger.exception("[ACCOUNT] DynamoDB DELETE failed")
        return _resp(500, {"error": "Failed to delete account data."})


# ───────── /extract ─────────
def _handle_extract(event):
    logger.info("[EXTRACT] Handler entered")
    try:
        user_id = _authenticate(event)
    except Exception as e:
        logger.warning("[EXTRACT] Auth failed: %s", e)
        return _resp(401, {"error": "Unauthorized"})

    # Rate limit check — fail closed: if rate-limit check errors, deny the request
    try:
        if not _check_rate_limit(user_id, "extract", RATE_LIMIT_MAX_EXTRACT):
            return _resp(429, {"error": "Rate limit exceeded. Please try again later."})
    except Exception:
        logger.exception("[EXTRACT] Rate limit check failed, denying request as precaution")
        return _resp(429, {"error": "Service temporarily unavailable. Please try again later."})

    # The Lambda executes with an IAM role that must have permissions to
    # call Textract and Bedrock. The model to invoke is configured via
    # the environment variable `BEDROCK_MODEL_ID`.
    if not BEDROCK_MODEL_ID:
        logger.error("[EXTRACT] BEDROCK_MODEL_ID env var not set")
        return _resp(500, {"error": "Server configuration error"})

    try:
        payload = _read_json_body(event)
        mime_type = payload["mime_type"]
        # Fix #7: Check base64 string size before decoding to prevent memory abuse
        data_b64_str = payload.get("data_b64", "")
        max_b64_len = (MAX_BYTES * 4 // 3) + 100  # base64 overhead is ~4:3
        if len(data_b64_str) > max_b64_len:
            logger.warning("[EXTRACT] base64 payload too large: %d chars", len(data_b64_str))
            return _resp(413, {"error": f"Payload too large (max {MAX_BYTES} bytes)"})
        file_bytes = base64.b64decode(data_b64_str)
    except (ValueError, KeyError, TypeError) as e:
        logger.warning("[EXTRACT] Bad request body: %s", e)
        return _resp(400, {"error": "Invalid request body"})

    logger.info("[EXTRACT] mime=%s, size=%d bytes, model=%s", mime_type, len(file_bytes), BEDROCK_MODEL_ID)

    if mime_type not in ALLOWED_MIMES:
        logger.warning("[EXTRACT] Unsupported mime: %s", mime_type)
        return _resp(400, {"error": f"Unsupported mime_type: {mime_type}"})
    if len(file_bytes) > MAX_BYTES:
        logger.warning("[EXTRACT] File too large: %d bytes", len(file_bytes))
        return _resp(413, {"error": f"File too large ({len(file_bytes)} bytes, max {MAX_BYTES})"})

    t0 = time.time()
    try:
        items_or_job = _extract(file_bytes, mime_type, user_id)
    except ClientError as e:
        logger.exception("[EXTRACT] AWS ClientError: %s", e)
        if e.response.get('Error', {}).get('Code') == 'UnsupportedDocumentException':
            return _resp(400, {"error": "Unsupported image format. Please ensure the file is a valid PNG or JPEG, not an HEIC image renamed to .png."})
        return _resp(502, {"error": "Extraction failed. Please try again."})
    except json.JSONDecodeError:
        logger.exception("[EXTRACT] Bedrock returned unparseable response")
        return _resp(502, {"error": "Extraction failed. Please try again."})
    except ValueError as e:
        logger.exception("[EXTRACT] ValueError: %s", e)
        return _resp(502, {"error": "Extraction failed. Please try again."})
    except Exception as e:
        logger.exception("[EXTRACT] Extraction failed: %s", type(e).__name__)
        return _resp(502, {"error": "Extraction failed. Please try again."})

    elapsed = (time.time() - t0) * 1000

    # For images, _extract returns the items list. For PDFs, it returns a job
    # descriptor that the frontend should poll via /extract/status.
    if isinstance(items_or_job, dict) and items_or_job.get("jobId"):
        job_id = items_or_job["jobId"]
        # M-2: Persist job ownership so /extract/status can verify the requester owns this job
        try:
            _dynamodb.Table(STATE_TABLE_NAME).put_item(Item={
                "userId": f"job#{job_id}",
                "owner": user_id,
                "ttl": int(time.time()) + 7200  # auto-expire after 2 hours
            })
        except Exception:
            logger.exception("[EXTRACT] Failed to store job ownership for jobId=%s", job_id)
        logger.info("[EXTRACT] PDF async job started in %.0fms, jobId=%s", elapsed, job_id)
        return _resp(202, items_or_job)
    item_count = len(items_or_job) if isinstance(items_or_job, list) else "?"
    logger.info("[EXTRACT] Completed in %.0fms, items=%s", elapsed, item_count)
    return _resp(200, items_or_job)


def _extract(file_bytes: bytes, mime_type: str, user_id: str = "") -> list[dict]:
    # Current implementation supports synchronous image extraction via Textract.
    # PDFs are deferred to an async pipeline (see GENAI_PLAN.md) because
    # Textract PDF processing is asynchronous and may take several seconds.
    if mime_type == "application/pdf":
        logger.info("[EXTRACT:PDF] Starting async PDF pipeline, size=%d bytes", len(file_bytes))
        # Upload PDF to S3 and start an asynchronous Textract job. Return the
        # jobId so the frontend can poll /extract/status?jobId=<id>.
        if not UPLOAD_BUCKET:
            raise ValueError("UPLOAD_BUCKET env var not set for PDF processing")

        safe_name = f"{UPLOAD_PREFIX}{user_id}/{uuid.uuid4()}.pdf"
        t0 = time.time()
        try:
            _s3.put_object(Bucket=UPLOAD_BUCKET, Key=safe_name, Body=file_bytes, ContentType=mime_type)
        except Exception:
            logger.exception("[EXTRACT:PDF] Failed to upload PDF to S3 bucket=%s key=%s", UPLOAD_BUCKET, safe_name)
            raise ValueError("Failed to upload PDF for processing")
        s3_elapsed = (time.time() - t0) * 1000
        logger.info("[EXTRACT:PDF] Uploaded to S3 in %.0fms, bucket=%s, key=%s", s3_elapsed, UPLOAD_BUCKET, safe_name)

        t1 = time.time()
        try:
            resp = _textract.start_document_text_detection(
                DocumentLocation={"S3Object": {"Bucket": UPLOAD_BUCKET, "Name": safe_name}}
            )
            job_id = resp.get("JobId")
        except Exception:
            logger.exception("[EXTRACT:PDF] Failed to start Textract job for key=%s", safe_name)
            raise ValueError("Failed to start Textract job")
        textract_elapsed = (time.time() - t1) * 1000
        logger.info("[EXTRACT:PDF] Textract job started in %.0fms, jobId=%s", textract_elapsed, job_id)

        return {"jobId": job_id, "s3_key": safe_name}

    # 1) OCR via Textract (synchronous path for images)
    logger.info("[EXTRACT:IMG] Starting sync image pipeline, size=%d bytes", len(file_bytes))
    t0 = time.time()
    try:
        resp = _textract.detect_document_text(Document={"Bytes": file_bytes})
    except Exception:
        logger.exception("[EXTRACT:IMG] Textract detect_document_text failed")
        raise
    textract_elapsed = (time.time() - t0) * 1000

    blocks = resp.get("Blocks", [])
    lines = [b.get("Text", "") for b in blocks if b.get("BlockType") == "LINE"]
    extracted_text = "\n".join(lines).strip()
    logger.info("[EXTRACT:IMG] Textract OCR in %.0fms, blocks=%d, lines=%d, text_len=%d",
                textract_elapsed, len(blocks), len(lines), len(extracted_text))

    # 2) Ask Bedrock LLM to parse the extracted text into JSON items
    prompt = PROMPT + "\n\nOCR_TEXT:\n" + (extracted_text or "")

    if _bedrock is None:
        logger.error("[EXTRACT:IMG] Bedrock client is None")
        raise RuntimeError("Bedrock client unavailable in this runtime environment")

    body = json.dumps({
        "messages": [
            {
                "role": "user",
                "content": [{"text": prompt}]
            }
        ],
        "inferenceConfig": {"maxTokens": 1500}
    })
    logger.info("[EXTRACT:IMG] Calling Bedrock model=%s, prompt_len=%d", BEDROCK_MODEL_ID, len(prompt))
    t1 = time.time()
    try:
        response = _bedrock.invoke_model(
            modelId=BEDROCK_MODEL_ID,
            contentType="application/json",
            accept="application/json",
            body=body,
        )
    except Exception:
        logger.exception("[EXTRACT:IMG] Bedrock invoke_model failed, model=%s", BEDROCK_MODEL_ID)
        raise
    bedrock_elapsed = (time.time() - t1) * 1000

    raw_out = response.get("body").read()
    text = raw_out.decode("utf-8").strip()
    logger.info("[EXTRACT:IMG] Bedrock responded in %.0fms, response_len=%d", bedrock_elapsed, len(text))

    try:
        wrapper = json.loads(text)
        content = wrapper.get("output", {}).get("message", {}).get("content", [])
        if content and isinstance(content, list):
            text = content[0].get("text", "")
        
        # sometimes LLMs wrap JSON in markdown blocks
        if text.startswith("```json"):
            text = text[7:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
            
        parsed = json.loads(text)
    except Exception:
        logger.exception("[EXTRACT:IMG] Failed to parse Bedrock JSON output (len=%d)", len(text))
        raise RuntimeError("Bedrock returned unparseable JSON")

    if not isinstance(parsed, dict) or "items" not in parsed:
        logger.error("[EXTRACT:IMG] Expected JSON object with 'items', got %s", type(parsed).__name__)
        raise ValueError(f"Expected a JSON object with 'items', got {type(parsed).__name__}")

    items = parsed.get("items", [])
    logger.info("[EXTRACT:IMG] Successfully parsed %d items from Bedrock response", len(items))
    return parsed


def _handle_extract_status(event):
    logger.info("[STATUS] Handler entered")
    try:
        user_id = _authenticate(event)  # B-1 fix: must capture return value
    except Exception as e:
        logger.warning("[STATUS] Auth failed: %s", e)
        return _resp(401, {"error": "Unauthorized"})

    # Query param: jobId
    qs = (event.get("queryStringParameters") or {})
    job_id = qs.get("jobId")
    if not job_id:
        logger.warning("[STATUS] Missing jobId query parameter")
        return _resp(400, {"error": "Missing jobId query parameter"})
    # M-2: Verify the requesting user owns this Textract job to prevent enumeration
    try:
        owner_resp = _dynamodb.Table(STATE_TABLE_NAME).get_item(Key={"userId": f"job#{job_id}"})
        owner_item = owner_resp.get("Item", {})
        # A MISSING ownership record is not a pass. The record is written when
        # the job starts, but that write is best-effort — and treating "absent"
        # as "allowed" let any authenticated user poll any Textract jobId and
        # read someone else's receipt text.
        if not owner_item or owner_item.get("owner") != user_id:
            logger.warning("[STATUS] Job ownership not confirmed: user=%s jobId=%s", user_id, job_id)
            return _resp(403, {"error": "Access denied"})
    except Exception:
        # Fix #4: Fail closed — deny access if ownership cannot be verified
        logger.exception("[STATUS] Could not verify job ownership jobId=%s — denying", job_id)
        return _resp(500, {"error": "Unable to verify job ownership. Please try again."})
    logger.info("[STATUS] Polling Textract jobId=%s", job_id)

    t0 = time.time()
    try:
        resp = _textract.get_document_text_detection(JobId=job_id)
    except Exception:
        logger.exception("[STATUS] Textract get_document_text_detection failed for jobId=%s", job_id)
        return _resp(500, {"error": "Failed to query Textract job status"})
    textract_elapsed = (time.time() - t0) * 1000

    status = resp.get("JobStatus")
    logger.info("[STATUS] Textract job status=%s in %.0fms, jobId=%s", status, textract_elapsed, job_id)
    if status in ("IN_PROGRESS", "IN_PROGRESS_WITH_ERRORS"):
        return _resp(202, {"status": status})
    if status != "SUCCEEDED":
        logger.error("[STATUS] Textract job failed: status=%s, jobId=%s", status, job_id)
        return _resp(502, {"error": f"Textract job failed: {status}"})

    # Gather all blocks (handle pagination)
    blocks = resp.get("Blocks", [])
    next_token = resp.get("NextToken")
    page_count = 1
    while next_token:
        try:
            page = _textract.get_document_text_detection(JobId=job_id, NextToken=next_token)
            blocks.extend(page.get("Blocks", []))
            next_token = page.get("NextToken")
            page_count += 1
        except Exception:
            logger.exception("[STATUS] Failed to paginate Textract results at page %d", page_count)
            break

    lines = [b.get("Text", "") for b in blocks if b.get("BlockType") == "LINE"]
    extracted_text = "\n".join(lines).strip()
    logger.info("[STATUS] Textract complete: pages=%d, blocks=%d, lines=%d, text_len=%d",
                page_count, len(blocks), len(lines), len(extracted_text))

    # Ask Bedrock to parse
    prompt = PROMPT + "\n\nOCR_TEXT:\n" + (extracted_text or "")
    if _bedrock is None:
        logger.error("[STATUS] Bedrock client is None")
        return _resp(500, {"error": "Bedrock client unavailable"})

    body = json.dumps({
        "messages": [
            {
                "role": "user",
                "content": [{"text": prompt}]
            }
        ],
        "inferenceConfig": {"maxTokens": 1500}
    })
    logger.info("[STATUS] Calling Bedrock model=%s, prompt_len=%d", BEDROCK_MODEL_ID, len(prompt))
    t1 = time.time()
    try:
        response = _bedrock.invoke_model(
            modelId=BEDROCK_MODEL_ID,
            contentType="application/json",
            accept="application/json",
            body=body,
        )
    except Exception:
        logger.exception("[STATUS] Bedrock invoke_model failed, model=%s, jobId=%s", BEDROCK_MODEL_ID, job_id)
        return _resp(500, {"error": "Bedrock invocation failed"})
    bedrock_elapsed = (time.time() - t1) * 1000

    raw_out = response.get("body").read()
    text = raw_out.decode("utf-8").strip()
    logger.info("[STATUS] Bedrock responded in %.0fms, response_len=%d", bedrock_elapsed, len(text))

    try:
        wrapper = json.loads(text)
        content = wrapper.get("output", {}).get("message", {}).get("content", [])
        if content and isinstance(content, list):
            text = content[0].get("text", "")
            
        # sometimes LLMs wrap JSON in markdown blocks
        if text.startswith("```json"):
            text = text[7:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
        
        parsed = json.loads(text)
    except Exception:
        logger.exception("[STATUS] Failed to parse Bedrock JSON output (len=%d)", len(text))
        return _resp(502, {"error": "Failed to parse extraction results. Please try again."})

    if not isinstance(parsed, dict) or "items" not in parsed:
        logger.error("[STATUS] Expected JSON object with 'items', got %s", type(parsed).__name__)
        return _resp(500, {"error": "Bedrock returned invalid structure"})

    items = parsed.get("items", [])
    logger.info("[STATUS] Successfully parsed %d items from Bedrock for jobId=%s", len(items), job_id)
    return _resp(200, parsed)


# ───────── /upload-url ─────────
def _handle_upload_url(event):
    logger.info("[UPLOAD] Handler entered")
    try:
        user_id = _authenticate(event)
    except Exception as e:
        logger.warning("[UPLOAD] Auth failed: %s", e)
        return _resp(401, {"error": "Unauthorized"})

    if not UPLOAD_BUCKET:
        logger.error("[UPLOAD] UPLOAD_BUCKET env var not set")
        return _resp(500, {"error": "UPLOAD_BUCKET env var not set"})

    try:
        payload = _read_json_body(event)
        filename = str(payload.get("filename") or "receipt")[:128]
        content_type = payload["content_type"]
    except (ValueError, KeyError, TypeError) as e:
        logger.warning("[UPLOAD] Bad request body: %s", e)
        return _resp(400, {"error": "Invalid request body"})

    logger.info("[UPLOAD] filename=%s, content_type=%s, bucket=%s", filename, content_type, UPLOAD_BUCKET)

    if content_type not in ALLOWED_MIMES:
        logger.warning("[UPLOAD] Unsupported content_type: %s", content_type)
        return _resp(400, {"error": f"Unsupported content_type: {content_type}"})

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("_") or "receipt"
    key = f"{UPLOAD_PREFIX}{user_id}/{uuid.uuid4()}/{safe_name}"

    t0 = time.time()
    try:
        post = _s3.generate_presigned_post(
            Bucket=UPLOAD_BUCKET,
            Key=key,
            Fields={"Content-Type": content_type},
            Conditions=[
                {"Content-Type": content_type},
                ["content-length-range", 1, MAX_BYTES]
            ],
            ExpiresIn=UPLOAD_TTL
        )
    except Exception:
        logger.exception("[UPLOAD] Failed to sign upload POST for bucket=%s key=%s", UPLOAD_BUCKET, key)
        return _resp(500, {"error": "Failed to sign upload URL"})
    elapsed = (time.time() - t0) * 1000
    logger.info("[UPLOAD] Presigned POST generated in %.0fms, key=%s, expires=%ds", elapsed, key, UPLOAD_TTL)

    return _resp(200, {
        "url": post["url"],
        "fields": post["fields"],
        "key": key,
        "expires_in": UPLOAD_TTL
    })


# ───────── helpers ─────────
def _http(event):
    return (event.get("requestContext") or {}).get("http") or {}


def _headers(event):
    return {k.lower(): v for k, v in (event.get("headers") or {}).items()}


def _read_json_body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    # Fix #10: Return empty dict instead of crashing on empty/missing body
    if not raw:
        return {}
    return json.loads(raw)


def _get_cors_origin(origin: str) -> str:
    """Return the origin if it's in our allowlist, otherwise empty string."""
    if origin in ALLOWED_ORIGINS:
        return origin
    return ""


class _DecimalEncoder(json.JSONEncoder):
    """DynamoDB returns numbers as Decimal, which json.dumps cannot encode."""
    def default(self, o):
        if isinstance(o, decimal.Decimal):
            return int(o) if o == o.to_integral_value() else float(o)
        return super().default(o)


def _resp(status: int, body, origin: str = "") -> dict:
    resp_body = json.dumps(body, cls=_DecimalEncoder)
    if status >= 400:
        logger.warning("[RESP] status=%d body=%s", status, resp_body[:500])
    cors_origin = _get_cors_origin(origin)
    headers = {
        "Content-Type": "application/json",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
        "Access-Control-Allow-Methods": "OPTIONS,POST,GET,DELETE",
        # L-5: Security response headers
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }
    if cors_origin:
        headers["Access-Control-Allow-Origin"] = cors_origin
        headers["Vary"] = "Origin"
    return {
        "statusCode": status,
        "headers": headers,
        "body": resp_body,
    }


def _with_origin(resp: dict, origin: str) -> dict:
    """Inject CORS origin header into an already-built response."""
    cors_origin = _get_cors_origin(origin)
    if cors_origin:
        resp["headers"]["Access-Control-Allow-Origin"] = cors_origin
        resp["headers"]["Vary"] = "Origin"
    return resp


def _check_rate_limit(user_id: str, action: str, max_count: int, window: int = RATE_LIMIT_WINDOW) -> bool:
    """DynamoDB-based fixed-window rate limiter. Returns True if allowed.

    Uses conditional writes so parallel requests cannot slip past the cap
    (a read-then-write let concurrent calls all see the same count).
    """
    try:
        table = _dynamodb.Table(RATE_LIMIT_TABLE)
        now = int(time.time())
        cutoff = now - window
        window_key = f"{user_id}#ratelimit#{action}"
        names = {"#c": "count", "#ws": "windowStart"}
        for _ in range(2):
            # 1) Inside the current window: count up only while under the cap.
            try:
                table.update_item(
                    Key={"userId": window_key},
                    UpdateExpression="SET #c = #c + :one",
                    ConditionExpression="#ws >= :cutoff AND #c < :max",
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues={":one": 1, ":cutoff": cutoff, ":max": max_count},
                )
                return True
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
            # 2) No record yet, or the window has expired: start a new one.
            #    M-5: include TTL so records self-expire from DynamoDB.
            try:
                table.update_item(
                    Key={"userId": window_key},
                    UpdateExpression="SET #c = :one, #ws = :now, #t = :ttl",
                    ConditionExpression="attribute_not_exists(#ws) OR #ws < :cutoff",
                    ExpressionAttributeNames={**names, "#t": "ttl"},
                    ExpressionAttributeValues={":one": 1, ":now": now, ":cutoff": cutoff, ":ttl": now + window * 2},
                )
                return True
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
            # Neither applied. Either the cap is reached, or another request
            # just opened a new window; one more pass tells the two apart.
        logger.warning("[RATE_LIMIT] User %s exceeded %s limit (%d per %ds)", user_id, action, max_count, window)
        return False
    except Exception:
        # H-2 fix: fail closed — if rate-limit infra has issues, deny the request
        logger.exception("[RATE_LIMIT] Failed to check rate limit, denying request")
        return False


def _clean_share_items(items):
    """Validate the caller's items: plain values only, bounded sizes."""
    cleaned = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("Item") or "Item")[:200]
        try:
            price = decimal.Decimal(str(it.get("Price", 0)))
        except (TypeError, ValueError, decimal.InvalidOperation):
            price = decimal.Decimal("0")
        if not price.is_finite() or not (decimal.Decimal("0") <= price <= decimal.Decimal("1000000")):
            price = decimal.Decimal("0")
        belongs = str(it.get("BelongsTo") or "Unassigned")[:100]
        cleaned.append({"Item": name, "Price": float(round(price, 2)), "BelongsTo": belongs})
    return cleaned


def _clamp_pct(value):
    try:
        pct = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return pct if 0 <= pct <= 100 else 0.0


def _build_shared_bill(shop_name, items, tax_pct, discount_pct):
    """A saved-bill entry in the same shape the website and app write to history."""
    subtotal = sum(it["Price"] for it in items)
    tax = subtotal * tax_pct / 100
    discount = (subtotal + tax) * discount_pct / 100
    people_subtotals = {}
    for it in items:
        people_subtotals[it["BelongsTo"]] = people_subtotals.get(it["BelongsTo"], 0) + it["Price"]
    return {
        "id": str(int(time.time() * 1000)),
        "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "shopName": f"{shop_name or 'Bill'} (shared)",
        "items": items,
        "subtotal": round(subtotal, 2),
        "tax": round(tax, 2),
        "discount": round(discount, 2),
        "total": round(subtotal + tax - discount, 2),
        "peopleSubtotals": {k: round(v, 2) for k, v in people_subtotals.items()},
        "shared": True,
    }


def _add_shared_bill(target_sub, bill):
    """Put the shared bill at the top of the recipient's saved bills (history).

    Shared bills used to be appended to `items`, but both clients clear `items`
    on every load, so they were never seen. They also went back as a map full
    of Decimals, which GET /state could not serialise. History survives
    reloads, and the state is written back as a JSON string like the clients do.
    """
    table = _dynamodb.Table(STATE_TABLE_NAME)
    max_retries = 3
    for attempt in range(max_retries):
        resp = table.get_item(Key={"userId": target_sub})
        existing_item = resp.get("Item")
        raw_state = (existing_item or {}).get("state", {})
        current_version = int((existing_item or {}).get("_share_version", 0))

        if isinstance(raw_state, str):
            try:
                target_state = json.loads(raw_state) if raw_state else {}
            except json.JSONDecodeError:
                target_state = {}
        elif isinstance(raw_state, dict):
            target_state = json.loads(json.dumps(raw_state, cls=_DecimalEncoder))
        else:
            target_state = {}
        if not isinstance(target_state, dict):
            target_state = {}

        history = target_state.get("history")
        if not isinstance(history, list):
            history = []
        target_state["history"] = [bill] + history

        new_state = json.dumps(target_state)
        if len(new_state.encode("utf-8")) > STATE_MAX_BYTES:
            logger.warning("[SHARE] Recipient state would exceed size limit; bill not stored")
            return False

        new_item = {**(existing_item or {}), "userId": target_sub, "state": new_state,
                    "_share_version": current_version + 1}
        try:
            if existing_item:
                # Conditional write: fail if another share has written since we read
                table.put_item(
                    Item=new_item,
                    ConditionExpression="attribute_not_exists(#v) OR #v = :cv",
                    ExpressionAttributeNames={"#v": "_share_version"},
                    ExpressionAttributeValues={":cv": current_version},
                )
            else:
                table.put_item(Item=new_item, ConditionExpression="attribute_not_exists(userId)")
            return True
        except ClientError as ce:
            if ce.response["Error"]["Code"] == "ConditionalCheckFailedException" and attempt < max_retries - 1:
                logger.warning("[SHARE] Concurrent write conflict, retrying (attempt %d/%d)", attempt + 2, max_retries)
                time.sleep(0.1 * (attempt + 1))
                continue
            raise
    return False


def _handle_share(event):
    logger.info("[SHARE] POST handler entered")
    try:
        sender_id = _authenticate(event)
    except Exception as e:
        logger.warning("[SHARE] auth failed: %s", e)
        return _resp(401, {"error": "Unauthorized"})

    # H-4: Rate limits — fail closed (same as /extract)
    if not _check_rate_limit(sender_id, "share", RATE_LIMIT_MAX_SHARE) or \
            not _check_rate_limit(sender_id, "share_day", SHARE_USER_MAX_PER_DAY, window=86400):
        return _resp(429, {"error": "Rate limit exceeded. Please try again later."})

    try:
        # Fix #18: Use _read_json_body for consistent base64 body handling
        body = _read_json_body(event)
        if not isinstance(body, dict):
            return _resp(400, {"error": "Invalid request body"})
        target_email = str(body.get("email") or "").strip()
        # H-2: Cap shopName length; it only ever appears HTML-escaped in the body
        shop_name = re.sub(r"[\x00-\x1f\x7f]", "", str(body.get("shopName") or "")).strip()[:200]
        items = body.get("items") or []

        if not target_email or not isinstance(items, list) or not items:
            return _resp(400, {"error": "Missing email or items in request body"})
        # The regex allows no quotes or spaces, which also keeps the Cognito
        # filter below safe from injection.
        if len(target_email) > 254 or not _EMAIL_RE.match(target_email):
            return _resp(400, {"error": "Invalid email address format"})
        if len(items) > 200:
            return _resp(400, {"error": "Too many items (max 200)"})

        items = _clean_share_items(items)
        if not items:
            return _resp(400, {"error": "Missing email or items in request body"})

        # L-1: Use module-level USER_POOL_ID — no hardcoded fallback
        if not USER_POOL_ID:
            logger.error("[SHARE] USER_POOL_ID env var not set")
            return _resp(500, {"error": "Server configuration error"})
        ses_from = os.environ.get("SES_FROM_EMAIL", "")
        if not ses_from:
            logger.error("[SHARE] SES_FROM_EMAIL env var not set")
            return _resp(500, {"error": "Server configuration error"})

        # Global cap across every account, checked last so that rejected
        # requests do not use it up.
        if not _check_rate_limit("global", "share_day", SHARE_GLOBAL_MAX_PER_DAY, window=86400):
            logger.error("[SHARE] Global daily share limit reached")
            return _resp(429, {"error": "Sharing is busy right now. Please try again later."})

        target_sub = None
        try:
            res = _cognito.list_users(
                UserPoolId=USER_POOL_ID,
                Filter=f'email = "{target_email}"',
                Limit=1
            )
            for attr in (res.get("Users") or [{}])[0].get("Attributes", []):
                if attr["Name"] == "sub":
                    target_sub = attr["Value"]
                    break
        except Exception:
            logger.exception("[SHARE] Cognito lookup failed")

        bill = _build_shared_bill(shop_name, items, _clamp_pct(body.get("taxPct")), _clamp_pct(body.get("discountPct")))

        if target_sub:
            try:
                _add_shared_bill(target_sub, bill)
            except Exception:
                logger.exception("[SHARE] Failed to add shared bill to recipient state")

        # C-1: HTML-escape every user-supplied value in the email
        target_name = str(body.get("name") or "")
        their_items = [it for it in items if it["BelongsTo"] == target_name] if target_name else []
        items_html = ""
        if their_items:
            items_html += "<h3>Your Items</h3><ul>"
            for it in their_items:
                items_html += f"<li>{html_escape(it['Item'])} - ${it['Price']:.2f}</li>"
            their_total = sum(it["Price"] for it in their_items)
            items_html += f"</ul><p><strong>Your Total: ${their_total:.2f}</strong></p><hr/>"

        items_html += "<h3>Full Bill Summary</h3><ul>"
        for it in items:
            items_html += (f"<li>{html_escape(it['Item'])} - ${it['Price']:.2f} "
                           f"<i>(Assigned to: {html_escape(it['BelongsTo'])})</i></li>")
        items_html += f"</ul><p><strong>Total Bill: ${bill['total']:.2f}</strong></p>"

        title_text = f"ShopShare Bill - {html_escape(shop_name)}" if shop_name else "ShopShare Bill"
        # The same wording whether or not the address has an account, so the
        # endpoint does not reveal who is registered.
        cta_text = ("Sign in to ShopShare with this email address to find this bill under your saved bills. "
                    "If you don't have an account, signing up with this address lets future shared bills appear there.")

        try:
            _ses = boto3.client("ses", region_name=AWS_REGION)
            _ses.send_email(
                Source=ses_from,
                Destination={"ToAddresses": [target_email]},
                Message={
                    # A fixed subject: caller-supplied text in the subject line
                    # made phishing through this sender easy.
                    "Subject": {"Data": "A bill was shared with you on ShopShare"},
                    "Body": {
                        "Html": {
                            "Data": f"<h2>{title_text}</h2><p>A bill has been shared with you!</p>{items_html}<p>{cta_text}</p>"
                        }
                    }
                }
            )
        except Exception as e:
            logger.warning("[SHARE] SES email failed: %s", e)
            return _resp(502, {"error": "Failed to send the bill. Please try again."})

        return _resp(200, {"message": "Bill shared."})

    except Exception:
        logger.exception("[SHARE] Unhandled error")
        return _resp(500, {"error": "An unexpected error occurred."})
