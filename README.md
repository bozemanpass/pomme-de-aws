# pomme-de-aws

`pomme` is a small CLI for renting Apple Macs on AWS EC2 for iOS development and CI, and for
switching them off properly when they're not in use.

## How EC2 Mac billing works

- AWS bills the **Dedicated Host** (a physical Mac mini), not the instance. Billing runs the whole
  time the host is allocated, even if the instance is stopped or terminated.
- Apple's licence imposes a **24-hour minimum** per host allocation.
- Hibernation isn't supported. Stopping doesn't save money while you hold the host.

The only way to stop paying is to **release the host**. `pomme` does that without losing your
setup: `park` saves the disk as an image (AMI), terminates the instance and releases the host.
`up` allocates a host and restores the image. While parked you pay only for snapshot storage
(a few dollars a month).

Approximate prices (check current AWS pricing): M1 `mac2.metal` about $0.65/hour, so about
$16/day or $470/month if left allocated. M2 Pro `mac2-m2pro.metal` is about $1.56/hour.

Because of the 24-hour minimum, parking pays off for gaps longer than a day (weekends, idle
weeks). If you'll be back tomorrow, `pomme park --keep-host` (or just leave it running) costs
the same. A host that hasn't been released is reused by the next `pomme up`.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```sh
uv tool install .        # puts `pomme` on your PATH (re-run with --force after updates)
```

## AWS access (one time)

1. In IAM, create a user (e.g. `pomme-de-aws`) with no console access. Add the inline policy in
   [`iam-policy.json`](iam-policy.json). It allows creating resources only in us-west-2, and
   stopping, terminating, releasing or deleting only resources tagged `pomme:managed=true`.
2. Create an access key for that user, then: `aws configure --profile pomme` (region `us-west-2`).
3. Check the Mac host quota: Service Quotas → Amazon EC2 → "Running Dedicated mac2 Hosts"
   (`pomme init` prints it). It must be at least 1. Ask for an increase if not; approval can take a while.

## First-time setup

```sh
pomme init --profile pomme       # SSH key, security group (SSH from this network only), settings
pomme up                         # allocate an M1 host and start fresh macOS (15-30 min)
pomme bootstrap                  # grow disk, Homebrew, xcodes, Screen Sharing, ec2-user password, auto-login
pomme ssh -- sudo reboot         # so automatic login takes effect
pomme xcode                      # Xcode + iOS Simulator; asks for your Apple ID and 2FA code
pomme vnc                        # desktop over an SSH tunnel; then open Xcode → Settings → Accounts
```

Settings are saved in `~/.config/pomme/config.toml`, including `profile`, `region`,
`instance_type`, disk size and allowed networks. `pomme init` makes a dedicated SSH key,
`~/.ssh/pomme-de-aws`.

Notes:

- SSH (port 22) is the only port open, and only from the networks in `allowed_cidrs`.
  Screen Sharing goes through the SSH tunnel. If the office IP changes, run `pomme allow-ip`.
- From WSL, point a Windows VNC client (e.g. TightVNC or RealVNC Viewer) at `localhost:5900`.
  Use `pomme vnc --port 5901` if 5900 is taken.
- Signing into your Apple ID in Xcode (for code signing) is the one step that needs the GUI.
  For CI, App Store Connect API keys or fastlane `match` avoid it.
- The IP address changes on every `up`; `pomme status` shows it.

## Day to day

```sh
pomme up            # back to where you left off
pomme status        # hosts (with cost so far and when releasable), instances/IPs, parked images
pomme park          # save + terminate + release the host (if past the 24h minimum)
pomme release       # release a host later, once the 24h minimum has passed
pomme release --wait   # ...or leave this running and it will release it as soon as allowed
```

`pomme status` also warns about any Mac host in the region that `pomme` doesn't manage, since
it would still be billing.

Use `-m NAME` for more than one machine (default `dev`), e.g. `pomme up -m ci`. Use
`pomme up --type mac2-m2pro.metal` (or set `instance_type`) for a faster Mac. A parked image
restores onto any Apple Silicon type whose hardware supports the image's macOS version. `park` keeps the 2 newest images per machine (`keep_images`).
`pomme destroy` deletes a machine without saving it.

## GitHub Actions runner

```sh
pomme runner install --repo OWNER/REPO     # or --org ORG; token fetched with your `gh` login
pomme runner status
pomme runner remove --repo OWNER/REPO
```

In a workflow: `runs-on: [self-hosted, macOS, pomme-dev]`. The runner runs as a login service,
so it needs the automatic login set up by `pomme bootstrap`. Its registration is saved with the
parked image, so it comes back online after `pomme up`.

- Jobs queue while the machine is parked. GitHub deletes a self-hosted runner that has been
  offline for 14 days; after that, run `runner install` again.
- Don't use a self-hosted runner on a public repository: pull requests from forks could run code on it.
- Dev work and CI on the same Mac compete for CPU and share state (simulators, DerivedData).
  A second machine (`-m ci`) avoids that.

## Limitations

- No physical iPhone can be attached to an EC2 Mac. Use it for builds, simulators, tests, and
  archive/TestFlight uploads; debug on a device with a local Mac.
- Uses the default VPC of the region.
- Mac host capacity sometimes runs out. `up` tries every zone in the region and tells you if none
  has one.
- After an instance stops or terminates, AWS wipes the host before it can be used again. That
  can take an hour or more. `up` and `release --wait` wait for it.
