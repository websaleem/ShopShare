# Packaging and deploying the ShopShare backend

The normal route is the pipeline in `infra/ci-cd.yaml`, which runs these same steps from `buildspec.yml`. This is how to run them by hand. See [`../DEPLOY.md`](../DEPLOY.md) for the full runbook.

## Prerequisites

- AWS CLI v2, with credentials that can create CloudFormation stacks, IAM roles, DynamoDB tables, S3 buckets, Cognito user pools, API Gateway APIs and Lambda functions, and write SSM parameters.

## Deploy

```bash
# 1. Build the Lambda package
cd backend/lambda
./build.sh                                  # -> backend/lambda/lambda.zip

# 2. Deploy the stack and export its outputs to SSM
cd ../deploy
./package_and_deploy.sh shopshare-stack amazon.nova-pro-v1:0

# 3. Put the real code on the function
aws lambda update-function-code \
  --function-name shopshare-extract-shopshare-stack \
  --zip-file fileb://../lambda/lambda.zip
```

## Notes

- `package_and_deploy.sh <stack-name> <bedrock-model-id>` deploys `infra/shopshare-backend.yml`. The template carries only a placeholder for the Lambda code, which is why step 3 is needed after the first deploy and after every code change.
- The function is named `shopshare-extract-<stack-name>`.
- The script writes the API URL and Cognito ids to SSM Parameter Store: under `/shopshare/dev/` when the stack name contains `dev`, otherwise under both `/shopshare/` and `/shopshare/prod/`. The website and mobile builds read them from there.
- The template has a required `SesFromEmail` parameter (a verified SES sender, used for share emails) that the script does not pass. On an existing stack CloudFormation reuses the stored value. For a **new** stack, create it once with the parameter set:

  ```bash
  aws cloudformation deploy --template-file ../../infra/shopshare-backend.yml \
    --stack-name <stack-name> --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
    --parameter-overrides BedrockModelId=<model-id> SesFromEmail=<verified-address>
  ```
