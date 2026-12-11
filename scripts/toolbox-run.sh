#!/usr/bin/env bash
# toolbox-run.sh – thin wrapper that runs the kaipr toolbox container.
# See docs/operations.md ("Toolbox container") for what it adds over the
# raw `docker run`/`podman run` invocation.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

usage() {
  cat >&2 <<EOF
Usage: scripts/toolbox-run.sh <bootstrap|teardown> [extra kaipr-bootstrap args]

Env:
  TOOLBOX_IMAGE   image reference (default: ghcr.io/polarsquad/kaipr-toolbox:latest;
                  build locally with: docker build -f bootstrap-rs/Dockerfile \
                    -t kaipr-toolbox:dev . && TOOLBOX_IMAGE=kaipr-toolbox:dev)
  KAIPR_PROFILE   local-host (the only environment this reference ships;
                  default: the mise environment in use)
EOF
  exit 2
}

[ $# -ge 1 ] || usage
LIFECYCLE="$1"
shift

# ── .env passthrough, parsed like mise's env_file ─────────────────────────────
# Loaded before engine/socket resolution below; .env wins over the process
# environment, as it does under mise. Never log these values.
ltrim() { printf '%s' "${1#"${1%%[![:space:]]*}"}"; }
rtrim() { printf '%s' "${1%"${1##*[![:space:]]}"}"; }
if [ -f .env ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    line="$(rtrim "$(ltrim "$line")")"
    case "$line" in
      ''|'#'*) continue ;;
      export[[:space:]]*) line="$(ltrim "${line#export}")" ;;
    esac
    case "$line" in
      *=*) ;;
      *) continue ;;
    esac
    key="$(rtrim "${line%%=*}")"
    value="$(ltrim "${line#*=}")"
    case "$value" in
      \"*) value="${value#\"}"; value="${value%%\"*}" ;;
      \'*) value="${value#\'}"; value="${value%%\'*}" ;;
      *)   value="$(rtrim "${value%%[[:space:]]#*}")" ;;
    esac
    # Only accept valid, non-empty identifiers not starting with a digit;
    # skip garbage lines instead of exporting them.
    case "$key" in
      ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;;
    esac
    export "$key=$value"
  done < .env
fi

# Resolve checkout metadata on the host: linked worktree .git pointers refer
# outside /workspace and cannot be followed inside the toolbox. Refresh after
# .env loading so stale OCI metadata cannot describe a different checkout.
# Failure is nonfatal for lifecycle operations that do not publish OCI artifacts.
unset KAIPR_OCI_GIT_SHA KAIPR_OCI_GIT_REF KAIPR_OCI_SOURCE_URL
if KAIPR_OCI_GIT_SHA=$(git rev-parse HEAD 2>/dev/null); then
  KAIPR_OCI_GIT_REF="$(git branch --show-current 2>/dev/null)" || KAIPR_OCI_GIT_REF=""
  KAIPR_OCI_GIT_REF="${KAIPR_OCI_GIT_REF:-detached}"
  KAIPR_OCI_SOURCE_URL="$(git config --get remote.origin.url 2>/dev/null)" || KAIPR_OCI_SOURCE_URL=""
  KAIPR_OCI_SOURCE_URL="${KAIPR_OCI_SOURCE_URL:-file://${REPO_ROOT}}"
  export KAIPR_OCI_GIT_SHA KAIPR_OCI_GIT_REF KAIPR_OCI_SOURCE_URL
else
  unset KAIPR_OCI_GIT_SHA
fi

TOOLBOX_IMAGE="${TOOLBOX_IMAGE:-ghcr.io/polarsquad/kaipr-toolbox:latest}"

# ── Engine detection (bootstrap.sh parity) ────────────────────────────────────
if [ -z "${CONTAINER_ENGINE:-}" ]; then
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    if docker --version 2>/dev/null | grep -qi podman; then
      CONTAINER_ENGINE=podman
    else
      CONTAINER_ENGINE=docker
    fi
  elif command -v podman >/dev/null 2>&1 && podman info >/dev/null 2>&1; then
    CONTAINER_ENGINE=podman
  else
    echo "ERROR: No running container engine found (tried docker and podman)" >&2
    exit 1
  fi
fi
export CONTAINER_ENGINE

# ── Socket resolution: mount source (host side) vs ENGINE_SOCK (daemon side) ──
case "$CONTAINER_ENGINE" in
  docker)
    SOCK_SOURCE="$(docker context inspect --format '{{(index .Endpoints "docker").Host}}' \
      2>/dev/null | sed 's|^unix://||')"
    [ -S "$SOCK_SOURCE" ] || SOCK_SOURCE=/var/run/docker.sock
    ENGINE_SOCK_IN=/var/run/docker.sock
    ;;
  podman)
    # On macOS that rootful socket only exists for a rootful connection; a
    # rootless one fails late with an opaque "statfs ...: permission denied"
    # when the run mounts it. Fail early with the fix instead. The check
    # precedes socket resolution so it fires before the Darwin
    # machine-socket fallback as well.
    if [ "$(uname -s)" = Darwin ] &&
       [ "$(podman info --format '{{.Host.Security.Rootless}}' 2>/dev/null)" = true ]; then
      cat >&2 <<'EOF'
ERROR: The Podman connection is rootless; kaipr on macOS needs a rootful one.
  The toolbox mounts the rootful socket (/run/podman/podman.sock) inside the
  Podman VM, which a rootless connection cannot access.
  Fix (restarts the VM; rootful has separate image/container storage):
    podman machine stop
    podman machine set --rootful
    podman machine start
  Or, without changing the machine, use its root connection for this run:
    CONTAINER_CONNECTION=podman-machine-default-root scripts/toolbox-run.sh ...
  (list connections with: podman system connection list)
EOF
      exit 1
    fi
    SOCK_SOURCE="$(podman info --format '{{.Host.RemoteSocket.Path}}' \
      2>/dev/null | sed 's|^unix://||')"
    [ -S "$SOCK_SOURCE" ] || SOCK_SOURCE=/run/podman/podman.sock
    # kind's extraMounts hostPath resolves inside the podman VM/rootful
    # namespace, where the socket lives at the standard path. (On Linux
    # rootless the daemon-side path IS the reported one; keep it then.)
    case "$(uname -s):$SOCK_SOURCE" in
      Darwin:*)
        ENGINE_SOCK_IN=/run/podman/podman.sock
        if [ ! -S "$SOCK_SOURCE" ]; then
          MACHINE_SOCK="$(podman machine inspect --format '{{.ConnectionInfo.PodmanSocket.Path}}' 2>/dev/null || true)"
          if [ -n "${MACHINE_SOCK:-}" ] && [ -S "$MACHINE_SOCK" ]; then
            SOCK_SOURCE="$MACHINE_SOCK"
          else
            echo "ERROR: Engine socket lives inside the podman machine VM, not on the host." >&2
            echo "Remediation: enable podman.socket in the VM, symlink the rootless in-VM socket" >&2
            echo "to the expected path, or use Docker Desktop/OrbStack which expose a real" >&2
            echo "/var/run/docker.sock on the host." >&2
            exit 1
          fi
        fi
        ;;
      *)       ENGINE_SOCK_IN="$SOCK_SOURCE" ;;
    esac
    ;;
  *)
    echo "ERROR: Unsupported CONTAINER_ENGINE '${CONTAINER_ENGINE}' (expected docker or podman)" >&2
    exit 1
    ;;
esac

# Repo-local persistent kubeconfig state (gitignored): the toolbox's internal
# kind kubeconfig and the exported host kubeconfig both live under .kube/.
mkdir -p .kube
KUBECONFIG_IN=/workspace/.kube/kind.yaml

# Splits TOOLBOX_ENV_SPEC into mutable/immutable -e flags; see
# docs/operations.md ("Toolbox container").
build_env_args() {
  MUTABLE_ENV_ARGS=()
  IMMUTABLE_ENV_ARGS=()
  local spec key value
  for spec in "$@"; do
    case "$spec" in
      *=*)
        key="${spec%%=*}"
        value="${spec#*=}"
        if [ -n "${!key:-}" ] && [ "${!key}" != "$value" ]; then
          echo "WARNING: $key is set to '${!key}' but toolbox-run.sh always overrides it with '$value'; see docs/operations.md (\"Toolbox container\")." >&2
        fi
        IMMUTABLE_ENV_ARGS+=(-e "$spec")
        ;;
      *)
        MUTABLE_ENV_ARGS+=(-e "$spec")
        ;;
    esac
  done
}

TOOLBOX_ENV_SPEC=(
  CONTAINER_ENGINE
  "ENGINE_SOCK=$ENGINE_SOCK_IN"
  KAIPR_PROFILE
  REGISTRY_PORT
  OCI_REPOSITORY
  OCI_TAG
  KAIPR_OCI_GIT_SHA
  KAIPR_OCI_GIT_REF
  KAIPR_OCI_SOURCE_URL
  "KUBECONFIG=$KUBECONFIG_IN"
)
build_env_args "${TOOLBOX_ENV_SPEC[@]}"

# Interactive TTY when run from a terminal (teardown prompts, ctrl-c).
TTY_ARGS=()
if [ -t 0 ] && [ -t 1 ]; then
  TTY_ARGS=(-it)
fi

# SELinux-enforcing Podman hosts (every `podman machine` VM, Fedora and RHEL)
# deny a labelled container access to the mounted engine socket, even as
# root; the CLI then finds no engine. Disable labelling for the toolbox only.
# A no-op where SELinux is off.
SECURITY_ARGS=()
if [ "$CONTAINER_ENGINE" = podman ]; then
  SECURITY_ARGS=(--security-opt label=disable)
fi

# The lifecycle command: bootstrap takes extra CLI args (e.g. --recreate),
# teardown uses the subcommand.
case "$LIFECYCLE" in
  bootstrap) CLI_ARGS=("$@") ;;
  teardown)  CLI_ARGS=(teardown "$@") ;;
  *)         usage ;;
esac

exec "$CONTAINER_ENGINE" run --rm ${TTY_ARGS[@]+"${TTY_ARGS[@]}"} \
  ${SECURITY_ARGS[@]+"${SECURITY_ARGS[@]}"} \
  -v "$REPO_ROOT:/workspace" \
  -v "$REPO_ROOT/.kube:/root/.kube" \
  -v "$SOCK_SOURCE:/var/run/docker.sock" \
  -w /workspace \
  "${IMMUTABLE_ENV_ARGS[@]}" \
  "${MUTABLE_ENV_ARGS[@]}" \
  "$TOOLBOX_IMAGE" \
  ${CLI_ARGS[@]+"${CLI_ARGS[@]}"}
