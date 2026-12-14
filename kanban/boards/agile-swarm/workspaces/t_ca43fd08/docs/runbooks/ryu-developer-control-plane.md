# Ryu Developer Control Plane

Operator landing for core `ryu-dev-stack` services, Ryu POS, Ryu Design System,
Grafana, hosted LangSmith, and Dockge. This slice adds configuration only; it
does not deploy or restart containers.

## Landing links

| Surface | URL | Notes |
|---|---|---|
| Grafana board | `https://grafana.ryu-technologies.com/d/ryu-dev-control-plane` | Provisioned dashboard; Cloudflare Access |
| Krovia API | `http://127.0.0.1:8090` | Metrics `/metrics`, health `/health` |
| Ryu POS | `http://127.0.0.1:5173` | Vite development surface; availability probe only |
| Ryu Design System | `https://github.com/Ryu-Technologies/ryu-design-system` | Documentation repository; no runtime scrape |
| Hosted LangSmith | `https://smith.langchain.com/` | Visibility link; project selection occurs after login |
| Dockge | `https://dockge.ryu-technologies.com` | Admin-only Cloudflare Access |

## Observability contract

As of PR #539 (commit cd98e456, merged 2026-12-12), Prometheus no longer scrapes the former Platform API and Transformer endpoints on host.docker.internal:8100 and :8101. Staging transformer (job=staging-transformer, tunnel) and prod platform-api remain the live metrics paths. This change was made to retire the Platform API and Transformer services.

- Blackbox exporter probes their health endpoints, Ryu POS, and Dockge.
- Recording rules expose `ryu_dev:probe_success` and
  `ryu_dev:probe_duration_seconds`.
- Alerts fire after five minutes of probe or metrics failure.
- Promtail adds `product` and `environment="development"` labels to recognized
  sibling development Compose projects.
- Grafana provisions dashboard UID `ryu-dev-control-plane`.
- Hosted LangSmith remains separate from self-hosted Langfuse. Configure each
  participating app with `LANGSMITH_API_KEY=op://Infrastructure/LangSmith/api_key`
  and a project name through 1Password injection. Do not put keys in Grafana
  links, dashboards, Compose labels, or Prometheus.

## Dockge security gate

**The Docker socket is root-equivalent.** A process with access can mount the
host filesystem, start privileged containers, and obtain host root. Read-only
socket syntax does not make Docker API access safe.

Dockge is therefore:

1. opt-in through Compose profile `developer-control-plane`;
2. published only on `127.0.0.1:${DOCKGE_HOST_PORT:-5001}`;
3. reachable remotely only through `cloudflare-tunnel` on the internal network;
4. allowed only after a Cloudflare Access application restricts
   `dockge.ryu-technologies.com` to the admin identity/group.

Create and verify the Access application in Zero Trust before running the
ingress helper. The helper changes tunnel ingress only; it does not create an
Access policy:

```bash
op run --env-file=.env -- \
  python3 scripts/cloudflare-ensure-dockge-tunnel-ingress.py
```

Example validation without starting anything:

```bash
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml \
  --profile developer-control-plane config --quiet
promtool check config configs/prometheus/prometheus.yml
promtool check rules configs/prometheus/alerts/*.yml configs/prometheus/rules/*.yml
python3 -m json.tool configs/grafana/dashboards/ryu-dev-control-plane.json > /dev/null
```

To deploy later, follow normal change-control and 1Password workflow. This
runbook intentionally omits `up` commands so review and Access policy can happen
first.
