# DataSpoon 🥄

**Spoon-fed menu insights for restaurants.** DataSpoon takes in a restaurant's orders, works out what sells, when it sells, and what gets ordered together, and (on the roadmap) uses AI to turn those numbers into plain-English menu advice: what to promote, bundle or drop.

It's built as a set of small services on Kubernetes, designed to stay fast during a dinner rush by moving slow work onto a queue and scaling background workers independently.

> **Status:** core platform, autoscaling and monitoring working. Load tests with Prometheus and Grafana traced the bottleneck to Postgres connection overhead; adding connection pooling raised throughput **about 4x, from 50,117 to 202,573 orders in 3 minutes, with 0 errors**. See the [load test](#load-test-the-dinner-rush) and the [roadmap](#roadmap).

---

## Architecture

```mermaid
flowchart LR
  subgraph mac[Your machine]
    browser[Browser]
    sim[Order simulator]
  end
  subgraph k8s[kind cluster · namespace dataspoon]
    menu[menu-api<br/>2 pods · NodePort]
    orders[orders-api<br/>2–6 pods · pooled DB connections]
    redis[(Redis<br/>queue)]
    worker[stats-worker<br/>1–5 pods]
    pg[(Postgres<br/>StatefulSet + PVC)]
  end
  browser -->|localhost:8080| menu
  sim -->|port-forward :8081| orders
  orders -->|validate dish| menu
  orders -->|save order| pg
  orders -->|new-order note| redis
  redis -->|batches| worker
  worker -->|daily stats| pg
  worker -->|dish names| menu
  subgraph mon[namespace monitoring]
    prom[(Prometheus)]
    graf[Grafana]
  end
  prom -.->|scrapes pod and cluster metrics| k8s
  graf --> prom
```

**What happens when an order comes in:**

1. `orders-api` checks the dish against `menu-api`, saves the order in Postgres, and drops a small "new order" note on a Redis queue. Then it replies immediately.
2. `stats-worker` takes notes off the queue in batches and recounts the affected days: sales per dish, tickets per hour, and dishes ordered together.
3. *(Roadmap)* A nightly job sends those stats to an AI model, which writes menu recommendations.

| Component | Kubernetes object | Replicas | Exposed |
|---|---|---|---|
| `menu-api` | Deployment + NodePort Service | 2 | `localhost:8080` |
| `orders-api` | Deployment + ClusterIP Service | 2–6, autoscaled on CPU (HPA) | via port-forward |
| `stats-worker` | Deployment (no Service) | 1–5, autoscaled on queue depth (KEDA) | no |
| Redis | Deployment + ClusterIP Service | 1 | no |
| Postgres | StatefulSet + 1Gi PersistentVolumeClaim | 1 | no |

---

## Design decisions

**A queue between taking orders and counting them.**
Saving an order takes milliseconds, but recounting stats doesn't need to happen while the customer waits. The orders API drops a note on Redis and moves on, so it stays fast during a rush. Notes queue up safely, and the backlog (`LLEN orders:new`) is a clear signal for scaling workers. Polling the database would have worked at this size, but it lags, wastes queries when it's quiet, and is harder to share across workers.

**Postgres is the source of truth. Redis is disposable.**
Redis has no persistent storage on purpose. If it restarts and loses notes, the stats worker rebuilds every day's totals from the orders in Postgres when it starts. Nothing is lost.

**Idempotent recounts instead of running totals.**
The worker recounts a whole day from scratch rather than adding to a counter. Processing the same note twice gives the same answer, so retries and restarts can never double-count.

**Advisory locks so workers can scale safely.**
With several workers, two could recount the same day at once and collide (a race condition). Each recount first takes a Postgres advisory lock keyed by the date (`pg_advisory_xact_lock(20261208)`), so recounts of the same day happen one after another while different days still run in parallel.

**Two autoscaling signals: CPU for the API, queue depth for the workers.**
The orders API does CPU work per request, so a Horizontal Pod Autoscaler keeps 2–6 pods at about 60% of their requested CPU. The stats worker spends most of its time waiting on Postgres, so its CPU stays low even when thousands of notes are waiting. KEDA scales it on the Redis queue length instead (about 50 waiting notes per worker, 1–5 workers). Every pod declares CPU and memory requests and limits, which the HPA needs and which stop one runaway pod from starving the others. The Deployments leave `replicas` unset, so applying a manifest never fights the autoscalers.

**Connection pooling between the API and Postgres.**
Each `orders-api` pod keeps a small pool of open database connections (`psycopg_pool`, 2–10 per pod) and reuses them, instead of opening a new connection for every order. Opening a Postgres connection means starting a new server process and authenticating, which dominated the database's work under load. The pool size is capped so that 6 pods × 10 connections, plus the workers, stays well under Postgres's default limit of 100.

**StatefulSet and persistent storage for the database.**
API pods are interchangeable and disposable. The database needs a stable identity (`postgres-0`) and a disk that survives restarts.

**Fake data with a known answer key.**
The order simulator plants specific patterns, so the analytics (and later the AI) can be checked against known right answers instead of guessed at.

**Code does the counting, AI does the explaining.**
Language models are bad at counting thousands of rows and good at explaining a short summary. Exact numbers come from SQL. The AI only interprets them.

---

## The simulator and its answer key

`simulator/simulate.py` acts as a restaurant's customers. It can **backfill** weeks of history in a couple of minutes or send orders **live**, following realistic opening hours, lunch and dinner peaks.

| Planted pattern | Confirmed in the stats |
|---|---|
| Chicken parm is the best seller, especially on weekends | ✅ |
| Tacos sell about twice as much on Tuesdays | ✅ |
| About 70% of taco tickets include a margarita | ✅ |
| Nobody orders the beet salad | ✅ |
| Friday 7–8pm is the busiest hour of the week | ✅ |

**A bug worth mentioning:** an early version of live mode sent orders around the clock, ignoring opening hours. Left running overnight, it buried the real patterns ("busiest hour: Monday 11pm"). The counting was correct but the input was unrealistic. Planting known patterns caught it, and live mode now follows the same hourly model as the backfill.

---

## Load test: the dinner rush

A rush mode in the simulator sends orders from many customers at once. It runs as a **Kubernetes Job inside the cluster** (`loadtest/rush-job.yaml`), calling the `orders-api` Service by name. A `kubectl port-forward` from a laptop pins all traffic to a single pod, so pods added by the autoscaler would sit idle. Going through the Service spreads the load across every pod, like real traffic.

**Setup:** 20 simulated customers ordering nonstop for 3 minutes, on a single-node kind cluster on a laptop. Prometheus and Grafana record CPU per pod throughout.

### Round 1: autoscaling

| Result | |
|---|---|
| Orders processed | **51,587 in 3 minutes**, sustained ~17,000–20,000/min |
| Errors | **0** |
| `orders-api` (HPA, CPU) | scaled **2 → 6 pods**, its configured maximum |
| `stats-worker` (KEDA, queue depth) | scaled **1 → 2 workers** when the queue passed 50 notes, then drained it to 0 |
| Pod restarts | **0** |
| Stats accuracy after the rush | items ordered today **61,705** = items counted in stats **61,705** |
| Scale-down | back to the minimums after the ~5-minute stabilization window |

Both autoscalers worked, and the stats stayed exact with two workers recounting the same day under load (advisory locks plus idempotent recounts).

### Round 2: finding and fixing the bottleneck

The HPA maxing out at 6 pods suggested the API was the limit. **Grafana showed otherwise:** each `orders-api` pod used only about 0.13–0.2 cores (over the HPA's 60% target only because each pod *requests* just 0.1 core), while **`postgres-0` used about 1.3 cores, more than everything else combined.** The likely cause was that every order opened a brand-new database connection, and Postgres starts a process and authenticates for each one.

The fix was **connection pooling** in `orders-api` (v4). To compare fairly, each run started from identical data (reset, then the same seeded backfill), so the only difference was the code:

| | v3: new connection per order | v4: pooled connections |
|---|---|---|
| Orders in 3 minutes | 50,117 (~16,700/min) | **202,573 (~67,500/min)** |
| Errors | 0 | 0 |
| Postgres CPU near the peak | ~1.2–1.3 cores | ~1.2 cores |
| Peak database connections | churning, opened and closed per order | **67**, capped by the pools |
| Stats workers (KEDA) | 1 → 2 | 1 → **5** (maximum) |
| Stats accuracy after the v4 rush | | items ordered today **244,032** = items counted in stats **244,032** |

**What it showed:**
- **About 4x the throughput at the same database CPU.** The rush is closed-loop: each customer sends the next order as soon as the last is answered. So making orders cheaper didn't lower Postgres's CPU line; it let 4x more orders through at the same level. Measured per order, Postgres now does about **75% less work**.
- **Still exact at 4x the load.** With five workers recounting the same day concurrently, the stats matched the orders to the item (244,032 = 244,032).
- **The bottleneck moved.** With connection overhead gone, KEDA scaled the stats workers to their maximum, and full-day recounts are now the main load on Postgres. The next step there is incremental stats instead of recounting the whole day.
- **Measure before fixing.** The first guess (API CPU) was wrong; per-pod metrics in Grafana pointed at the database.

**Run it:**

```bash
docker build -t dataspoon-simulator:v1 ./simulator
kind load docker-image dataspoon-simulator:v1 --name dataspoon
kubectl delete job dinner-rush -n dataspoon --ignore-not-found
kubectl apply -f loadtest/rush-job.yaml
kubectl logs -n dataspoon job/dinner-rush -f
kubectl get hpa -n dataspoon -w
```

A Job runs once, so the old one is deleted first. For fair before-and-after comparisons, reset the data and rerun the same seeded backfill before each rush, because every rush adds its orders to today and makes the next day-recount heavier.

---

## Tech stack

| Area | Tools |
|---|---|
| Services | Python 3.12, FastAPI, Uvicorn |
| Data | PostgreSQL 17 (psycopg 3 with connection pooling), Redis 7 |
| Platform | Kubernetes (kind), Docker |
| Scaling | Horizontal Pod Autoscaler, metrics-server, KEDA |
| Monitoring | Prometheus, Grafana (kube-prometheus-stack) |
| Tooling | kubectl, k9s, Helm |
| Planned | Terraform, LocalStack (S3), Ollama, GitHub Actions |

---

## Run it locally

**Prerequisites:** Docker, [kind](https://kind.sigs.k8s.io/), kubectl, [Helm](https://helm.sh/) and Python 3.9+. Everything runs on your machine, so there are no cloud costs.

```bash
# 1. Create the cluster (maps localhost:8080 into the cluster)
kind create cluster --name dataspoon --config kind-config.yaml
kubectl wait --for=condition=Ready node --all --timeout=120s
kubectl create namespace dataspoon

# 2. Install the autoscaling add-ons
#    metrics-server: CPU and memory readings for the HPA
#    (--kubelet-insecure-tls is only for kind's self-signed node certificates; never use it on a real cluster)
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
kubectl patch deployment metrics-server -n kube-system --type=json \
  -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
#    KEDA: queue-based autoscaling for the stats worker
helm repo add kedacore https://kedacore.github.io/charts
helm repo update
helm install keda kedacore/keda --namespace keda --create-namespace
#    Optional: Prometheus and Grafana, with a random admin password kept in a Secret
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm install monitoring prometheus-community/kube-prometheus-stack -n monitoring \
  --create-namespace --set grafana.adminPassword="$(openssl rand -hex 16)"

# 3. Create the database password as a Kubernetes Secret (never stored in the repo)
kubectl create secret generic postgres-secret -n dataspoon \
  --from-literal=password="$(openssl rand -hex 16)"

# 4. Build the images and load them into the cluster
#    (tags must match the image: lines in k8s/*.yaml)
docker build -t dataspoon-menu:v1 ./menu
docker build -t dataspoon-orders:v4 ./orders
docker build -t dataspoon-stats:v4 ./stats
kind load docker-image dataspoon-menu:v1 dataspoon-orders:v4 dataspoon-stats:v4 --name dataspoon

# 5. Deploy everything (KEDA must be running first, for k8s/autoscaling.yaml)
kubectl apply -f k8s/
kubectl get pods -n dataspoon -w        # wait until all pods are Running, then Control + C
kubectl get hpa -n dataspoon            # both autoscalers should show real TARGETS within a minute
```

**Try it:**

```bash
# The menu (always available through the NodePort)
curl localhost:8080/menu

# Reach the orders API (leave this running in its own terminal)
kubectl port-forward -n dataspoon svc/orders-api 8081:80

# Backfill two weeks of orders with planted patterns
python3 simulator/simulate.py --days 14 --seed 42

# See the results
kubectl exec -n dataspoon postgres-0 -- psql -U dataspoon -c \
  "SELECT dish_name, SUM(sold) AS sold FROM dish_daily_stats GROUP BY dish_name ORDER BY sold DESC;"
```

**Watch it in Grafana** (if installed):

```bash
kubectl get secret -n monitoring monitoring-grafana -o jsonpath='{.data.admin-password}' | base64 -d; echo
kubectl port-forward -n monitoring svc/monitoring-grafana 3000:80
```

Open `http://localhost:3000`, log in as `admin`, and open **Kubernetes / Compute Resources / Namespace (Pods)** for `dataspoon`.

**Clean up:** `kind delete cluster --name dataspoon`

---

## Project layout

```
dataspoon/
├── menu/              # menu-api: serves the menu
├── orders/            # orders-api: validates, saves and queues orders (pooled DB connections)
├── stats/             # stats-worker: turns queued notes into daily stats
├── simulator/         # fake customers with planted patterns (backfill, live and rush modes)
├── loadtest/          # the dinner-rush Kubernetes Job (kept out of k8s/ on purpose)
├── k8s/               # Kubernetes manifests for every component, plus autoscaling.yaml
└── kind-config.yaml   # local cluster with the localhost:8080 port mapping
```

---

## Roadmap

- [x] **Step 1:** `menu-api` on Kubernetes, with a NodePort entry point
- [x] **Step 2:** `orders-api` + Postgres (Secret, StatefulSet, persistent volume)
- [x] **Step 3:** Order simulator with planted patterns (backfill and live modes)
- [x] **Step 4:** Redis queue + stats worker (batched, idempotent recounts)
- [x] **Step 5:** Dinner rush
  - [x] Advisory locks so stats workers can run in parallel (verified with two workers sharing the queue)
  - [x] Resource requests and limits, metrics-server, HPA (CPU) for the API and KEDA (queue depth) for workers
  - [x] Load test: 51,587 orders in 3 minutes, 0 errors, API scaled 2 → 6 pods, stats exact
- [x] **Monitoring and tuning:** Prometheus + Grafana; found Postgres connection overhead as the bottleneck; connection pooling raised throughput ~4x (50,117 → 202,573 orders in 3 minutes, 0 errors)
- [ ] **Next:** a custom DataSpoon dashboard (queue length and order-rate metrics), and incremental stats instead of full-day recounts
- [ ] **Step 6:** Terraform + LocalStack: S3 bucket for nightly reports
- [ ] **Step 7:** Nightly AI analyst: Kubernetes CronJob + local LLM (Ollama), reports to S3
- [ ] **Step 8:** CI/CD with GitHub Actions: build, test, image and secret scanning, deploy
- [ ] **Later:** a single Ingress or Gateway entry point, customer-review data, hardening (non-root containers, pinned dependencies, network policies)

---

## Security

- No credentials are stored in the repository. The database password is generated at deploy time into a Kubernetes Secret.
- Only the APIs are reachable from outside the cluster, and only on localhost. Postgres, Redis and the worker stay internal.
- Grafana gets a random admin password at install time, stored only in a Kubernetes Secret, and is reached through a localhost-only port-forward.
- Planned hardening is listed in the roadmap.
