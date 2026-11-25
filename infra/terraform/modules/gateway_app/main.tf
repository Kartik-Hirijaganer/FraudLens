# Gateway app module (plan §4.3, §15.1, §15.7) — the SINGLE external entry point in v1.
# The gateway edge and the in-process service modules ship as one Container App with
# `ingress: external` and `allow_insecure_connections = false` (HTTPS only). It owns the
# shared Container Apps environment (linked to Log Analytics) that the internal `service_app`
# split reuses unchanged later (ADR-004). Probes are tuned for a heavy-ML cold start: a
# startup probe with a budget > the ≤75s cold-start target so the platform never kills a
# still-loading container, with liveness/readiness engaging only after startup succeeds.
# Revision mode is Multiple so a new revision is created at 0% traffic and promoted only
# after smoke passes (the deploy workflow shifts traffic; §15.7 promote-or-abort).

variable "name_prefix" {
  type        = string
  description = "Prefix for resource names."
}

variable "location" {
  type        = string
  description = "Azure region."
}

variable "resource_group_name" {
  type        = string
  description = "Resource group for the app."
}

variable "infrastructure_subnet_id" {
  type        = string
  description = "Custom Container Apps infrastructure subnet, or null for the platform-managed network."
  default     = null
  nullable    = true
}

variable "log_analytics_workspace_id" {
  type        = string
  description = "Log Analytics workspace id the environment ships app logs to."
}

variable "identity_id" {
  type        = string
  description = "User-assigned managed identity id (registry pull + Blob + Infisical OIDC)."
}

variable "identity_client_id" {
  type        = string
  description = "User-assigned managed identity client id for runtime managed-identity token calls."
}

variable "subscription_id" {
  type        = string
  description = "Azure subscription id for Container Apps Jobs ARM calls."
}

variable "azure_resource_group_name" {
  type        = string
  description = "Resource group containing the gateway and Container Apps Jobs."
}

variable "storage_account_name" {
  type        = string
  description = "Storage account name for Azure Blob runtime calls."
}

variable "storage_container_name" {
  type        = string
  description = "Blob container for model/artifact keys."
}

variable "sar_pdf_container_name" {
  type        = string
  description = "Blob container for SAR PDF keys."
}

variable "retrain_job_name" {
  type        = string
  description = "Container Apps Job name for retraining."
}

variable "batch_score_job_name" {
  type        = string
  description = "Container Apps Job name for batch scoring."
}

variable "registry_server" {
  type        = string
  description = "Image registry login server. Empty => public GHCR (anonymous pull, no registry block)."
  default     = ""
}

variable "container_image" {
  type        = string
  description = "Fully-qualified backend image reference (registry/repo:tag)."
}

variable "cpu" {
  type        = number
  description = "vCPU per replica."
  default     = 0.5
}

variable "memory" {
  type        = string
  description = "Memory per replica (xgboost/shap/chromadb resident)."
  default     = "1Gi"
}

variable "min_replicas" {
  type        = number
  description = "Minimum replicas (0 => scale-to-zero, ~$0 idle)."
  default     = 0
}

variable "max_replicas" {
  type        = number
  description = "Maximum replicas."
  default     = 3
}

variable "cold_start_budget_seconds" {
  type        = number
  description = "Worst-case cold start (model + ChromaDB load). The startup probe budget must exceed it."
  default     = 75
}

variable "startup_probe_period_seconds" {
  type        = number
  description = "Seconds between startup-probe attempts."
  default     = 10
}

variable "cors_allow_origins" {
  type        = list(string)
  description = "Allowed CORS origins (the Vercel frontend), injected as FRAUDLENS_CORS_ALLOW_ORIGINS."
  default     = []
}

variable "app_insights_connection_string" {
  type        = string
  description = "Application Insights connection string injected for traces/APM."
  default     = ""
  sensitive   = true
}

variable "supabase_url" {
  type        = string
  description = "Supabase project URL (non-secret); the JWKS URL and JWT issuer are derived from it."

  validation {
    condition     = startswith(var.supabase_url, "https://")
    error_message = "supabase_url must be the https:// project URL; an empty value would strip auth from the app."
  }
}

variable "portfolio_demo_enabled" {
  type        = bool
  description = "Whether the app serves the portfolio demo route; tied to the variable that gates the story bootstrap."
  default     = false
}

variable "tags" {
  type        = map(string)
  description = "Tags applied to all resources."
  default     = {}
}

locals {
  # failure_count_threshold * period must clear the cold-start budget so the platform never
  # kills a still-loading ML container. ceil(budget/period) + 2 attempts of headroom.
  startup_failure_threshold = ceil(var.cold_start_budget_seconds / var.startup_probe_period_seconds) + 2
  supabase_url              = trimsuffix(var.supabase_url, "/")
  # Container Apps secret name -> the env var that references it (D8). Terraform declares the
  # REFERENCE; the deploy's `az containerapp secret set` writes the value from Infisical. A list,
  # not a map: env is compared in order, and a map would re-sort it into a spurious revision.
  runtime_secret_refs = [
    { secret = "database-url", env = "DATABASE_URL" },
    { secret = "supabase-service-role-key", env = "SUPABASE_SERVICE_ROLE_KEY" },
    { secret = "demo-auth-password", env = "FRAUDLENS_DEMO_AUTH_PASSWORD" },
    { secret = "openrouter-api-key", env = "OPENROUTER_API_KEY" },
  ]
  # Only ever reaches a from-scratch create: the lifecycle block ignores `secret`, which keeps
  # every later apply off the real values, and the next deploy overwrites this before promotion.
  runtime_secret_placeholder = "set-by-deploy"
}

resource "azurerm_container_app_environment" "this" {
  name                       = "${var.name_prefix}-env"
  location                   = var.location
  resource_group_name        = var.resource_group_name
  infrastructure_subnet_id   = var.infrastructure_subnet_id
  log_analytics_workspace_id = var.log_analytics_workspace_id
  tags                       = var.tags
}

resource "azurerm_container_app" "this" {
  name                         = "${var.name_prefix}-api"
  container_app_environment_id = azurerm_container_app_environment.this.id
  resource_group_name          = var.resource_group_name
  # Multiple => a new revision lands at 0% traffic; the deploy workflow promotes it to 100%
  # only after smoke passes (and aborts by leaving the prior revision live). §15.7.
  revision_mode = "Multiple"
  tags          = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [var.identity_id]
  }

  # Names only. Azure refuses an env var that references a secret the app does not hold, so a
  # from-scratch create needs these to exist; afterwards the lifecycle block (D7) hands the
  # values to the deploy and Terraform never sees a real one in config.
  dynamic "secret" {
    for_each = local.runtime_secret_refs
    content {
      name  = secret.value.secret
      value = local.runtime_secret_placeholder
    }
  }

  # Only emitted when pulling from a private registry (ACR via managed identity). Public GHCR
  # needs no credentials, so the block is omitted entirely when registry_server is empty.
  dynamic "registry" {
    for_each = var.registry_server == "" ? [] : [var.registry_server]
    content {
      server   = registry.value
      identity = var.identity_id
    }
  }

  ingress {
    external_enabled           = true
    allow_insecure_connections = false # HTTPS only (plan §15.3 / Phase 13)
    target_port                = 8000
    transport                  = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = var.min_replicas
    max_replicas = var.max_replicas

    container {
      name   = "fraudlens-backend"
      image  = var.container_image
      cpu    = var.cpu
      memory = var.memory

      env {
        name  = "FRAUDLENS_ENVIRONMENT"
        value = "prod"
      }
      env {
        name  = "FRAUDLENS_CORS_ALLOW_ORIGINS"
        value = jsonencode(var.cors_allow_origins)
      }
      env {
        name  = "FRAUDLENS_AZURE_MANAGED_IDENTITY_CLIENT_ID"
        value = var.identity_client_id
      }
      env {
        name  = "FRAUDLENS_AZURE_SUBSCRIPTION_ID"
        value = var.subscription_id
      }
      env {
        name  = "FRAUDLENS_AZURE_RESOURCE_GROUP_NAME"
        value = var.azure_resource_group_name
      }
      env {
        name  = "FRAUDLENS_AZURE_STORAGE_ACCOUNT_NAME"
        value = var.storage_account_name
      }
      env {
        name  = "FRAUDLENS_AZURE_STORAGE_CONTAINER_NAME"
        value = var.storage_container_name
      }
      env {
        name  = "FRAUDLENS_AZURE_STORAGE_SAR_PDF_CONTAINER_NAME"
        value = var.sar_pdf_container_name
      }
      env {
        name  = "FRAUDLENS_AZURE_CONTAINER_APPS_RETRAIN_JOB_NAME"
        value = var.retrain_job_name
      }
      env {
        name  = "FRAUDLENS_AZURE_CONTAINER_APPS_BATCH_SCORE_JOB_NAME"
        value = var.batch_score_job_name
      }
      dynamic "env" {
        for_each = var.app_insights_connection_string == "" ? [] : [var.app_insights_connection_string]
        content {
          name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
          value = env.value
        }
      }

      # The runtime env the deploy used to stamp with `--set-env-vars` lives HERE, so Terraform
      # and the deploy describe one template. Split, every apply saw these as drift and removed
      # them, minting a revision with no database or auth config that failed activation and, at
      # min_replicas = 1, billed a replica nobody could reach (2026-09-22, 2026-10-22).
      dynamic "env" {
        for_each = local.runtime_secret_refs
        content {
          name        = env.value.env
          secret_name = env.value.secret
        }
      }
      env {
        name  = "SUPABASE_URL"
        value = local.supabase_url
      }
      # Derived rather than stored a second time.
      env {
        name  = "FRAUDLENS_AUTH_JWKS_URL"
        value = "${local.supabase_url}/auth/v1/.well-known/jwks.json"
      }
      env {
        name  = "FRAUDLENS_AUTH_JWT_ISSUER"
        value = "${local.supabase_url}/auth/v1"
      }
      env {
        name  = "FRAUDLENS_PORTFOLIO_DEMO_ENABLED"
        value = tostring(var.portfolio_demo_enabled)
      }

      # Generous startup budget so a slow model/ChromaDB load is never killed mid-boot.
      startup_probe {
        transport               = "HTTP"
        port                    = 8000
        path                    = "/healthz"
        interval_seconds        = var.startup_probe_period_seconds
        failure_count_threshold = local.startup_failure_threshold
        timeout                 = 5
      }

      # Engages only after startup succeeds; /readyz gates traffic on DB+ChromaDB+model+Infisical.
      liveness_probe {
        transport        = "HTTP"
        port             = 8000
        path             = "/healthz"
        interval_seconds = 30
      }

      # 30s x 3 consecutive failures: /readyz caches its two remote probes for 5 minutes, so a
      # tighter cadence would only re-serve the same cached result (D9).
      # Let dependency-backed readiness finish: the platform's 1s default can reject healthy
      # responses. The measured baseline and follow-up checks live in the Azure deploy runbook.
      readiness_probe {
        transport               = "HTTP"
        port                    = 8000
        path                    = "/readyz"
        interval_seconds        = 30
        failure_count_threshold = 3
        timeout                 = 5
      }
    }
  }

  # D7 — the deploy workflow owns the image, the blue/green traffic split, and (via
  # `az containerapp secret set`) the Infisical-sourced secret values. Terraform owns the app,
  # its scaling envelope, its whole env list, and the secret *reference names* only; without
  # this the next apply would reset traffic to the latest revision and bypass the smoke gate.
  # `env` is deliberately NOT ignored: ignoring it would freeze every Terraform-owned value at
  # create time. Instead nothing outside Terraform writes env at all.
  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      ingress[0].traffic_weight,
      secret,
    ]
  }
}

output "environment_id" {
  description = "Container Apps environment id (shared with the internal service split)."
  value       = azurerm_container_app_environment.this.id
}

output "app_name" {
  description = "Name of the gateway container app."
  value       = azurerm_container_app.this.name
}

output "app_fqdn" {
  description = "Stable public FQDN of the gateway app ingress (survives revision promotion)."
  value       = azurerm_container_app.this.ingress[0].fqdn
}

output "startup_probe_budget_seconds" {
  description = "Effective startup-probe budget (threshold * period); must exceed the cold start."
  value       = local.startup_failure_threshold * var.startup_probe_period_seconds
}
