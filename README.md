# Serverless Document Intelligence

> The Python package, environment variables (`PRAJ_*`) and AWS resource
> names (`praj-<env>-...`) keep the `praj` prefix from the original codebase.

A multi-tenant, serverless pipeline on AWS that turns business documents
(invoices, receipts, bank statements, payslips and 16 more kinds) into
**validated, normalized, signed JSON**. Every extracted value carries a
pointer back to the exact text block it came from, every output is
checked against per-kind consistency rules, and every result is sealed in
a KMS-signed evidence pack.

It deploys into **your own AWS account** with one PowerShell script and a
CloudFormation template. Nothing in this repository depends on any
pre-existing infrastructure.

---

## Contents

1. [Features](#features)
2. [Technology stack](#technology-stack)
3. [Architecture](#architecture)
4. [End-to-end processing flow](#end-to-end-processing-flow)
5. [Repository layout](#repository-layout)
6. [Local installation and quick start (no AWS needed)](#local-installation-and-quick-start-no-aws-needed)
7. [AWS prerequisites and configuration](#aws-prerequisites-and-configuration)
8. [Deployment](#deployment)
9. [Processing documents on AWS](#processing-documents-on-aws)
10. [API reference](#api-reference)
11. [Sample JSON output](#sample-json-output)
12. [Testing](#testing)
13. [Operations](#operations)
14. [Troubleshooting](#troubleshooting)
15. [Costs](#costs)
16. [Rollback and cleanup](#rollback-and-cleanup)
17. [Security notes](#security-notes)
18. [pip-audit exceptions](#pip-audit-exceptions)
19. [License](#license)

---

## Features

- **20 document kinds** with typed schemas: invoice, receipt, credit note,
  debit note, quotation, purchase order, delivery note, expense report,
  inventory report, bank statement, credit card statement, balance sheet,
  income statement, cash flow statement, POS sales / transaction / refund
  reports, payslip, payroll summary. Line items and tables included.
- **Many input formats**: PDF (digital and scanned), PNG, JPEG, TIFF,
  DOCX, DOC, XLSX, XLS, PPTX, CSV, TXT, HTML, EML and MSG (including
  attachments).
- **Pointer-based extraction**: the LLM (Amazon Bedrock, Claude Haiku by
  default) returns *pointers* to parsed text blocks, not free text, so
  every value is traceable to its source.
- **Verification and recovery**: per-kind consistency rules (for example
  subtotal + tax = total, line items sum to subtotal); failed documents
  get bounded automatic recovery, then go to human review.
- **Human-in-the-loop review** with tiered fields (strict / relaxed) and
  role checks (`junior`, `senior`, `platform-admin`, `legal-reviewer`).
- **Multi-tenant isolation** enforced three times: Postgres row-level
  security, IAM session tags on Step Functions executions, and S3 / KMS /
  Bedrock tag conditions.
- **PII masking** of sensitive identifiers (for example tax IDs) for
  payroll and other PII-heavy kinds.
- **Signed evidence packs**: each result is canonicalised, hashed and
  signed with a per-tenant asymmetric KMS key; verifiable offline.
- **Per-document spend cap** on LLM cost (default 50 cents).

## Technology stack

| Layer | Technology |
|---|---|
| Language | Python 3.13 (3.11+ supported locally) |
| API | FastAPI + Mangum on AWS Lambda (container image, arm64), API Gateway HTTP API |
| Orchestration | AWS Step Functions (S3 checkpoint per stage) |
| Parsing | Amazon Textract (PDF / images), native parsers for Office, email, text, HTML |
| Extraction | Amazon Bedrock (Claude Haiku 4.5 via application inference profiles), Instructor, DSPy |
| Storage | Amazon S3 (Object Lock), PostgreSQL 16 with pgvector (Amazon RDS) |
| Data access | SQLAlchemy 2, Alembic migrations, Postgres RLS |
| Security | AWS KMS (data key + RSA signing key), Secrets Manager, Cognito, VPC endpoints |
| Infrastructure | CloudFormation (`infra/cloudformation/main.yaml`), PowerShell deploy driver (`deploy.ps1`) |
| Testing | pytest, moto, LocalStack (optional), Docker Compose (optional) |

## Architecture

```mermaid
flowchart LR
    subgraph Client
        U[Uploader / script]
        R[Reviewer / API client]
    end

    subgraph AWS["Your AWS account (one VPC, private subnets)"]
        S3I[(S3 ingest bucket<br/>uploads/ checkpoints/ evidence/)]
        Q[SQS ingest queue + DLQ]
        IL[Ingest Lambda]
        SFN{{Step Functions<br/>DocumentPipeline}}
        APP[App Lambda<br/>FastAPI + stage dispatcher]
        TX[Amazon Textract]
        SNS[SNS Textract completion]
        TCL[Textract completion Lambda]
        BR[Amazon Bedrock<br/>per-tenant inference profile]
        DB[(RDS PostgreSQL<br/>RLS per tenant)]
        KMS[KMS keys<br/>data + signing]
        SM[Secrets Manager]
        APIGW[API Gateway HTTP API<br/>Cognito JWT authorizer]
        SW[Orphan sweeper Lambda<br/>hourly]
        S3E[(S3 evidence bucket)]
    end

    U -- "put-object + tag prajai:tenant" --> S3I
    S3I -- "event (uploads/ only)" --> Q --> IL
    IL -- "assume role with tenant session tag,<br/>StartExecution" --> SFN
    SFN -- "invoke :stage alias" --> APP
    APP --> TX
    TX --> SNS --> TCL -- "SendTaskSuccess" --> SFN
    APP --> BR
    APP --> DB
    APP --> KMS
    APP --> SM
    R --> APIGW --> APP
    SW --> DB
    SW -- "replay callbacks" --> SFN
    APP --> S3E
```

Key design points:

- **One container image, two aliases.** The same Lambda serves the API
  (`:live` alias, behind API Gateway) and the pipeline stages (`:stage`
  alias, invoked by Step Functions). The Step Functions role is explicitly
  denied from invoking `:live`.
- **Stateless stages.** Each stage reads its inputs and writes its result
  as a JSON checkpoint under `checkpoints/<tenant>/<document>/` in S3, so
  any stage can be retried or inspected independently.
- **Tenant from the object tag.** The ingest Lambda reads the tenant from
  the `prajai:tenant` S3 object tag and starts the execution under an IAM
  session tagged with that tenant; IAM conditions then block cross-tenant
  reads, writes and Bedrock calls.
- **Private networking.** Lambdas run in your private subnets. With
  `CreateVpcEndpoints=true` the stack creates an S3 gateway endpoint and
  interface endpoints, so no NAT gateway is required.

## End-to-end processing flow

```mermaid
stateDiagram-v2
    [*] --> Arrival
    Arrival --> DedupeCheck
    DedupeCheck --> Done: already processed
    DedupeCheck --> ParseChoice
    ParseChoice --> ParseSync: Office / text / email / HTML
    ParseChoice --> ParseAsync: PDF / image (Textract async)
    ParseSync --> Classify
    ParseAsync --> Classify
    Classify --> Extract
    Extract --> Verify
    Verify --> Persist: rules pass
    Verify --> Recover: rules fail, attempts left
    Recover --> Verify
    Verify --> EnqueueReview: attempts exhausted
    Persist --> ExportEvidence
    ExportEvidence --> Done
    EnqueueReview --> Persist: reviewer confirms / corrects
    EnqueueReview --> ReviewFailed: reviewer rejects
    Done --> [*]
```

1. **Upload** a file to `s3://praj-<env>-<account>-ingest/uploads/<tenant>/<name>.<ext>`
   with the object tag `prajai:tenant=<tenant>`.
2. **Ingest**: S3 notifies SQS, the ingest Lambda resolves the tenant,
   hashes the file and starts a `DocumentPipeline` execution.
3. **Arrival / DedupeCheck**: registers the document; a re-upload of the
   same bytes for the same tenant returns the stored result.
4. **Parse**: PDFs and images go to Textract asynchronously (the execution
   waits on a task token until the completion Lambda calls back); other
   formats are parsed natively in the Lambda.
5. **Classify** the document kind, then **Extract** fields as pointers via
   Bedrock under the tenant's inference profile.
6. **Verify** against the kind's schema and consistency rules; **Recover**
   (re-read, schema remap) up to the attempt limit.
7. **Persist** the extraction to Postgres, **ExportEvidence** writes the
   signed pack to `evidence/<tenant>/<document>/`.
8. Documents that cannot be verified land in **EnqueueReview** and wait
   for a reviewer through the `/review` API.

## Repository layout

```
praj/                      Python package
  access/                  FastAPI app, auth, routes
  config.py                Settings (env vars + Secrets Manager)
  data/                    SQLAlchemy models, repositories, tenancy, Alembic migrations
  engines/                 parsing, native formats, classifier, Bedrock extractor,
                           normalizer, verifier, recovery
  evidence/                canonical JSON, KMS signer, offline verifier CLI
  schemas/                 document-kind schemas and consistency rules
  security/                PII detection and masking
  workflow/                pipeline, stage dispatcher, stages, Textract completion,
                           orphan sweeper
  lambda_handler.py        Lambda entry point (API, stages, migrate)
infra/
  cloudformation/main.yaml The whole stack
  stepfunctions/           State machine definition (ASL)
  iam/                     Reference copies of the IAM policies
docker/                    Dockerfile (runtime + lambda targets), docker-compose for local dev
deploy.ps1                 Deployment driver: plan | apply | smoke | rollback | destroy-logical-db
scripts/
  deploy/params.staging.json  Parameter template for deploy.ps1
  db/                      RDS bootstrap / teardown SQL, SCRAM helper
  test-e2e.ps1             End-to-end harness against a deployed stack
  make_*_fixtures.py       Generators for the synthetic test documents
  diagnose-*.ps1, check-iam-tenant-isolation.ps1   Optional diagnostics
tests/                     unit, integration, e2e, security tests + synthetic fixtures
```

## Local installation and quick start (no AWS needed)

Locally the API runs against SQLite with a stub extractor, so you can
explore the API and run the full test suite without an AWS account.

```bash
git clone https://github.com/Maruthiphani/serverless-document-intelligence.git
cd serverless-document-intelligence

python -m venv .venv
# Windows:  .venv\Scripts\activate      macOS / Linux:  source .venv/bin/activate
pip install -r requirements.txt
pip install -e .

cp .env.example .env            # optional; defaults already point at SQLite
```

Create the local database and start the API:

```bash
# A fixed secret lets you mint tokens from a second shell. Use any random string.
export PRAJ_JWT_SECRET="replace-with-a-long-random-string"      # PowerShell: $env:PRAJ_JWT_SECRET = "..."
export PRAJ_DB_URL="sqlite:///./praj_dev.sqlite"

alembic upgrade head
uvicorn praj.access:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000/docs for the interactive OpenAPI UI, or use the
API from Python (same `PRAJ_JWT_SECRET` in the shell):

```python
import requests
from praj.access import issue_token

base = "http://127.0.0.1:8000"
admin = issue_token("t-demo", "admin-1", role="platform-admin")
requests.post(f"{base}/admin/tenants", json={"id": "t-demo", "name": "Demo"},
              headers={"Authorization": f"Bearer {admin}"})

token = issue_token("t-demo", "user-1", role="senior")
with open("tests/fixtures/sample_invoice.pdf", "rb") as f:
    r = requests.post(f"{base}/documents?kind=invoice",
                      files={"file": ("invoice.pdf", f, "application/pdf")},
                      headers={"Authorization": f"Bearer {token}"})
print(r.json())   # {"document_id": "...", "status": "review"}
```

The local `/documents` route uses a stub extractor (no Bedrock call), so
documents end in `review`. Real extraction happens in the AWS pipeline.

**Optional: Postgres + LocalStack with Docker Compose.**

```bash
# A dev-only password file (gitignored).
python -c "import secrets; print(secrets.token_urlsafe(24))" > docker/postgres_password.local
docker compose -f docker/docker-compose.yml up -d postgres localstack
# Run the Postgres RLS integration tests against it:
export PRAJ_PG_TEST_URL="postgresql+psycopg://praj:<password>@127.0.0.1:5433/praj"
pytest tests/integration/test_rls_postgres.py
```

## AWS prerequisites and configuration

The deployment path in this repository is **bring-your-own RDS**: you
provide a PostgreSQL database, and the stack provides everything else.

### Tools on your workstation

- PowerShell 5.1 or 7+ (`deploy.ps1` and `test-e2e.ps1` are PowerShell;
  on macOS / Linux install PowerShell 7 and run them with `pwsh`).
- AWS CLI v2, signed in to **your** account (`aws configure` or
  `aws sso login --profile <name>`, then set `AWS_PROFILE`).
- Docker Desktop with Buildx (the image is built for `linux/arm64`).
- Python 3.13 and this repo's virtualenv at `.venv` (the scripts call
  `.venv/Scripts/python.exe` / `cfn-lint`; `pip install cfn-lint`).
- `psql` 15+ (only for the one-time database bootstrap).

No credentials are stored in this repository or written by the scripts;
everything uses your current AWS CLI session and AWS Secrets Manager.

### AWS resources you create once

| # | Resource | Notes |
|---|---|---|
| 1 | **Region** with Bedrock + Textract | Default `us-east-1`. |
| 2 | **Bedrock model access** | Bedrock console → Model access → enable Anthropic **Claude Haiku 4.5**. |
| 3 | **VPC** with **two private subnets** in different AZs | Lambdas attach here. |
| 4 | **RDS for PostgreSQL 16** in that VPC | Note the writer endpoint, port and security group. The master user needs `rds_superuser` (default on RDS). |
| 5 | **Two Secrets Manager secrets** for the DB | Runtime role (`praj_app`) and migration role (`praj_migrator`), JSON: `{"username","password","engine":"postgres","host","port","dbname"}`. |
| 6 | **ECR repository** `praj-<env>-api` | e.g. `aws ecr create-repository --repository-name praj-staging-api`. |
| 7 | **Artifact S3 bucket** | The template is larger than CloudFormation's 51,200-byte inline limit, so it is uploaded here. |
| 8 | **Bedrock application inference profile per tenant**, tagged `prajai:tenant=<tenant>` | The pipeline's IAM policy only allows Bedrock calls through a profile carrying the tenant's tag. |

**Step 4–5, database bootstrap.** `scripts/db/bootstrap-staging.sql`
creates the logical database (default `praj_staging`), the `praj_app`
role (CRUD only, no `BYPASSRLS`) and the `praj_migrator` role. Its header
contains the full operator procedure; in short:

```powershell
# 1. Generate passwords locally and compute SCRAM verifiers (plaintext never reaches RDS).
$buf = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buf)
$env:PRAJ_APP_PLAINTEXT = [Convert]::ToBase64String($buf).TrimEnd('=').Replace('+','-').Replace('/','_')
$env:PRAJ_APP_PW = & scripts/db/compute-scram-password.ps1 -PasswordFromEnv
$buf2 = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buf2)
$env:PRAJ_MIGRATOR_PLAINTEXT = [Convert]::ToBase64String($buf2).TrimEnd('=').Replace('+','-').Replace('/','_')
$env:PRAJ_MIGRATOR_PW = & scripts/db/compute-scram-password.ps1 -PasswordFromEnv -EnvVarName PRAJ_MIGRATOR_PLAINTEXT

# 2. Run the bootstrap as the RDS master user (from a host that can reach the DB).
psql "host=<writer-endpoint> port=5432 dbname=postgres user=<master> sslmode=require" `
     -v ON_ERROR_STOP=1 -v target_endpoint=<writer-endpoint> -v target_db=praj_staging `
     -f scripts/db/bootstrap-staging.sql

# 3. Store the plaintexts in the two Secrets Manager secrets (step 5), then clear the env vars.
```

The SQL refuses endpoints or database names that look like production and
never grants `SUPERUSER` or `BYPASSRLS`. Re-running it is safe; rotating
the `praj_app` password requires `-v allow_rotate=1`.

**Step 7, artifact bucket** (replace `<env>`, `<account>`, `<region>`):

```bash
aws s3api create-bucket --bucket praj-<env>-artifacts-<account> --region <region>
#   (outside us-east-1 add: --create-bucket-configuration LocationConstraint=<region>)
aws s3api put-public-access-block --bucket praj-<env>-artifacts-<account> \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket praj-<env>-artifacts-<account> \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-versioning --bucket praj-<env>-artifacts-<account> --versioning-configuration Status=Enabled
aws s3api put-bucket-lifecycle-configuration --bucket praj-<env>-artifacts-<account> \
  --lifecycle-configuration file://scripts/deploy/artifact-bucket-lifecycle.json
```

**Step 8, tenant inference profile** (one per tenant, e.g. `t-alpha`):

```bash
aws bedrock create-inference-profile \
  --inference-profile-name praj-t-alpha \
  --model-source copyFrom=arn:aws:bedrock:us-east-1:<account>:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0 \
  --tags key=prajai:tenant,value=t-alpha
# Note the returned inferenceProfileArn (…:application-inference-profile/<id>).
```

### Parameters file

Copy the template and fill in your values (copies named
`params.<anything>.json` are gitignored):

```bash
cp scripts/deploy/params.staging.json scripts/deploy/params.mine.json
```

| Key | Value |
|---|---|
| `Env` | `dev`, `staging` or `prod` |
| `StackName` | e.g. `praj-staging` |
| `Region` | e.g. `us-east-1` |
| `AccountId` | your 12-digit account ID (`aws sts get-caller-identity --query Account --output text`) |
| `VpcId` | `vpc-…` |
| `PrivateSubnetIds` | `subnet-aaa,subnet-bbb` (two or more, different AZs) |
| `CreateVpcEndpoints` | `true` unless your VPC already has equivalent endpoints |
| `BringYourOwnDb` | `true` |
| `ExistingDbClusterEndpoint` | RDS writer endpoint (`….rds.amazonaws.com`) |
| `ExistingDbPort` / `ExistingDbName` | `5432` / `praj_staging` |
| `ExistingDbSecretArn` | ARN of the `praj_app` secret |
| `MigrateDbSecretArn` | ARN of the `praj_migrator` secret (must differ) |
| `ExistingDbSecurityGroupId` | the RDS security group `sg-…` |
| `BedrockRegion` / `BedrockModelId` | defaults are fine |
| `TenantInferenceProfiles` | JSON string mapping tenant → profile ARN, e.g. `"{\"t-alpha\":\"arn:aws:bedrock:us-east-1:<account>:application-inference-profile/<id>\"}"` |

`deploy.ps1` validates every value offline before making any AWS call
and prints where to find each one if it is missing or malformed. The
committed template contains only placeholders and the synthetic account
`123456789012`.

## Deployment

All commands run from the repository root.

**1. Plan** (safe, no cost): preflight checks (caller identity, region,
`cfn-lint`, secret shape), uploads the template, creates a change set and
prints every resource change.

```powershell
./deploy.ps1 -Action plan -Env staging -ParamsPath scripts/deploy/params.mine.json -ArtifactBucket praj-staging-artifacts-<account>
```

**2. Apply**: builds the arm64 Lambda image, pushes it to ECR, executes
the change set (must be under 24 hours old), publishes a new Lambda
version, moves the `:stage` and `:live` aliases, and writes stack outputs
to `.deploy/outputs.json` (gitignored).

```powershell
./deploy.ps1 -Action apply -Env staging -ParamsPath scripts/deploy/params.mine.json -ArtifactBucket praj-staging-artifacts-<account> -ConfirmApply -RunPostgresMigration
```

`-RunPostgresMigration` runs `alembic upgrade head` inside the deployed
Lambda (your laptop cannot reach the private database). The migrate token
is read from Secrets Manager at invoke time and never written to disk.

**3. Allow the Lambdas to reach the database** (one time). The stack does
not modify your RDS security group; run the command from the
`DbIngressFromLambdaSgCommand` stack output, which has this shape:

```bash
aws ec2 authorize-security-group-ingress --group-id <ExistingDbSecurityGroupId> \
  --protocol tcp --port 5432 --source-group <LambdaSecurityGroupId> --region <region>
```

**4. Smoke test**: calls `GET /health` (expects 200) and
`GET /openapi.json` (200 or 401) through API Gateway. Add `-RunSfnSmoke`
to run one real document through the whole pipeline.

```powershell
./deploy.ps1 -Action smoke -Env staging -ParamsPath scripts/deploy/params.mine.json
```

What the stack creates: tenant KMS key and RSA signing key, ingest and
evidence buckets (versioned, Object Lock), SQS queue + DLQ, ingest Lambda,
app Lambda with `:live` / `:stage` aliases, Textract completion topic +
Lambda, orphan sweeper Lambda + hourly rule, Step Functions state machine,
API Gateway HTTP API with a Cognito JWT authorizer, Cognito user pool,
JWT and migrate-token secrets, security groups, VPC endpoints, log groups.
Key outputs: `ApiEndpoint`, `IngestBucketName`, `EvidenceBucketName`,
`DocumentPipelineArn`, `FunctionName`, `TenantSigningKeyArn`,
`JwtSecretArn`, `CognitoUserPoolId`.

> Always deploy with `deploy.ps1`. It owns the Lambda version and alias
> lifecycle; a bare `aws cloudformation deploy` would reset the aliases.

## Processing documents on AWS

The simplest way is the end-to-end harness. It reads `.deploy/outputs.json`,
registers the tenant, uploads each file with the tenant tag, follows the
Step Functions execution, downloads the evidence pack and compares it with
an optional `<name>.expected.json` sidecar:

```powershell
./scripts/test-e2e.ps1 -Tenant t-alpha                                  # generated sample invoices
./scripts/test-e2e.ps1 -Tenant t-alpha -InputPath C:\docs\invoice.pdf  # your own file or folder
./scripts/test-e2e.ps1 -Tenant t-alpha -Manifest tests/fixtures/regression/manifest.csv
```

Results go to `tests/fixtures/out/` (gitignored). Documents that end in
human review are reported as `NEEDS_REVIEW`.

To do it by hand, upload with the tenant tag and the real file extension:

```bash
aws s3api put-object --bucket praj-<env>-<account>-ingest \
  --key uploads/t-alpha/invoice-001.pdf --body invoice-001.pdf \
  --content-type application/pdf --tagging "prajai%3Atenant=t-alpha"
```

then watch the execution in the Step Functions console and read the
result from `s3://praj-<env>-<account>-ingest/evidence/t-alpha/<document-id>/`.

Before the first upload for a tenant, the tenant row must exist (the
harness does this via `POST /admin/tenants`).

## API reference

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | none | Liveness; no dependencies touched |
| GET | `/ready` | none | Readiness: settings + database round trip |
| POST | `/documents?kind=<kind>` | bearer | Upload a file (multipart `file`); returns `document_id`, `status` |
| GET | `/documents/{id}` | bearer | Document status, kind, schema version |
| GET | `/review` | bearer | Pending review tasks for the caller's tenant |
| POST | `/review/{task_id}/resolve` | bearer | Body `{"accepted": true}` or `{"accepted": false, "value": "…"}` or `{"action": "reject"}`; strict-tier fields need `senior` |
| POST | `/admin/tenants` | bearer, `platform-admin` | Create / update the caller's own tenant: `{"id","name","allowed_inference_profiles"}` |
| GET | `/docs`, `/openapi.json` | none | OpenAPI UI (disabled when `PRAJ_ENV=prod`) |

**Tokens.** The app validates HS256 JWTs with claims
`tenant_id`, `user_id`, `role`, `aud`, `iss`, `iat`, `exp`, signed with the
secret in `JwtSecretArn` (field `jwt_secret`). Mint one with
`praj.access.issue_token(...)` after exporting `PRAJ_JWT_SECRET`.

### Known limitation: authentication through API Gateway

**What works and what does not.** On AWS, only the public routes
(`/health`, and `/docs` / `/openapi.json` outside prod) can be called
through the API Gateway URL. Every protected route (`/documents`,
`/review`, `/admin/tenants`) returns **401** through API Gateway, even with
a valid token.

**Why.** Two different token checks sit in front of the app and they do not
accept the same token:

| Layer | Expects | Status |
|---|---|---|
| API Gateway JWT authorizer | a **Cognito** ID token from the stack's user pool | provisioned |
| The FastAPI app (`praj/access`) | an **HS256** token signed with the `JwtSecretArn` secret | implemented |
| Cognito validation inside the app (JWKS) | would let one Cognito token pass both layers | **not implemented yet** |

A Cognito token passes the authorizer but is rejected by the app; an HS256
app token is rejected by the authorizer.

**Workaround: invoke the Lambda directly.** A direct `lambda:InvokeFunction`
call bypasses API Gateway (your IAM permissions are the access control) and
the app still checks the HS256 token, tenant and role. This is exactly what
`scripts/test-e2e.ps1` does (`Invoke-LambdaDirect` and `New-OperatorJwt`),
so the simplest path is to use that script. To do it by hand:

```bash
# 1. Mint an app token with the stack's JWT secret (needs secretsmanager:GetSecretValue).
export PRAJ_JWT_SECRET=$(aws secretsmanager get-secret-value --secret-id <JwtSecretArn> \
  --query SecretString --output text | python -c "import json,sys; print(json.load(sys.stdin)['jwt_secret'])")
TOKEN=$(python -c "from praj.access import issue_token; print(issue_token('t-alpha', 'me', role='senior'))")

# 2. Wrap the request in an API Gateway v2 event and invoke the function (needs lambda:InvokeFunction).
cat > event.json <<EOF
{"version": "2.0", "routeKey": "GET /review", "rawPath": "/review", "rawQueryString": "",
 "headers": {"authorization": "Bearer $TOKEN", "host": "direct-invoke.local", "accept": "application/json"},
 "requestContext": {"accountId": "<account>", "apiId": "direct-invoke", "domainName": "direct-invoke.local",
   "http": {"method": "GET", "path": "/review", "protocol": "HTTP/1.1", "sourceIp": "127.0.0.1", "userAgent": "cli"},
   "requestId": "cli-1", "routeKey": "GET /review", "stage": "$default",
   "time": "01/Jan/2026:00:00:00 +0000", "timeEpoch": 0},
 "isBase64Encoded": false}
EOF
aws lambda invoke --function-name <FunctionName> --payload file://event.json \
  --cli-binary-format raw-in-base64-out response.json && cat response.json
# response.json: {"statusCode": 200, "body": "[...]", ...}
```

Treat the JWT secret like a password: anyone who can read it can mint a
token for any tenant, so grant `secretsmanager:GetSecretValue` on it only
to operators. Implementing Cognito JWKS validation in the app would remove
the need for this workaround and make the API Gateway URL usable directly.

## Sample JSON output

Evidence pack for the synthetic invoice `tests/fixtures/e2e_invoice_a.pdf`
(pointers shortened, signature truncated):

```json
{
  "document_id": "040538f8228943be83d847b92a06515f",
  "tenant_id": "t-alpha",
  "schema_version": 1,
  "values": {
    "invoice_number": "Invoice #: INV-E2E-001",
    "invoice_date": "2026-12-01",
    "vendor_name": "Acme Widgets LLC",
    "customer_name": "Bill To: Beta Corp",
    "subtotal": "$500.00",
    "tax_amount": "$36.25",
    "total_amount": "$536.25",
    "line_items[0].description": "Widget Model A",
    "line_items[0].quantity": "10",
    "line_items[0].unit_price": "$15.00",
    "line_items[0].amount": "$150.00"
  },
  "pointers": {
    "invoice_number": { "block_ids": ["b14"], "join": null },
    "invoice_date":   { "block_ids": ["b15.w2"], "join": null }
  },
  "normalized": {
    "invoice_number": "INV-E2E-001",
    "invoice_date": "2026-12-01",
    "vendor_name": "Acme Widgets LLC",
    "customer_name": "Beta Corp",
    "subtotal": "500.00",
    "tax_amount": "36.25",
    "total_amount": "536.25",
    "line_items[0].description": "Widget Model A",
    "line_items[0].quantity": "10",
    "line_items[0].unit_price": "15.00",
    "line_items[0].amount": "150.00"
  },
  "exported_from": "recover",
  "meta": {
    "kind": "invoice",
    "schema_id": "invoice:v1",
    "category": "accounting",
    "validation": {
      "status": "recovered",
      "recovery_strategy": "schema_remap",
      "advisory_failures": [{ "field": "currency", "check": "value_format" }],
      "rules_not_evaluated": []
    }
  },
  "signature": {
    "algorithm": "RSASSA_PSS_SHA_256",
    "key_id": "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000000",
    "signature_hex": "271ef18e…",
    "body_sha256": "9881aab1…"
  }
}
```

- `values` are the raw strings the pointers resolve to; `normalized` are
  typed, cleaned values (ISO dates, plain decimals).
- Payroll and banking kinds mask identifiers (for example
  `"employee_tax_id": "[TAX_ID]"`).
- Signatures can be checked offline with the tenant signing key's public
  half (`aws kms get-public-key --key-id <TenantSigningKeyArn>`), so
  auditors need no AWS access. The helpers live in `praj/evidence/`;
  `praj-verify <pack.zip> --pubkey <key.pem>` (installed by
  `pip install -e .`) verifies zip-format packs.

## Testing

```bash
pytest                                   # ~980 tests, about a minute; no AWS needed
pytest tests/unit -q                     # unit tests only
ruff check praj tests                    # lint (as in CI)
bandit -r praj -ll                       # security lint (as in CI)
cfn-lint infra/cloudformation/main.yaml  # template lint
```

AWS calls in tests are mocked with `moto` / botocore `Stubber`. Five tests
are skipped by default: the Postgres RLS tests (set `PRAJ_PG_TEST_URL`,
see the Docker Compose section) and the Step Functions Local test.

**Fixtures.** Every document under `tests/fixtures/` is synthetic,
generated by the `scripts/make_*_fixtures.py` scripts (install
`requirements-fixtures.txt` to regenerate them; `.doc` / `.xls` need
Microsoft Office). Companies, people and identifiers are fictional; UK NI
numbers use the reserved `QQ` prefix.

**CI.** `.github/workflows/ci.yml` runs lint, the test suite, Bandit and
pip-audit on every push and pull request. It needs no secrets.

## Operations

**Logs.** `/aws/lambda/praj-<env>-app`, `/aws/lambda/praj-<env>-ingest`,
`/aws/lambda/praj-<env>-textract-completion`,
`/aws/lambda/praj-<env>-orphan-sweeper`, `/aws/stepfunctions/praj-<env>`.
Pipeline cost is published as the CloudWatch metric
`Praj/Pipeline/cost_cents` per tenant.

**Alerts.** Subscribe to the stack's alert topic (`praj-<env>-alerts`)
and add alarms for Step Functions `ExecutionsFailed`, Lambda `Errors` /
`Throttles` on the app function, and the ingest queue's
`ApproximateNumberOfMessagesVisible`:

```bash
aws sns subscribe --topic-arn arn:aws:sns:<region>:<account>:praj-<env>-alerts \
  --protocol email --notification-endpoint you@example.com
```

**Pending Textract jobs.** Each async parse writes
`checkpoints/<tenant>/<doc>/parse_pending.json` (task token, job id,
start time) and the completion Lambda deletes it on callback. A file older
than about 30 minutes means the SNS → Lambda callback failed: check the
completion Lambda's logs. If the Step Functions task token has expired,
the execution has already gone to review; re-upload the document.

**Orphan sweeper.** Runs hourly. It re-sends Step Functions callbacks for
reviewer decisions whose callback failed, gives up on a row after 5
sweeps, and can be run on demand:

```bash
aws lambda invoke --function-name praj-<env>-orphan-sweeper --payload '{}' \
  --cli-binary-format raw-in-base64-out sweep.json && cat sweep.json
# {"scanned": 3, "resent": 2, "capped": 0, "failed": 1}
```

**Tenant isolation check.** `scripts/check-iam-tenant-isolation.ps1`
simulates the IAM policies for one tenant against another's resources.
`scripts/diagnose-dlq.ps1` explains messages stuck in the ingest DLQ.
Both default to your current account; pass `-AwsProfile <profile>`.

**Adding a tenant.** Create its inference profile (tag
`prajai:tenant=<id>`), add it to `TenantInferenceProfiles`, re-run
`plan` / `apply`, register the tenant (`POST /admin/tenants`), and upload
with the matching object tag.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `deploy.ps1` stops with "unresolved placeholder" | A params value is still `<fill-in>` or has the wrong format; the message says where to find it. No AWS call was made. |
| "template exceeds inline limit; -ArtifactBucket required" | Create the artifact bucket (prerequisite 7) and pass `-ArtifactBucket`. |
| ECR push fails / image not found | Create the `praj-<env>-api` repository in the same region. |
| `/ready` returns 503 with `db: err` | The DB ingress rule (deployment step 3) is missing, the secret's host / port / dbname is wrong, or the bootstrap SQL has not been run. |
| Execution fails at Extract with `AccessDeniedException` from Bedrock | The tenant has no inference profile, the profile is not tagged `prajai:tenant=<tenant>`, or model access is not enabled. |
| `ConfigError ... tenant 'x' has no entry in tenant_inference_profiles` | Add the tenant to `TenantInferenceProfiles` and re-deploy. |
| Upload does nothing | The key is not under `uploads/`, or the object lacks the `prajai:tenant` tag (the ingest Lambda logs the reason; check the DLQ). |
| Execution waits at ParseAsync for 15 minutes | Textract callback failed; see "Pending Textract jobs" above. |
| `ResourceNotFoundException ... end of its life` | The Bedrock model ID is deprecated; update `BedrockModelId` and the inference profile source. |
| API Gateway returns 401 on `/documents`, `/review` or `/admin/tenants` | Known limitation; call the Lambda directly as shown in "Known limitation: authentication through API Gateway". |
| Lambda 502 on cold start with `local-jwt not allowed in prod` | `PRAJ_ENV=prod` requires a non-local auth provider; deploy as `dev` / `staging` until the Cognito adapter is implemented. |

## Costs

Estimate for a small staging deployment in `us-east-1` processing about
10,000 documents a month on an existing RDS instance:

| Item | Monthly |
|---|---|
| Lambda (arm64, 1 GB) | $3 – $7 |
| API Gateway HTTP API | $0.10 – $1 |
| ECR (one image) | ~$0.05 |
| VPC interface endpoints | $29 – $33 (largest fixed cost) |
| KMS keys (2 symmetric + 1 RSA) | $3 – $4 |
| Secrets Manager (3–5 secrets) | $1 – $2 |
| S3 (ingest + evidence) | $5 – $20 |
| CloudWatch logs and metrics | $4 – $10 |
| Step Functions | $3 – $5 |
| SQS | $1 – $2 |
| Textract | per page, depends on volume |
| Bedrock Claude Haiku | $20 – $200 (variable) |
| RDS | your existing instance |
| **Total** | **roughly $70 – $285 + Textract** |

Bedrock dominates the variance; measure `Praj/Pipeline/cost_cents` before
extrapolating. The per-document spend cap (`PerDocSpendCapCents`) bounds
LLM cost per file. Setting `CreateVpcEndpoints=false` removes the endpoint
cost only if your VPC already provides equivalent endpoints.

## Rollback and cleanup

**Roll back code.** `./deploy.ps1 -Action rollback -ParamsPath …` prints
recent stack events and either continues a failed rollback or prints the
commands to point the `live` alias at the previous Lambda version:

```bash
aws lambda list-versions-by-function --function-name praj-<env>-app --output table
aws lambda update-alias --function-name praj-<env>-app --name live --function-version <previous>
```

**Remove everything.**

1. Delete the stack:
   `aws cloudformation delete-stack --stack-name praj-<env>`.
2. The ingest and evidence buckets are **retained** on stack deletion and
   use S3 Object Lock in governance mode (ingest: 30 / 90 / 365 days for
   dev / staging / prod; evidence: 2,555 days). Deleting locked objects
   early needs `s3:BypassGovernanceRetention`; otherwise empty and delete
   the buckets after retention expires. Use `-Env dev` for experiments to
   keep retention short.
3. KMS keys enter a deletion waiting period; Secrets Manager secrets enter
   a recovery window.
4. Delete the ECR repository, the artifact bucket, the tenant inference
   profiles and the two DB secrets you created.
5. Drop the logical database: `./deploy.ps1 -Action destroy-logical-db
   -Force -IAmSureThisIsNotProd -ExistingDbClusterEndpoint <endpoint>`
   prints the teardown SQL (`scripts/db/teardown-staging.sql`) for you to
   run with `psql`; it refuses anything that looks like production.

## Security notes

- No secrets are accepted on the command line or stored in the repo;
  database credentials, the JWT key and the migrate token live in Secrets
  Manager and are fetched at runtime.
- `.env`, `.deploy/`, filled-in params files, key files and local password
  files are gitignored. Keep it that way.
- Postgres RLS is enforced with a non-superuser runtime role; IAM session
  tags and resource-tag conditions enforce tenant isolation for S3, KMS
  and Bedrock.
- The local JWT provider is for development and staging only and is
  refused when `PRAJ_ENV=prod`.

## pip-audit exceptions

CI runs `pip-audit` with these advisories ignored after reachability
review. Re-check them when dependencies change.

| Advisory | Package | Reachable from `praj/`? | Notes |
|---|---|---|---|
| PYSEC-2026-2447 (CVE-2025-69872) | diskcache | No: transitive via dspy; no cache reads | Watch for an upstream fix |
| PYSEC-2026-1325 (CVE-2024-23342) | ecdsa | No: transitive via python-jose; HS256 only | Side channels out of upstream scope |
| PYSEC-2026-4298 (CVE-2026-85394) | python-jose | Mitigated: `algorithms=["HS256"]` pinned | Cognito JWKS validation planned |
| PYSEC-2026-1795, 1796, 2875, 2876, 196, 3721 | pip | Build time only | Upgrade pip on the build host |

## License

MIT. See [LICENSE](LICENSE).
