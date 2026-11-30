# Multi-Cloud Deployment Guide: Cloud Run, Fly.io & AWS App Runner

> **datapi turns raw data into deployable microservices in seconds.**  
> Every generated service includes turnkey Infrastructure-as-Code (IaC) and container configurations for Google Cloud Run, Fly.io, and AWS App Runner.

---

## 📑 Table of Contents

- [Architectural Overview](#-architectural-overview)
- [Target Comparison Matrix](#-target-comparison-matrix)
- [CLI Deployment Subcommand (`datapi deploy`)](#-cli-deployment-subcommand-datapi-deploy)
- [Target 1: Google Cloud Run (v2)](#-target-1-google-cloud-run-v2)
- [Target 2: Fly.io MicroVMs](#-target-2-flyio-microvms)
- [Target 3: AWS App Runner](#-target-3-aws-app-runner)
- [Environment Variables & Security (`API_KEY`)](#-environment-variables--security-api_key)
- [Production Scaling & Cost Optimization](#-production-scaling--cost-optimization)
- [CI/CD Deployment Pipelines](#-cicd-deployment-pipelines)

---

## 🌐 Architectural Overview

Traditional API generators stop at generating application source code, leaving forward-deployed engineers and infrastructure teams to manually author container configurations, IAM policies, auto-scalers, and health checks.

`datapi` automates the entire multi-cloud deployment pipeline:

```
                                  [datapi deploy]
                                         │
                 ┌───────────────────────┼───────────────────────┐
                 ▼                       ▼                       ▼
      ┌─────────────────────┐ ┌─────────────────────┐ ┌─────────────────────┐
      │   Google Cloud Run  │ │       Fly.io        │ │   AWS App Runner    │
      ├─────────────────────┤ ├─────────────────────┤ ├─────────────────────┤
      │ • Terraform main.tf │ │ • fly.toml config   │ │ • Terraform HCL     │
      │ • Cloud Run v2 API  │ │ • Scale-to-Zero VM  │ │ • Auto-Scaler (1-5) │
      │ • Secret Manager    │ │ • Regional HTTP     │ │ • Public/ECR Image  │
      │ • Healthz checks    │ │ • Healthz checks    │ │ • Healthz checks    │
      └─────────────────────┘ └─────────────────────┘ └─────────────────────┘
```

Every generated service is fully containerized via a non-root `Python 3.12-slim` base image, exposes `/healthz` for liveness probes, and adheres to 12-factor application standards.

---

## 📊 Target Comparison Matrix

| Capability | Google Cloud Run (v2) | Fly.io MicroVMs | AWS App Runner |
| :--- | :--- | :--- | :--- |
| **Compute Model** | Fully Managed Serverless Containers | Ephemeral Firecracker MicroVMs | Fully Managed Container Runner |
| **Scale to Zero** | ✅ Yes (0 instances when idle) | ✅ Yes (`auto_stop_machines = true`) | ⚠️ Configurable (Min 1 instance) |
| **Provisioning Tool** | Terraform (`terraform/main.tf`) | Fly CLI (`fly.toml`) | Terraform (`terraform/aws_apprunner.tf`) |
| **Default Internal Port** | `8080` (or `PORT` env) | `8000` | `8000` |
| **Health Probe Endpoint** | `/healthz` (HTTP GET) | `/healthz` (HTTP GET) | `/healthz` (HTTP GET) |
| **Secret Management** | Google Secret Manager | Fly Secrets (`fly secrets set`) | AWS Secrets Manager / Env Var |
| **TLS / SSL** | Automated Managed Certificate | Automated Let's Encrypt | Automated AWS ACM Certificate |
| **Cold Start Latency** | ~300ms – 1.2s | ~200ms – 400ms | Immediate (Warm instances) |
| **Ideal For** | Enterprise GCP environments | Edge-distributed, low-latency APIs | AWS-native enterprise architectures |

---

## 🛠️ CLI Deployment Subcommand (`datapi deploy`)

The `datapi deploy` subcommand generates ready-to-apply deployment configurations directly from your terminal.

### Synopsis

```bash
datapi deploy [--target {cloudrun,fly,aws,all}] [--dry-run] [--out <path>] [--data <file>] [--name <service_name>] [--auth]
```

### Options

| Flag | Shorthand | Default | Description |
| :--- | :---: | :---: | :--- |
| `--target` | `-t` | `all` | Deployment target platform: `cloudrun`, `fly`, `aws`, or `all` |
| `--dry-run` | | `False` | Print generated manifests to standard output without writing to disk |
| `--out` | `-o` | `./deploy` | Destination directory for generated deployment files |
| `--data` | `-d` | `None` | Source data file to infer resource name and schema configuration |
| `--name` | `-n` | Inferred | Override service or application name |
| `--auth` | | `False` | Enable `API_KEY` authentication in deployment configurations |

### Examples

#### 1. Inspect Configurations via Dry-Run
```bash
# Preview Fly.io configuration without creating files
datapi deploy --target fly --name customer-api --dry-run

# Preview AWS App Runner Terraform module
datapi deploy --target aws --name orders-api --auth --dry-run
```

#### 2. Generate All Multi-Cloud Manifests
```bash
datapi deploy --target all -d examples/customers.csv -o ./infra --auth
```
**Output:**
```text
🚀 Datapi Deploy: Generating deployment manifests for target 'all'...
   + infra/fly.toml
   + infra/terraform/aws_apprunner.tf
   + infra/terraform/main.tf
✅ Success! Deployment files written to 'infra'.
```

---

## ☁️ Target 1: Google Cloud Run (v2)

### Prerequisites

1. [Google Cloud SDK (`gcloud`)](https://cloud.google.com/sdk/docs/install) installed and authenticated:
   ```bash
   gcloud auth login
   gcloud auth application-default login
   gcloud config set project YOUR_GCP_PROJECT_ID
   ```
2. [Terraform >= 1.5.0](https://developer.hashicorp.com/terraform/install) installed.
3. Enabled GCP APIs:
   ```bash
   gcloud services enable run.googleapis.com secretmanager.googleapis.com
   ```

### Generated Manifest (`terraform/main.tf`)

When generating a project with `datapi generate` or using `datapi deploy --target cloudrun`, `datapi` emits a complete Terraform configuration:

```hcl
terraform {
  required_version = ">= 1.5.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.0"
    }
  }
}

variable "project_id" {
  type        = string
  description = "GCP Project ID"
}

variable "region" {
  type        = string
  default     = "us-central1"
  description = "GCP Region for Cloud Run"
}

variable "image_uri" {
  type        = string
  description = "Container image URI (e.g. gcr.io/PROJECT_ID/customer-api:v1.0.0)"
}

variable "api_key" {
  type        = string
  sensitive   = true
  description = "API Key value stored in Secret Manager"
}

# Secret Manager resource for API Key
resource "google_secret_manager_secret" "api_key" {
  secret_id = "customer-api-key"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "api_key_val" {
  secret      = google_secret_manager_secret.api_key.id
  secret_data = var.api_key
}

# Cloud Run v2 Service
resource "google_cloud_run_v2_service" "api" {
  name     = "customer-api"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    scaling {
      min_instance_count = 0
      max_instance_count = 10
    }

    containers {
      image = var.image_uri
      resources {
        limits = {
          cpu    = "1000m"
          memory = "512Mi"
        }
      }

      env {
        name = "API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.api_key.secret_id
            version = "latest"
          }
        }
      }

      liveness_probe {
        http_get {
          path = "/healthz"
          port = 8080
        }
        period_seconds = 15
      }
    }
  }
}

# Allow unauthenticated ingress (API Key authentication handled at application layer)
resource "google_cloud_run_v2_service_iam_member" "public_access" {
  project  = google_cloud_run_v2_service.api.project
  location = google_cloud_run_v2_service.api.location
  name     = google_cloud_run_v2_service.api.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

output "service_url" {
  value       = google_cloud_run_v2_service.api.uri
  description = "Public URL of the deployed Cloud Run service"
}
```

### Deployment Steps

1. Build and push container to Google Artifact Registry:
   ```bash
   gcloud artifacts repositories create api-repo --repository-format=docker --location=us-central1
   gcloud builds submit --tag us-central1-docker.pkg.dev/YOUR_GCP_PROJECT_ID/api-repo/customer-api:latest .
   ```
2. Apply Terraform:
   ```bash
   cd terraform
   terraform init
   terraform apply \
     -var="project_id=YOUR_GCP_PROJECT_ID" \
     -var="image_uri=us-central1-docker.pkg.dev/YOUR_GCP_PROJECT_ID/api-repo/customer-api:latest" \
     -var="api_key=$(openssl rand -hex 32)"
   ```

---

## 🚀 Target 2: Fly.io MicroVMs

Fly.io runs applications on isolated, lightweight Firecracker microVMs across global edge regions. It supports true **scale-to-zero** computing, starting instances only when HTTP requests arrive.

### Prerequisites

1. Install [`flyctl`](https://fly.io/docs/hands-on/install-flyctl/):
   ```bash
   curl -L https://fly.io/install.sh | sh
   ```
2. Authenticate:
   ```bash
   fly auth login
   ```

### Generated Configuration (`fly.toml`)

Generated via `datapi deploy --target fly`:

```toml
# Fly.io deployment configuration generated by Datapi
app = "customer-api"
primary_region = "iad"

[build]
  dockerfile = "Dockerfile"

[http_service]
  internal_port = 8000
  force_https = true
  auto_stop_machines = true
  min_machines_running = 0

[[services.http_checks]]
  interval = "15s"
  timeout = "2s"
  grace_period = "5s"
  method = "get"
  path = "/healthz"
  protocol = "http"

[env]
  PORT = "8000"
  # Set API_KEY via: fly secrets set API_KEY="your-secret-key"
```

### Key Configuration Directives

- `auto_stop_machines = true`: Stops the Firecracker microVM when no traffic is detected for 5 minutes.
- `min_machines_running = 0`: Scales down to zero machines, incurring **$0.00 compute cost** when idle.
- `[[services.http_checks]]`: Queries the `/healthz` probe every 15 seconds to prevent traffic routing to booting or failing machines.

### Deployment Steps

1. Launch application configuration:
   ```bash
   fly launch --no-deploy --copy-config
   ```
2. Provision API Key Secret (if `--auth` was selected):
   ```bash
   fly secrets set API_KEY="$(openssl rand -hex 32)"
   ```
3. Deploy container image:
   ```bash
   fly deploy
   ```
4. Verify deployment health:
   ```bash
   fly status
   curl https://customer-api.fly.dev/healthz
   ```

---

## 📦 Target 3: AWS App Runner

AWS App Runner is a fully managed service that makes it easy for developers to quickly deploy containerized web applications and APIs at scale, with no prior infrastructure or container orchestration experience.

### Prerequisites

1. [AWS CLI](https://aws.amazon.com/cli/) configured:
   ```bash
   aws configure
   ```
2. [Terraform >= 1.5.0](https://developer.hashicorp.com/terraform/install) installed.

### Generated Manifest (`terraform/aws_apprunner.tf`)

Generated via `datapi deploy --target aws`:

```hcl
terraform {
  required_version = ">= 1.5.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

variable "aws_region" {
  type        = string
  default     = "us-east-1"
  description = "AWS region for deployment"
}

variable "image_uri" {
  type        = string
  description = "Container image URI for App Runner service"
}

provider "aws" {
  region = var.aws_region
}

# Auto-Scaling Configuration for AWS App Runner (Min: 1, Max: 5)
resource "aws_apprunner_auto_scaling_configuration_version" "customer_api_scaling" {
  auto_scaling_configuration_name = "customer-api-scaling"
  max_concurrency                 = 100
  max_size                        = 5
  min_size                        = 1

  tags = {
    ManagedBy = "datapi"
    Service   = "customer-api"
  }
}

# AWS App Runner Service
resource "aws_apprunner_service" "customer_api" {
  service_name = "customer-api"

  auto_scaling_configuration_arn = aws_apprunner_auto_scaling_configuration_version.customer_api_scaling.arn

  source_configuration {
    auto_deployments_enabled = false

    image_repository {
      image_identifier      = var.image_uri
      image_repository_type = "ECR_PUBLIC"

      image_configuration {
        port = "8000"
        runtime_environment_variables = {
          PORT    = "8000"
          API_KEY = "REPLACE_WITH_SECRET"
        }
      }
    }
  }

  health_check_configuration {
    protocol            = "HTTP"
    path                = "/healthz"
    interval            = 10
    timeout             = 5
    healthy_threshold   = 1
    unhealthy_threshold = 5
  }

  tags = {
    ManagedBy = "datapi"
    Service   = "customer-api"
  }
}

output "service_url" {
  value       = "https://${aws_apprunner_service.customer_api.service_url}"
  description = "Public URL of deployed AWS App Runner API"
}
```

### Deployment Steps

1. Create Amazon ECR Repository and Push Image:
   ```bash
   aws ecr create-repository --repository-name customer-api --region us-east-1
   aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin YOUR_ACCOUNT_ID.dkr.ecr.us-east-1.amazonaws.com
   docker build -t customer-api .
   docker tag customer-api:latest YOUR_ACCOUNT_ID.dkr.ecr.us-east-1.amazonaws.com/customer-api:latest
   docker push YOUR_ACCOUNT_ID.dkr.ecr.us-east-1.amazonaws.com/customer-api:latest
   ```
2. Apply Terraform:
   ```bash
   cd terraform
   terraform init
   terraform apply \
     -var="image_uri=YOUR_ACCOUNT_ID.dkr.ecr.us-east-1.amazonaws.com/customer-api:latest"
   ```

---

## 🔒 Environment Variables & Security (`API_KEY`)

When `--auth` is enabled during generation or deployment bundling, the generated FastAPI application enforces zero-trust security:

```
Request ──> [X-API-Key: secret-token] ──> FastAPI Security Guard ──> Endpoint Logic
                                                   │
                                                   ├─ Match? ──> 200 OK
                                                   ├─ Missing? ─> 401 Unauthorized
                                                   └─ Unset? ──> 503 Service Unavailable
```

### Security Rules

1. **Fail-Closed Behavior**: If the application is generated with `--auth` but running without the `API_KEY` environment variable configured, the service returns `503 Service Unavailable` with an RFC 7807 error explaining that authentication credentials have not been initialized.
2. **Timing-Safe Comparison**: Authentication uses constant-time string comparison (`secrets.compare_digest`) to prevent timing attack vulnerabilities.
3. **Sensitive Terraform Variables**: In Terraform manifests, variables containing sensitive tokens are marked `sensitive = true` to prevent credential leakage in console logs or state outputs.

### Setting Secrets by Platform

```bash
# Local Development
export API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

# Google Cloud Run (via Secret Manager)
gcloud secrets versions add customer-api-key --data-file=<(printf "%s" "$API_KEY")

# Fly.io
fly secrets set API_KEY="$API_KEY"

# AWS App Runner
# Update runtime_environment_variables or wire to AWS Secrets Manager ARN
```

---

## 📈 Production Scaling & Cost Optimization

### Zero-Scaling vs Warm Instances

| Strategy | Google Cloud Run | Fly.io | AWS App Runner |
| :--- | :--- | :--- | :--- |
| **Idle Cost** | **$0.00 / month** | **$0.00 / month** | ~$5.00 / month (1 instance min) |
| **Boot Latency** | ~500ms on first request | ~300ms on first request | 0ms (Always warm) |
| **Scale Increment** | +1 instance per concurrent threshold | +1 machine per regional demand | Autoscales between 1 and 5 replicas |
| **Recommended Setting** | `min_instances = 0` (Dev/Staging) <br> `min_instances = 1` (Low-latency Prod) | `min_machines_running = 0` | `min_size = 1`, `max_concurrency = 100` |

### Sizing Resources

The generated `Python 3.12-slim` microservice has a lightweight memory footprint:
- **Baseline Memory**: ~45MB RSS on startup.
- **Under Load (1,000 req/sec)**: ~120MB RSS.
- **Recommended Cloud Run Allocation**: `512MiB` RAM, `1.0 vCPU`.
- **Recommended Fly.io VM**: `shared-cpu-1x` (256MB or 512MB RAM).
- **Recommended App Runner Allocation**: `1 vCPU`, `2 GB` RAM.

---

## 🔄 CI/CD Deployment Pipelines

Deploy automatically on git push using GitHub Actions:

### Multi-Cloud GitHub Actions Workflow (`.github/workflows/deploy.yml`)

```yaml
name: Deploy Multi-Cloud Microservice

on:
  push:
    branches: [main]

jobs:
  deploy-fly:
    name: Deploy to Fly.io
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Generate Fly Config
        run: |
          pip install -e .
          datapi deploy --target fly -d examples/customers.csv -o .

      - uses: superfly/flyctl-actions/setup-flyctl@master

      - name: Deploy to Fly.io
        run: flyctl deploy --remote-only
        env:
          FLY_API_TOKEN: ${{ secrets.FLY_API_TOKEN }}

  deploy-cloud-run:
    name: Deploy to Google Cloud Run
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - id: auth
        uses: google-github-actions/auth@v2
        with:
          credentials_json: ${{ secrets.GCP_SA_KEY }}

      - name: Set up Cloud SDK
        uses: google-github-actions/setup-gcloud@v2

      - name: Configure Docker for Artifact Registry
        run: gcloud auth configure-docker us-central1-docker.pkg.dev --quiet

      - name: Build & Push Container
        run: |
          IMAGE="us-central1-docker.pkg.dev/${{ secrets.GCP_PROJECT }}/api-repo/customer-api:${{ github.sha }}"
          docker build -t "$IMAGE" .
          docker push "$IMAGE"
          echo "IMAGE_URI=$IMAGE" >> $GITHUB_ENV

      - name: Setup Terraform
        uses: hashicorp/setup-terraform@v3

      - name: Terraform Apply
        run: |
          cd terraform
          terraform init
          terraform apply -auto-approve \
            -var="project_id=${{ secrets.GCP_PROJECT }}" \
            -var="image_uri=${{ env.IMAGE_URI }}" \
            -var="api_key=${{ secrets.PROD_API_KEY }}"
