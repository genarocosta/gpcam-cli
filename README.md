# gpcam-cli

Unofficial command line and web tools for your GoPro cloud account: sync, upload, download, back up
and browse your media. It's a Python port of [dustin/gopro](https://github.com/dustin/gopro), which
is written in Haskell. Commands, options, configuration files and the database format are the same
as the original's.

> **This project is not affiliated with, endorsed by or supported by GoPro, Inc.** GoPro and its
> marks belong to their owner. The cloud API it uses is undocumented and may change or stop working
> at any time. Checking that your use complies with GoPro's terms is up to you.

## Installation

With [Homebrew](https://brew.sh):

```bash
brew install genarocosta/tap/gpcam-cli
```

Otherwise, from a clone of this repository, you need Python 3.11 or newer, a C compiler, and
`ffmpeg` and `ffprobe` on the `PATH` to read video metadata. Everything else it uses to run is in
the standard library.

```bash
pip install .
```

The build compiles the modules with [Cython](https://cython.org), which `pip` fetches by itself.
This package isn't on PyPI. `pip install gpcam` gets an unrelated scientific package.
Running from a clone, without installing, uses the plain Python source.

There are two optional extras: `aws` for backups to S3, and `postgres` to use Postgres instead of
SQLite.

```bash
pip install '.[aws,postgres]'
```

## Usage

```bash
gpcam auth
gpcam sync
```

`gpcam --help` lists every command, and the original project's README explains each one. To run it
without installing, use `python3 -m gpcam_cli` from this directory.

### Configuration

Everything is kept in `~/.config/gpcam`, which only your user can open: the configuration
(`config.toml`), the database (`gpcam.db`) and the `cache` of downloaded videos. Upgrading or
uninstalling the program doesn't touch it.

To set options, copy `example.toml`, which has every option, to `~/.config/gpcam/config.toml`. A
`.gpcam.toml` in the directory you run `gpcam` from takes precedence over it, and the command line
overrides both. The original program's files, `~/.config/gopro/config.toml` and `.gopro.toml`, are
read too, before their `gpcam` counterparts.

`gpcam config` shows the value in use of every option, with the passwords hidden, and
`gpcam config KEY VALUE` changes one. Quote values that have spaces:

```bash
gpcam config videoDir "/Volumes/My Disk/GoPro"
```

Authenticating also needs `clientId` and `clientSecret`, the credentials that identify a program to
the GoPro API. This project doesn't include any or provide them: configure your own.

`gpcam auth` never stores your password, but the access tokens it gets are kept in the database as
plain text. Don't share that file.

### Uploading

To upload the whole configured directory, including its subdirectories, first check what would
happen:

```bash
gpcam upload --dry-run
```

The same command without `--dry-run` does the upload. To use other files or directories, name them
at the end of the command.

- Files with the same content as another one are skipped, and so are recordings already in the
  cloud with the same name and size. `createmulti` doesn't make these checks.
- Only files named by a camera (such as `GX010001.MP4`) and JPG photos are uploaded.
- `gpcam upload` also resumes interrupted uploads. To resume without looking for new files, use
  `gpcam upload --resume`.
- Temporary errors are tried again for some minutes. A recording that keeps failing doesn't stop the
  others: it stays queued, and is listed with the reason at the end. Run the command again to retry.
- `gpcam cleanup` empties the queue and deletes from the cloud everything that's still uploading.
  Don't use it to fix a failed upload.

### Web interface

```bash
gpcam serve
```

This opens the interface at http://localhost:8008/. As in the original, the server doesn't ask for
a password and accepts connections from any computer on the network.

The interface in `gpcam_cli/static` is the original project's compiled version, unmodified. Its Elm
source is in that project's `ui` directory.

## Differences from the Haskell version

Fixed:

- Postgres: creating a new database failed in one of the migrations.
- Postgres: `backup` picked media that had already been copied instead of media that hadn't.
- Positions within 0.1° of the equator or the prime meridian were lost.
- Without `ffmpeg`, every video was permanently marked as having no metadata. Now the command stops
  with an error.
- A failed or truncated download is an error, and is retried, instead of leaving a bad file.
- An unknown media type or state no longer breaks the listing.
- The web server answers 404 for missing media (it was 500) and reports failed syncs.

Added:

- To read a video's telemetry, `sync` first tries the separate `gpmf` file GoPro keeps, which is
  much smaller. If it's missing or unusable, it falls back to the copies of the video.
- `upload` skips duplicates and has `--dry-run`, `--resume` and `videoDir`. The original uploads
  everything again.

Changed: the database and the cache are in `~/.config/gpcam` instead of the current directory (use
`--db gopro.db` for a database of the original), the API client credentials come from the
configuration file, and requests identify themselves as this program instead of as the GoPro
website.

Not ported, because the program doesn't use them: `interactively` (a GHCI helper), `loadMoments`,
and the interpretation of accelerometer, gyroscope and audio data.

Kept on purpose: the maximum distance is measured from the *end* of the recording.

Known problem in the original interface: it tries to open its WebSocket before the module is ready,
so notifications and the automatic reload after a sync may not appear. Reload the page if so. The
server does send the messages.

## Tests

```bash
python3 -m unittest
```

These cover the original project's tests, and the main commands against a fake GoPro API. To run
them on Postgres too, set `GPCAM_TEST_POSTGRES` to the URL of a **disposable** database: the tests
empty it.

All messages and documentation are in English.

## Layout

| Module | Purpose |
| --- | --- |
| `cli.py`, `app.py` | command line, configuration, authentication and logging |
| `api.py` | GoPro API client (formerly the `gopro-plus` package) |
| `sync.py`, `upload.py`, `backup.py` | the commands |
| `web.py`, `static/` | web server and interface |
| `db.py`, `schema.py` | SQLite and Postgres |
| `gpmf.py`, `exif.py`, `meta.py` | video and photo metadata |
| `files.py` | camera file names |

## License

BSD 3-Clause, as the original: see `LICENSE`. The licenses of the bundled web interface's components
and of the libraries this port follows are in `THIRD_PARTY_LICENSES`.
