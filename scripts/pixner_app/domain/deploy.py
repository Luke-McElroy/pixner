"""pixner_app.domain.deploy — pure deploy/rollback/remove planners and parsers.

Extracted verbatim from scripts/pixner.py (Phase A code motion): remote-script
builders, tar/ignore helpers, staging/swap/rollback naming and parsers, and
the rollback plan. No adb/ssh calls. Imports stdlib + pixner_app.connect
(PixelError, stamp) only.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from ..connect import PixelError, stamp


TAR_EXCLUDES = ("._*", ".git", ".env", ".env.*")


ENV_IGNORE_PATTERNS = (".env", ".env.*")


SWAPPED_MARK = "PIXNER_SWAPPED"


ROLLED_BACK_MARK = "PIXNER_ROLLED_BACK"


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def deploy_tar_argv(src):
    """Tar argv for the deploy stream: no resource forks, VCS, or dotenv files."""
    argv = ["tar"]
    for pattern in TAR_EXCLUDES:
        argv += ["--exclude", pattern]
    argv += ["-czf", "-", "-C", str(src), "."]
    return argv


def _normalize_ignore_pattern(pattern):
    pattern = pattern.strip()
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.lstrip("/")
    if pattern.startswith("**/"):
        pattern = pattern[3:]
    return pattern


def dockerignore_env_missing(text):
    """Return the required dotenv ignore patterns missing from .dockerignore text.

    Both ``.env`` and ``.env.*`` must be excluded; a later ``!`` negation that
    re-includes either one makes the exclusion ineffective for that pattern.
    """
    covered = set()
    negated = set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        is_negation = line.startswith("!")
        pattern = _normalize_ignore_pattern(line[1:] if is_negation else line)
        if is_negation:
            if pattern == ".env":
                negated.add(".env")
            elif pattern == ".env.*" or pattern == ".env*" or pattern.startswith(".env."):
                negated.add(".env.*")
            if pattern == ".env*":
                negated.add(".env")
            continue
        if pattern in (".env", ".env*"):
            covered.add(".env")
        if pattern in (".env.*", ".env*"):
            covered.add(".env.*")
    return [pat for pat in ENV_IGNORE_PATTERNS if pat not in covered or pat in negated]


def check_env_dockerignore(src, has_env):
    """Gate before build: when .env exists, the build context must exclude it.

    Returns None when the deploy may proceed, or a PixelError-ready message
    with instructions. No file contents are ever read or printed.
    """
    if not has_env:
        return None
    path = Path(src) / ".dockerignore"
    if not path.is_file():
        return (
            "deploy: %s/.env exists but %s is missing; Docker would send .env values into the "
            "build context. Create .dockerignore in the app directory containing the lines "
            "`.env` and `.env.*` (and never COPY .env into the image), then rerun."
            % (src, path)
        )
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return "deploy: could not read %s (%s); refusing to build with a .env present" % (path, exc)
    missing = dockerignore_env_missing(text)
    if missing:
        return (
            "deploy: %s exists but does not effectively exclude %s from the build context "
            "(a .env file is present); add those lines to %s (and never COPY .env into the "
            "image), then rerun." % (path, " and ".join("`%s`" % p for p in missing), path)
        )
    return None


def deploy_env_chmod_cmd(name, workdir=None):
    """Remote command: chmod 600 the deployed .env and print its mode.

    workdir overrides the directory (staging); the default is ~/apps/<name>.
    """
    base = workdir or ("$HOME/apps/%s" % name)
    return 'chmod 600 "%s/.env" && stat -c %%a "%s/.env"' % (base, base)


def env_mode_from_stat(stdout):
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def env_mode_ok(rc, stdout):
    return rc == 0 and env_mode_from_stat(stdout) == "600"


def docker_env_file_flag(has_env, name, workdir=None):
    if not has_env:
        return ""
    base = workdir or ("$HOME/apps/%s" % name)
    return ' --env-file "%s/.env"' % base


def bare_docker_build_script(image, workdir):
    """Remote script: build the (already version-tagged) image in workdir."""
    return 'set -e\ncd "%s"\ndocker build -t %s .\n' % (workdir, image)


def bare_docker_run_script(name, image, port, cport, has_env, workdir=None):
    """Remote script: (re)create the container from an already-built image."""
    return (
        "set -e\n"
        "docker rm -f %s >/dev/null 2>&1 || true\n"
        "docker run -d --name %s --restart unless-stopped%s -p %d:%d %s\n"
        % (name, name, docker_env_file_flag(has_env, name, workdir), port, cport, image)
    )


def bare_docker_script(name, image, port, cport, has_env):
    """Remote script for a bare-Dockerfile deploy (passes --env-file when .env exists)."""
    workdir = "$HOME/apps/%s" % name
    return (bare_docker_build_script(image, workdir)
            + bare_docker_run_script(name, image, port, cport, has_env, workdir))


def compose_project(name):
    """Compose project name pinned to the app name (stable across staging dirs).

    Compose v2 project names allow only [a-z0-9_-], so dots map to '-'.
    Before staging, compose derived the project from the ~/apps/<name>
    basename; pinning `-p <project>` keeps the same container/network/image
    names now that the build happens in a .staging-* directory. Compose keeps
    its default <project>-<service> image naming (no per-deploy tag needed:
    `up -d --no-build` after a build in staging recreates containers from the
    just-built image). Bare Dockerfiles get an explicit version tag
    pixner/<name>:<token> instead.
    """
    return re.sub(r"[^a-z0-9_-]", "-", name.lower())


def compose_build_script(project, workdir):
    return 'set -e\ncd "%s"\ndocker compose -p %s build\n' % (workdir, project)


def compose_up_script(project, workdir):
    return 'set -e\ncd "%s"\ndocker compose -p %s up -d --no-build\n' % (workdir, project)


def deploy_token():
    """Run-unique token for the staging dir and (bare) image tag."""
    return "%s-%s" % (stamp(), os.urandom(3).hex())


def deploy_staging_name(name, token):
    """Staging directory basename under ~/apps (never the live app dir)."""
    return ".staging-%s-%s" % (name, token)


def deploy_prev_name(name, ts):
    """Previous-version directory basename under ~/apps."""
    return "%s.prev-%s" % (name, ts)


def parse_digest(text):
    """First 64-hex sha256 digest in text, or None."""
    match = re.search(r"\b([0-9a-f]{64})\b", text or "")
    return match.group(1) if match else None


def deploy_stage_dir(name, token):
    """Remote staging dir path in $HOME form (used inside remote shell cmds)."""
    return "$HOME/apps/%s" % deploy_staging_name(name, token)


def deploy_upload_cmd(staging):
    """Remote shell: create a NEW staging dir and stream stdin into its tar."""
    return (
        "set -e\n"
        'mkdir -p "$HOME/apps"\n'
        'stage="$HOME/apps/%s"\n'
        'rm -rf "$stage"\n'
        'mkdir -p "$stage"\n'
        'cat > "$stage/.deploy.tar"\n'
        'sha256sum "$stage/.deploy.tar"\n'
    ) % staging


def deploy_extract_cmd(staging):
    """Remote shell: extract the uploaded tar inside staging, then drop the tar."""
    return (
        "set -e\n"
        'stage="$HOME/apps/%s"\n'
        'tar -xzf "$stage/.deploy.tar" -C "$stage"\n'
        'rm -f "$stage/.deploy.tar"\n'
    ) % staging


def deploy_cleanup_cmd(staging):
    """Remote shell: remove a staging dir (never touches the live app dir)."""
    return 'rm -rf "$HOME/apps/%s"' % staging


def deploy_swap_cmd(name, staging, ts):
    """Remote shell: move current aside to .prev-<ts>, staging -> live.

    Older .prev-* dirs for this app are pruned after a successful move; the
    newest one is always kept. Prints PIXNER_SWAPPED moved=1|0 prev=<dir>.
    """
    prev = deploy_prev_name(name, ts)
    return (
        "set -e\n"
        'cd "$HOME/apps"\n'
        'name="%s"\n'
        'stage="%s"\n'
        'prev="%s"\n'
        '[ -d "$stage" ] || { echo "staging dir missing: $stage" >&2; exit 4; }\n'
        "moved=0\n"
        'if [ -e "$name" ]; then\n'
        '  mv "$name" "$prev"\n'
        "  moved=1\n"
        "fi\n"
        'mv "$stage" "$name"\n'
        'if [ "$moved" = 1 ]; then\n'
        '  for d in "$name".prev-*; do\n'
        '    [ "$d" = "$prev" ] || rm -rf -- "$d"\n'
        "  done\n"
        "fi\n"
        'echo "%s moved=$moved prev=$prev"\n'
    ) % (name, staging, prev, SWAPPED_MARK)


def parse_swap_output(stdout):
    """Return (moved: bool, prev_basename|None) from deploy_swap_cmd output."""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if line.startswith(SWAPPED_MARK):
            moved = False
            prev = None
            for part in line[len(SWAPPED_MARK):].split():
                if part.startswith("moved="):
                    moved = part[len("moved="):] == "1"
                elif part.startswith("prev="):
                    prev = part[len("prev="):] or None
            return moved, prev
    return False, None


def parse_prev_dirs(stdout, name):
    """Prev dir basenames for name, oldest -> newest (timestamps sort)."""
    pat = re.compile(r"^%s\.prev-[A-Za-z0-9_.-]+$" % re.escape(name))
    found = []
    for line in (stdout or "").splitlines():
        base = os.path.basename(line.strip().rstrip("/"))
        if base and pat.match(base) and base not in found:
            found.append(base)
    return sorted(found)


def rollback_swap_cmd(name, prev_base, ts):
    """Remote shell: restore prev_base -> live; current moved aside to .prev-<ts>."""
    aside = deploy_prev_name(name, ts)
    return (
        "set -e\n"
        'cd "$HOME/apps"\n'
        'name="%s"\n'
        'prev="%s"\n'
        'aside="%s"\n'
        '[ -d "$prev" ] || { echo "no previous version to roll back to" >&2; exit 3; }\n'
        "moved=0\n"
        'if [ -e "$name" ]; then mv "$name" "$aside"; moved=1; fi\n'
        'mv "$prev" "$name"\n'
        'for d in "$name".prev-*; do\n'
        '  [ "$d" = "$aside" ] || rm -rf -- "$d"\n'
        "done\n"
        'echo "%s restored=$name aside=$aside moved=$moved"\n'
    ) % (name, prev_base, aside, ROLLED_BACK_MARK)


def rollback_plan(prev_rec, cur_rec, has_compose, name):
    """Pure plan for restarting the restored previous version.

    Uses the stored metadata of the previous deploy when present; otherwise
    falls back to the current deploy record's port/container_port and the
    restored dir's mode (compose file present -> compose).
    Returns {"mode", "port", "cport", "image"} or raises PixelError.
    """
    prev_rec = prev_rec or {}
    cur_rec = cur_rec or {}
    mode = prev_rec.get("mode") or ("compose" if has_compose else "dockerfile")
    port = prev_rec.get("port")
    if port is None:
        port = cur_rec.get("port")
    cport = prev_rec.get("container_port")
    if cport is None:
        cport = cur_rec.get("container_port")
    if port is None:
        raise PixelError("rollback: no recorded port for %r — deploy metadata missing from state; rerun deploy" % name)
    if mode != "compose" and cport is None:
        raise PixelError("rollback: no recorded --container-port for %r — deploy metadata missing from state; rerun deploy" % name)
    return {
        "mode": mode,
        "port": int(port),
        "cport": None if cport is None else int(cport),
        "image": prev_rec.get("image"),
    }


def rollback_restart_script(name, plan, has_env):
    """Remote script that restarts the restored ~/apps/<name> directory."""
    live = "$HOME/apps/%s" % name
    if plan["mode"] == "compose":
        return compose_up_script(compose_project(name), live)
    image = plan.get("image")
    if image:
        return bare_docker_run_script(name, image, plan["port"], plan["cport"], has_env)
    return bare_docker_script(name, "pixner/%s" % name, plan["port"], plan["cport"], has_env)


def remove_script(name, mode):
    """Remote shell for `pixner.py remove`: stop/remove containers only.

    Parity with the old deploy "rollback" line: compose -> `docker compose
    down`; bare Dockerfile -> `docker rm -f` + `docker rmi` of the app's
    images. Directories (~/apps/<name>, .prev-*) and .env are left in place.
    """
    if mode == "compose":
        project = compose_project(name)
        return (
            "set -e\n"
            'if [ -d "$HOME/apps/%s" ]; then\n'
            '  cd "$HOME/apps/%s"\n'
            "  docker compose -p %s down\n"
            "else\n"
            '  ids="$(docker ps -aq --filter \'label=com.docker.compose.project=%s\' || true)"\n'
            '  [ -z "$ids" ] || docker rm -f $ids\n'
            "fi\n"
        ) % (name, name, project, project)
    return (
        "set -e\n"
        "docker rm -f %s >/dev/null 2>&1 || true\n"
        "docker rmi -f $(docker images -q 'pixner/%s') >/dev/null 2>&1 || true\n"
    ) % (name, name)


def _validate_app_name(name):
    if not name or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,40}", name):
        raise PixelError("app name %r invalid: use lowercase letters, digits, '_', '.' or '-' (max 41 chars)" % name)
    return name
