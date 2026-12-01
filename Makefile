.PHONY: up down test logs crash-test kind-up kind-rollout kind-down

CLUSTER_NAME ?= pulse

up:
	docker compose up -d --build

down:
	docker compose down

test:
	docker compose run --rm --no-deps pulse python -m unittest discover -s tests -v

logs:
	docker compose logs -f --tail=100

crash-test:
	@curl -fsS http://localhost:8080/status
	@docker compose exec pulse pkill -9 python || true
	@sleep 3
	@docker compose ps
	@curl -fsS http://localhost:8080/status

kind-up:
	docker build --build-arg SERVICE_VERSION=1.0.0 -t pulse:1.0.0 .
	kind create cluster --name $(CLUSTER_NAME) --config kind-config.yaml
	kind load docker-image pulse:1.0.0 --name $(CLUSTER_NAME)
	kubectl apply -f k8s/
	kubectl rollout status deployment/pulse --timeout=60s

kind-rollout:
	docker build --build-arg SERVICE_VERSION=2.0.0 -t pulse:2.0.0 .
	kind load docker-image pulse:2.0.0 --name $(CLUSTER_NAME)
	kubectl set image deployment/pulse pulse=pulse:2.0.0
	kubectl rollout status deployment/pulse --timeout=60s

kind-down:
	kind delete cluster --name $(CLUSTER_NAME)
