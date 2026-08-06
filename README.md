# apple-container-docker-wrapper-cli

A single-file `docker` CLI shim that rewrites `docker <subcommand> …` into the
equivalent [Apple `container`](https://github.com/apple/container) invocation —
so docker-only tooling (dev scripts, Makefiles, CI, test harnesses) runs on
macOS's native container runtime **without** Docker Desktop, OrbStack, or a
Docker daemon.

## Custom or ready-made? — both: ready base + the improvements that make it actually work

Short answer to the obvious question: this is **the existing
[`mostlyobvious/apple-container-docker-shim`](https://github.com/mostlyobvious/apple-container-docker-shim)
(MIT, fully attributed) as the base, extended** — not a from-scratch rewrite, and
not vanilla.

It is extended because **the vanilla base does not work for the real consumer it
needed to serve.** The base forwards `docker inspect -f '{{…}}'` straight to
`container inspect`, which has **no** `-f`/`--format` flag, so it dies with
`Unknown option '-f'`. Our local dev stand gates its postgres/redis
running-check on exactly that — `docker inspect -f '{{.State.Running}}'` — so the
ready shim failed on the very first thing it was pointed at.

So this wrapper keeps the ready base and adds the pieces that make it actually
work end-to-end:

- **`docker inspect -f|--format '{{…}}'`** — a Go-template subset rendered over a
  docker-shaped reshape of `container inspect` JSON (the gap that broke vanilla).
- **`docker wait`** — poll `inspect` until the container stops (base had none).
- explicit **`logs` / `exec` / `start` / `stop` / `kill` / `volume`** mapping.
- dropped-flag handling for docker-only `--restart` / `--health-*`.
- a louder unknown-subcommand passthrough (never a silent no-op).

Net: **ready base + the improvements that make it actually work = the best
available docker→Apple-container shim** for a real local dev stand. The MIT
license is kept as-is (it's the base's license and it requires attribution; see
[Attribution](#attribution) and [LICENSE](LICENSE)).

It is a thin bash `case` dispatcher you put on `PATH` as `docker`. Most
subcommands map 1:1 onto a `container` subcommand; a handful need real
translation because Apple `container` has no equivalent or a different shape
(`inspect -f` Go templates, `wait`, `run -p` auto-assign, `commit`, `info`).

> **It is not a 100% drop-in docker.** Apple `container` has no `compose`, a
> per-container-VM network model that differs from docker's, and no exit-code in
> `inspect`. See [Known gaps](#known-gaps) — they are documented honestly, not
> papered over. The shim is tuned to cover the **real** consumers it was built
> for (a postgres+redis local dev stand and a containerized e2e build), and it
> does that end-to-end.

## Why

Apple ships `container` on macOS 15+/Apple Silicon, but a lot of tooling speaks
only the `docker` CLI. The two are close but **not** wire-compatible: `container`
has no `commit`, its `inspect` JSON uses a different schema and takes no
`--format`, it rejects docker's auto-assign port syntax, has no `wait`, and has
no `info`. This shim closes those gaps so docker-based tools "just work".

## Install

```sh
git clone https://github.com/alex-mextner/apple-container-docker-wrapper-cli
cd apple-container-docker-wrapper-cli
./install.sh              # symlinks /usr/local/bin/docker -> bin/docker (sudo if needed)
                          # an existing OrbStack/Docker Desktop docker is backed up, never clobbered
docker --version          # -> "Docker version 29.0.0, build container-shim"
```

Or just put `bin/docker` anywhere on `PATH` **ahead of** any real docker, e.g.
`ln -s "$PWD/bin/docker" ~/.local/bin/docker`.

Uninstall (restores the backed-up docker):

```sh
./install.sh --uninstall
```

### Requirements

- `bash`, `jq`
- Apple `container` — `container system start` must be running
- `python3` **or** `ruby` (only for the `run --publish` auto-assign-port path)

## Command coverage matrix

| docker                                   | maps to                                | status | notes |
|------------------------------------------|----------------------------------------|--------|-------|
| `docker build [-f -t --build-arg …]`     | `container build …`                    | ✅ full | BuildKit; the e2e Dockerfile builds verbatim. Post-build storage GC: builder VM stopped, dangling images pruned (skipped for untagged builds — their fresh image is itself dangling), builder deleted if its rootfs exceeds 5 GB ([#1](https://github.com/alex-mextner/apple-container-docker-wrapper-cli/issues/1)) |
| `docker run [-d --name -e -v -p -i -t -m -c --init …]` | `container run …`         | ✅ full | see `-p` and dropped-flags notes below |
| `docker ps` / `ps -a`                    | `container ls` / `ls -a`               | ✅ full | |
| `docker images`                          | `container image ls`                   | ✅ full | |
| `docker image ls/rm/tag/pull/push`       | `container image …`                    | ✅ full | `image inspect` returns docker-shaped cache-miss |
| `docker pull` / `push`                   | `container image pull` / `push`        | ✅ full | bare Docker Hub refs auto-resolve (`postgres:16-alpine`) |
| `docker rmi` / `tag`                     | `container image rm` / `tag`           | ✅ full | |
| `docker logs [-f] [-n N]`                | `container logs [-f] [-n N]`           | ✅ full | |
| `docker exec [-i -t] <c> <cmd>`          | `container exec …`                     | ✅ full | |
| `docker inspect <c>`                     | `container inspect` + JSON reshape     | ✅ full | reshaped to docker schema (`.State`, `.Config`, `.NetworkSettings.Ports`) |
| `docker inspect -f '{{.State.Running}}'` | (template render over reshaped JSON)   | ✅ full | Go-template subset, see below |
| `docker start` / `stop` / `kill`         | `container start` / `stop` / `kill`    | ✅ full | |
| `docker restart`                         | `container stop` + `start`             | ✅ full | |
| `docker rm`                              | `container delete`                     | ✅ full | |
| `docker cp`                              | `container cp`                         | ✅ full | |
| `docker stats` / `top`                   | `container stats` / `top`              | ✅ full | |
| `docker wait <c>`                        | poll `inspect` until stopped           | ⚠️ partial | blocks correctly; **always prints exit code `0`** — `container` 1.0.0 has no exit code in `inspect` |
| `docker volume create/ls/rm/inspect`     | `container volume …`                   | ✅ full | named volumes work; see ext4 caveat below |
| `docker network …`                       | `container network …`                  | ✅ passthrough | |
| `docker commit <id> <ref>`               | `export` + `build` (FROM scratch)      | ✅ full | single-layer rebuild; reads arm64 base config (adopted from base shim) |
| `docker login` / `logout`                | `container registry login` / `logout`  | ✅ full | |
| `docker version` / `--version`           | synthesized string                     | ✅ | |
| `docker info`                            | exit 0 (rootless/daemon probe)         | ✅ | |
| `docker compose …`                       | —                                      | ❌ gap | Apple `container` has no compose; fails with a clear message |
| daemon/TLS global flags (`-H --tls* --context …`) | stripped                      | ✅ | no daemon to point at |
| unknown subcommand                       | passthrough to `container <cmd>` + warn | ⚠️ | never a silent no-op |

### `inspect -f` / `--format` (Go templates)

`container inspect` takes **no** `--format`. The shim reshapes each record into
docker's JSON schema and renders a **subset** of Go `text/template` field paths —
exactly the ones real callers use:

```
{{.State.Running}}   {{.State.Status}}   {{.State.ExitCode}}
{{.Id}}  {{.Name}}  {{.Config.Image}}  {{.NetworkSettings.IPAddress}}
{{.State.Health.Status}}
```

Multiple placeholders in one template work (`'r={{.State.Running}} s={{.State.Status}}'`).
Unsupported paths render empty. Full pipelines / `range` / `if` are **not**
implemented (no real consumer in scope needs them).

### `run --publish` (`-p`)

docker auto-assigns a free host port when it is empty or literal `0`
(`-p 127.0.0.1::5432` or `-p 127.0.0.1:0:5432`). Apple `container` rejects both,
so the shim allocates a concrete free loopback port and rewrites the spec to
`host-ip:port:cport/proto`. Fixed mappings (`-p 127.0.0.1:5433:5432`) pass
through unchanged.

`run` also **drops** docker-only orchestration flags `container` has no concept
of — `--restart`, `--health-cmd/-interval/-timeout/-retries/-start-period` — so a
`docker run` that asks for a restart policy or healthcheck still succeeds (those
are advisory in single-host dev). Set `DOCKER_SHIM_DEBUG=/tmp/x.log` to see every
dropped flag.

## Proven against: a real local dev stand

Built and verified against HyperIDE's `dev-stand.sh` — a one-command local SaaS
stand that boots **postgres + redis** with named volumes, then drives them with
`docker exec` (`pg_isready` / `redis-cli ping`) and gates restart logic on
`docker inspect -f '{{.State.Running}}'`. Through this shim, on Apple `container`:

- postgres `run -d` (with `-p`, `-v`, `-e`, `--restart`, `--health-*`) → up, then
  `docker exec … pg_isready` → ready, `inspect -f '{{.State.Running}}'` → `true`,
  a real `SELECT 1` over `docker exec psql` → returns. ✅
- redis `run -d` (with `-p`, `-v`) → up, `redis-cli ping` → PONG, SET/GET → ✅
- `docker stop` → `inspect -f Running` → `false` → `docker rm` → `volume rm` → ✅

**One caveat for postgres on a named volume — not a shim bug, a runtime
difference:** Apple `container` named volumes are ext4 filesystems whose root
contains a `lost+found` directory. The official `postgres` image's `initdb`
refuses a non-empty data dir. Fix it the way the image itself hints — point
`PGDATA` at a subdirectory of the mount:

```sh
docker run -d -e PGDATA=/var/lib/postgresql/data/pgdata \
  -v pgdata:/var/lib/postgresql/data  postgres:16-alpine
```

With that one extra `-e PGDATA=…`, postgres initializes and runs cleanly. redis
and most images don't care (they tolerate a non-empty mount).

## Known gaps

- **`docker compose` — unsupported.** Apple `container` has no compose engine.
  The shim fails with a clear, actionable message (exit 2) rather than pretending.
  Translate the compose services to `docker run` calls (which the shim handles),
  or use a compose-to-container tool. (The dev stand above uses plain `docker run`,
  so it is unaffected.)
- **`docker wait` exit code is always `0`.** `container` 1.0.0 exposes only
  `state: running|stopped` in `inspect`, no exit code. The shim's `wait` blocks
  correctly until the container stops (the common use), but cannot report the
  real exit status.
- **Port publishing model differs.** `container` publishes to the host loopback
  per-VM; there's no docker bridge network, no `--link`, no container-to-container
  DNS by service name beyond what `container network` provides. Fixed `-p`
  mappings to `127.0.0.1` work; exotic docker networking does not translate.
- **`inspect -f` is a template subset** (field paths only — no `range`/`if`/pipes).
- **`commit` reads the arm64 base-image variant** and squashes to a single layer.
- **No healthcheck / restart-policy enforcement** — those `run` flags are dropped.

## Debugging

```sh
DOCKER_SHIM_DEBUG=/tmp/docker-shim.log docker run …   # logs every translated call
```

## Attribution

The dispatcher skeleton and the `do_run` / `do_inspect` (JSON-reshape) /
`do_commit` helpers were adopted from
[mostlyobvious/apple-container-docker-shim](https://github.com/mostlyobvious/apple-container-docker-shim)
(MIT), which reverse-engineered the pg-ephemeral docker surface. This wrapper
extends that base with Go-template `inspect -f|--format` emulation, `docker wait`
(poll-until-stopped), explicit `logs`/`exec`/`stop`/`kill`/`start`/`volume`
mapping, dropped-flag handling for `--restart`/`--health-*`, and a louder
unknown-subcommand path — the surface a postgres+redis dev stand and a
containerized e2e build actually exercise.

## License

MIT — see [LICENSE](LICENSE). Includes MIT-licensed portions from
mostlyobvious/apple-container-docker-shim.
