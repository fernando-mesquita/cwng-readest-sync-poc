# Isolated example setup

Review the source and run the offline tests first. These instructions demonstrate the experimental proof of concept using a disposable library and account, not an existing production environment. They are not a production deployment or support guide.

Build locally with Podman:

```sh
podman build -f Containerfile -t cwng-readest-sync:0.4.4 .
install -d -m 700 "$HOME/example-sync-state"
```

With a disposable CWNG container named `cwng`, serving its native API on port 8083, and a disposable Calibre library at `$HOME/example-library`, create a Podman secret interactively. Do not put passwords in command arguments, files tracked by Git or screenshots.

```bash
read -rsp 'CWNG password: ' pw; echo
printf '%s' "$pw" | podman secret create cwng-readest-password -
unset pw

sync_readest() {
  podman run --rm -it --network container:cwng \
    --secret cwng-readest-password,target=cwng-password,mode=0400 \
    --env CWNG_PASSWORD_FILE=/run/secrets/cwng-password \
    -v "$HOME/example-library:/library:ro" \
    -v "$HOME/example-sync-state:/state:Z" \
    cwng-readest-sync:0.4.4 "$@"
}
sync_readest login       # disposable Readest account
sync_readest cwng-setup  # http://127.0.0.1:8083; disposable CWNG user
sync_readest reconcile   # plan; may refresh credentials and write local reports
sync_readest status
```

The CWNG native KOSync/annotation API must be available, with appropriate account permissions. For a remote CWNG endpoint use HTTPS. Never mount the CWNG configuration or socket into the bridge. Do not relabel the library without checking its existing access requirements.

Only after reviewing the plan, confirming backups and validating the isolated integration should an operator explicitly invoke `sync_readest reconcile --apply`. A newly created state directory is not safe to use against existing production accounts, because it lacks their inventory and ledger.

The optional `systemd/` units are examples only; adapt the container name and generic paths to a test installation. The service applies changes, including eligible remote-copy deletions. Do not enable it until explicitly reviewed. Keep the state directory and its backups private: they contain credentials, reading data, inventory and reports.
