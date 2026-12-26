"""The command line."""

import argparse
import getpass
import json
import os
import re
import sys
import tempfile
import tomllib
from dataclasses import fields

from . import __version__, api, backup, sync, upload, web
from .app import HOME, App, Options
from .db import CONFIG_OPTIONS, open_db

MIN_CHUNK = 5 * 1024 * 1024

# Later files take precedence.  The gopro ones are the original program's.
CONFIG_FILE = HOME + "/config.toml"  # the one `gpcam config` changes
CONFIG_FILES = ("~/.config/gopro/config.toml", CONFIG_FILE,
                ".gopro.toml", ".gpcam.toml")

# TOML key -> (option, type, minimum)
_CONFIG_FILE = {
    "database": ("db_path", str, None),
    "staticPath": ("static_path", str, None),
    "upload.concurrency": ("upload_concurrency", int, 1),
    "download.concurrency": ("download_concurrency", int, 1),
    "upload.chunkSize": ("chunk_size", int, MIN_CHUNK),
    "referenceDir": ("reference_dir", str, None),
    "videoDir": ("video_dir", str, None),
    "clientId": ("client_id", str, None),
    "clientSecret": ("client_secret", str, None),
}


def load_config_file(opts, path):
    """Update opts from a TOML file, if it exists."""
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        return opts
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: {e}") from e
    for key, (attr, typ, _) in _CONFIG_FILE.items():
        value = _lookup(cfg, key)
        if value is not None:
            _check(path, key, value)
            setattr(opts, attr, os.path.expanduser(value) if typ is str else value)
    return opts


def _lookup(cfg, key):
    for part in key.split("."):
        cfg = cfg.get(part) if isinstance(cfg, dict) else None
    return cfg


def _check(path, key, value):
    _, typ, least = _CONFIG_FILE[key]
    if type(value) is not typ:
        raise ValueError(f"{path}: {key} must be {typ.__name__}")
    if least is not None and value < least:
        raise ValueError(f"{path}: {key} must be at least {least}")


# A string or number in TOML.
_VALUE = r'''(?:"(?:[^"\\]|\\.)*"|'[^']*'|[^\s#"']+)'''


def edit_toml(text, key, value):
    """Set a key in a TOML document, leaving everything else (comments too) as it is."""
    expected = tomllib.loads(text)
    *tables, name = key.split(".")
    inner = expected
    for t in tables:
        inner = inner.setdefault(t, {})
    inner[name] = value

    new = json.dumps(value, ensure_ascii=False)
    lines = text.rstrip("\n").split("\n") if text else []
    table, header, sample, first_table = "", None, None, len(lines)
    for i, line in enumerate(lines):
        if m := re.match(r"\s*\[\s*([^\[\]]+?)\s*\]", line):
            table, first_table = m[1], min(first_table, i)
            if table == ".".join(tables):
                header = i
        here = key if not table else name if table == ".".join(tables) else None
        if here is None:
            continue
        if m := re.match(rf"(\s*{re.escape(here)}\s*=\s*){_VALUE}(\s*(?:#.*)?)$", line):
            lines[i] = m[1] + new + m[2]
            break
        if not table and re.match(rf"\s*#\s*{re.escape(here)}\s*=", line):
            sample = i
    else:
        if tables and header is not None:
            lines.insert(header + 1, f"{name} = {new}")
        else:
            lines.insert(first_table if sample is None else sample + 1, f"{key} = {new}")
    text = "\n".join(lines) + "\n"
    try:
        ok = tomllib.loads(text) == expected
    except tomllib.TOMLDecodeError:
        ok = False
    if not ok:
        raise ValueError(f"can't change {key} without damaging the file: edit it by hand")
    return text


def _set_in_file(key, value):
    typ = _CONFIG_FILE[key][1]
    if not value:
        raise ValueError(f"no value: to go back to the default, remove {key} from {CONFIG_FILE}")
    if typ is int:
        try:
            value = int(value)
        except ValueError:
            raise ValueError(f"{key} must be a number") from None
    elif key in ("staticPath", "referenceDir", "videoDir", "database") \
            and not value.startswith(("~", "postgres:", "postgresql:")):
        value = os.path.abspath(value)  # the file applies to every directory
    _check(CONFIG_FILE, key, value)
    path = os.path.realpath(os.path.expanduser(CONFIG_FILE))
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    text = edit_toml(text, key, value)
    # Replace it at once, so that a failure can't truncate it.  mkstemp files are private.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with open(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    for other in CONFIG_FILES[CONFIG_FILES.index(CONFIG_FILE) + 1:]:
        if os.path.exists(other):
            with open(other, "rb") as f:
                if _lookup(tomllib.load(f), key) is not None:
                    print(f"note: {other} in this directory also sets {key}, and takes precedence",
                          file=sys.stderr)


def _at_least(least):
    def number(s):
        if int(s) < least:
            raise argparse.ArgumentTypeError(f"must be at least {least}")
        return int(s)

    return number


def make_parser(defaults):
    p = argparse.ArgumentParser(prog="gpcam", description="Unofficial GoPro cloud utility.")

    def option(*flags, attr, help, **kw):
        default = getattr(defaults, attr)
        shown = "" if default in (None, False) else f" (default: {default})"
        p.add_argument(*flags, dest=attr, default=default, help=help + shown, **kw)

    p.add_argument("--version", action="version", version=f"gpcam {__version__}")
    option("--db", attr="db_path", help="db path")
    option("--static", attr="static_path", help="static asset path")
    option("-v", "--verbose", attr="verbose", action="store_true", help="enable debug logging")
    option("-u", "--upload-concurrency", attr="upload_concurrency", type=_at_least(1),
           metavar="N", help="upload concurrency")
    option("-d", "--download-concurrency", attr="download_concurrency", type=_at_least(1),
           metavar="N", help="download concurrency")
    option("-s", "--chunk-size", attr="chunk_size", type=_at_least(MIN_CHUNK), metavar="BYTES",
           help="upload chunk size")
    option("--refdir", attr="reference_dir", help="download reference directory")

    p.set_defaults(**{k: getattr(defaults, k)
                      for k in ("cache_dir", "video_dir", "client_id", "client_secret")})

    commands = p.add_subparsers(metavar="command", required=True)

    def command(name, help, run, *args):
        c = commands.add_parser(name, help=help, description=help)
        for arg, kw in args:
            c.add_argument(arg, **kw)
        c.set_defaults(run=run)

    mids = ("mids", {"nargs": "+", "metavar": "mID"})
    files = ("files", {"nargs": "+", "metavar": "file"})
    uploads = ("files", {"nargs": "*", "metavar": "file",
                         "help": "files or directories (default: videoDir in the config file"
                                 + (f", {defaults.video_dir})" if defaults.video_dir else ")")})
    dry_run = ("--dry-run", {"action": "store_true",
                             "help": "only show what would be uploaded or skipped"})
    paths = ("paths", {"nargs": "+", "metavar": "path"})

    command("auth", "Authenticate to GoPro", lambda app, a: _auth(app))
    command("reauth", "Refresh authentication credentials", lambda app, a: app.reauth())
    command("sync", "Sync recent data from GoPro Plus", lambda app, a: sync.full_sync(app))
    command("refresh", "Refresh individual media", lambda app, a: sync.refresh(app, a.mids), mids)
    command("createupload", "Create an upload",
            lambda app, a: _report(_create_upload(app, a)), uploads, dry_run)
    command("upload", "Create uploads for new files, then run all uploads", _upload,
            uploads, dry_run,
            ("--resume", {"action": "store_true",
                          "help": "only continue unfinished uploads, without looking for files"}))
    command("download", "Download media to local path",
            lambda app, a: backup.download_media(app, backup.extract_media, [a.path], a.mids),
            ("path", {}), mids)
    command("createmulti", "Create a multipart upload",
            lambda app, a: upload.create_multipart(app, a.type, a.files),
            ("type", {"choices": api.MEDIUM_TYPES, "metavar": "mediumtype",
                      "help": ", ".join(api.MEDIUM_TYPES)}), files)
    command("fetchall", "Fully sync all metadata", lambda app, a: sync.fetch(app, full=True))
    command("removedeleted", "Delete local media missing from remote",
            lambda app, a: sync.remove_deleted(app))
    command("cleanup", "Clean up any outstanding ops", lambda app, a: _cleanup(app))
    command("serve", "Run the UI web server", lambda app, a: web.run_server(app))
    command("wait", "Wait for outstanding uploads to complete", lambda app, a: sync.wait(app))
    command("reprocess", "Reprocess failed uploads",
            lambda app, a: [app.api.reprocess(m) for m in a.mids], mids)
    command("backup", "Backup original media to S3",
            lambda app, a: _backup(app, backup.extract_orig))
    command("backupall", "Backup all media to S3",
            lambda app, a: _backup(app, backup.extract_media))
    command("clearmeta", "Remove local, backed-up metadata", lambda app, a: backup.clear_meta(app))
    command("processSQS", "Process SQS queue", lambda app, a: backup.receive_s3_copy_queue(app))
    command("backuplocal", "Backup original media to local path",
            lambda app, a: backup.local_backup(app, backup.extract_orig, a.paths), paths)
    command("backuplocalall", "Backup all media to local path",
            lambda app, a: backup.local_backup(app, backup.extract_media, a.paths), paths)
    command("fixup", "Update GoPro cloud properties via SQL", lambda app, a: _fixup(app, a.query),
            ("query", {}))
    command("config", "Interact with config", _config,
            ("key", {"nargs": "?", "choices": (*CONFIG_OPTIONS, *_CONFIG_FILE), "metavar": "key"}), ("value", {"nargs": "?"}))
    return p


def _auth(app):
    client = app.api_client()
    username = input("Enter email: ")
    app.db.update_auth(api.authenticate(client, username, getpass.getpass("Enter password: ")))


def _create_upload(app, args):
    files = args.files or [app.opts.video_dir]
    if files == [None]:
        raise ValueError("nothing to upload: name some files, or set videoDir in the config file")
    return upload.create_uploads(app, files, args.dry_run)


def _report(errors):
    if errors:
        raise RuntimeError("\n  ".join(
            [f"{len(errors)} failed. Run the same command to try again:", *map(str, errors)]))


def _upload(app, args):
    errors = []
    if args.resume and (args.files or args.dry_run):
        raise ValueError("--resume can't be used with files or --dry-run")
    if not args.resume and (args.files or args.dry_run or app.opts.video_dir):
        errors += _create_upload(app, args)
    if not args.dry_run:
        errors += upload.resume_uploads(app)
    _report(errors)


def _backup(app, extract):
    backup.backup(app, extract)
    backup.receive_s3_copy_queue(app)


def _cleanup(app):
    app.db.clear_uploads()
    for m in app.api.not_ready():
        if m.ready_to_view in ("registered", "uploading", "failure"):
            print(f"Removing {m.id} ({m.ready_to_view})")
            errors = app.api.delete(m.id)
            if errors and all(e.get("reason") == "not_found" for e in errors):
                print(" already removed")  # GoPro's list takes a while to notice
            elif errors:
                print(f" error: {errors}")


def _fixup(app, query):
    for row in app.db.fixup_query(query):
        ids = [v for k, v in row if k == "media_id"]
        if len(ids) != 1 or not isinstance(ids[0], str):
            raise RuntimeError("no media_id found in result set")
        app.log.info(f"Fixing {ids[0]}")
        medium = app.api.medium(ids[0])
        # Only fields GoPro already knows about can be changed.
        medium.update({k: v for k, v in row if k != "media_id" and k in medium})
        app.api.put_medium(ids[0], medium)


def _shown(app, key):
    """The value in use of any option, without passwords."""
    if key in CONFIG_OPTIONS:
        return app.config.get(key, "")
    value = getattr(app.opts, _CONFIG_FILE[key][0])
    if value is None:
        return ""
    if key == "clientSecret":
        return "********"
    if key == "database" and value.startswith("postgres"):
        return re.sub(r"(//[^:@/]*:)[^/]*@|(password=)[^&]*",
                      lambda m: f"{m[1]}********@" if m[1] else f"{m[2]}********", value)
    return value


def _config(app, args):
    if args.key is None:
        print("# Change any option with `gpcam config KEY VALUE`.\n\n# Kept in the database")
        for k in CONFIG_OPTIONS:
            print(f"{k} = {_shown(app, k)}")
        print(f"\n# Kept in {CONFIG_FILE}, unless overridden")
        for k in _CONFIG_FILE:
            print(f"{k} = {_shown(app, k)}")
    elif args.value is None:
        print(_shown(app, args.key))
    elif args.key not in CONFIG_OPTIONS:
        _set_in_file(args.key, args.value)
    else:
        app.set_config(args.key, args.value)


def main(argv=None):
    verbose = False
    try:
        defaults = Options()
        for path in CONFIG_FILES:
            load_config_file(defaults, os.path.expanduser(path))
        parser = make_parser(defaults)
        args = parser.parse_args(argv)
        opts = Options(**{f.name: getattr(args, f.name) for f in fields(Options)})
        verbose = opts.verbose
        home = os.path.expanduser(HOME)
        os.makedirs(home, exist_ok=True)
        os.chmod(home, 0o700)  # it holds credentials
        with open_db(opts.db_path) as db:
            db.init_tables()
            args.run(App(opts, db), args)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        if verbose:
            raise
        sys.exit(f"gpcam: {type(e).__name__}: {e}")
