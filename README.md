# DataSpoon 🥄

**Spoon-fed menu insights for restaurants.** DataSpoon takes in a restaurant's orders, works out what sells, when it sells, and what gets ordered together, and (on the roadmap) uses AI to turn those numbers into plain-English menu advice: what to promote, bundle or drop.

It's built as a set of small services on Kubernetes, designed to stay fast during a dinner rush by moving slow work onto a queue and scaling background workers independently.

> **Status:** core platform and autoscaling working (steps 1–5). A simulated dinner rush pushed **51,587 orders in 3 minutes (~20,000/min) with 0 errors**, autoscaling the API from 2 to 6 pods, with stats still exact. See the [load test](#load-test-the-dinner-rush) and the [roadmap](#roadmap).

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
    orders[orders-api<br/>2 pods]
    redis[(Redis<br/>queue)]
    worker[stats-worker]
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

**Setup:** 20 simulated customers ordering nonstop for 3 minutes, on a single-node kind cluster on a laptop.

| Result | |
|---|---|
| Orders processed | **51,587 in 3 minutes**, sustained ~20,000/min (~340/s) |
| Errors | **0** |
| `orders-api` (HPA, CPU) | scaled **2 → 6 pods**, its configured maximum |
| `stats-worker` (KEDA, queue depth) | scaled **1 → 2 workers** when the queue passed 50 notes, then drained it to 0 |
| Pod restarts | **0** |
| Stats accuracy after the rush | items ordered today **61,705** = items counted in stats **61,705** |
| Scale-down | back to the minimums after the ~5-minute stabilization window |

**What it showed:**
- **The bottleneck was the API, not the workers.** `orders-api` hit its CPU ceiling, while batched recounts (up to 500 notes each) let a second worker clear the queue. Each order opens a fresh Postgres connection, so the next improvement is **connection pooling**, then revisiting the API's CPU limits and maximum replicas.
- **Parallel workers stayed correct.** Advisory locks and idempotent recounts kept the stats exactly equal to the orders, even with two workers recounting the same day under load.

**Run it:**

```bash
docker build -t dataspoon-simulator:v1 ./simulator
kind load docker-image dataspoon-simulator:v1 --name dataspoon
kubectl apply -f loadtest/rush-job.yaml
kubectl logs -n dataspoon job/dinner-rush -f
kubectl get hpa -n dataspoon -w
```

Delete the Job (`kubectl delete job dinner-rush -n dataspoon`) before running it again.

---

## Tech stack

| Area | Tools |
|---|---|
| Services | Python 3.12, FastAPI, Uvicorn |
| Data | PostgreSQL 17, Redis 7 |
| Platform | Kubernetes (kind), Docker |
| Scaling | Horizontal Pod Autoscaler, metrics-server, KEDA |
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

# 3. Create the database password as a Kubernetes Secret (never stored in the repo)
kubectl create secret generic postgres-secret -n dataspoon \
  --from-literal=password="$(openssl rand -hex 16)"

# 4. Build the images and load them into the cluster
#    (tags must match the image: lines in k8s/*.yaml)
docker build -t dataspoon-menu:v1 ./menu
docker build -t dataspoon-orders:v3 ./orders
docker build -t dataspoon-stats:v4 ./stats
kind load docker-image dataspoon-menu:v1 dataspoon-orders:v3 dataspoon-stats:v4 --name dataspoon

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

**Clean up:** `kind delete cluster --name dataspoon`

---

## Project layout

```
dataspoon/
├── menu/              # menu-api: serves the menu
├── orders/            # orders-api: validates, saves and queues orders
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
- [ ] **Next:** connection pooling for the API, and a live dashboard (visualizer) for the rush
- [ ] **Step 6:** Terraform + LocalStack: S3 bucket for nightly reports
- [ ] **Step 7:** Nightly AI analyst: Kubernetes CronJob + local LLM (Ollama), reports to S3
- [ ] **Step 8:** CI/CD with GitHub Actions: build, test, image and secret scanning, deploy
- [ ] **Later:** a single Ingress or Gateway entry point, customer-review data, hardening (non-root containers, pinned dependencies, network policies)

---

## Security

- No credentials are stored in the repository. The database password is generated at deploy time into a Kubernetes Secret.
- Only the APIs are reachable from outside the cluster, and only on localhost. Postgres, Redis and the worker stay internal.
- Planned hardening is listed in the roadmap.
