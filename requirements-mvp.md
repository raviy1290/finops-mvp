# FinOps Platform — MVP Requirements (AWS-only, Locally Testable)

A condensed, build-ready scope derived from [requirements.md](../finops-platform/requirements.md). The MVP proves the
full 5-stage pipeline end-to-end on a single cloud (**AWS**), with **everything runnable and testable
on a laptop** via Docker Compose + LocalStack (no real AWS account, no real warehouse required).

---

## 1. MVP Goal

Take an AWS Cost & Usage Report (CUR) + utilization metrics, enrich each line item with business
context, land it in a queryable warehouse, and serve cost reports, one allocation type, one
recommendation type, and one forecast — for a single tenant, single region — with the architecture
seams intact so the full platform can grow from it.

**Definition of done:** `docker compose up` brings up the whole stack against LocalStack; a seeded
synthetic CUR flows through all five stages; `GET /reports/cost` returns a discount-applied total in
under 2s on the sample dataset.

---

## 2. MVP Scope

### In scope
- **One cloud: AWS.** CUR (Parquet) ingestion + CloudWatch-style utilization metrics + EC2/EBS resource describes.
- All **5 pipeline stages** (Connectivity → Ingestion → Enrichment → Storage → Query/Allocation), thinned to one happy path each.
- **Enrichment**: all three rule-engine passes (vendor categorization, customer pricing/EDP, business mappings) — but with a small starter rule set.
- **Query**: cost transparency (UC-T1, T2, T3, T4, T6) over REST.
- **Allocation**: single-pass proportional allocation (UC-A1, A3) — chaining deferred.
- **Recommendation**: rightsizing only (UC-R1) + idle-resource detection (UC-R4).
- **Forecasting/Budget**: linear end-of-period forecast (UC-F1) + one budget with threshold alert to a webhook (UC-F2, UC-F3).
- **Multi-tenancy key** `(organization_id, environment_id)` threaded through every API and enforced at the warehouse role/schema level (even with one seeded tenant).
- **Audit log** for every rule change (allocations, pricing, business mappings).
- **Local-first**: full stack on Docker Compose + LocalStack; DuckDB as the local warehouse behind the query gateway.

### Out of scope for MVP (deferred to full build)
- Azure / GCP / OCI.
- Multi-region / data residency (single region, single stack).
- Chained allocations (UC-A5), MSP per-end-customer split (UC-A6), Sankey (UC-A4).
- RI/SP planning (UC-R2), commitment coverage (UC-R3), storage transitions (UC-R5), anomaly detection (UC-R6).
- Long-range trajectory (UC-F4).
- Compiled-mode rule engine (interpreted mode only for MVP).
- OpenSearch typeahead (substring search over Postgres is acceptable for MVP).
- Real KMS (LocalStack KMS or a local envelope-encryption shim is sufficient).
- Customer auth/authz, customer-facing UI, Kubernetes (Compose only).

---

## 3. MVP Use Cases by Persona

Top needs per persona that the MVP actually serves — written as user stories, traced to use-case IDs in
[requirements.md](../finops-platform/requirements.md). Personas whose primary needs map to deferred
features are listed at the end.

**CFO / VP of Finance**
- As a CFO, I want to see my total spend for a period — with our negotiated discounts applied — so I can report a board-ready number (UC-T1).
- As a CFO, I want to forecast where this period will land and set budgets that alert me before we overshoot (UC-F1, F2, F3).
- As a CFO, I want each business unit's cost with shared infrastructure fairly allocated, so I can hold owners accountable (UC-A3).

**FinOps Practitioner**
- As a FinOps practitioner, I want to break cost down by team, environment, or cost-type and drill into the resources behind a number (UC-T2, T3).
- As a FinOps practitioner, I want to find spend that nobody owns yet so I can chase tag hygiene (UC-T6).
- As a FinOps practitioner, I want a ranked list of rightsizing and idle-resource savings so I can act on the biggest wins first (UC-R1, R4).

**Engineering Manager / Tech Lead**
- As an engineering manager, I want to see my team's cost split by service and environment (UC-T2).
- As an engineering manager, I want to compare this period to the last one so I can see what changed (UC-T4).
- As an engineering manager, I want to be alerted before my team blows its budget (UC-F3).

**SRE / Platform Engineer**
- As an SRE, I want to define how shared platform cost is split across the teams that consume it (UC-A1).
- As an SRE, I want a report that shows that shared cost redistributed fairly across those teams (UC-A3).

**Compliance / Security Officer**
- As a compliance officer, I want a queryable, versioned audit trail of every pricing, allocation, and business-mapping change (§5 Audit).
- As a compliance officer, I want to filter cost reports by environment for isolation reporting (UC-T2).

**Deferred personas** (primary needs map to out-of-scope features, covered in the full build): Cloud
Architect / Eng Director (multi-year trends, cross-vendor), Procurement (commitment & vendor-concentration
analysis), MSP Operations (per-end-customer split), Product Manager (unit economics).

---

## 4. Local Development & Test Constraint (hard requirement)

The MVP **MUST** be fully developable and testable on a single machine with no cloud account.

| Real-world dependency | Local substitute |
|---|---|
| AWS S3 (archive + decorated parquet) | **LocalStack S3** |
| AWS SQS (job/transform queue) | **LocalStack SQS** |
| AWS KMS (secret envelope encryption) | **LocalStack KMS** |
| AWS STS / IAM role assume (connectivity verify) | **LocalStack IAM/STS** |
| Analytical warehouse (Snowflake/BigQuery) | **DuckDB** behind the query-gateway gRPC contract |
| OLTP (job state, hierarchy, budgets, audit, recommendations) | **Postgres** container |
| Orchestration | **Docker Compose** (Kubernetes deferred) |
| Cloud CUR file | **Synthetic CUR generator** (seed fixture) |

Requirements:
- **R-LOCAL-1**: `docker compose up` starts every service + LocalStack + Postgres + DuckDB-backed gateway with one command.
- **R-LOCAL-2**: A `make seed` (or equivalent) loads a synthetic AWS CUR, utilization, and describe data into LocalStack S3 and triggers an ingestion run.
- **R-LOCAL-3**: All AWS SDK calls target the LocalStack endpoint via a single configurable endpoint URL / env var — no code branches between "local" and "cloud".
- **R-LOCAL-4**: An end-to-end integration test (`make e2e`) runs the full pipeline against the Compose stack and asserts a known cost total, allocation result, recommendation, and forecast.
- **R-LOCAL-5**: Each service has unit tests runnable without the full stack (mocks for its neighbors).
- **R-LOCAL-6**: The warehouse adapter is interface-driven so DuckDB (local) and Snowflake/BigQuery (prod) are swappable without touching callers.

---

## 5. MVP Pipeline (thinned)

### Stage 1 — Connectivity (AWS)
- Store an AWS IAM role ARN + external ID as the access secret, envelope-encrypted (LocalStack KMS).
- Generate an onboarding CloudFormation template granting CUR + CloudWatch + describe read access.
- Verify connectivity by assuming the role via LocalStack STS; publish a `connectivity.verified` event.
- Persist payer → linked-account hierarchy in Postgres.

### Stage 2 — Ingestion (AWS)
- Controller enqueues `(org, env, period, data_type)` jobs to SQS.
- Worker: fetch CUR Parquet from (LocalStack) customer S3 → copy to platform archive S3 (immutable) → parse to canonical **SpendRecord** stream → publish.
- Utilization + describe pollers read synthetic metric/describe fixtures.
- Job state + heartbeats + bounded retries + DLQ in Postgres/SQS.

### Stage 3 — Enrichment
- Reusable interpreted rule engine (equality / inequality / substring / AND-OR-parens / first-match-wins / default).
- Pass 1: vendor categorization → `usage_family` (Compute/Storage/Network/Other).
- Pass 2: customer pricing/EDP → adjusted cost + description; validate rule references supported dimensions.
- Pass 3: business mappings → up to N category columns (start with Team, Environment, CostType) + tag normalization + untagged fallback.
- Output: decorated Parquet to platform S3.

### Stage 4 — Storage
- Query gateway (gRPC) keyed by `(product/org, environment_id)` → resolves DuckDB schema/role.
- Loader: decorated Parquet → `cost_and_usage_all` + `cost_and_usage_all_daily_pa` + `util_all`.
- `live` / `shared` schema split; per-tenant access enforced at the gateway/role level.
- Metadata registry + job registry (Postgres tables acceptable for MVP).

### Stage 5 — Query, Allocation & Analytics
- **Reporting REST**: `/reports/cost` with group_by, filter, time range, period compare, untagged bucket, drill-down; pagination.
- **Allocation engine**: detect allocated dims, strip/reapply filters, single-pass proportional allocation via the `Aggregated→Direct→Shared→Joined→Final→TotalCost` SQL pipeline; passthrough when no allocated dims. Rule CRUD + telemetry CSV upload.
- **Recommendation (batch)**: rightsizing (util vs spec vs price) + idle detection (cost present, util absent/zero); persist with status (new/ack/dismissed/actioned).
- **Forecast/Budget (batch)**: linear EoP forecast; budget definition + threshold alert to a webhook channel.

---

## 6. Cross-cutting (MVP-level)

- **Tenancy**: every API carries `(organization_id, environment_id)`; warehouse access scoped per tenant. One seeded tenant is fine, but the boundary must exist by construction.
- **Audit**: every allocation/pricing/business-mapping change writes a versioned audit record queryable per org.
- **Observability**: structured logs + basic request tracing (trace id propagated across services) + per-service latency/error metrics. Full distributed-tracing backend optional locally (stdout/Jaeger container).
- **Schema stability**: SpendRecord + decorated-row schemas are additive-only and frozen as shared contracts before track work starts.
- **Failure isolation**: ingestion failure for the tenant moves to DLQ without crashing services; missing recommendation/forecast is simply absent.

---

## 7. MVP Acceptance Criteria

1. `docker compose up` + `make seed` produces first cost data with no real cloud account.
2. `GET /reports/cost` (single month, single org) returns a discount-applied total, **p95 < 2s** on the sample dataset.
3. A proportional allocation rule redistributes a shared team's cost and the allocated report total equals the pre-allocation total.
4. Editing a business mapping / allocation / pricing rule takes effect on the next `make seed`/ingest run and emits an audit record.
5. Rightsizing + idle recommendations appear after an ingest run, ranked by savings.
6. A linear forecast and one budget threshold alert (to a local webhook receiver) are produced.
7. `make e2e` passes: full pipeline asserted end-to-end against the local stack.
8. Swapping DuckDB for a real warehouse requires changing only the warehouse adapter, not callers.

---

## 8. Mapping to parallel tracks (unchanged seams)

Same three independent tracks as the full plan — Phase 0 contracts first, then:
- **Track A** — Connectivity + Ingestion + Enrichment (Stages 1–3).
- **Track B** — Storage + query gateway + DuckDB adapter + tenancy (Stage 4).
- **Track C** — Reporting + allocation + rightsizing/idle + forecast/budget (Stage 5 + analytics).

The Docker Compose stack + LocalStack + synthetic CUR generator are the shared Phase-0 fixtures that
let all three tracks run the whole pipeline locally without waiting on each other.
