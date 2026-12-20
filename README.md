iPhone Backup Service
=====================

A convenient web wrapper around `idevicebackup2` to allow users to backup their iPhone over USB / network and have live feedback through command line streaming.

Open the service homepage and select a device to start a backup in the browser's
live progress view. The existing `/backup/<device-id>` URL remains a plain-text
stream for scripts and other clients. The browser view makes one request per
visit and reports an interrupted stream as unknown; it does not automatically
retry or reconnect. Refreshing or revisiting starts another backup request.
When the browser or API client disconnects, the service terminates its backup
process (SIGTERM first, then SIGKILL if needed) and reaps it. A configured
HealthChecks task is reported as failed on this forced cancellation.

## Installation

You will need `stdbuf` on your system (usually provided by GNU coreutils package). You will also need to install `libimobiledevice` on your system, which provides the useful tools to talk to your iPhone (including `idevicebackup2`).

If you intend to use this tool over the network (default configuration), then follow [this guide](https://valinet.ro/2021/01/20/Automatically-backup-the-iPhone-to-the-Raspberry-Pi.html) to install the specific version of `libimobiledevice` with network support.

Ensure you have [uv](https://docs.astral.sh/uv/getting-started/) on your system. Then,

```
git clone …  # Clone the repository
cd iphone-backup-service
uv sync  # Use --extra dev to also install the linting and test tools
```

To enable the local Gitleaks hook, run `uv run pre-commit install --install-hooks`
once per clone.

## Running

To run the tool, you can use the built-in `uvicorn` webserver:

```
uv run uvicorn iphone_backup_service.main:app
```

Use the following environment variables to customize the tool:
* `BACKUP_ROOT_PATH=/path/to/folder` to define the root folder in which backups should be stored.
* `NO_NETWORK_SWITCH=1` to use `idevicebackup2` over USB and not network.
* `HC_ENDPOINT = "https://hc-ping.com/<ping-key>/"` to ping a HealthChecks
instance on backup finishing/failing. You should create a task in advance in
your HealthChecks instance with a slug matching the slug of your device name
(displayed at the beginning of the backup task). Relevant doc:
https://blog.healthchecks.io/2021/09/new-feature-slug-urls/.


## License

The content of this repository is licensed under an MIT license, unless explicitly mentionned otherwise.
