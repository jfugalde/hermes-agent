# Ryu Dev Stack — Onboarding (ADR-012)

**Status:** shipped (ADR-012 accepted 2026-07-27)  
**Supersedes:** `~/ryu-dev-stack-plan.md` (phantom `Ryu-Technologies/ryu-dev-stack` repo — never created)

There is **no** separate orchestrator repo. Orchestration lives in **`infrastructure`**:

| Artifact | Path |
|----------|------|
| Network bootstrap | `docker-compose.dev-unified.yml` |
| Start / stop / verify | `scripts/ryu-dev-stack-{start,stop,verify}.sh` |
| Collision‑safe compose | per‑repo `docker-compose.dev.yml` |

ADR: [`docs/architecture/ADR-012-unified-local-dev-stack.md`](../architecture/ADR-012-unified-local-dev-stack.md)

Developer observability and admin landing:
[`ryu-developer-control-plane.md`](./ryu-developer-control-plane.md).

---

## Two hosts, two modes

| Host | What to run |
|------|-------------|
| **Laptop / clean Docker** | `./scripts/ryu-dev-stack-start.sh` → projects `platform-api-dev` / `krovia-dev` / `toledo-dev` |


---

## Prerequisites (laptop)

1. Docker Desktop / daemon running  
2. 1Password CLI signed in (`op`) — secrets from `~/infrastructure/.env` via `op run`  
3. Sibling clones under `$RYU_DEV_ROOT` (default `$HOME`):

```text
$RYU_DEV_ROOT/
├── infrastructure/          # this repo (scripts + network)
├── platform-api/            # Ryu-Technologies/platform-api
├── wa-mvp-e2e-charlie/      # Ryu-Technologies/krovia-connect checkout (local dir name)
└── toledo-os-refactor/      # SoloGabbo/toledo-os (or current Toledo refactor clone)
```

> **Naming trap:** scripts expect the Krovia working copy at **`wa-mvp-e2e-charlie`**, not `krovia-connect`. Rename or symlink if you clone under another path, or set `RYU_DEV_ROOT` + match those leaf names.

4. Free host ports: `8100`, `8101`, `8090`, `15432`, `15433`, `4200` (and `3001` if Gotenberg)

---

## One-time setup

```bash
export RYU_DEV_ROOT="$HOME"   # optional

# Clone if missing (adjust remotes as needed)
git clone git@github.com:jfugalde/infrastructure.git "$RYU_DEV_ROOT/infrastructure"
git clone git@github.com:Ryu-Technologies/platform-api.git "$RYU_DEV_ROOT/platform-api"
git clone git@github.com:Ryu-Technologies/krovia-connect.git "$RYU_DEV_ROOT/wa-mvp-e2e-charlie"
git clone git@github.com:SoloGabbo/toledo-os.git "$RYU_DEV_ROOT/toledo-os-refactor"

# Toledo env (mesh defaults)
cp "$RYU_DEV_ROOT/toledo-os-refactor/.env.dev.example" \
   "$RYU_DEV_ROOT/toledo-os-refactor/.env.dev"
# fill Clerk / DB secrets as needed
```

Each service repo must have `docker-compose.dev.yml` on `main` (shipped):

| Repo | Ports (host) | Mesh aliases |
|------|--------------|--------------|
| platform-api | `8100`, `8101`, DB `15432`, Redis `16379` | `platform-api`, `transformer` |
| wa-mvp-e2e-charlie | `8090`, DB `15433` | `krovia-api` |
| toledo-os-refactor | `4200` | `toledo-refactor-api` |

---

## Daily commands

```bash
cd "$RYU_DEV_ROOT/infrastructure"

./scripts/ryu-dev-stack-start.sh          # full: PA → Krovia → Toledo
./scripts/ryu-dev-stack-verify.sh         # host + mesh checks
./scripts/ryu-dev-stack-stop.sh           # only *-dev projects — never hybrid UM790

# Profiles: full | platform-only | krovia-only | toledo-only | api-only
./scripts/ryu-dev-stack-start.sh platform-only
```

### Env knobs

| Variable | Default | Meaning |
|----------|---------|---------|
| `RYU_DEV_ROOT` | `$HOME` | Parent of the three service repos |
| `OP_ENV_FILE` | `$RYU_DEV_ROOT/infrastructure/.env` | 1Password env for `op run` |
| `RYU_DEV_HOST_IP` | auto (`127.0.0.1` then LAN) | Healthcheck probe host |
| `TOLEDO_REBUILD=1` | off | Rebuild Toledo image on start |
| `RYU_DEV_FORCE=1` | off | Skip conflict guard (UM790: don't) |

---

## URLs after start (laptop)

|| Surface | Host | Mesh DNS |
||---------|------|----------|
|| Krovia API | http://127.0.0.1:8090 | `http://krovia-api:3000` |


| Toledo | http://127.0.0.1:4200 | `http://toledo-refactor-api:4200` |

Krovia Admin UI is **not** in `.dev.yml` — use hybrid compose on UM790 (`:3002`) for admin.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `Refusing to start … conflicts` | Hybrid UM790 owns 8100/8090 | Use verify only; laptop: free ports or stop hybrid |
| `transformer` resolves to wrong IP | Multi-homed on `infra` + `shared` | Hybrid fix landed PA #191 — transformer on `platform-shared` only + alias |
| Krovia health fails on `localhost` | Hybrid binds `.25` + docker0, not loopback | Set `RYU_DEV_HOST_IP=192.168.0.25` or use verify auto-pick |
| `op run` / missing secrets | 1Password not signed in | `op signin`; ensure `infrastructure/.env` has `op://` refs |
| Start looks for missing dir | Wrong Krovia checkout name | Clone/symlink as `wa-mvp-e2e-charlie` under `RYU_DEV_ROOT` |
| Stop killed live Toledo | Used bare `compose down` on live project | Always use `ryu-dev-stack-stop.sh` (`-p toledo-dev` only) |

---

## What was cancelled (do not follow)

- Creating `Ryu-Technologies/ryu-dev-stack` + `make setup` / `make up`
- Top-level Compose `include:` of sibling repos in a public meta-repo
- Unchecked TODOs in `~/ryu-dev-stack-plan.md` (archived by this runbook)

## Still out of scope (separate work)

- ADR-010 Krovia **staging** lane (8290/3202)
- Laptop cold-start proof on a Docker with zero hybrid containers (optional dogfood)
- Baseline CI red on PA/Krovia (orthogonal to compose onboarding)