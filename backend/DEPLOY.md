# Deploying ShopShare to AWS

The backend is one CloudFormation stack, `infra/shopshare-backend.yml`. The website is static files on S3 behind CloudFront. A CodePipeline (`infra/ci-cd.yaml`) deploys both on every push; the same steps can be run by hand.

```
   CloudFront ──► S3 site bucket            (shopshare.websaleem.com)
                  index.html, app.js, config.js

   Browser / app ──► API Gateway HTTP API ── JWT authorizer (Cognito)
                              │
                              ▼
                     Lambda shopshare-extract-<stack>   (Python 3.12)
                              │
          ┌──────────┬────────┴───────┬───────────┬─────────┐
          ▼          ▼                ▼           ▼         ▼
      DynamoDB   S3 uploads        Textract    Bedrock     SES
      (state)    (3-day expiry)    (OCR)       (parsing)   (share emails)
```

## What the stack creates

| Resource | Notes |
| --- | --- |
| Lambda `shopshare-extract-<stack>` | Python 3.12, 512 MB, 120 s timeout, handler `extract.lambda_handler` |
| API Gateway HTTP API | One `$default` route to the Lambda, protected by a Cognito JWT authorizer. CORS allows only `https://shopshare.websaleem.com` and `https://dev.shopshare.websaleem.com`; stacks whose name ends in `-dev` also allow `https://dev.websaleem.com`, `http://localhost:3000` and `http://localhost:8081`. Throttled at 20 requests a second, burst 50 |
| Cognito user pool and app client | Email as username, SRP sign-in, no client secret. Passwords: 8+ characters with upper case, lower case and a number |
| DynamoDB table `shopshare-state-<stack>` | Keyed by `userId`, on-demand billing, encrypted, TTL on `ttl` for job and rate-limit records |
| S3 bucket `shopshare-uploads-<account>-<region>` | Private. Objects expire after 3 days |
| IAM role | Scoped to the resources above, plus Textract, `bedrock:InvokeModel`, SES send and the Cognito calls the Lambda makes |
| CloudWatch alarms | Lambda errors and duration |

Stack parameters:

| Parameter | Default | Purpose |
| --- | --- | --- |
| `BedrockModelId` | `amazon.nova-lite-v1:0` | Model that parses the OCR text. The pipeline passes `amazon.nova-pro-v1:0` |
| `LambdaS3KeyPrefix` | `uploads/` | Key prefix for uploaded files |
| `SesFromEmail` | *(none — required)* | Verified SES sender for share emails |

Stack outputs: `FunctionUrl` (the API Gateway URL, despite the name), `UserPoolId`, `UserPoolClientId`, `LambdaFunctionName`, `StateTableName`, `UploadBucketName`, `LambdaRoleArn`.

> The upload bucket's name contains only the account and region, not the stack name, so two stacks from this template cannot coexist in one account and region. Today only `shopshare-stack` exists.

## One-time setup

1. **Bedrock model access.** Enable the model you will use in the Bedrock console for the stack's region.
2. **SES.** Verify the address you will pass as `SesFromEmail`. While the SES account is in the sandbox, recipients must be verified too.
3. **Site bucket and CloudFront.** The site bucket (`shopshare.websaleem.com`, and `dev.shopshare.websaleem.com` for the dev branch) and its CloudFront distribution are not created by anything in this repository. They must exist first.
4. **Create the stack once by hand**, because `SesFromEmail` has no default and the deploy script does not pass it:

   ```bash
   aws cloudformation deploy --template-file infra/shopshare-backend.yml \
     --stack-name shopshare-stack \
     --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
     --parameter-overrides BedrockModelId=amazon.nova-pro-v1:0 SesFromEmail=<verified-address>
   ```

   Later deploys reuse the stored value.
5. **SSM parameters the builds read but nothing writes:**

   | Parameter | Used by | Contents |
   | --- | --- | --- |
   | `/shopshare/prod/cloudfront-dist-id`, `/shopshare/dev/cloudfront-dist-id` | `buildspec.yml` | Distribution to invalidate. Falls back to the pipeline's `CloudFrontDistributionId` parameter |
   | `/shopshare/expo-token` | `buildspec-mobile.yml` | Expo access token for EAS |
   | `/shopshare/mobile/api-url` | `buildspec-mobile.yml` | API Gateway URL |
   | `/shopshare/mobile/cognito-client-id` | `buildspec-mobile.yml` | Cognito app client id |

   The API URL and Cognito ids for the website (`/shopshare/<prod|dev>/api-url`, `cognito-user-pool-id`, `cognito-client-id`) and `/shopshare/mobile/cognito-user-pool-id` are written by `backend/deploy/package_and_deploy.sh` on every deploy.

## Automated deploy (CodePipeline)

1. Create an AWS CodeConnection to the GitHub repository (Developer Tools → Settings → Connections).
2. Deploy `infra/ci-cd.yaml` with:

   | Parameter | Notes |
   | --- | --- |
   | `FullRepositoryId` | e.g. `your-username/ShopShare` |
   | `BranchName` | default `main` |
   | `CodeConnectionArn` | from step 1 |
   | `NotificationEmail` | receives pipeline success and failure emails |
   | `WebBucketName` | site bucket the build role may write to; default `websaleem.com` |
   | `CloudFrontDistributionId` | distribution the build role may invalidate |

3. Each push to the branch then runs two builds in parallel.

   **Backend and website** (`buildspec.yml`):
   - checks `backend/lambda/extract.py` compiles and builds `lambda.zip`;
   - deploys the stack — `shopshare-stack` and the `shopshare.websaleem.com` bucket from `main`, `shopshare-stack-dev` and `dev.shopshare.websaleem.com` from any other branch — and exports its outputs to SSM;
   - updates the Lambda code;
   - writes `website/config.js` from SSM, syncs `website/` to the site bucket and invalidates CloudFront.

   **Mobile** (`buildspec-mobile.yml`): `eas build --platform all --non-interactive --auto-submit` from `mobile/`.

## Deploying by hand

```bash
# Lambda package
cd backend/lambda && ./build.sh               # -> backend/lambda/lambda.zip

# Stack + SSM export
cd ../deploy && ./package_and_deploy.sh shopshare-stack amazon.nova-pro-v1:0

# Lambda code (the template only carries a placeholder)
aws lambda update-function-code \
  --function-name shopshare-extract-shopshare-stack \
  --zip-file fileb://../lambda/lambda.zip

# Website
cd ../..
cp website/config.example.js website/config.js   # then fill in the three stack outputs
aws s3 sync website/ s3://shopshare.websaleem.com/ \
  --exclude "*.DS_Store" --exclude "config.example.js" \
  --cache-control "public, max-age=300"
aws cloudfront create-invalidation --distribution-id <dist-id> --paths "/*"
```

`build.sh` targets Python 3.12 on x86_64. `requirements.txt` is empty because `boto3` ships with the Lambda runtime.

## Testing a deployment

1. Open `https://shopshare.websaleem.com/`, sign up and confirm the email code.
2. Add a person.
3. On **AI Import**, upload a JPG, PNG or PDF receipt and extract the items.
4. The pending list should fill. Assign rows to people, accept them, and watch the per-person split update.
5. Refresh the page: the people and items should still be there.

| Symptom | Likely cause |
| --- | --- |
| 401 from every `/api/*` call | No token, an expired token, or `config.js` holds the ids of a different user pool than the API's authorizer |
| CORS error in the browser | The page is not served from an allowed origin. `localhost` works only against the dev stack |
| 413 `File too large` | Receipt over 5 MB |
| 429 | The per-user hourly limit was reached (30 extractions, 10 shares, 60 state calls) |
| 500 or 502 on extract | Check the Lambda's CloudWatch logs; usually Bedrock model access is not enabled or the model id is wrong |
| Share reports the email failed | `SesFromEmail` is not verified, or SES is in the sandbox and the recipient is not verified |
| CSS/JS not updating | CloudFront cached the old files; invalidate again |

## Tear-down

```bash
aws s3 rm s3://shopshare-uploads-<account>-<region>/ --recursive   # the bucket must be empty
aws cloudformation delete-stack --stack-name shopshare-stack
```

Deleting the stack deletes the user pool and the state table with it. The site bucket, the CloudFront distribution and the SSM parameters are separate and are left in place.
