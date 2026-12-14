"""Explicitly share native chat databases while keeping account homes separate."""
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import shutil
from uuid import UUID, uuid4

from agy_cli_manager.manager import account_dir, get_live_dir, load_state, manager_lock, save_state


CONVERSATIONS = Path(".gemini/antigravity-cli/conversations")
# Keep the original journal key so interrupted migrations survive upgrades.
MIGRATION = "relay_history_migration"
RESUME = "History migration is incomplete. Run agy-cli-manager share-history --apply to resume."


def _target(paths, state):
    live = get_live_dir(state)
    if live is None or live.name != ".gemini":
        raise ValueError("Shared conversations require a configured live .gemini directory.")
    target = live.parent.resolve() / CONVERSATIONS
    if target.resolve() != target or target.is_relative_to(paths.accounts_dir.resolve()):
        raise ValueError("Shared history must be outside saved accounts and use a real directory.")
    if target.exists() and not target.is_dir():
        raise ValueError("Invalid live conversation directory.")
    return target


def history_home(paths, state, home, *, create=False):
    """Validate the one allowed directory link before reading history or launching AGY."""
    if MIGRATION in state:
        raise ValueError(RESUME)
    local = home.resolve() / CONVERSATIONS
    if local.parent.resolve() != local.parent:
        raise ValueError("Refusing redirected account profile.")
    configured = state.get("shared_conversations")
    if not configured:
        if local.is_symlink():
            raise ValueError("Unexpected conversation link. Check agy-cli-manager share-history.")
        return home
    target = _target(paths, state)
    if str(target) != configured or not target.is_dir():
        raise ValueError("Shared history directory changed or is missing. Check agy-cli-manager share-history.")
    if create and not local.exists() and not local.is_symlink():
        local.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        local.symlink_to(target, target_is_directory=True)
    if not local.is_symlink() or local.readlink() != target:
        raise ValueError("Unexpected account history path. Check agy-cli-manager share-history.")
    return get_live_dir(state).parent.resolve()


def _check_idle(homes, proc=Path("/proc")):
    """Only private homes are replaced. Existing live chats are never overwritten."""
    homes = set(homes)
    if not homes:
        return
    if not proc.is_dir():
        raise ValueError("Cannot verify AGY is idle. Applying history changes requires Linux /proc.")
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            if (process / "comm").read_text().strip().lower() not in {"agy", "agy.exe"}:
                continue
            values = (process / "environ").read_bytes().split(b"\0")
            home = next((Path(os.fsdecode(v[5:])) for v in values if v.startswith(b"HOME=")), None)
            if home is None or not home.is_absolute() or home.resolve() in homes:
                raise ValueError("Close AGY in the saved account homes before changing history links.")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            raise ValueError("Cannot verify AGY is idle. Close AGY before changing history links.") from exc


def _identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _preflight(paths, state, target, backup=None, stage=None):
    """Recover private sources under either name after an interrupted rename."""
    pending = []
    sources = {}
    sidecars = {p.name.partition(".db-")[0] + ".db" for p in target.glob("*.db-*")}
    fingerprint = hashlib.sha256()
    for name in sorted(state["accounts"]):
        home = account_dir(paths, name).resolve()
        local = home / CONVERSATIONS
        if not home.is_dir() or local.parent.resolve() != local.parent:
            raise ValueError("Missing or redirected saved profile.")
        linked = local.is_symlink()
        if linked:
            if local.readlink() != target or not target.is_dir():
                raise ValueError("Unexpected conversation link.")
        else:
            pending.append((name, local))

        saved = backup / name if backup else None
        if saved and os.path.lexists(saved):
            if saved.is_symlink() or (not linked and local.exists()):
                raise ValueError("Conflicting private history and backup. No chats were overwritten.")
            directory = saved
        elif not linked and local.exists():
            directory = local
        else:
            directory = None
        fingerprint.update(repr((name, _identity(directory) if directory else None)).encode())
        if not directory:
            continue
        if not directory.is_dir():
            raise ValueError("Invalid private conversation directory.")
        for source in sorted(directory.iterdir()):
            if source.is_symlink() or not source.is_file() or source.suffix != ".db":
                raise ValueError("Unexpected file or SQLite sidecar. Close AGY and check saved history.")
            if str(UUID(source.stem)) != source.stem:
                raise ValueError("Unexpected conversation filename.")
            dest = target / source.name
            info = source.stat()
            fingerprint.update(repr((source.name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)).encode())
            if dest in sources or source.name in sidecars:
                raise ValueError("Conversation ID conflict. No chats were overwritten.")
            if os.path.lexists(dest):
                # An identical filename or even identical contents cannot prove
                # ownership. Only a hard link to our private copy can do that.
                staged = stage / source.name if stage else None
                if (not staged or staged.is_symlink() or not staged.is_file()
                        or dest.is_symlink() or not dest.samefile(staged)):
                    raise ValueError("Conversation ID conflict. No chats were overwritten.")
                live = dest.stat()
                if (live.st_size, live.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                    raise ValueError("Published conversation changed. No chats were overwritten.")
                sources[dest] = None
            else:
                sources[dest] = source
    return pending, sources, fingerprint.hexdigest()


def _directories(paths, target, record):
    """Derive all paths locally. Never follow a journal to another directory."""
    try:
        token = str(UUID(str(record["id"])))
        if (record["target"] != str(target) or record["id"] != token
                or type(record["published"]) is not bool):
            raise ValueError
        stage = target / (".agy-share-" + token)
        backup = paths.root / ("history-backup-" + token) if record["backup"] else None
        for path, key in ((stage, "stage"), (backup, "backup")):
            if path is None or (key == "stage" and record["published"] and not os.path.lexists(path)):
                continue
            if path.is_symlink() or not path.is_dir() or _identity(path) != record[key]:
                raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Cannot verify interrupted history migration. Check saved profiles and backups.") from exc
    return stage, backup


def _undo_publication(dest, staged):
    if not os.path.lexists(dest):
        return
    if dest.is_symlink() or staged.is_symlink() or not dest.samefile(staged):
        raise ValueError("Published conversation was replaced. The replacement was preserved.")
    dest.unlink()


def _publish(source, dest, staged, rollback):
    # A prior hard stop can leave an incomplete, unpublished private copy.
    # Never open an existing link for writing.
    if os.path.lexists(staged):
        if staged.is_symlink() or not staged.is_file() or staged.stat().st_nlink != 1:
            raise ValueError("Unexpected file in private history staging directory.")
        with staged.open("rb") as partial, source.open("rb") as original:
            while chunk := partial.read(1024 * 1024):
                if chunk != original.read(len(chunk)):
                    raise ValueError("Interrupted conversation copy changed. The file was preserved.")
        staged.unlink()
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    with source.open("rb") as src, os.fdopen(os.open(staged, flags, 0o600), "wb") as tmp:
        rollback.callback(staged.unlink, missing_ok=True)
        shutil.copyfileobj(src, tmp)
        tmp.flush()
        info = source.stat()
        os.utime(staged, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.fsync(tmp.fileno())
    os.link(staged, dest)
    rollback.callback(_undo_publication, dest, staged)


def _cleanup(stage, target):
    if not stage.exists():
        return
    for staged in stage.iterdir():
        dest = target / staged.name
        if (staged.is_symlink() or not staged.is_file() or staged.suffix != ".db"
                or dest.is_symlink() or not dest.is_file() or not staged.samefile(dest)):
            raise ValueError("Cannot verify published history. No unrelated files were removed.")
        staged.unlink()
    stage.rmdir()


def _save_migration(paths, state, rollback):
    try:
        save_state(paths, state)
    except BaseException:
        # If atomic replacement already committed, preserve the matching
        # directories so the next invocation can resume.
        if load_state(paths).get(MIGRATION) == state[MIGRATION]:
            rollback.pop_all()
        raise


def share_history(paths, *, apply=False, detach=False):
    """Publish independent copies, then link the homes. Reapply to resume a hard stop."""
    with manager_lock(paths):
        state = load_state(paths)
        return share_history_locked(paths, state, apply=apply, detach=detach)


def share_history_locked(paths, state, *, apply=False, detach=False):
    """Caller holds the manager lock from state loading through publication."""
    if detach:
        if MIGRATION in state:
            raise ValueError(RESUME)
        return _detach(paths, state, apply)
    target = _target(paths, state)
    if state.get("shared_conversations") not in (None, str(target)):
        raise ValueError("Configured shared history differs from the live directory.")
    resuming = MIGRATION in state
    if resuming:
        record = state[MIGRATION]
        stage, backup = _directories(paths, target, record)
        if record["published"]:
            # Publication committed. Only unlink private staging names.
            if state.get("shared_conversations") != str(target):
                raise ValueError("Shared history configuration changed during cleanup.")
            if apply:
                _cleanup(stage, target)
                state.pop(MIGRATION)
                save_state(paths, state)
            return dict(directory=str(target), profiles=len(state["accounts"]), links_needed=0,
                        chats_to_copy=0, applied=apply, backup=str(backup) if backup else None, resuming=True)
        pending, sources, fingerprint = _preflight(paths, state, target, backup, stage)
        if fingerprint != record.get("fingerprint"):
            raise ValueError("Private history changed during migration. No chats were overwritten.")
    else:
        pending, sources, fingerprint = _preflight(paths, state, target)
        token = str(uuid4())
        stage = target / (".agy-share-" + token)
        backup = (paths.root / ("history-backup-" + token)
                  if any(local.exists() for _, local in pending) else None)
    report = dict(directory=str(target), profiles=len(state["accounts"]), links_needed=len(pending),
                  chats_to_copy=sum(source is not None for source in sources.values()), applied=apply,
                  backup=str(backup) if backup and (apply or resuming) else None, resuming=resuming)
    if not apply or (not resuming and not pending and state.get("shared_conversations")):
        return report
    _check_idle(account_dir(paths, name).resolve() for name, _ in pending)
    target.mkdir(parents=True, mode=0o700, exist_ok=True)
    with ExitStack() as rollback:
        if not resuming:
            stage.mkdir(mode=0o700)
            rollback.callback(stage.rmdir)
            if backup:
                backup.mkdir(mode=0o700)
                rollback.callback(backup.rmdir)
            record = dict(id=token, target=str(target), fingerprint=fingerprint, published=False,
                          stage=_identity(stage), backup=_identity(backup) if backup else None)
            _save_migration(paths, {**state, MIGRATION: record}, rollback)
            rollback.callback(save_state, paths, state)
        for dest, source in sources.items():
            if source is not None:
                _publish(source, dest, stage / dest.name, rollback)
        # A large copy can span several minutes. Recheck originals and
        # destinations before replacing any account's directory.
        remaining, verified, check = _preflight(paths, state, target, backup, stage)
        if check != fingerprint or remaining != pending or any(verified.values()):
            raise ValueError("Conversation storage changed while copying. Retry the migration.")
        for name, local in pending:
            local.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if local.exists():
                saved = backup / name
                if os.path.lexists(saved):
                    raise ValueError("Backup destination exists. No chats were overwritten.")
                local.rename(saved)
                rollback.callback(saved.rename, local)
            local.symlink_to(target, target_is_directory=True)
            rollback.callback(local.unlink)
        committed = {**state, "shared_conversations": str(target),
                     MIGRATION: dict(record, published=True)}
        _save_migration(paths, committed, rollback)
        rollback.pop_all()
    _cleanup(stage, target)
    committed.pop(MIGRATION)
    save_state(paths, committed)
    return report


def _detach(paths, state, apply):
    """Remove only managed symlinks. All conversations remain in the live directory."""
    configured = state.get("shared_conversations")
    if not configured:
        raise ValueError("Shared history is not configured.")
    target = Path(configured)
    links = []
    for name in state["accounts"]:
        local = account_dir(paths, name).resolve() / CONVERSATIONS
        if local.parent.resolve() != local.parent:
            raise ValueError("Refusing redirected account profile.")
        if local.is_symlink():
            if local.readlink() != target:
                raise ValueError("Unexpected conversation link.")
            links.append(local)
    if apply:
        _check_idle(account_dir(paths, name).resolve() for name in state["accounts"])
        with ExitStack() as rollback:
            for local in links:
                local.unlink()
                rollback.callback(local.symlink_to, target, target_is_directory=True)
            del state["shared_conversations"]
            save_state(paths, state)
            rollback.pop_all()
    return {"directory": configured, "profiles": len(state["accounts"]), "links_needed": len(links),
            "chats_to_copy": 0, "applied": apply, "backup": None, "detach": True}
