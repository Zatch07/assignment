# pulse

A minimal, zero-dependency Python 3.12 HTTP service engineered to be easy for a stranger to run, hard to break, and observable in production.

- **Two endpoints:** `GET /health` and `GET /status`
- **Zero runtime dependencies:** pure Python standard library (tiny Alpine image, no `pip` supply-chain surface)
- **Self-healing:** Docker/Kubernetes health probes + `restart: unless-stopped` + `init: true`
- **Graceful drain:** `SIGTERM` switches `/health` to `503` (`Connection: close`) and waits for in-flight requests to finish
- **Hardened container:** numeric non-root UID (`10001`), read-only root filesystem, `no-new-privileges`, `cap_drop: ALL`, CPU/memory limits, single-line JSON logs

## Quick Start (Core)

Start with one command (`make up` or `docker compose`):

```bash
docker compose up -d --build
```

Stop and clean up:

```bash
docker compose down
```

## Tell It's Healthy

1. Confirm the container reports `(healthy)` within ~5 seconds:

   ```bash
   docker compose ps
   ```

2. Query both endpoints:

   ```bash
   curl -i http://localhost:8080/health
   curl -i http://localhost:8080/status
   ```

   - `GET /health` returns `200 OK` (`{"status": "ok", ...}`) when ready, or `503` (`{"status": "draining", ...}`) while shutting down.
   - `GET /status` returns `service`, `version`, `boot_id`, `pid`, `started_at`, `uptime_seconds`, and `requests_served`.

## Run Tests

Run inside Docker (no local Python setup required) or directly on your host (Python 3.11+):

```bash
docker compose run --rm --no-deps pulse python -m unittest discover -s tests -v
# or locally:
python -m unittest discover -s tests -v
```

Every push/PR to `main` also runs unit tests and a live container health smoke test via [CI](.github/workflows/ci.yml).

## Verify Crash Recovery

Check `boot_id`, kill the Python process inside the container, and verify Docker restarts it with a fresh `boot_id`:

```bash
curl -s http://localhost:8080/status
docker compose exec pulse pkill -9 python
sleep 3
docker compose ps
curl -s http://localhost:8080/status
```

---

## Stretches Included

### 1. Run on `kind` (Local Kubernetes)

*(If port `8080` is currently used by Docker Compose, run `docker compose down` first.)*

```bash
docker build --build-arg SERVICE_VERSION=1.0.0 -t pulse:1.0.0 .
kind create cluster --name pulse --config kind-config.yaml
kind load docker-image pulse:1.0.0 --name pulse
kubectl apply -f k8s/
kubectl rollout status deployment/pulse --timeout=60s
```

Or simply `make kind-up`. Query through the Kubernetes `NodePort` Service (`kube-proxy` load-balancing across 2 replicas):

```bash
curl -s http://localhost:8080/status
```

### 2. Zero-Downtime Update Under Live Traffic

[k8s/deployment.yaml](k8s/deployment.yaml) configures `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 1`), `readinessProbe` on `/health`, and a `preStop` (`sleep 3`) hook so `kube-proxy` removes terminating pods from Service endpoints before `SIGTERM` drains in-flight requests.

**Terminal 1 — continuous traffic loop (counts total vs. failed requests):**

```bash
python -c "import time, urllib.request; ok=err=0
for _ in range(120):
    try:
        r = urllib.request.urlopen('http://127.0.0.1:8080/status', timeout=2)
        ok += (r.status == 200)
    except Exception as e:
        err += 1; print('ERR:', e)
    time.sleep(0.1)
print(f'ok={ok} err={err}')"
```

**Terminal 2 — trigger rolling update from `1.0.0` to `2.0.0`:**

```bash
docker build --build-arg SERVICE_VERSION=2.0.0 -t pulse:2.0.0 .
kind load docker-image pulse:2.0.0 --name pulse
kubectl set image deployment/pulse pulse=pulse:2.0.0
kubectl rollout status deployment/pulse --timeout=60s
```

Clean up the cluster with `kind delete cluster --name pulse` (or `make kind-down`).

### 3. Alerting & Short Runbook

**One thing I'd alert on:** **Unexpected restart rate (`RestartCount` / Pod restarts > 2 in 10 minutes, or `boot_id` churn)** paired with `/health` returning non-200 for > 30s.  
**Why:** Automatic restarts hide crashes from simple uptime pings when a process restarts in under a second—until OOM kills, dropped in-flight work, or crash-loop backoff degrade the service.

**Short Runbook:**

1. **Check status & restart count:**
   - Compose: `docker compose ps` and `docker inspect --format '{{.RestartCount}} {{.State.Health.Status}} OOMKilled={{.State.OOMKilled}}' $(docker compose ps -q pulse)`
   - Kubernetes: `kubectl get pods -l app=pulse` and `kubectl describe pod -l app=pulse`
2. **Inspect structured JSON logs around the exit:**
   - `docker compose logs --tail=100 pulse` (or `kubectl logs -l app=pulse --previous --tail=100`)
   - Look for `shutdown_signal` (expected stop) vs. `request_error`, `OOMKilled`, or a new `server_started` without a preceding `server_stopped` (unclean crash / `SIGKILL`).
3. **Mitigate:** If OOM-killed, inspect traffic spikes and raise memory limits or fix the leak; otherwise roll back (`kubectl rollout undo deployment/pulse` or redeploy the previous image tag).

---

## What I'd Change Next

1. **Split `/livez` and `/readyz`:** Today `/health` serves both probes. Separating liveness (is the process wedged?) from readiness (should traffic route here?) prevents a draining or temporarily overloaded instance from being killed mid-flight.
2. **Add a `PodDisruptionBudget` & Prometheus `/metrics`:** A `PDB` (`minAvailable: 1`) protects availability during voluntary node drains, and a `/metrics` endpoint exposes request latency histograms, error rates, and restart counters without scraping logs.
3. **Production WSGI/ASGI server behind TLS:** `ThreadingHTTPServer` keeps this submission dependency-free and transparent; for high-concurrency workloads or TLS/HTTP2 termination, I'd front it with Uvicorn/Gunicorn and an Ingress/reverse proxy.
