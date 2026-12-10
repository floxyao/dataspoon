# DataSpoon 🥄

**Spoon-fed menu insights for restaurants.** DataSpoon takes in a restaurant's orders, works out what sells, when it sells, and what gets ordered together, and (on the roadmap) uses AI to turn those numbers into plain-English menu advice: what to promote, bundle or drop.

It's built as a set of small services on Kubernetes, designed to stay fast during a dinner rush by moving slow work onto a queue and scaling background workers independently.

> **Status:** core platform working (steps 1–4). Stats workers can now run in parallel safely; autoscaling under load is in progress. See the [roadmap](#roadmap).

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
| `orders-api` | Deployment + ClusterIP Service | 2 | via port-forward |
| `stats-worker` | Deployment (no Service) | 1, safe to scale out (autoscaling in progress) | no |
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

## Tech stack

| Area | Tools |
|---|---|
| Services | Python 3.12, FastAPI, Uvicorn |
| Data | PostgreSQL 17, Redis 7 |
| Platform | Kubernetes (kind), Docker |
| Tooling | kubectl, k9s |
| Planned | Horizontal Pod Autoscaler, Terraform, LocalStack (S3), Ollama, GitHub Actions |

---

## Run it locally

**Prerequisites:** Docker, [kind](https://kind.sigs.k8s.io/), kubectl and Python 3.9+. Everything runs on your machine, so there are no cloud costs.

```bash
# 1. Create the cluster (maps localhost:8080 into the cluster)
kind create cluster --name dataspoon --config kind-config.yaml
kubectl wait --for=condition=Ready node --all --timeout=120s
kubectl create namespace dataspoon

# 2. Create the database password as a Kubernetes Secret (never stored in the repo)
kubectl create secret generic postgres-secret -n dataspoon \
  --from-literal=password="$(openssl rand -hex 16)"

# 3. Build the images and load them into the cluster
#    (tags must match the image: lines in k8s/*.yaml)
docker build -t dataspoon-menu:v1 ./menu
docker build -t dataspoon-orders:v3 ./orders
docker build -t dataspoon-stats:v4 ./stats
kind load docker-image dataspoon-menu:v1 dataspoon-orders:v3 dataspoon-stats:v4 --name dataspoon

# 4. Deploy everything
kubectl apply -f k8s/
kubectl get pods -n dataspoon -w        # wait until all pods are Running, then Control + C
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
├── simulator/         # fake customers with planted patterns
├── k8s/               # Kubernetes manifests for every component
└── kind-config.yaml   # local cluster with the localhost:8080 port mapping
```

---

## Roadmap

- [x] **Step 1:** `menu-api` on Kubernetes, with a NodePort entry point
- [x] **Step 2:** `orders-api` + Postgres (Secret, StatefulSet, persistent volume)
- [x] **Step 3:** Order simulator with planted patterns (backfill and live modes)
- [x] **Step 4:** Redis queue + stats worker (batched, idempotent recounts)
- [ ] **Step 5:** Dinner rush
  - [x] Advisory locks so stats workers can run in parallel (verified with two workers sharing the queue)
  - [ ] Resource limits, metrics-server, HPA for the API and KEDA queue-based scaling for workers
  - [ ] Load test: simulated dinner rush, workers scaling up and back down
- [ ] **Step 6:** Terraform + LocalStack: S3 bucket for nightly reports
- [ ] **Step 7:** Nightly AI analyst: Kubernetes CronJob + local LLM (Ollama), reports to S3
- [ ] **Step 8:** CI/CD with GitHub Actions: build, test, image and secret scanning, deploy
- [ ] **Later:** a single Ingress or Gateway entry point, customer-review data, hardening (non-root containers, resource limits, network policies)

---

## Security

- No credentials are stored in the repository. The database password is generated at deploy time into a Kubernetes Secret.
- Only the APIs are reachable from outside the cluster, and only on localhost. Postgres, Redis and the worker stay internal.
- Planned hardening is listed in the roadmap.
