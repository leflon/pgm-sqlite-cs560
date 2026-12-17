"""Start, inspect or stop a loopback-only PostgreSQL cluster for the index experiment."""
import argparse
import os
import secrets
import shlex
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status", "stop"))
    parser.add_argument("--bin-dir", type=Path, required=True, help="PostgreSQL bin directory")
    parser.add_argument("--state-dir", type=Path, default=ROOT / "build/pg17/bench")
    parser.add_argument("--port", type=int, default=56560)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1..65535")
    bin_dir, state = args.bin_dir.resolve(), args.state_dir.resolve()
    cluster, passfile = state / "data", state / "pgpass"
    env = dict(os.environ, PGHOST="127.0.0.1", PGUSER="postgres", PGDATABASE="postgres",
               PGPORT=str(args.port), PGPASSFILE=str(passfile), PGCONNECT_TIMEOUT="4",
               PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

    def run(program, *flags, check=True, quiet=False):
        exe = bin_dir / (program + (".exe" if os.name == "nt" else ""))
        if not exe.is_file():
            parser.error(f"missing executable: {exe}")
        return subprocess.run([str(exe), *map(str, flags)], env=env, check=check,
                              stdout=subprocess.DEVNULL if quiet else None,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode

    if args.action != "start":
        if not (cluster / "PG_VERSION").is_file():
            parser.error(f"no initialized cluster: {cluster}")
        if args.action == "stop":
            run("pg_ctl", "stop", "-w", "-D", cluster, "-m", "fast")
        else:
            run("pg_ctl", "status", "-D", cluster)
        return

    state.mkdir(parents=True, exist_ok=True)
    if not (cluster / "PG_VERSION").is_file():
        if passfile.exists() or cluster.exists():
            parser.error(f"partial state at {state}; specify a fresh --state-dir")
        password = secrets.token_urlsafe(32)
        with tempfile.NamedTemporaryFile(mode="w", dir=state, encoding="ascii", delete=False) as f:
            f.write(password + "\n")
            init_password = Path(f.name)
        try:
            run("initdb", "-D", cluster, "-U", "postgres", "--auth=scram-sha-256",
                "--pwfile", init_password, "--no-locale", "--encoding=UTF8")
        finally:
            init_password.unlink(missing_ok=True)
        with os.fdopen(os.open(passfile, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(f"127.0.0.1:{args.port}:*:postgres:{password}\n")
    if not passfile.is_file():
        parser.error(f"missing cluster credentials: {passfile}")
    if run("pg_ctl", "status", "-D", cluster, check=False, quiet=True) != 0:
        options = f"-h 127.0.0.1 -p {args.port}"
        if os.name != "nt":
            options += " -k " + shlex.quote(str(state))
        run("pg_ctl", "start", "-w", "-D", cluster, "-l", state / "server.log", "-o", options)
    # Verify the database being contacted is the cluster this helper owns.
    result = subprocess.check_output([str(bin_dir / ("psql.exe" if os.name == "nt" else "psql")),
                                      "-XAtw", "-c", "SHOW data_directory"], env=env, text=True).strip()
    if Path(result).resolve() != cluster:
        raise RuntimeError(f"port {args.port} points at a different cluster")
    print(f"PGHOST=127.0.0.1  PGPORT={args.port}  PGUSER=postgres  PGDATABASE=postgres")
    print(f"PGPASSFILE={passfile}")


if __name__ == "__main__":
    main()
