# Collecting show commands: `axlib collect`

`axlib collect` logs in to many devices at once, runs a list of show commands
on each one, and saves one text file per device. `axlib parse` and
`axlib parse diff` read those files as they are. Use it to record the state of
the network before a maintenance window and again after it, then read only
what changed.

karvi is another way to collect. [Collect or karvi?](#collect-or-karvi) says
when each one fits.

## A maintenance window from start to finish

List the devices in one file and the commands in another, one per line:

```console
$ cat hosts.txt
# Devices in change chg-4411
sw1
rtr1
$ cat checks.txt
show cdp neighbors
show ip arp
```

Collect before the work:

```console
$ axlib collect -p cisco_ios -o before --hosts hosts.txt --commands checks.txt
sw1: 2 commands -> before/sw1.txt
rtr1: 2 commands -> before/rtr1.txt
2 devices: 2 collected, 0 failed
```

Do the work. Then collect again into a new directory, and compare:

```console
$ axlib collect -p cisco_ios -o after --hosts hosts.txt --commands checks.txt
sw1: 2 commands -> after/sw1.txt
rtr1: 2 commands -> after/rtr1.txt
2 devices: 2 collected, 0 failed
$ axlib parse diff -p cisco_ios before after
rtr1: show cdp neighbors
  - local_interface=GigabitEthernet0/0/1 neighbor_name=core1
  + local_interface=GigabitEthernet0/0/2 neighbor_name=core1
rtr1: show ip arp
  - ip_address=10.0.0.1 interface=GigabitEthernet0/0/1
  - ip_address=10.0.0.2 interface=GigabitEthernet0/0/1
  + ip_address=10.0.0.5 interface=GigabitEthernet0/0/2
  + ip_address=10.0.0.6 interface=GigabitEthernet0/0/2
sw1: show cdp neighbors
  - local_interface=GigabitEthernet1/0/5 neighbor_name=ap-lobby.example.net
sw1: show ip arp
  + ip_address=10.30.0.112 interface=Vlan30
4 commands compared: 4 changed, 0 only before, 0 only after, 0 unchanged
```

The change moved rtr1's link to core1 from one port to another, and the
report shows that. It also shows something nobody planned: sw1 lost the
access point on GigabitEthernet1/0/5. That is the line to act on before the
window closes. [What to look for in each
table](KARVI.md#what-to-look-for-in-each-table) helps you read the rest.

Before the first collection on a host, do three things, each described below:
[install the extra](#install), [store your login](#credentials), and [add the
devices' host keys](#host-keys).

## Install

```bash
uv add 'axlib[collect,textfsm]'
```

The `collect` extra installs [netmiko](https://github.com/ktbyers/netmiko),
which handles the SSH session and each vendor's prompts and paging. The
`textfsm` extra is for `axlib parse`. On a shared server,
`sudo ./install.sh --with-collect --with-textfsm` installs both for everyone
(see [Install](INSTALL.md)).

## Command line

```text
axlib collect -o DIR [-p PLATFORM] [--hosts FILE] [-c COMMAND ...]
              [--commands FILE] [options] [HOST ...]
```

The same command is available as `axlib-collect` and `python -m axlib.collect`.

| Option | Meaning |
| --- | --- |
| `HOST ...` | Device names or addresses. |
| `--hosts FILE` | Read more devices from a file, one per line. `-` reads standard input. |
| `-c`, `--command COMMAND` | A show command to run. Repeat it for more. |
| `--commands FILE` | Read more commands from a file, one per line. |
| `-p`, `--platform` | The devices' platform, such as `cisco_ios`. Default: the platform `axlib parse` uses (see [Platforms](#platforms)). |
| `-o`, `--output DIR` | The directory for the files (required). It is created when missing. |
| `--service NAME` | The credential record to use (see [Credentials](#credentials)). |
| `--port N` | SSH port (default 22). |
| `--workers N` | Devices to collect from at the same time (default 10). |
| `--timeout SECONDS` | The longest wait for one command's output (default 60). Raise it for long output such as `show tech-support`. |
| `--accept-new-host-keys` | For this run, accept the key of a device that is not in `known_hosts` (see [Host keys](#host-keys)). |
| `--json` | Print the report as JSON on standard output instead of one line per device. |

In both kinds of file, blank lines and lines that start with `#` are ignored.
A device named twice is collected once. A device name can't hold a `/` or a
space, or start with `.` or `-`, because it names a file. A connection attempt
gives up after 10 seconds.

Only show commands are accepted: `show`, `display`, and their abbreviations,
such as `sh ip int br`. Anything else stops the run before any login. This
check guards against a slip, such as a `reload` left in a command file. It
does not guard against someone who means harm: on some platforms
`show ... | redirect` writes a file on the device, and NX-OS runs both commands
of `show clock ; reload`. On platforms with a Unix shell, such as `linux` and
`vyos`, write `show` in full: `sh` is refused, because it runs a script there.

### Platforms

The platform is netmiko's name for the operating system, and ntc-templates
uses the same names: `cisco_ios` (also for IOS XE), `cisco_xr`, `cisco_nxos`,
`arista_eos`, `juniper_junos`. Give `axlib parse` the same name later.

Without `-p`, the platform is the one `axlib parse` uses:
`AXLIB_TEXTFSM_PLATFORM`, else `platform` in the `[textfsm]` table of
`axlib.toml` (see [Settings](PARSING.md#settings)).

### One run per platform and role

One run has one platform and one command list. A router rejects `show mac
address-table`, and IOS XR spells many commands its own way, so give each
kind of device its own run. Runs for different devices on the same platform can
share a directory, but keep platforms apart, because `axlib parse` takes one
platform per run:

```bash
CHG=chg-4411
axlib collect -p cisco_ios -o $CHG/before/cisco_ios --hosts switches.txt --commands checks/switches.txt
axlib collect -p cisco_ios -o $CHG/before/cisco_ios --hosts routers.txt --commands checks/routers.txt
axlib collect -p cisco_xr -o $CHG/before/cisco_xr --hosts core.txt --commands checks/core-xr.txt
```

`examples/karvi/checks` holds these three command lists.

## What the files look like

Each device has one file, `DIR/HOST.txt`, named as you gave the device. It
reads like a session log: the device's own prompt and the command on one
line, the output, and a blank line. The file ends with a bare prompt:

```text
rtr1#show cdp neighbors
Capability Codes: R - Router, T - Trans Bridge, B - Source Route Bridge
...
Total cdp entries displayed : 2

rtr1#show ip arp
Protocol  Address          Age (min)  Hardware Addr   Type   Interface
Internet  10.0.0.1               12   0c75.bd61.0a01  ARPA   GigabitEthernet0/0/1
...

rtr1#
```

`axlib parse` finds the commands and the device name from the prompts, so it
needs no `--marker`. When `axlib parse` would not recognize a device's prompt,
such as `[admin@fw1 ~]$`, the file has one made from the name you gave, such as
`fw1#`.

Three rules keep a collection trustworthy:

- **A collection never mixes with an older one.** All the files are checked
  before any login. If one of them exists, nothing is tried and the exit
  status is 2. Use a new directory for each collection.
- **A device's file is complete or absent.** It is written only when the output
  of every command was read. A device that fails part way gets no file, and
  the report says why. `axlib parse diff` then lists that device's commands as
  `only before` or `only after`. There is one rare exception. A command ends
  when the device shows its prompt and then nothing more. If a log holds a line
  with only that prompt, and the device pauses right after it, the output is cut
  there.
- **A rejected command stays visible.** When a device answers a command with
  an error such as `% Invalid input`, or the AAA server doesn't allow it
  (`Command authorization failed`), its file keeps that text, and the
  report names the command. The other commands are unaffected, but the exit
  status is 1. Act on it then: `axlib parse` may not warn you later, because
  some templates read the error text as an empty table.

## Credentials

The username, password, and enable secret come from `ax.getkeys()`, like those
of every axlib script: `NETUSER`, `NETPASS`, and `NETENABLE` first, then the
credential stores. There is no password option and no prompt. Check what
axlib finds before the first run:

```bash
axlib credentials network
```

By default the record is the one named by `$USER`, then the shared service.
`--service NAME` selects another record. Without a username and a password,
nothing is tried and the exit status is 2. [Credentials](CREDENTIALS.md)
explains how to store a login.

When the record has an enable secret and the login is not already privileged,
`axlib collect` enters enable mode as part of the login. If the device refuses
the secret, that device fails. On a Linux platform, such as `cumulus_linux`, enable mode is
`sudo -s`.

Login is by password only. SSH keys and the SSH agent are not used. A device
that offers only keyboard-interactive login works too, as long as it asks for
one thing, the password. A login that also asks for a one-time code fails.
OpenSSH servers work this way, but some others close the connection when the
client changes to keyboard-interactive. The report then says
`keyboard-interactive login failed`, although the password may be right. Turn on
the password method on such a device, or use karvi.

### The guard against account lockout

A wrong password sent to ten devices at once can lock the account on the AAA
server. So `axlib collect` logs in to one device at a time until a device
accepts the login, and only then starts the others in parallel. If a device
rejects the login first, the run stops there and reports the other devices as
not tried. A device that can't be reached, or whose host key is refused, was not
given the password, so the next one is tried.

Some devices close the connection instead of answering a wrong password, and
some ask for the login again inside the session. So, until a login is accepted,
the run also stops at a device that fails in any other way before it shows its
prompt. A wrong `--platform` stops it too. One device can still receive a wrong
password more than once: a wireless controller (`cisco_wlc`) that asks three
times gets it three times.

```console
$ axlib collect -p cisco_ios -o before -c 'show ip arp' sw1 rtr1 sw3
sw1: login rejected: Authentication failed.
rtr1: not tried: sw1 did not accept the login
sw3: not tried: sw1 did not accept the login
3 devices: 0 collected, 1 failed, 2 not tried
```

The enable secret is part of the login here, because an AAA server can count a
wrong one too. A device that refuses it first also stops the run. If the first
device logs you in privileged already, it doesn't test the secret.

After the first accepted login, a device that rejects it fails alone.

## Host keys

A device's host key proves that you are talking to the device, not to someone
in between who wants your password. `axlib collect` checks it before it sends
the password, against `~/.ssh/known_hosts`, the file `ssh` uses.

A device whose key isn't there fails. To add the keys of new devices:

```bash
ssh-keyscan -f hosts.txt > new-keys      # fetch each device's key
ssh-keygen -lf new-keys                  # print the fingerprints
```

`ssh-keyscan` believes whoever answers, so **compare before you trust**. Check
each fingerprint, or the key itself, against a source other than this network
path: the device's console (`show ip ssh` prints the key on Cisco IOS, and
`show ssh key` prints the fingerprint on NX-OS) or your build records. Then
add the keys:

```bash
cat new-keys >> ~/.ssh/known_hosts
```

For one device, `ssh sw1` does the same: it shows the fingerprint and asks
before it stores the key.

Five details decide whether a key is found:

- **The name must be the one you collect with.** `sw1`, `sw1.example.net`, and
  `192.0.2.11` are three names, each with its own line.
- **Names in the file must be in lower case,** as `ssh` and `ssh-keyscan` write
  them. `axlib collect` changes the name you give to lower case.
- **Another port has its own line,** `[sw1]:2222`. Run `ssh-keyscan -p 2222`.
- **`~/.ssh/config` is not read,** so an alias defined there doesn't work.
- **Only your own file is read,** not `/etc/ssh/ssh_known_hosts`.

`ssh` accepts more than that in the file. When a line names a device by a pattern
such as `*.example.net`, in upper case, or with an old key type such as
`ssh-dss`, `axlib collect` can't compare the key. It fails that device with the
line's number, also with `--accept-new-host-keys`, until the file has a line for
exactly that device. A line that starts with `@cert-authority` or `@revoked`
stops every run, because host certificates are not supported. Collect from an
account whose `known_hosts` has no such line.

### Accepting new keys for one run

`--accept-new-host-keys` accepts a key that is not in `known_hosts`, for this
run only. It stores nothing, so the next run checks again. Use it in a lab,
or on a network you trust, because the password goes to whoever answers.

It still refuses a key that **changed**: one that differs from the key in
`known_hosts`. A changed key means that the device was replaced or its key was
made again, or that something else answers at its address. Find out which.
Then remove the old key with `ssh-keygen -R sw1` and add the new one.

## Exit status

| Status | Meaning |
| --- | --- |
| 0 | Every device was collected, and no command was rejected. |
| 1 | At least one device failed or was not tried, a device rejected a command, or the report could not be printed. The collection goes on when its output is closed, as in `axlib collect ... \| head`. |
| 2 | Nothing was tried: a mistake on the command line, netmiko not installed, no credentials, or a file that already exists. |
| 130 | You pressed Ctrl+C. Devices not started were canceled, and files already written were kept. The command can take about 10 seconds to end if it is still waiting for an address that does not answer. Press Ctrl+C again to end it at once. |

The line for each collected device goes to standard output as the device
finishes. Problems and the summary go to standard error:

```console
$ axlib collect -p cisco_ios -o before -c 'show ip arp' -c 'show mac address-table' sw1 rtr1 sw9
sw1: 2 commands -> before/sw1.txt
sw9: cannot connect: timed out
rtr1: 2 commands -> before/rtr1.txt
rtr1: rejected: show mac address-table
3 devices: 2 collected, 1 failed, 1 command rejected
```

### JSON report

`--json` prints one object with the commands and one entry per device. The
`status` is `collected`, `failed`, or `not-tried`:

```json
{
  "commands": ["show ip arp", "show mac address-table"],
  "devices": [
    {"host": "sw1", "status": "collected", "file": "before/sw1.txt", "rejected": [], "error": null},
    {"host": "rtr1", "status": "collected", "file": "before/rtr1.txt", "rejected": ["show mac address-table"], "error": null},
    {"host": "sw9", "status": "failed", "file": null, "rejected": [], "error": "cannot connect: timed out"}
  ]
}
```

A device that failed has no file, so a second run can add it to the same
collection:

```bash
axlib collect -p cisco_ios -o before --hosts hosts.txt --commands checks.txt --json > report.json
jq -r '.devices[] | select(.status != "collected") | .host' report.json > retry.txt
axlib collect -p cisco_ios -o before --hosts retry.txt --commands checks.txt
```

## Python API

```python
import axlib as ax
from axlib.collect import Login, collect

user, password, enable = ax.getkeys()
report = collect(
    ["sw1", "rtr1"],
    ["show cdp neighbors", "show ip arp"],
    platform="cisco_ios",
    output_dir="before",
    login=Login(user, password, enable),
)
for result in report.failed:
    print(result.host, result.error)
```

- `collect()` takes the options of the command line as keyword arguments:
  `port`, `workers`, `timeout`, and `accept_new_host_keys`. Without
  `platform` it uses the one `axlib parse` uses. `on_result` is a function that
  gets each device's result as soon as it is known.
- It returns a `CollectReport`. `report.ok` is true when every device was
  collected and no command was rejected. `report.results` lists every device
  in the order you gave them, and `report.failed` those without a file.
  `report.to_dict()` gives the JSON form.
- Each `DeviceResult` has `host`, `status`, `path` (the file, or `None`),
  `rejected` (the commands the device rejected), and `error`.
- A device that fails is in the report. It doesn't raise. `CollectError` means
  that nothing was tried, and its subclass `CollectDependencyError` that
  netmiko is not installed.
- `Login` leaves the password and the enable secret out of its `repr`, so
  printing or logging it is safe.

## Collect or karvi?

Both log in to many devices, run your commands, and save one file per device
that `axlib parse` reads. Use `axlib collect` for a quick before-and-after check
from a host where axlib already works. Use karvi for a large or regular
collection.

| | `axlib collect` | karvi |
| --- | --- | --- |
| Install | The `collect` extra of axlib | A program of its own |
| Choose devices | Names on the command line or in a file | The same, or by site, group, or platform from its inventory |
| Commands | Show commands only | Any command |
| Credentials | One record from `ax.getkeys()` for the whole run | Its own credential settings, which can differ by device |
| Login | Password | SSH key or password |
| New host key | Refused, unless you accept it for one run | Accepted and stored by default; a stricter policy is a setting |
| Existing files | Refused: each collection needs a new directory | Replaced, one device at a time, when the device answered |
| Parse the files | No `--marker` | `--marker`, given in [KARVI.md](KARVI.md#step-2-parse-with-axlib) |
| Record of the run | The report | A job folder with every command, a summary, and a list of failed devices for a rerun |
| Nightly collection | Not its purpose | `karvi crun`, with a command list per platform and ready-made timer, cron, and git-commit examples |
| From Python | `collect()` | Run the program |

[Collecting with karvi, parsing with axlib](KARVI.md) follows the same kind of
change with karvi. You can compare a karvi collection with one from
`axlib collect`: give `axlib parse diff` karvi's `--marker`, which doesn't
affect the other files. The two pair up when karvi's file name (`sw1`) equals the
name in the device's prompt.

## Security

- **Treat the files as confidential.** A saved `show running-config` holds
  password hashes, SNMP communities, and keys. Even neighbor tables describe
  your network. Your umask sets who can read the files, so run `umask 077`
  before you collect:

  ```bash
  umask 077
  axlib collect -p cisco_ios -o before --hosts hosts.txt -c 'show running-config'
  ```

  Delete the files when the change is closed, and keep them out of a public
  repository.
- **Your password stays out of the output.** It is not in the files, the
  messages, or the JSON report, and no session log is written.
- **The show-command check is a guard against slips.** What a login may do is
  decided on the device or the AAA server. For collection, use an account
  that can only read, if you have one.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `netmiko is not installed` | Run `uv add 'axlib[collect]'`. On a shared server, an administrator runs `sudo ./install.sh --with-collect`. |
| `no network username or password` | Run `axlib credentials network`, with the same `--service` if you gave one. Then see [Credentials](CREDENTIALS.md). Under cron, `$USER` may be unset, so give `--service`. |
| `... exists already` | Collect into a new directory. To add only the devices that failed, see [JSON report](#json-report). |
| `cannot connect` | The name doesn't resolve, the address doesn't answer, or something blocks the SSH port. Try `ssh HOST` from the same host. |
| `cannot connect: Incompatible ssh peer` | The device's SSH is too old: it offers only SHA-1 algorithms, which paramiko no longer has. Upgrade the device, or use karvi with an `ssh-algorithms-profile`. |
| `unknown host key` | Add it as described in [Host keys](#host-keys). If `ssh` already knows the device, check that you use the same name. |
| `cannot check the host key` | The named line of `~/.ssh/known_hosts` covers the device in a way `axlib collect` can't compare. Add a line for exactly that device. See [Host keys](#host-keys). |
| `known_hosts has a line that paramiko cannot read`, or `cannot read ~/.ssh/known_hosts` | A line is damaged, has two spaces between its fields, or starts with `@cert-authority` or `@revoked`. See [Host keys](#host-keys). |
| `host key changed` | Find out why before you do anything else. See [Accepting new keys for one run](#accepting-new-keys-for-one-run). |
| `login rejected`, and the other devices `not tried` | The password is wrong or expired, or that device doesn't know the account. Test one device with `ssh`, or the account with [`axlib radius`](RADIUS.md). Put a device you know accepts the login first. |
| `login failed: ...` | The connection ended after the device may have been given the password. Some devices do that when the password is wrong. Test that device with `ssh`. |
| `connected, but no ... prompt` | The device is of another platform, so check `--platform`. Or it asks for the login again inside the session, and the password is wrong. |
| `cannot enter enable mode` | The enable secret in the record is wrong, or the device took more than about 10 seconds to check it. Update `netenable`, or remove it if the account logs in privileged. |
| `timed out while running ...` | Raise `--timeout`. That doesn't help a device that takes more than 10 seconds to show the command it was given. |
| `rejected: ...` | The command doesn't exist on that platform or model, or the account may not run it. Give that kind of device its own command list, or allow the command on the AAA server. |
| `axlib parse` finds a device under another name | It uses the name in the device's prompt, not the name you collected with. |

## See also

- [Parsing show commands](PARSING.md): every option of `axlib parse` and
  `axlib parse diff`.
- [Collecting with karvi, parsing with axlib](KARVI.md): the same work with
  karvi, and what to look for in each table.
- [Credentials](CREDENTIALS.md): where `ax.getkeys()` finds your login.
