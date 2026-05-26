#!/usr/bin/env python3
"""
Remote Tools — Claude Code style file operations over SSH.

Supports multiple servers via servers.yaml configuration.

Usage:
    remote_tools.py [--server NAME] <command> [options]
    remote_tools.py list-servers

Commands:
    list-servers
    read, write, edit, glob, grep, bash, ls, upload, download,
    docker-read, docker-write, docker-edit, docker-bash, docker-grep,
    docker-cp, docker-run-script, docker (ps)
"""

import argparse
import os
import sys
import io
import stat
import fnmatch
import base64

import socket
import subprocess
import time

import paramiko
import yaml


# ── Config loading ───────────────────────────────────────────────────

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SERVERS_YAML = os.path.join(SCRIPT_DIR, "..", "servers.yaml")

_config = None


def load_config():
    """Load servers.yaml, return parsed dict."""
    global _config
    if _config is not None:
        return _config
    path = os.path.normpath(SERVERS_YAML)
    if not os.path.isfile(path):
        print(f"Error: servers.yaml not found at {path}", file=sys.stderr)
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        _config = yaml.safe_load(f)
    return _config


def get_server_config(server_name=None):
    """Get connection config for a server. Falls back to default_server."""
    config = load_config()
    if server_name is None:
        server_name = config.get("default_server")
    if server_name is None:
        print("Error: no --server specified and no default_server in servers.yaml", file=sys.stderr)
        sys.exit(1)
    servers = config.get("servers", {})
    if server_name not in servers:
        available = ", ".join(servers.keys())
        print(f"Error: server '{server_name}' not found. Available: {available}", file=sys.stderr)
        sys.exit(1)
    return servers[server_name]


# ── Connection state (set after parsing args) ───────────────────────

CONN_HOST = None
CONN_PORT = None
CONN_USER = None
CONN_PASSWORD = None
CONN_KEY_FILE = None
CONN_SERVER_CFG = None

_ssh_client = None


def init_connection(server_name=None):
    """Initialize connection parameters from server config + env overrides."""
    global CONN_HOST, CONN_PORT, CONN_USER, CONN_PASSWORD, CONN_KEY_FILE, CONN_SERVER_CFG
    cfg = get_server_config(server_name)
    CONN_SERVER_CFG = cfg
    CONN_HOST = os.environ.get("NAS_HOST", cfg.get("host", "127.0.0.1"))
    CONN_PORT = int(os.environ.get("NAS_PORT", cfg.get("port", 22)))
    CONN_USER = os.environ.get("NAS_USER", cfg.get("user", "root"))
    CONN_PASSWORD = os.environ.get("NAS_PASSWORD", cfg.get("password", ""))
    CONN_KEY_FILE = cfg.get("key_file", "")


def _ensure_frpc():
    """For frp_stcp servers, ensure the frpc visitor process is running.

    Checks if the local port is reachable. If not, starts frpc in the
    background using the binary and config from servers.yaml.
    """
    cfg = CONN_SERVER_CFG or {}
    if cfg.get("connection_type") != "frp_stcp":
        return
    frp_config = cfg.get("frp_config")
    frpc_bin = cfg.get("frpc_bin")
    if not frp_config or not frpc_bin:
        return

    # Quick check: is the port already listening?
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1)
    try:
        sock.connect((CONN_HOST, CONN_PORT))
        sock.close()
        return  # Port is open, frpc is already running
    except (ConnectionRefusedError, OSError):
        pass
    finally:
        sock.close()

    # Check if frpc process for this config is already running (but not yet listening)
    try:
        result = subprocess.run(
            ["pgrep", "-f", f"frpc.*{os.path.basename(frp_config)}"],
            capture_output=True, timeout=3,
        )
        if result.returncode == 0:
            # Process exists but port not ready yet, just wait
            print(f"frpc process found, waiting for port {CONN_PORT}...", file=sys.stderr)
            for _ in range(10):
                time.sleep(1)
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(1)
                try:
                    sock.connect((CONN_HOST, CONN_PORT))
                    sock.close()
                    return
                except (ConnectionRefusedError, OSError):
                    pass
                finally:
                    sock.close()
            return  # Give up waiting, let SSH connect handle the error
    except Exception:
        pass

    # Start frpc
    print(f"Starting frpc for {cfg.get('name', 'server')}...", file=sys.stderr)
    log_path = f"/tmp/frpc_{os.path.basename(frp_config).replace('.toml', '')}.log"
    subprocess.Popen(
        [frpc_bin, "-c", frp_config],
        stdout=open(log_path, "a"),
        stderr=subprocess.STDOUT,
        start_new_session=True,  # Detach from parent process
    )

    # Wait for port to become available
    for i in range(15):
        time.sleep(1)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        try:
            sock.connect((CONN_HOST, CONN_PORT))
            sock.close()
            print(f"frpc started successfully (log: {log_path})", file=sys.stderr)
            return
        except (ConnectionRefusedError, OSError):
            pass
        finally:
            sock.close()

    print(f"Warning: frpc started but port {CONN_PORT} not ready after 15s. "
          f"Check log: {log_path}", file=sys.stderr)


def _try_ssh_connect():
    """Attempt SSH connection with current CONN_* globals. Returns client or raises."""
    _ensure_frpc()
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    connect_kwargs = dict(
        hostname=CONN_HOST,
        port=CONN_PORT,
        username=CONN_USER,
        timeout=15,
    )
    if CONN_KEY_FILE:
        key_path = os.path.expanduser(CONN_KEY_FILE)
        connect_kwargs["key_filename"] = key_path
        connect_kwargs["look_for_keys"] = False
        connect_kwargs["allow_agent"] = False
    elif CONN_PASSWORD:
        connect_kwargs["password"] = CONN_PASSWORD
        connect_kwargs["look_for_keys"] = False
        connect_kwargs["allow_agent"] = False
    client.connect(**connect_kwargs)
    return client


def get_ssh():
    """Return a shared SSH client, creating it on first call.

    If connection fails and the server has a 'fallback' route configured,
    automatically retries with the fallback server(s). Supports chained
    fallbacks (e.g. A -> B -> C).
    """
    global _ssh_client
    if _ssh_client is not None:
        return _ssh_client

    # Try primary connection
    primary_name = (CONN_SERVER_CFG or {}).get("name", "server")
    try:
        _ssh_client = _try_ssh_connect()
        return _ssh_client
    except Exception as primary_err:
        fallback = (CONN_SERVER_CFG or {}).get("fallback")
        if not fallback:
            raise
        print(f"Connection to {primary_name} failed: {primary_err}", file=sys.stderr)

        # Try fallback route(s), follow chain
        visited = set()
        while fallback and fallback not in visited:
            visited.add(fallback)
            print(f"Trying fallback route: {fallback}...", file=sys.stderr)
            init_connection(fallback)
            try:
                _ssh_client = _try_ssh_connect()
                fb_name = (CONN_SERVER_CFG or {}).get("name", fallback)
                print(f"Connected via fallback: {fb_name}", file=sys.stderr)
                return _ssh_client
            except Exception as fb_err:
                print(f"Fallback {fallback} failed: {fb_err}", file=sys.stderr)
                fallback = (CONN_SERVER_CFG or {}).get("fallback")

        # All routes exhausted
        raise ConnectionError(
            f"All routes exhausted. Primary ({primary_name}) and "
            f"{len(visited)} fallback(s) failed."
        ) from primary_err


def get_sftp():
    return get_ssh().open_sftp()


def ssh_exec(cmd, check=True):
    """Execute a command over SSH, return (stdout, stderr, exit_code)."""
    ssh = get_ssh()
    _, stdout, stderr = ssh.exec_command(cmd, timeout=600)
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    code = stdout.channel.recv_exit_status()
    if check and code != 0 and err.strip():
        print(err, file=sys.stderr)
    return out, err, code


# ── Helpers ──────────────────────────────────────────────────────────

def add_line_numbers(text, offset=1):
    lines = text.split("\n")
    width = len(str(offset + len(lines)))
    numbered = []
    for i, line in enumerate(lines):
        numbered.append(f"{offset + i:>{width}}\t{line}")
    return "\n".join(numbered)


def _sftp_path(path):
    """Convert SSH path to SFTP path based on server config.

    Some NAS SFTP maps user home differently, e.g. /home/user -> /volume1/homes/user.
    This is configured via sftp_home_map in servers.yaml.
    """
    sftp_home = (CONN_SERVER_CFG or {}).get("sftp_home_map")
    if not sftp_home:
        return path
    home = f"/home/{CONN_USER}"
    if path == home:
        return sftp_home
    if path.startswith(home + "/"):
        return sftp_home + path[len(home):]
    return path


def read_remote_file(path):
    """Read entire remote file via SSH cat (avoids SFTP path issues)."""
    out, err, code = ssh_exec(f"cat {_sq(path)}", check=False)
    if code != 0:
        print(f"Error reading {path}: {err.strip()}", file=sys.stderr)
        sys.exit(1)
    return out


def write_remote_file(path, content):
    """Write content to remote file via SSH."""
    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    cmd = f"echo '{b64}' | base64 -d > {_sq(path)}"
    _, err, code = ssh_exec(cmd, check=False)
    if code != 0:
        print(f"Error writing {path}: {err.strip()}", file=sys.stderr)
        sys.exit(1)


# ── Shell quoting helper ─────────────────────────────────────────────

def _sq(s):
    """Shell-quote a string with single quotes."""
    return "'" + s.replace("'", "'\"'\"'") + "'"


# ── Commands ─────────────────────────────────────────────────────────

def cmd_list_servers(args):
    """List all configured servers."""
    config = load_config()
    default = config.get("default_server", "")
    servers = config.get("servers", {})
    if not servers:
        print("No servers configured in servers.yaml")
        return
    print(f"{'Name':<15} {'Host':<20} {'Port':<7} {'User':<12} {'Description'}")
    print("-" * 80)
    for key, srv in servers.items():
        marker = " *" if key == default else ""
        host = srv.get("host", "?")
        port = srv.get("port", 22)
        user = srv.get("user", "?")
        desc = srv.get("description", "")
        print(f"{key + marker:<15} {host:<20} {port:<7} {user:<12} {desc}")
    print(f"\n* = default server")


def cmd_read(args):
    content = read_remote_file(args.file)
    lines = content.split("\n")
    offset = args.offset if args.offset else 1
    limit = args.limit if args.limit else len(lines)
    selected = lines[offset - 1 : offset - 1 + limit]
    print(add_line_numbers("\n".join(selected), offset))


def cmd_write(args):
    if args.content is not None:
        content = args.content
    else:
        content = sys.stdin.read()
    write_remote_file(args.file, content)
    print(f"Written {len(content)} bytes to {args.file}")


def _unshellescape(s):
    """Fix zsh BANG_HIST escaping: \\! -> ! (zsh escapes ! even in single quotes)."""
    if s and "\\!" in s:
        fixed = s.replace("\\!", "!")
        print(f"Warning: detected shell-escaped '\\!' in argument, auto-fixed to '!'", file=sys.stderr)
        return fixed
    return s


def cmd_edit(args):
    if args.old_file:
        with open(args.old_file, "r") as f:
            old_string = f.read()
    else:
        old_string = _unshellescape(args.old)
    if args.new_file:
        with open(args.new_file, "r") as f:
            new_string = f.read()
    else:
        new_string = _unshellescape(args.new) if args.new is not None else ""

    if old_string is None:
        print("Error: must provide --old or --old-file", file=sys.stderr)
        sys.exit(1)

    content = read_remote_file(args.file)
    count = content.count(old_string)

    if count == 0:
        print("Error: old_string not found in file", file=sys.stderr)
        sys.exit(1)

    if not args.replace_all and count > 1:
        print(
            f"Error: old_string appears {count} times (must be unique). "
            "Use --replace-all to replace all occurrences.",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.replace_all:
        new_content = content.replace(old_string, new_string)
    else:
        new_content = content.replace(old_string, new_string, 1)

    write_remote_file(args.file, new_content)
    replacements = count if args.replace_all else 1
    print(f"Replaced {replacements} occurrence(s) in {args.file}")


def cmd_glob(args):
    pattern = args.pattern
    path = args.path or "."
    cmd = f"find {_sq(path)} -name {_sq(pattern)} -type f -printf '%T@ %p\\n' 2>/dev/null | sort -rn | cut -d' ' -f2-"
    out, _, code = ssh_exec(cmd, check=False)
    if out.strip():
        print(out.rstrip())
    elif code != 0:
        cmd2 = f"find {_sq(path)} -name {_sq(pattern)} -type f 2>/dev/null"
        out2, _, _ = ssh_exec(cmd2, check=False)
        print(out2.rstrip())


def cmd_grep(args):
    parts = ["grep", "-rn"]
    if args.case_insensitive:
        parts.append("-i")
    if args.context:
        parts.extend(["-C", str(args.context)])
    if args.type:
        for ext in args.type.split(","):
            parts.extend(["--include", f"*.{ext.strip()}"])
    parts.append("--")
    parts.append(_sq(args.pattern))
    path = args.path or "."
    parts.append(_sq(path))
    cmd = " ".join(parts)
    out, _, _ = ssh_exec(cmd, check=False)
    if out.strip():
        print(out.rstrip())


def cmd_bash(args):
    cmd = " ".join(args.cmd_args)
    out, err, code = ssh_exec(cmd, check=False)
    if out:
        print(out, end="")
    if err:
        print(err, end="", file=sys.stderr)
    sys.exit(code)


def cmd_ls(args):
    path = args.path or "."
    out, _, _ = ssh_exec(f"ls -lah {_sq(path)}")
    print(out.rstrip())


def cmd_upload(args):
    local = args.local
    remote = _sftp_path(args.remote)
    sftp = get_sftp()
    if os.path.isdir(local):
        _upload_dir(sftp, local, remote)
    else:
        sftp.put(local, remote)
        print(f"Uploaded {local} -> {args.remote}")


def _upload_dir(sftp, local_dir, remote_dir):
    try:
        sftp.mkdir(remote_dir)
    except IOError:
        pass
    for item in os.listdir(local_dir):
        local_path = os.path.join(local_dir, item)
        remote_path = remote_dir.rstrip("/") + "/" + item
        if os.path.isdir(local_path):
            _upload_dir(sftp, local_path, remote_path)
        else:
            sftp.put(local_path, remote_path)
            print(f"Uploaded {local_path} -> {remote_path}")


def cmd_download(args):
    remote = _sftp_path(args.remote)
    local = args.local
    sftp = get_sftp()
    try:
        st = sftp.stat(remote)
        if stat.S_ISDIR(st.st_mode):
            _download_dir(sftp, remote, local)
        else:
            os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
            sftp.get(remote, local)
            print(f"Downloaded {remote} -> {local}")
    except IOError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def _download_dir(sftp, remote_dir, local_dir):
    os.makedirs(local_dir, exist_ok=True)
    for entry in sftp.listdir_attr(remote_dir):
        remote_path = remote_dir.rstrip("/") + "/" + entry.filename
        local_path = os.path.join(local_dir, entry.filename)
        if stat.S_ISDIR(entry.st_mode):
            _download_dir(sftp, remote_path, local_path)
        else:
            sftp.get(remote_path, local_path)
            print(f"Downloaded {remote_path} -> {local_path}")


# ── Docker commands ──────────────────────────────────────────────────

def _docker_exec(container, cmd, check=True):
    """Run a command inside a Docker container on the remote server."""
    full_cmd = f"docker exec {_sq(container)} sh -c {_sq(cmd)}"
    return ssh_exec(full_cmd, check=check)


def cmd_docker_read(args):
    cmd = f"cat {_sq(args.file)}"
    out, err, code = _docker_exec(args.container, cmd)
    if code != 0:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)
    lines = out.split("\n")
    offset = args.offset if args.offset else 1
    limit = args.limit if args.limit else len(lines)
    selected = lines[offset - 1 : offset - 1 + limit]
    print(add_line_numbers("\n".join(selected), offset))


def cmd_docker_write(args):
    if args.content is not None:
        content = args.content
    else:
        content = sys.stdin.read()
    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    pycmd = f"import base64; open({repr(args.file)}, 'w').write(base64.b64decode('{b64}').decode('utf-8'))"
    cmd = f"python3 -c {_sq(pycmd)}"
    _, err, code = _docker_exec(args.container, cmd)
    if code != 0:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)
    print(f"Written {len(content)} bytes to {args.container}:{args.file}")


def cmd_docker_edit(args):
    if args.old_file:
        with open(args.old_file, "r") as f:
            old_string = f.read()
    else:
        old_string = _unshellescape(args.old)
    if args.new_file:
        with open(args.new_file, "r") as f:
            new_string = f.read()
    else:
        new_string = _unshellescape(args.new) if args.new is not None else ""

    if old_string is None:
        print("Error: must provide --old or --old-file", file=sys.stderr)
        sys.exit(1)

    out, err, code = _docker_exec(args.container, f"cat {_sq(args.file)}")
    if code != 0:
        print(f"Error reading file: {err}", file=sys.stderr)
        sys.exit(1)

    content = out
    count = content.count(old_string)

    if count == 0:
        print("Error: old_string not found in file", file=sys.stderr)
        sys.exit(1)

    if not args.replace_all and count > 1:
        print(
            f"Error: old_string appears {count} times (must be unique). "
            "Use --replace-all to replace all occurrences.",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.replace_all:
        new_content = content.replace(old_string, new_string)
    else:
        new_content = content.replace(old_string, new_string, 1)

    b64 = base64.b64encode(new_content.encode("utf-8")).decode("ascii")
    pycmd = f"import base64; open({repr(args.file)}, 'w').write(base64.b64decode('{b64}').decode('utf-8'))"
    cmd = f"python3 -c {_sq(pycmd)}"
    _, err, code = _docker_exec(args.container, cmd)
    if code != 0:
        print(f"Error writing file: {err}", file=sys.stderr)
        sys.exit(1)
    replacements = count if args.replace_all else 1
    print(f"Replaced {replacements} occurrence(s) in {args.container}:{args.file}")


def cmd_docker_bash(args):
    cmd = " ".join(args.cmd_args)
    out, err, code = _docker_exec(args.container, cmd, check=False)
    if out:
        print(out, end="")
    if err:
        print(err, end="", file=sys.stderr)
    sys.exit(code)


def cmd_docker_grep(args):
    parts = ["grep", "-rn"]
    if args.case_insensitive:
        parts.append("-i")
    if args.context:
        parts.extend(["-C", str(args.context)])
    if args.type:
        for ext in args.type.split(","):
            parts.extend(["--include", f"*.{ext.strip()}"])
    parts.append("--")
    parts.append(_sq(args.pattern))
    path = args.path or "."
    parts.append(_sq(path))
    cmd = " ".join(parts)
    out, _, _ = _docker_exec(args.container, cmd, check=False)
    if out.strip():
        print(out.rstrip())


def cmd_docker_ps(args):
    out, _, _ = ssh_exec("docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'")
    print(out.rstrip())


def cmd_docker_cp(args):
    """Copy a local file into a Docker container on the remote server."""
    local_path = args.local
    if not os.path.isfile(local_path):
        print(f"Error: local file not found: {local_path}", file=sys.stderr)
        sys.exit(1)

    with open(local_path, "rb") as f:
        raw = f.read()

    b64 = base64.b64encode(raw).decode("ascii")
    container = args.container
    remote_path = args.remote

    parent_dir = os.path.dirname(remote_path) or "/"
    cmd = (
        f"docker exec {_sq(container)} mkdir -p {_sq(parent_dir)} && "
        f"echo '{b64}' | docker exec -i {_sq(container)} sh -c "
        f"'base64 -d > {_sq(remote_path)}'"
    )
    _, err, code = ssh_exec(cmd, check=False)
    if code != 0:
        print(f"Error copying to {container}:{remote_path}: {err.strip()}", file=sys.stderr)
        sys.exit(1)
    print(f"Copied {local_path} ({len(raw)} bytes) -> {container}:{remote_path}")


def cmd_docker_run_script(args):
    """Copy a local script into a container and execute it."""
    local_path = args.script
    if not os.path.isfile(local_path):
        print(f"Error: script not found: {local_path}", file=sys.stderr)
        sys.exit(1)

    with open(local_path, "rb") as f:
        raw = f.read()

    container = args.container
    interpreter = args.interpreter or "python3"
    script_name = os.path.basename(local_path)
    remote_path = f"/tmp/_remote_tools_{script_name}"

    b64 = base64.b64encode(raw).decode("ascii")
    cp_cmd = (
        f"echo '{b64}' | docker exec -i {_sq(container)} sh -c "
        f"'base64 -d > {_sq(remote_path)} && chmod +x {_sq(remote_path)}'"
    )
    _, err, code = ssh_exec(cp_cmd, check=False)
    if code != 0:
        print(f"Error uploading script: {err.strip()}", file=sys.stderr)
        sys.exit(1)

    extra_args = " ".join(_sq(a) for a in args.script_args) if args.script_args else ""
    exec_cmd = f"docker exec {_sq(container)} {_sq(interpreter)} {_sq(remote_path)} {extra_args}"
    out, err, code = ssh_exec(exec_cmd, check=False)
    if out:
        print(out, end="")
    if err:
        print(err, end="", file=sys.stderr)

    ssh_exec(f"docker exec {_sq(container)} rm -f {_sq(remote_path)}", check=False)
    sys.exit(code)


# ── Argument parser ─────────────────────────────────────────────────

def build_parser():
    parser = argparse.ArgumentParser(
        prog="remote_tools.py",
        description="Remote Tools — Claude Code style file operations over SSH (multi-server)",
    )
    parser.add_argument(
        "--server", "-s",
        help="Server name from servers.yaml (default: use default_server)",
    )
    sub = parser.add_subparsers(dest="command", help="Available commands")

    # list-servers
    sub.add_parser("list-servers", help="List all configured servers")

    # read
    p = sub.add_parser("read", help="Read a remote file with line numbers")
    p.add_argument("file", help="Remote file path")
    p.add_argument("--offset", type=int, help="Start from line N (1-based)")
    p.add_argument("--limit", type=int, help="Number of lines to read")

    # write
    p = sub.add_parser("write", help="Write content to a remote file")
    p.add_argument("file", help="Remote file path")
    p.add_argument("--content", help="Content to write (or pipe via stdin)")

    # edit
    p = sub.add_parser("edit", help="Edit a remote file via string replacement")
    p.add_argument("file", help="Remote file path")
    p.add_argument("--old", help="String to find")
    p.add_argument("--new", help="Replacement string")
    p.add_argument("--old-file", help="File containing the old string")
    p.add_argument("--new-file", help="File containing the new string")
    p.add_argument("--replace-all", action="store_true", help="Replace all occurrences")

    # glob
    p = sub.add_parser("glob", help="Find files by glob pattern")
    p.add_argument("pattern", help="Glob pattern (e.g. '*.py')")
    p.add_argument("--path", help="Directory to search in")

    # grep
    p = sub.add_parser("grep", help="Search file contents")
    p.add_argument("pattern", help="Search pattern (regex)")
    p.add_argument("--path", help="Directory to search in")
    p.add_argument("--type", help="File extension filter (e.g. 'py' or 'py,js')")
    p.add_argument("--context", "-C", type=int, help="Lines of context")
    p.add_argument("-i", dest="case_insensitive", action="store_true", help="Case insensitive")

    # bash
    p = sub.add_parser("bash", help="Execute a remote command")
    p.add_argument("cmd_args", nargs=argparse.REMAINDER, help="Command to execute")

    # ls
    p = sub.add_parser("ls", help="List remote directory")
    p.add_argument("path", nargs="?", help="Remote path (default: home)")

    # upload
    p = sub.add_parser("upload", help="Upload file/directory to remote server")
    p.add_argument("local", help="Local file or directory")
    p.add_argument("remote", help="Remote destination path")

    # download
    p = sub.add_parser("download", help="Download file/directory from remote server")
    p.add_argument("remote", help="Remote file or directory")
    p.add_argument("local", help="Local destination path")

    # docker-read
    p = sub.add_parser("docker-read", help="Read a file inside a Docker container")
    p.add_argument("container", help="Container name")
    p.add_argument("file", help="File path inside container")
    p.add_argument("--offset", type=int, help="Start from line N (1-based)")
    p.add_argument("--limit", type=int, help="Number of lines to read")

    # docker-write
    p = sub.add_parser("docker-write", help="Write a file inside a Docker container")
    p.add_argument("container", help="Container name")
    p.add_argument("file", help="File path inside container")
    p.add_argument("--content", help="Content to write (or pipe via stdin)")

    # docker-edit
    p = sub.add_parser("docker-edit", help="Edit a file inside a Docker container")
    p.add_argument("container", help="Container name")
    p.add_argument("file", help="File path inside container")
    p.add_argument("--old", help="String to find")
    p.add_argument("--new", help="Replacement string")
    p.add_argument("--old-file", help="File containing the old string")
    p.add_argument("--new-file", help="File containing the new string")
    p.add_argument("--replace-all", action="store_true", help="Replace all occurrences")

    # docker-bash
    p = sub.add_parser("docker-bash", help="Execute command in a Docker container")
    p.add_argument("container", help="Container name")
    p.add_argument("cmd_args", nargs=argparse.REMAINDER, help="Command to execute")

    # docker-grep
    p = sub.add_parser("docker-grep", help="Search file contents in a Docker container")
    p.add_argument("container", help="Container name")
    p.add_argument("pattern", help="Search pattern (regex)")
    p.add_argument("--path", help="Directory to search in")
    p.add_argument("--type", help="File extension filter (e.g. 'py' or 'py,js')")
    p.add_argument("--context", "-C", type=int, help="Lines of context")
    p.add_argument("-i", dest="case_insensitive", action="store_true", help="Case insensitive")

    # docker-cp
    p = sub.add_parser("docker-cp", help="Copy a local file into a Docker container")
    p.add_argument("container", help="Container name")
    p.add_argument("local", help="Local file path")
    p.add_argument("remote", help="Destination path inside container")

    # docker-run-script
    p = sub.add_parser("docker-run-script", help="Upload and execute a local script in a Docker container")
    p.add_argument("container", help="Container name")
    p.add_argument("script", help="Local script file path")
    p.add_argument("--interpreter", help="Interpreter to use (default: python3)")
    p.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments to pass to the script")

    # docker (subcommand: ps)
    p = sub.add_parser("docker", help="Docker management commands")
    p.add_argument("docker_cmd", choices=["ps"], help="Docker subcommand")

    return parser


DISPATCH = {
    "list-servers": cmd_list_servers,
    "read": cmd_read,
    "write": cmd_write,
    "edit": cmd_edit,
    "glob": cmd_glob,
    "grep": cmd_grep,
    "bash": cmd_bash,
    "ls": cmd_ls,
    "upload": cmd_upload,
    "download": cmd_download,
    "docker-read": cmd_docker_read,
    "docker-write": cmd_docker_write,
    "docker-edit": cmd_docker_edit,
    "docker-bash": cmd_docker_bash,
    "docker-grep": cmd_docker_grep,
    "docker-cp": cmd_docker_cp,
    "docker-run-script": cmd_docker_run_script,
    "docker": cmd_docker_ps,
}

# Commands that don't need SSH connection
NO_CONNECT_COMMANDS = {"list-servers"}


def main():
    parser = build_parser()
    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)
    try:
        if args.command not in NO_CONNECT_COMMANDS:
            init_connection(args.server)
        DISPATCH[args.command](args)
    except paramiko.SSHException as e:
        print(f"SSH Error: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        if _ssh_client:
            _ssh_client.close()


if __name__ == "__main__":
    main()
