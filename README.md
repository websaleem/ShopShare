# ShopShare

A serverless app for splitting shopping or restaurant expenses across several people. Items can be added by hand or extracted from a photo or PDF of a receipt using an AWS GenAI pipeline (Textract + Bedrock). The app then prorates the subtotal, an optional service tax and a discount across the people the items are assigned to.

There is a website and an Expo / React Native mobile app. Both sign in against the same Cognito user pool and call the same API.

## Features

- **Accounts** — sign up and sign in with email (Cognito). Every API route requires a signed-in user.
- **Manual item entry** — name, price, owner.
- **AI receipt import** — upload a JPG, PNG or PDF receipt; the backend returns `{Item, Price}` rows that you can review, edit, reassign and bulk-accept.
- **Per-person prorated split** — the final total (subtotal + tax − discount) is divided in proportion to each person's subtotal.
- **Configurable** — service-tax toggle and percentage, discount percentage, dynamic people list.
- **Saved state** — people, items and settings are stored per user in DynamoDB, so they survive a refresh and follow you between the website and the app.
- **Share a bill** — email your items to anyone. If the address belongs to a ShopShare account, the items are also added to that user's list, marked "(Shared)" and unassigned.
- **Delete account** — removes the stored state, then the Cognito user.

## Architecture

```
Browser / mobile app
      │  Authorization: <Cognito token>
      ▼
API Gateway HTTP API ── JWT authorizer (Cognito user pool)
      │
      ▼
Lambda  shopshare-extract-<stack>   (Python 3.12, backend/lambda/extract.py)
      ├── DynamoDB   per-user state, PDF job ownership, rate-limit counters
      ├── S3         temporary uploads (expire after 3 days)
      ├── Textract   OCR
      └── Bedrock    turns OCR text into {Item, Price} rows
```

The website is static files on S3 behind CloudFront (`shopshare.websaleem.com`, and `dev.shopshare.websaleem.com` for the dev branch). Everything in the diagram is one CloudFormation stack, `infra/shopshare-backend.yml`.

### API

All routes are served by the one Lambda and require a Cognito token in the `Authorization` header. The API Gateway authorizer checks the token, and the Lambda checks it again against Cognito to identify the user.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/extract` | Body `{mime_type, data_b64}`. Images return the items, with the shop name and purchase date when the receipt shows them; PDFs return HTTP 202 with a `jobId` |
| `GET` | `/api/extract/status?jobId=...` | Poll a PDF job; returns `{items}` when Textract has finished. Only the user who started the job may poll it |
| `POST` | `/api/upload-url` | Body `{filename, content_type}`. Returns a pre-signed S3 upload form |
| `GET` | `/api/state` | Fetch the caller's saved state |
| `POST` | `/api/state` | Save the caller's state |
| `POST` | `/api/share` | Body `{email, items}`. Emails the bill (SES) and, if the address is a registered user, appends the items to their list |
| `DELETE` | `/api/account` | Delete the caller's stored state. The client then deletes the Cognito user itself |

Limits enforced by the Lambda, per user per hour: 30 extractions, 10 shares, 60 state reads or writes, 5 account deletions. Uploads are limited to PNG, JPEG and PDF, 5 MB. The API stage is also throttled (20 requests a second, burst 50).

### Receipt extraction

```
image ─► Textract detect_document_text (synchronous) ─► OCR text ─┐
                                                                  ├─► Bedrock invoke_model ─► {shopName, purchaseDate, items: [{Item, Price}, ...]}
pdf ──► S3 ─► Textract StartDocumentTextDetection (async) ────────┘
              client polls /api/extract/status
```

The Bedrock reply is parsed server-side: markdown fences are stripped, the result must be a JSON object with an `items` list, and invalid rows are dropped before anything reaches the client. Extracted rows land in a pending list and are only added to the split when the user accepts them.

### Calculation

```
total_subtotal    = Σ subtotals
total_tax         = total_subtotal * tax_pct       (if include_tax else 0)
total_discount    = (total_subtotal + total_tax) * discount_pct
total             = total_subtotal + total_tax − total_discount
per_person_share  = total × (person_subtotal / total_subtotal)
```

If an item's owner is no longer in the people list (for example the person was renamed), the item is shown under `"Unassigned"` instead of being silently given to someone else.

## Repository layout

```
ShopShare/
├── backend/
│   ├── lambda/               # The API Lambda
│   │   ├── extract.py
│   │   ├── requirements.txt  # empty: boto3 comes with the runtime
│   │   └── build.sh          # builds lambda.zip
│   ├── deploy/
│   │   └── package_and_deploy.sh   # deploys the stack, writes its outputs to SSM
│   ├── iam/lambda-policy.json      # reference policy; the stack defines the real role
│   └── DEPLOY.md             # deployment runbook
├── infra/
│   ├── shopshare-backend.yml # Backend stack: Lambda, HTTP API, Cognito, DynamoDB, S3
│   └── ci-cd.yaml            # CodePipeline + CodeBuild
├── website/                  # Static site: index.html, app.js, app.css, privacy, terms
│   └── config.example.js     # template for config.js, which the pipeline generates
├── mobile/                   # Expo / React Native app
├── tests/                    # TestZeus Hercules browser tests
├── buildspec.yml             # Backend + website build and deploy
├── buildspec-mobile.yml      # Mobile build through EAS
└── GENAI_PLAN.md             # Design notes for the Textract + Bedrock pipeline
```

## Deploying

Deployment is automated. `infra/ci-cd.yaml` defines a CodePipeline that, on a push to its branch:

1. checks the Lambda source compiles and builds `lambda.zip`;
2. deploys `infra/shopshare-backend.yml` (stack `shopshare-stack` from `main`, `shopshare-stack-dev` from any other branch) and writes the API URL and Cognito ids to SSM Parameter Store;
3. updates the Lambda code;
4. generates `website/config.js` from those SSM values and syncs `website/` to the site bucket, then invalidates CloudFront;
5. in parallel, builds the mobile app with EAS (`buildspec-mobile.yml`).

See [`backend/DEPLOY.md`](backend/DEPLOY.md) for the one-time setup and for deploying by hand.

## Running the website locally

`website/config.js` is generated at deploy time and is not committed. For local work, copy the template and fill in the three values from your stack's outputs:

```bash
cp website/config.example.js website/config.js
```

Use the dev stack's values. Its API also accepts calls from `http://localhost:3000`, `http://localhost:8081` and `https://dev.websaleem.com`. The production API only allows the two site origins through CORS, so a page served from `localhost` cannot call it.

## Mobile app

```bash
cd mobile
npm install
cp .env.example .env     # API URL, Cognito user pool id, Cognito client id
npx expo start
```

The app is built on Expo SDK 54 with Expo Router. Screens: sign-in, the split, people, receipt capture (camera), receipt review and settings.

## Automated testing (TestZeus Hercules)

The browser tests are written as Gherkin `.feature` files and executed by TestZeus Hercules, which uses an LLM (Gemini) to drive the browser.

1. From the repository root, create a virtual environment and install Hercules:
   ```bash
   python -m venv venv
   source venv/bin/activate
   pip install testzeus-hercules
   playwright install
   ```
2. Copy `.env.test` to `.env` at the repository root and set your Gemini API key:
   ```bash
   LLM_MODEL_API_KEY="your_api_key_here"
   LLM_MODEL_NAME="gemini-flash-latest"
   ```
3. Run the tests from the repository root. The script writes the LLM configuration itself, so the key is never committed:
   ```bash
   ./tests/run_tests.sh
   ```

It runs `tests/input/shopshare_split.feature` and writes traces and screenshots to `tests/output/` and `tests/proofs/`.

## Security notes

- **No secrets in the repository.** The site configuration is generated at deploy time; the values in it are public identifiers.
- **Authenticated API.** Every route needs a Cognito token, checked by API Gateway and again by the Lambda.
- **Bounded uploads.** PNG, JPEG and PDF only, 5 MB, enforced by the Lambda and by the pre-signed upload form.
- **Per-user rate limits** on extraction, sharing, state and account deletion.
- **Defensive parsing.** The Bedrock output is validated before it is returned, and items shared into another user's list are length- and range-checked first.
- **Short-lived uploads.** Objects in the upload bucket expire after 3 days.

## Limitations

- The discount applies to subtotal + tax. If a venue applies the discount before tax, the maths has to be reordered.
- Extraction quality depends on the OCR text; the user always reviews the rows before they are added.
- Sharing to an address with no ShopShare account only sends the email; nothing is stored for them.
- Share emails are sent from one verified SES address (`SesFromEmail`); while the SES account is in the sandbox, recipients must be verified too.
