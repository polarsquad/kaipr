#!/usr/bin/env python3
"""toolbox-run.sh's exec must not be truncated by a comment inside its
backslash continuation: the image and CLI args must always reach the
container engine, and KUBECONFIG must be forwarded exactly once, fixed to
the repo-local path (never from the process environment, so an operator
value can't override it). An operator value for an immutable key must also
warn on stderr instead of silently doing nothing."""
import os, shutil, socket, subprocess, sys, tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "scripts/toolbox-run.sh"


def run_once(extra_env: dict, engine: str = "docker"):
    """Run the wrapper against a fake engine (docker or podman) in an
    isolated fake repo; returns (argv, stderr)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # toolbox-run.sh always cds to its own repo root ("$(dirname
        # "$0")/.."); copy it into an isolated fake repo so the run (and the
        # .kube/ dir it creates) never touches the real checkout.
        fake_repo = tmp / "repo"
        (fake_repo / "scripts").mkdir(parents=True)
        wrapper = fake_repo / "scripts/toolbox-run.sh"
        shutil.copy(WRAPPER, wrapper)
        os.chmod(wrapper, 0o755)
        bin_dir = tmp / "bin"; bin_dir.mkdir()
        argv_log = tmp / "docker_argv.log"
        # Fake engine: record every arg it's called with, one per line per
        # invocation, then succeed (printing nothing for `info` queries).
        (bin_dir / engine).write_text(
            "#!/usr/bin/env sh\n"
            f'for a in "$@"; do echo "$a" >> {argv_log}; done\n'
            f'echo -- >> {argv_log}\n'
            "exit 0\n"
        )
        os.chmod(bin_dir / engine, 0o755)
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            CONTAINER_ENGINE=engine,
            TOOLBOX_IMAGE="kaipr-toolbox:test",
        )
        env.update(extra_env)
        result = subprocess.run(
            ["bash", str(wrapper), "bootstrap", "local-host"],
            env=env, cwd=fake_repo, stdout=subprocess.DEVNULL, capture_output=False,
            stderr=subprocess.PIPE, text=True, check=False,
        )
        argv = argv_log.read_text().splitlines() if argv_log.exists() else []
        return argv, result.stderr


def test_image_and_cli_args_reach_docker() -> None:
    argv, _ = run_once({})
    if "kaipr-toolbox:test" not in argv:
        raise AssertionError(f"image argument dropped from the exec: {argv}")
    if "local-host" not in argv:
        raise AssertionError(f"CLI args dropped from the exec: {argv}")
    kubeconfig = [a for a in argv if a.startswith("KUBECONFIG")]
    if kubeconfig != ["KUBECONFIG=/workspace/.kube/kind.yaml"]:
        raise AssertionError(
            f"KUBECONFIG must be forwarded exactly once, fixed to the repo-local path: {argv}"
        )
    # The image must come after the last -e (so it's not swallowed as a flag
    # value) and the CLI args must come after the image.
    image_idx = argv.index("kaipr-toolbox:test")
    cli_idx = argv.index("local-host")
    if not (image_idx < cli_idx):
        raise AssertionError(f"argument order wrong: {argv}")


def test_operator_override_of_immutable_key_warns_and_is_ignored() -> None:
    argv, stderr = run_once({"KUBECONFIG": "/home/operator/.kube/config"})
    kubeconfig = [a for a in argv if a.startswith("KUBECONFIG")]
    if kubeconfig != ["KUBECONFIG=/workspace/.kube/kind.yaml"]:
        raise AssertionError(
            f"an operator-set KUBECONFIG must still be overridden by the fixed value: {argv}"
        )
    if "KUBECONFIG" not in stderr or "/home/operator/.kube/config" not in stderr:
        raise AssertionError(
            f"overriding an immutable key must warn on stderr instead of silently doing nothing: {stderr!r}"
        )


def test_darwin_machine_socket_mount() -> None:
    """Darwin + podman machine: when podman machine inspect reports a
    host-side AF_UNIX socket, it is used as the mount source."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        fake_repo = tmp / "repo"
        (fake_repo / "scripts").mkdir(parents=True)
        wrapper = fake_repo / "scripts/toolbox-run.sh"
        shutil.copy(WRAPPER, wrapper)
        os.chmod(wrapper, 0o755)
        bin_dir = tmp / "bin"; bin_dir.mkdir()
        run_log = tmp / "run_argv.log"
        machine_sock = tmp / "machine.sock"
        # Fake uname: always reports Darwin
        (bin_dir / "uname").write_text("#!/usr/bin/env sh\necho Darwin\n")
        os.chmod(bin_dir / "uname", 0o755)
        # Fake docker: info fails to force podman detection
        (bin_dir / "docker").write_text(
            "#!/usr/bin/env sh\n"
            'case "$1" in info) exit 1 ;; esac\nexit 0\n'
        )
        os.chmod(bin_dir / "docker", 0o755)
        # Fake podman: info returns a non-socket host path; machine inspect
        # returns the real socket path; any other invocation is `run`.
        (bin_dir / "podman").write_text(
            "#!/usr/bin/env sh\n"
            'case "$1" in\n'
            "  info) echo '/nonexistent/fake.sock'; exit 0 ;;\n"
            "  machine)\n"
            "    if [ \"$2\" = inspect ]; then\n"
            f'      echo "{machine_sock}"; exit 0\n'
            "    fi ;;\n"
            "esac\n"
            'for a in "$@"; do echo "$a"; done > ' + str(run_log) + "\n"
            "exit 0\n"
        )
        os.chmod(bin_dir / "podman", 0o755)
        # Bind a real AF_UNIX socket so [ -S ] passes for the machine path
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(machine_sock))
        try:
            env = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                TOOLBOX_IMAGE="kaipr-toolbox:test",
            )
            # Scrub CONTAINER_ENGINE to force detection
            env.pop("CONTAINER_ENGINE", None)
            result = subprocess.run(
                ["bash", str(wrapper), "bootstrap", "local-host"],
                env=env, cwd=fake_repo, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True, check=False,
            )
            argv = run_log.read_text().splitlines() if run_log.exists() else []
            if result.returncode != 0:
                raise AssertionError(
                    f"wrapper exited {result.returncode}: {result.stderr}"
                )
            # Assert -v pairing: the element after "-v" is
            # <machine_sock>:/var/run/docker.sock
            found_v_pair = False
            for i, a in enumerate(argv):
                if a == "-v" and i + 1 < len(argv):
                    if argv[i + 1] == f"{machine_sock}:/var/run/docker.sock":
                        found_v_pair = True
                        break
            if not found_v_pair:
                raise AssertionError(
                    f"-v {machine_sock}:/var/run/docker.sock not found in argv: {argv}"
                )
            # Assert ENGINE_SOCK is the Darwin hardcode
            found_engine_sock = False
            for a in argv:
                if a.startswith("ENGINE_SOCK=") and "/run/podman/podman.sock" in a:
                    found_engine_sock = True
                    break
            if not found_engine_sock:
                raise AssertionError(
                    f"ENGINE_SOCK=/run/podman/podman.sock not found in argv: {argv}"
                )
        finally:
            srv.close()
            machine_sock.unlink(missing_ok=True)


def test_darwin_no_host_socket_fails_actionable() -> None:
    """Darwin + podman machine: when no host socket is resolvable, exit
    nonzero with actionable stderr before any `run` invocation."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        fake_repo = tmp / "repo"
        (fake_repo / "scripts").mkdir(parents=True)
        wrapper = fake_repo / "scripts/toolbox-run.sh"
        shutil.copy(WRAPPER, wrapper)
        os.chmod(wrapper, 0o755)
        bin_dir = tmp / "bin"; bin_dir.mkdir()
        run_log = tmp / "run_argv.log"
        # Fake uname: always reports Darwin
        (bin_dir / "uname").write_text("#!/usr/bin/env sh\necho Darwin\n")
        os.chmod(bin_dir / "uname", 0o755)
        # Fake docker: info fails to force podman detection
        (bin_dir / "docker").write_text(
            "#!/usr/bin/env sh\n"
            'case "$1" in info) exit 1 ;; esac\nexit 0\n'
        )
        os.chmod(bin_dir / "docker", 0o755)
        # Fake podman: info returns non-socket; machine inspect returns
        # nonexistent path (or fails); run would be recorded if reached.
        (bin_dir / "podman").write_text(
            "#!/usr/bin/env sh\n"
            'case "$1" in\n'
            "  info) echo '/nonexistent/fake.sock'; exit 0 ;;\n"
            "  machine)\n"
            "    if [ \"$2\" = inspect ]; then\n"
            f'      echo "{tmp}/no_such.sock"; exit 0\n'
            "    fi ;;\n"
            "esac\n"
            'for a in "$@"; do echo "$a"; done > ' + str(run_log) + "\n"
            "exit 0\n"
        )
        os.chmod(bin_dir / "podman", 0o755)
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            TOOLBOX_IMAGE="kaipr-toolbox:test",
        )
        env.pop("CONTAINER_ENGINE", None)
        result = subprocess.run(
            ["bash", str(wrapper), "bootstrap", "local-host"],
            env=env, cwd=fake_repo, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, check=False,
        )
        # Must exit nonzero
        if result.returncode == 0:
            raise AssertionError(
                "expected nonzero exit when no host socket resolvable"
            )
        # Must not have recorded a run invocation
        if run_log.exists():
            raise AssertionError(
                f"run must not be reached: {run_log.read_text()}"
            )
        # stderr must identify the in-VM situation and mention remediations
        lower = result.stderr.lower()
        if "podman machine vm" not in lower and "in-vm" not in lower:
            raise AssertionError(
                f"stderr must identify the in-VM socket: {result.stderr!r}"
            )
        has_remediation = (
            "docker desktop" in lower
            or "orbstack" in lower
            or "podman.socket" in lower
        )
        if not has_remediation:
            raise AssertionError(
                f"stderr must mention remediations: {result.stderr!r}"
            )


def run_args(argv: list) -> list:
    """The args of the final `run` invocation (the exec)."""
    calls, cur = [], []
    for a in argv:
        if a == "--":
            calls.append(cur); cur = []
        else:
            cur.append(a)
    runs = [c for c in calls if c and c[0] == "run"]
    if not runs:
        raise AssertionError(f"no run invocation: {argv}")
    return runs[-1]


def has_label_disable(args: list) -> bool:
    return any(
        a == "--security-opt" and i + 1 < len(args) and args[i + 1] == "label=disable"
        for i, a in enumerate(args)
    )


def test_podman_disables_selinux_labels_before_the_image() -> None:
    # SELinux-enforcing Podman hosts (podman machine, Fedora) deny the
    # toolbox the mounted engine socket unless labelling is disabled.
    # Ported from polarsquad/krops#850.
    args = run_args(run_once({}, engine="podman")[0])
    if not has_label_disable(args):
        raise AssertionError(f"podman run must pass --security-opt label=disable: {args}")
    if args.index("--security-opt") > args.index("kaipr-toolbox:test"):
        raise AssertionError(f"--security-opt must precede the image: {args}")


def test_docker_run_has_no_selinux_override() -> None:
    args = run_args(run_once({})[0])
    if has_label_disable(args):
        raise AssertionError(f"docker run must not change SELinux labelling: {args}")


def main() -> int:
    tests = [
        test_image_and_cli_args_reach_docker,
        test_operator_override_of_immutable_key_warns_and_is_ignored,
        test_darwin_machine_socket_mount,
        test_darwin_no_host_socket_fails_actionable,
        test_podman_disables_selinux_labels_before_the_image,
        test_docker_run_has_no_selinux_override,
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"ok - {test.__name__}")
        except AssertionError as exc:
            print(f"FAILED: {test.__name__}: {exc}", file=sys.stderr)
            failed += 1
    if failed:
        return 1
    print("toolbox-run.sh exec OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
