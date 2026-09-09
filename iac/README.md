# AWS infrastructure

This Terraform stack deploys the agreed minimum AWS architecture:

- Static UI in private S3 behind CloudFront
- One public ALB reachable only from CloudFront
- One shared ECS cluster with separate Brain API, Career DNA, and Voice Agent
  Fargate services
- Private Cloud Map DNS for service-to-service traffic
- Aurora PostgreSQL Serverless v2 with one writer and a 0.5 ACU minimum
- ElastiCache Serverless for Valkey
- Neo4j AuraDB Professional with 1 GB memory and 2 GB storage
- A private S3 document bucket
- One NAT gateway, ECR, Secrets Manager, IAM, CloudWatch, Route 53/ACM
  integration, EventBridge Scheduler scaffolding, and AWS Budgets

## Important deployment constraints

The stack defaults `deploy_services` to `false`. This is intentional: Terraform
must create ECR repositories before the application images can be pushed. Enabling
the ECS services before the images exist causes Fargate deployment failures.

The voice-agent service is disabled by default. Set `enable_voice_service = true`
in `terraform.tfvars` and the GitHub repository variable
`ENABLE_VOICE_SERVICE=true` only when voice support should be deployed. Leaving
the repository variable unset or setting it to any other value skips the voice
image build and ECS deployment in CI.

Account reactivation has a one-time staged-rollout requirement for migration
017. First keep `account_reactivation_enabled = false`, apply migration 017 as
a preparatory database gate, and verify that its
`privacy_tombstone_reactivation_protocol` trigger exists. The trigger makes old
Career DNA code fail closed instead of lifting a tombstone. Then roll out the
updated Brain API and Career DNA images and wait for both ECS services to be
stable so every pre-epoch worker has stopped. Only then set the variable to
`true`, apply Terraform to register the updated Brain task definition, and
deploy that latest Brain task-definition revision. Terraform intentionally does
not move an existing ECS service between task-definition revisions; CI or an
explicit ECS service update must perform that final step. Do not roll Career DNA
back below migration 017 while the staged rollout is in progress: the database
fence will deliberately keep that old code fail-closed. After any identity has
been reactivated, do not roll either Brain API or Career DNA below this
identity-epoch release; roll forward only. Disabling reactivation prevents new
lifts but does not make a pre-epoch Brain image safe for identities already
reactivated, because it would accept their still-live pre-deletion sessions. An
emergency downgrade requires first re-establishing those privacy barriers and
invalidating their sessions under an explicit incident procedure.

The application storage adapter is named `R2Storage` but also supports AWS S3.
Terraform grants the Brain ECS task role least-privilege access, opts the adapter
into boto3's refreshable task-role credential chain, and supplies the AWS signing
region. The document bucket's CORS policy allows browser uploads from the
configured frontend origin; each presigned URL remains a short-lived bearer
credential. Do not create a long-lived IAM access key for the container.

Document-bucket versioning is intentionally disabled. The application implements
account erasure and object deletion, and retaining noncurrent resume versions would
silently preserve data that users requested to delete.

Career DNA starts an hourly scraper inside the web process, and several application
states are currently process-local. For that reason, autoscaling and EventBridge
schedules are included but disabled. Keep Career DNA at one task until the
in-process scraper has a disable flag and the process-local state has moved to
Redis/PostgreSQL. Enabling the provided Career DNA schedule before that change
would run duplicate scrapes.

The Neo4j provider is a Neo4j Labs provider. AuraDB credentials returned during
creation are written to both encrypted Terraform state and AWS Secrets Manager.
Restrict access to the state bucket accordingly.

## Prerequisites

- Terraform 1.10 or newer
- AWS CLI credentials for the target account
- Docker
- A paid Neo4j Aura project and Aura API credentials
- A Google OAuth web client before production services are enabled

Export the Aura API credentials without adding them to a Terraform file:

```bash
export AURA_CLIENT_ID="..."
export AURA_CLIENT_SECRET="..."
```

## 1. Bootstrap remote state

The state bucket is a small standalone stack because Terraform cannot create its
own backend bucket during initialization.

```bash
cd iac/bootstrap
terraform init
terraform apply
terraform output -raw state_bucket_name
```

Copy `iac/backend.hcl.example` to the ignored `iac/backend.hcl` and set the bucket
name returned above.

## 2. Configure the application stack

Copy `iac/terraform.tfvars.example` to the ignored `iac/terraform.tfvars`, then set:

- `neo4j_aura_project_id`
- `google_client_id`
- optional domain, alert email, and budget email values
- immutable image tags, normally the Git commit SHA
- provider, model-tier, embedding, privacy-routing, and pricing values

All non-secret AI configuration is centralized in `terraform.tfvars`. Production
currently selects OpenRouter for generation and embeddings. A future direct
Anthropic or OpenAI migration changes `ai_provider`, the base URLs, the three
model-tier slugs, embedding settings when applicable, and pricing. It does not
require another ECS/IAM code change. Keep `embedding_dimensions` aligned with the
existing Neo4j vector indexes; changing it is a data migration, not only a model
configuration change.

If AuraDB is managed elsewhere, set `create_auradb = false`. Either provide
`existing_neo4j_secret_arn`, or populate the empty Neo4j secret created by this
stack with JSON keys `uri`, `username`, and `password`.

Initialize and review the first plan:

```bash
cd iac
terraform init -backend-config=backend.hcl
terraform fmt -check -recursive
terraform validate
terraform plan -out=bootstrap.tfplan
terraform apply bootstrap.tfplan
```

This first apply creates the infrastructure, ECR repositories, UI objects, and
secret containers, but not the ECS services.

## 3. Populate provider secrets

Get the secret ARN:

```bash
terraform output -raw application_secret_arn
```

Create a private local JSON file from
`iac/examples/providers-secret.json.example`, populate its values, and put it into
the returned secret with `aws secretsmanager put-secret-value`. Do not commit the
populated file.

Required keys:

- `LLM_API_KEY` (canonical generation and embedding key)
- `ANTHROPIC_API_KEY`
- `OPENAI_API_KEY`
- `SERPAPI_KEY`
- `ELEVENLABS_API_KEY`
- `ELEVENLABS_AGENT_ID`

Brain and Career DNA receive `LLM_API_KEY` from Secrets Manager. OpenRouter uses
that one key for generation and embeddings. The Anthropic/OpenAI keys remain
injected only for rollback compatibility; do not remove their JSON members until
their ECS secret references are removed in a reviewed deployment. The application
accepts `OPEN_ROUTER_API_KEY` and `OPENROUTER_API_KEY` as local compatibility
aliases, but production deliberately does not inject duplicate copies of the key.

Additional provider keys can be added to the secret, but they must also be added
to the relevant `application_secret_keys` list in `locals.tf` before ECS injects
them. Never put provider keys in `terraform.tfvars`, task-definition
`environment`, Terraform output, or a plan file.

## 4. Build and push images

Use the ECR URLs returned by:

```bash
terraform output -json ecr_repository_urls
```

Build each image from the repository root:

```bash
docker build --platform linux/amd64 --load -f brain_api/Dockerfile -t BRAIN_REPOSITORY:GIT_SHA .
docker build --platform linux/amd64 --load -f career_dna_service/Dockerfile -t CAREER_REPOSITORY:GIT_SHA .
docker build --platform linux/amd64 --load -f voice_agent_service/Dockerfile -t VOICE_REPOSITORY:GIT_SHA .
```

Authenticate Docker to ECR, push each image, and set the same immutable tags in
`terraform.tfvars`.

## 5. Enable ECS services

Set:

```hcl
deploy_services = true
```

Then run:

```bash
terraform plan -out=services.tfplan
terraform apply services.tfplan
```

After the deployment stabilizes, open `terraform output -raw frontend_url`. Add
that URL to the Google OAuth client's authorized JavaScript origins.

## Request routing

CloudFront selects the backend from the original path and strips the public prefix
before forwarding it. The ALB checks a CloudFront-only secret header and sends the
request to the corresponding target group:

| Public path | ECS service | Container port |
| --- | --- | ---: |
| `/api/brain/*` | Brain API | 8000 |
| `/api/career-dna/*` | Career DNA | 8001 |
| `/api/voice/*` | Voice Agent | 8002 |

The ALB security group accepts traffic only from the AWS-managed CloudFront
origin-facing prefix list. When `domain_name` is configured, Terraform also
creates `origin.<domain_name>` and a regional ACM certificate so the
CloudFront-to-ALB connection uses HTTPS. Without a custom domain, the restricted
origin connection uses HTTP during bootstrap. ECS tasks have no public IP
addresses.

## Cost and availability choices

The defaults implement the low-cost choices discussed:

- One task per backend service at 0.5 vCPU and 1 GB memory
- One Aurora Serverless v2 writer, minimum 0.5 ACU, no reader
- AuraDB Professional 1 GB, single-zone
- One NAT gateway shared by both private subnets
- No WAF, interface VPC endpoints, or multi-AZ NAT gateway
- Seven days of application logs and one Valkey snapshot

One NAT gateway and one task per service are not highly available. Add a NAT
gateway per AZ, a second task per service, and an Aurora reader when availability
requirements justify the extra cost.

## Destruction safeguards

Aurora deletion protection and final snapshots are enabled by default. The remote
state bucket also has `prevent_destroy`. Disabling these protections should be an
explicit, reviewed change.
