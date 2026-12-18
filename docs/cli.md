# Command reference

Generated from `tidemark --help`. Run any command with `--help` for the current text.

## tidemark

```
usage: tidemark [-h] [--version] COMMAND ...

Tidemark — back up, compare and safely restore network device configs over
SSH.

positional arguments:
  COMMAND
    init           Create XDG dirs, SQLite DB, configs git repo.
    device         Manage the device inventory.
    backup         Back up one or all devices.
    history        Recent runs for a device.
    diff           Diff two snapshots.
    import-yaml    Import a legacy devices.yaml.
    credentials    Manage the credential store.
    restore-plan   Refresh and compute a restore plan.
    restore-apply  Refresh, plan, and apply (gated by ALLOW_RESTORE).
    restore        Resolve or inspect a restore attempt.

options:
  -h, --help       show this help message and exit
  --version        show program's version number and exit
```

## tidemark init

```
usage: tidemark init [-h]

options:
  -h, --help  show this help message and exit
```

## tidemark device

```
usage: tidemark device [-h] SUB ...

positional arguments:
  SUB
    add       Add a device.
    list      List devices.
    edit      Edit a device.
    remove    Remove a device (refused if it has restore history).
    enable    Enable a device.
    disable   Disable a device.

options:
  -h, --help  show this help message and exit
```

## tidemark device add

```
usage: tidemark device add [-h] [--host HOST] [--port PORT]
                           [--profile PROFILE] [--group GROUP]
                           [--credential-ref CREDENTIAL_REF] [--disabled]
                           name

positional arguments:
  name

options:
  -h, --help            show this help message and exit
  --host HOST
  --port PORT
  --profile PROFILE
  --group GROUP
  --credential-ref CREDENTIAL_REF
  --disabled
```

## tidemark device edit

```
usage: tidemark device edit [-h] [--host HOST] [--port PORT]
                            [--profile PROFILE] [--group GROUP]
                            [--credential-ref CREDENTIAL_REF]
                            name

positional arguments:
  name

options:
  -h, --help            show this help message and exit
  --host HOST
  --port PORT
  --profile PROFILE
  --group GROUP
  --credential-ref CREDENTIAL_REF
```

## tidemark device remove

```
usage: tidemark device remove [-h] [--yes] name

positional arguments:
  name

options:
  -h, --help  show this help message and exit
  --yes       Skip the confirmation prompt.
```

## tidemark backup

```
usage: tidemark backup [-h] [--all] [--device DEVICE] [--use-env-credentials]

options:
  -h, --help            show this help message and exit
  --all
  --device DEVICE
  --use-env-credentials
                        Use TIDEMARK_USER / TIDEMARK_PASS (or prompt) instead
                        of the credential store for this command.
```

## tidemark history

```
usage: tidemark history [-h] --device DEVICE

options:
  -h, --help       show this help message and exit
  --device DEVICE
```

## tidemark diff

```
usage: tidemark diff [-h] [--from FROM_ID] [--to TO_ID] device

positional arguments:
  device

options:
  -h, --help      show this help message and exit
  --from FROM_ID
  --to TO_ID
```

## tidemark import-yaml

```
usage: tidemark import-yaml [-h] path

positional arguments:
  path

options:
  -h, --help  show this help message and exit
```

## tidemark credentials

```
usage: tidemark credentials [-h] SUB ...

positional arguments:
  SUB
    set       Add or replace a credential ref.
    list      List ref names from the index.
    delete    Delete a credential ref.
    check     Verify every device's ref resolves (the authority; `list` is a
              hint).

options:
  -h, --help  show this help message and exit
```

## tidemark credentials set

```
usage: tidemark credentials set [-h] [--username USERNAME] ref

positional arguments:
  ref

options:
  -h, --help           show this help message and exit
  --username USERNAME  Username (prompted if not given).
```

## tidemark credentials check

```
usage: tidemark credentials check [-h]

options:
  -h, --help  show this help message and exit
```

## tidemark restore-plan

```
usage: tidemark restore-plan [-h] [--snapshot SNAPSHOT] [--allow-removals]
                             [--use-env-credentials]
                             device

positional arguments:
  device

options:
  -h, --help            show this help message and exit
  --snapshot SNAPSHOT
  --allow-removals
  --use-env-credentials
                        Use TIDEMARK_USER / TIDEMARK_PASS (or prompt) instead
                        of the credential store for this command.
```

## tidemark restore-apply

```
usage: tidemark restore-apply [-h] [--snapshot SNAPSHOT] --plan-hash PLAN_HASH
                              --confirm CONFIRM [--ack ACK] [--allow-removals]
                              [--acknowledge-unverified ACKNOWLEDGE_UNVERIFIED]
                              [--use-env-credentials]
                              device

positional arguments:
  device

options:
  -h, --help            show this help message and exit
  --snapshot SNAPSHOT
  --plan-hash PLAN_HASH
  --confirm CONFIRM
  --ack ACK
  --allow-removals
  --acknowledge-unverified ACKNOWLEDGE_UNVERIFIED
  --use-env-credentials
                        Use TIDEMARK_USER / TIDEMARK_PASS (or prompt) instead
                        of the credential store for this command.
```

## tidemark restore resolve

```
usage: tidemark restore resolve [-h] --note NOTE attempt_id

positional arguments:
  attempt_id

options:
  -h, --help   show this help message and exit
  --note NOTE  What did you check on the device?
```

