"""pomme: create, park and restore EC2 Mac machines.

An EC2 Mac "machine" here is three things, all tagged pomme:machine=<name>:
  * a Dedicated Host (the physical Mac; this is what AWS bills, 24h minimum)
  * an instance running on that host
  * parked images (AMIs) holding the disk while the machine is switched off
"""

import argparse
import datetime as dt
import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, ProfileNotFound

from . import config as cfgmod

TAG_MANAGED = "pomme:managed"
TAG_MACHINE = "pomme:machine"
MIN_HOST_HOURS = 24
ACTIVE_HOST_STATES = ["available", "pending", "under-assessment", "permanent-failure"]
LIVE_INSTANCE_STATES = ["pending", "running", "stopping", "stopped", "shutting-down"]
SCRIPTS = Path(__file__).parent / "scripts"

# Approximate on-demand Dedicated Host prices (USD/hour, us-east-1/us-west-2). Estimates only:
# check https://aws.amazon.com/ec2/dedicated-hosts/pricing/ and set hourly_rate to override.
APPROX_HOURLY = {
    "mac1.metal": 1.083,
    "mac2.metal": 0.65,
    "mac2-m2.metal": 0.878,
    "mac2-m2pro.metal": 1.56,
}

FIRST_BOOT_USER_DATA = """#!/bin/bash
# pomme-de-aws: grow the APFS container to fill the EBS root volume.
PDISK=$(diskutil list physical external | head -n1 | cut -d' ' -f1)
APFSCONT=$(diskutil list physical external | grep Apple_APFS | tr -s ' ' | cut -d' ' -f8)
yes | sudo diskutil repairDisk "$PDISK"
sudo diskutil apfs resizeContainer "$APFSCONT" 0
"""


class Fail(Exception):
    pass


# ---------------------------------------------------------------- helpers

def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def fmt_time(t: dt.datetime) -> str:
    return t.astimezone().strftime("%Y-%m-%d %H:%M %Z")


def tag_dict(resource: dict) -> dict:
    return {t["Key"]: t["Value"] for t in resource.get("Tags", [])}


def poll(desc: str, fn, timeout_s: int, interval_s: int = 20):
    """Call fn() until it returns something truthy, printing progress."""
    start = time.monotonic()
    print(f"{desc} ", end="", flush=True)
    while True:
        result = fn()
        if result:
            print(f" done ({(time.monotonic() - start) / 60:.0f} min)", flush=True)
            return result
        if time.monotonic() - start > timeout_s:
            print(flush=True)
            raise Fail(f"Gave up after {timeout_s // 60} minutes: {desc}")
        print(".", end="", flush=True)
        time.sleep(interval_s)


def confirm(message: str, assume_yes: bool) -> None:
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise Fail(f"{message}\nNot running interactively: pass --yes to proceed.")
    if input(f"{message} [y/N] ").strip().lower() not in ("y", "yes"):
        raise Fail("Cancelled.")


def my_public_ip() -> str:
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as r:
        return r.read().decode().strip()


class Ctx:
    def __init__(self, args):
        self.cfg = cfgmod.load()
        if getattr(args, "profile", None):
            self.cfg["profile"] = args.profile
        if getattr(args, "region", None):
            self.cfg["region"] = args.region
        self.explicit_machine = getattr(args, "machine", None)
        self.name = self.explicit_machine or self.cfg["default_machine"]
        self.session = boto3.Session(profile_name=self.cfg["profile"] or None,
                                     region_name=self.cfg["region"])
        self.ec2 = self.session.client("ec2")

    def tags(self, name: str | None = None) -> list[dict]:
        name = name or self.name
        return [{"Key": "Name", "Value": f"pomme-{name}"},
                {"Key": TAG_MANAGED, "Value": "true"},
                {"Key": TAG_MACHINE, "Value": name}]

    def hourly_rate(self, instance_type: str) -> float | None:
        if self.cfg["hourly_rate"] and instance_type == self.cfg["instance_type"]:
            return float(self.cfg["hourly_rate"])
        return APPROX_HOURLY.get(instance_type)


# ---------------------------------------------------------------- AWS lookups

def default_vpc(ctx: Ctx) -> str:
    vpcs = ctx.ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
    if not vpcs:
        raise Fail(f"No default VPC in {ctx.cfg['region']}. (This tool currently relies on it.)")
    return vpcs[0]["VpcId"]


def default_subnets(ctx: Ctx, vpc_id: str) -> dict[str, str]:
    subnets = ctx.ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]},
                                                {"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
    return {s["AvailabilityZone"]: s["SubnetId"] for s in subnets}


def find_security_group(ctx: Ctx, vpc_id: str) -> dict | None:
    groups = ctx.ec2.describe_security_groups(Filters=[
        {"Name": "group-name", "Values": [ctx.cfg["security_group"]]},
        {"Name": "vpc-id", "Values": [vpc_id]}])["SecurityGroups"]
    return groups[0] if groups else None


def machine_hosts(ctx: Ctx, name: str | None) -> list[dict]:
    hosts = []
    for page in ctx.ec2.get_paginator("describe_hosts").paginate(
            Filters=[{"Name": "state", "Values": ACTIVE_HOST_STATES}]):
        hosts += page["Hosts"]
    return [h for h in hosts if tag_dict(h).get(TAG_MANAGED) == "true"
            and (not name or tag_dict(h).get(TAG_MACHINE) == name)]


def machine_instances(ctx: Ctx, name: str | None) -> list[dict]:
    filters = [{"Name": "instance-state-name", "Values": LIVE_INSTANCE_STATES},
               {"Name": f"tag:{TAG_MANAGED}", "Values": ["true"]}]
    if name:
        filters.append({"Name": f"tag:{TAG_MACHINE}", "Values": [name]})
    out = []
    for page in ctx.ec2.get_paginator("describe_instances").paginate(Filters=filters):
        for r in page["Reservations"]:
            out += r["Instances"]
    return out


def machine_images(ctx: Ctx, name: str | None) -> list[dict]:
    """Parked images, newest first."""
    filters = [{"Name": f"tag:{TAG_MANAGED}", "Values": ["true"]}]
    if name:
        filters.append({"Name": f"tag:{TAG_MACHINE}", "Values": [name]})
    images = ctx.ec2.describe_images(Owners=["self"], Filters=filters)["Images"]
    return sorted(images, key=lambda i: i["CreationDate"], reverse=True)


def describe_instance(ctx: Ctx, instance_id: str) -> dict:
    return ctx.ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]


def describe_host(ctx: Ctx, host_id: str) -> dict:
    return ctx.ec2.describe_hosts(HostIds=[host_id])["Hosts"][0]


def instance_arch(ctx: Ctx, instance_type: str) -> str:
    try:
        info = ctx.ec2.describe_instance_types(InstanceTypes=[instance_type])["InstanceTypes"][0]
    except ClientError as e:
        raise Fail(f"Unknown instance type {instance_type!r}: {e}")
    return info["ProcessorInfo"]["SupportedArchitectures"][0]  # arm64_mac or x86_64_mac


def base_macos_image(ctx: Ctx, arch: str) -> dict:
    version = str(ctx.cfg["macos_version"]).strip()
    pattern = f"amzn-ec2-macos-{version}.*" if version else "amzn-ec2-macos-*"
    images = ctx.ec2.describe_images(Owners=["amazon"], Filters=[
        {"Name": "name", "Values": [pattern]},
        {"Name": "architecture", "Values": [arch]},
        {"Name": "state", "Values": ["available"]}])["Images"]
    images = [i for i in images if "beta" not in i["Name"].lower()]
    if not images:
        raise Fail(f"No AWS macOS image matches {pattern} for {arch} in {ctx.cfg['region']}.")
    return max(images, key=lambda i: i["CreationDate"])


def current_ip(ctx: Ctx) -> str:
    for inst in machine_instances(ctx, ctx.name):
        if inst["State"]["Name"] == "running" and inst.get("PublicIpAddress"):
            return inst["PublicIpAddress"]
    raise Fail(f"Machine {ctx.name!r} is not running. Start it with: pomme up -m {ctx.name}")


def releasable_at(host: dict) -> dt.datetime:
    return host["AllocationTime"] + dt.timedelta(hours=MIN_HOST_HOURS)


# ---------------------------------------------------------------- ssh

def ssh_cmd(ctx: Ctx, ip: str, *opts: str) -> list[str]:
    cfgmod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return ["ssh", "-i", str(Path(ctx.cfg["ssh_key"]).expanduser()),
            "-o", f"UserKnownHostsFile={cfgmod.KNOWN_HOSTS}",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=30",
            *opts, f"{ctx.cfg['ssh_user']}@{ip}"]


def run_remote_script(ctx: Ctx, script: str, args: list[str]) -> None:
    ip = current_ip(ctx)
    remote = f"/tmp/pomme-{script}"
    with open(SCRIPTS / script, "rb") as f:
        subprocess.run(ssh_cmd(ctx, ip) + [f"cat > {remote}"], stdin=f, check=True)
    cmd = " ".join(["bash", remote] + [shlex.quote(a) for a in args])
    rc = subprocess.run(ssh_cmd(ctx, ip, "-t") + [cmd]).returncode
    if rc != 0:
        raise Fail(f"{script} failed on the Mac (exit {rc}).")


# ---------------------------------------------------------------- init / allow-ip

def set_ssh_rules(ctx: Ctx, sg: dict, cidrs: list[str]) -> None:
    existing = set()
    for perm in sg.get("IpPermissions", []):
        if perm.get("IpProtocol") == "tcp" and perm.get("FromPort") == 22:
            existing |= {r["CidrIp"] for r in perm.get("IpRanges", [])}
    remove, add = existing - set(cidrs), set(cidrs) - existing
    if remove:
        ctx.ec2.revoke_security_group_ingress(GroupId=sg["GroupId"], IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "IpRanges": [{"CidrIp": c} for c in sorted(remove)]}])
    if add:
        ctx.ec2.authorize_security_group_ingress(GroupId=sg["GroupId"], IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "IpRanges": [{"CidrIp": c, "Description": "pomme-de-aws"} for c in sorted(add)]}])
    print(f"SSH allowed from: {', '.join(sorted(cidrs))}")


def cmd_init(ctx: Ctx, args) -> None:
    cfg = ctx.cfg
    if args.instance_type:
        cfg["instance_type"] = args.instance_type
    if args.volume_size:
        cfg["volume_size_gb"] = args.volume_size
    ident = ctx.session.client("sts").get_caller_identity()
    print(f"AWS account {ident['Account']}, region {cfg['region']}, as {ident['Arn']}")

    # SSH key: a dedicated one, created locally if missing, imported into EC2.
    key = Path(cfg["ssh_key"]).expanduser()
    if not key.exists():
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "pomme-de-aws", "-f", str(key)], check=True)
    try:
        ctx.ec2.describe_key_pairs(KeyNames=[cfg["key_name"]])
        print(f"Key pair {cfg['key_name']} already in EC2.")
    except ClientError as e:
        if e.response["Error"]["Code"] != "InvalidKeyPair.NotFound":
            raise
        ctx.ec2.import_key_pair(KeyName=cfg["key_name"], PublicKeyMaterial=Path(f"{key}.pub").read_bytes(),
                                TagSpecifications=[{"ResourceType": "key-pair", "Tags": ctx.tags("shared")}])
        print(f"Imported {key}.pub as key pair {cfg['key_name']}.")

    # Security group in the default VPC: SSH only, from the office.
    vpc = default_vpc(ctx)
    sg = find_security_group(ctx, vpc)
    if not sg:
        gid = ctx.ec2.create_security_group(
            GroupName=cfg["security_group"], VpcId=vpc,
            Description="pomme-de-aws Mac machines: SSH from office only",
            TagSpecifications=[{"ResourceType": "security-group", "Tags": ctx.tags("shared")}])["GroupId"]
        print(f"Created security group {gid}.")
        sg = find_security_group(ctx, vpc)
    cidrs = args.cidr or cfg["allowed_cidrs"] or [f"{my_public_ip()}/32"]
    set_ssh_rules(ctx, sg, cidrs)
    cfg["allowed_cidrs"] = cidrs
    cfgmod.save(cfg)
    print(f"Saved settings to {cfgmod.CONFIG_FILE}")
    show_quota(ctx, cfg["instance_type"])


def show_quota(ctx: Ctx, instance_type: str) -> None:
    family = instance_type.split(".")[0]
    try:
        sq = ctx.session.client("service-quotas")
        for page in sq.get_paginator("list_service_quotas").paginate(ServiceCode="ec2"):
            for q in page["Quotas"]:
                if q["QuotaName"].lower() == f"running dedicated {family} hosts":
                    n = int(q["Value"])
                    print(f"Quota '{q['QuotaName']}': {n}")
                    if n < 1:
                        print("  You need a quota increase (Service Quotas console) before `pomme up` can work.")
                    return
        print(f"(No 'Running Dedicated {family} Hosts' quota found; it may still be at its default.)")
    except (ClientError, BotoCoreError) as e:
        print(f"(Could not check the host quota: {e})")


def cmd_allow_ip(ctx: Ctx, args) -> None:
    cidrs = args.cidr or [f"{my_public_ip()}/32"]
    if args.add:
        cidrs = sorted(set(ctx.cfg["allowed_cidrs"]) | set(cidrs))
    sg = find_security_group(ctx, default_vpc(ctx))
    if not sg:
        raise Fail("Run `pomme init` first.")
    set_ssh_rules(ctx, sg, cidrs)
    ctx.cfg["allowed_cidrs"] = cidrs
    cfgmod.save(ctx.cfg)


# ---------------------------------------------------------------- up

def allocate_host(ctx: Ctx, instance_types: list[str], subnets: dict[str, str], assume_yes: bool,
                  retry_minutes: int = 0) -> dict:
    """Allocate a host of the first type (in order of preference) that any zone has capacity for."""
    zones = {}
    for itype in instance_types:
        offered = ctx.ec2.describe_instance_type_offerings(
            LocationType="availability-zone",
            Filters=[{"Name": "instance-type", "Values": [itype]}])["InstanceTypeOfferings"]
        zones[itype] = sorted(o["Location"] for o in offered if o["Location"] in subnets)
        if not zones[itype]:
            print(f"Note: {itype} is not offered in {ctx.cfg['region']}; skipping it.")
    instance_types = [t for t in instance_types if zones[t]]
    if not instance_types:
        raise Fail(f"None of the requested types is offered in {ctx.cfg['region']}.")
    costs = []
    for itype in instance_types:
        rate = ctx.hourly_rate(itype)
        costs.append(f"{itype}" + (f" (about ${rate * MIN_HOST_HOURS:.0f} minimum, then ~${rate:.2f}/hour)"
                                   if rate else ""))
    confirm(f"Allocate a Dedicated Host for {ctx.name!r}, first available of: {', '.join(costs)}? "
            f"Billing starts now and lasts at least {MIN_HOST_HOURS}h.", assume_yes)
    deadline = time.monotonic() + retry_minutes * 60
    while True:
        errors = []
        for itype in instance_types:
            for az in zones[itype]:
                try:
                    host_id = ctx.ec2.allocate_hosts(
                        AvailabilityZone=az, InstanceType=itype, Quantity=1, AutoPlacement="off",
                        TagSpecifications=[{"ResourceType": "dedicated-host", "Tags": ctx.tags()}])["HostIds"][0]
                    print(f"Allocated {itype} host {host_id} in {az}.", flush=True)
                    return describe_host(ctx, host_id)
                except ClientError as e:
                    code = e.response["Error"]["Code"]
                    if code in ("HostLimitExceeded", "DedicatedHostLimitExceeded"):
                        errors.append(f"  {itype}: quota reached ({e.response['Error']['Message']})")
                        break
                    errors.append(f"  {itype} {az}: {code}: {e.response['Error']['Message']}")
        if time.monotonic() >= deadline:
            break
        print(f"{fmt_time(now())}: no capacity for {', '.join(instance_types)}; retrying in 5 minutes.", flush=True)
        time.sleep(300)
    raise Fail("No host available:\n" + "\n".join(errors) +
               "\nTry again later (pomme up --retry MINUTES keeps trying), or another --type or region.")


def cmd_up(ctx: Ctx, args) -> None:
    vpc = default_vpc(ctx)
    sg = find_security_group(ctx, vpc)
    if not sg:
        raise Fail("Run `pomme init` first.")
    subnets = default_subnets(ctx, vpc)

    insts = machine_instances(ctx, ctx.name)
    if insts:
        inst = insts[0]
        state = inst["State"]["Name"]
        if state == "stopped":
            print(f"Starting stopped instance {inst['InstanceId']}...")
            ctx.ec2.start_instances(InstanceIds=[inst["InstanceId"]])
        elif state != "running" and state != "pending":
            raise Fail(f"Instance {inst['InstanceId']} is {state}; wait for it to finish, then retry.")
        wait_until_reachable(ctx, inst["InstanceId"])
        return

    hosts = [h for h in machine_hosts(ctx, ctx.name) if not h.get("Instances")]
    wanted = [t.strip() for t in (args.type or ctx.cfg["instance_type"]).split(",") if t.strip()]
    hosts = [h for h in hosts if h["State"] in ("available", "pending")
             and (not args.type or h["HostProperties"]["InstanceType"] in wanted)]
    if hosts:
        host = hosts[0]
        print(f"Reusing host {host['HostId']} ({host['HostProperties']['InstanceType']}, "
              f"{host['AvailabilityZone']}).")
        if host["State"] == "pending":
            print("The host is still being wiped after its last instance (normal; can take an hour or more).")
            host = poll("Waiting for host to become available",
                        lambda: (h := describe_host(ctx, host["HostId"]))["State"] == "available" and h,
                        timeout_s=3 * 3600, interval_s=60)
    else:
        host = allocate_host(ctx, wanted, subnets, args.yes, args.retry)
    instance_type = host["HostProperties"]["InstanceType"]

    arch = instance_arch(ctx, instance_type)
    parked = [] if args.fresh else [i for i in machine_images(ctx, ctx.name) if i["State"] == "available"]
    if parked:
        image = parked[0]
        if image["Architecture"] != arch:
            raise Fail(f"Parked image {image['ImageId']} is {image['Architecture']} but {instance_type} "
                       f"needs {arch}. Use --fresh to start from a new macOS image.")
        print(f"Restoring parked image {image['ImageId']} ({image['Name']}).")
    else:
        image = base_macos_image(ctx, arch)
        print(f"Starting fresh from {image['Name']} ({image['ImageId']}).")

    root_snapshot_size = next((b["Ebs"]["VolumeSize"] for b in image["BlockDeviceMappings"]
                               if b.get("DeviceName") == image["RootDeviceName"] and "Ebs" in b), 0)
    size = max(int(args.volume_size or ctx.cfg["volume_size_gb"]), root_snapshot_size)
    inst = ctx.ec2.run_instances(
        ImageId=image["ImageId"], InstanceType=instance_type, MinCount=1, MaxCount=1,
        KeyName=ctx.cfg["key_name"],
        Placement={"HostId": host["HostId"], "Tenancy": "host"},
        NetworkInterfaces=[{"DeviceIndex": 0, "SubnetId": subnets[host["AvailabilityZone"]],
                            "Groups": [sg["GroupId"]], "AssociatePublicIpAddress": True}],
        BlockDeviceMappings=[{"DeviceName": image["RootDeviceName"], "Ebs": {
            "VolumeSize": size, "VolumeType": "gp3", "DeleteOnTermination": True,
            "Iops": int(ctx.cfg["volume_iops"]), "Throughput": int(ctx.cfg["volume_throughput"])}}],
        UserData=FIRST_BOOT_USER_DATA,
        MetadataOptions={"HttpTokens": "required"},
        TagSpecifications=[{"ResourceType": "instance", "Tags": ctx.tags()},
                           {"ResourceType": "volume", "Tags": ctx.tags()}])["Instances"][0]
    print(f"Launched instance {inst['InstanceId']} with a {size} GB disk.")
    wait_until_reachable(ctx, inst["InstanceId"])


def wait_until_reachable(ctx: Ctx, instance_id: str) -> None:
    def running_ip():
        i = describe_instance(ctx, instance_id)
        return i["State"]["Name"] == "running" and i.get("PublicIpAddress")

    ip = poll("Waiting for the instance to be running", running_ip, timeout_s=45 * 60)
    # IPs get reused across machines: forget any old host key for this address.
    if cfgmod.KNOWN_HOSTS.exists():
        subprocess.run(["ssh-keygen", "-R", ip, "-f", str(cfgmod.KNOWN_HOSTS)], capture_output=True)

    def ssh_open():
        try:
            with socket.create_connection((ip, 22), timeout=5):
                return True
        except OSError:
            return False

    poll(f"Waiting for macOS to boot and accept SSH at {ip}", ssh_open, timeout_s=60 * 60)

    # sshd starts before macOS has installed the key pair, so wait for a real login.
    def ssh_login():
        cmd = ssh_cmd(ctx, ip, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10") + ["true"]
        return subprocess.run(cmd, capture_output=True).returncode == 0

    poll("Waiting for the SSH key to be installed", ssh_login, timeout_s=20 * 60, interval_s=15)
    print(f"\nReady: {ip}\n  pomme ssh -m {ctx.name}\n  pomme vnc -m {ctx.name}   (after `pomme bootstrap`)")


# ---------------------------------------------------------------- park / release / destroy

def try_release(ctx: Ctx, host: dict, wait: bool) -> bool:
    host_id = host["HostId"]
    host = describe_host(ctx, host_id)
    if host.get("Instances"):
        print(f"Host {host_id} still has an instance on it; not releasing.")
        return False
    when = releasable_at(host)
    if now() < when:
        if not wait:
            print(f"Host {host_id} can't be released until {fmt_time(when)} (24-hour minimum). It keeps billing "
                  f"until then.\n  Release it then with: pomme release -m {ctx.name}   (or: pomme release --wait)")
            return False
        poll(f"Waiting until {fmt_time(when)} to release host {host_id}",
             lambda: now() >= when, timeout_s=MIN_HOST_HOURS * 3600 + 600, interval_s=300)

    def attempt():
        resp = ctx.ec2.release_hosts(HostIds=[host_id])
        if resp.get("Successful"):
            return True
        attempt.error = resp["Unsuccessful"][0]["Error"]["Message"]
        return False
    attempt.error = ""

    if attempt():
        print(f"Released host {host_id}. It no longer bills.")
        return True
    if not wait:
        print(f"Could not release host {host_id} yet: {attempt.error}\n"
              "  (Usually it is still being wiped after the instance ended.) Retry with: pomme release --wait")
        return False
    poll(f"Retrying release of host {host_id}", attempt, timeout_s=3 * 3600, interval_s=120)
    print(f"Released host {host_id}. It no longer bills.")
    return True


def delete_image(ctx: Ctx, image: dict) -> None:
    ctx.ec2.deregister_image(ImageId=image["ImageId"])
    for b in image.get("BlockDeviceMappings", []):
        if "Ebs" in b and b["Ebs"].get("SnapshotId"):
            ctx.ec2.delete_snapshot(SnapshotId=b["Ebs"]["SnapshotId"])
    print(f"Deleted image {image['ImageId']} ({image['Name']}) and its snapshot.")


def terminate_and_wait(ctx: Ctx, instance_id: str) -> None:
    ctx.ec2.terminate_instances(InstanceIds=[instance_id])
    poll(f"Terminating instance {instance_id}",
         lambda: describe_instance(ctx, instance_id)["State"]["Name"] == "terminated", timeout_s=60 * 60)


def cmd_park(ctx: Ctx, args) -> None:
    insts = machine_instances(ctx, ctx.name)
    if not insts:
        print(f"No instance for machine {ctx.name!r}; nothing to save.")
    for inst in insts:
        iid = inst["InstanceId"]
        if inst["State"]["Name"] in ("pending", "running"):
            print(f"Shutting down {iid} so the saved disk is consistent.")
            ctx.ec2.stop_instances(InstanceIds=[iid])
        poll(f"Waiting for {iid} to stop",
             lambda: describe_instance(ctx, iid)["State"]["Name"] == "stopped", timeout_s=60 * 60)
        stamp = now().strftime("%Y%m%d-%H%M%S")
        image_id = ctx.ec2.create_image(
            InstanceId=iid, Name=f"pomme-{ctx.name}-{stamp}",
            Description=f"pomme-de-aws parked disk of machine {ctx.name}",
            TagSpecifications=[{"ResourceType": "image", "Tags": ctx.tags()},
                               {"ResourceType": "snapshot", "Tags": ctx.tags()}])["ImageId"]

        def image_ready():
            state = ctx.ec2.describe_images(ImageIds=[image_id])["Images"][0]["State"]
            if state in ("failed", "error", "invalid"):
                raise Fail(f"Saving image {image_id} failed ({state}). The instance was left stopped; "
                           f"nothing was deleted.")
            return state == "available"

        poll(f"Saving disk as image {image_id} (the first time can take an hour)", image_ready,
             timeout_s=4 * 3600, interval_s=30)
        terminate_and_wait(ctx, iid)

    for old in machine_images(ctx, ctx.name)[int(ctx.cfg["keep_images"]):]:
        delete_image(ctx, old)

    if args.keep_host:
        print("Keeping the host allocated (--keep-host): it keeps billing.")
    else:
        for host in machine_hosts(ctx, ctx.name):
            try_release(ctx, host, wait=args.wait)
    print(f"\nParked {ctx.name!r}. Bring it back with: pomme up -m {ctx.name}")


def cmd_release(ctx: Ctx, args) -> None:
    hosts = machine_hosts(ctx, None if args.all else ctx.name)
    if not hosts:
        print("No allocated hosts.")
    for host in hosts:
        try_release(ctx, host, wait=args.wait)


def cmd_destroy(ctx: Ctx, args) -> None:
    insts = machine_instances(ctx, ctx.name)
    hosts = machine_hosts(ctx, ctx.name)
    images = machine_images(ctx, ctx.name) if args.images else []
    print(f"This deletes machine {ctx.name!r} WITHOUT saving it: {len(insts)} instance(s), "
          f"{len(hosts)} host(s) (if past 24h), {len(images)} parked image(s).")
    if not args.yes:
        if input(f"Type the machine name ({ctx.name}) to confirm: ").strip() != ctx.name:
            raise Fail("Cancelled.")
    for inst in insts:
        terminate_and_wait(ctx, inst["InstanceId"])
    for host in hosts:
        try_release(ctx, host, wait=False)
    for image in images:
        delete_image(ctx, image)


# ---------------------------------------------------------------- status

def cmd_status(ctx: Ctx, args) -> None:
    name = ctx.explicit_machine
    print(f"Region {ctx.cfg['region']}" + (f", machine {name}" if name else ", all machines"))
    hosts = machine_hosts(ctx, name)
    print("\nDedicated hosts (billed while allocated):")
    if not hosts:
        print("  none")
    total = 0.0
    for h in hosts:
        itype = h["HostProperties"]["InstanceType"]
        hours = (now() - h["AllocationTime"]).total_seconds() / 3600
        rate = ctx.hourly_rate(itype)
        cost = ""
        if rate:
            spent = max(hours, MIN_HOST_HOURS) * rate
            total += spent
            cost = f", ~${spent:.0f} so far"
        rel = releasable_at(h)
        rel_s = "releasable now" if now() >= rel else f"releasable {fmt_time(rel)}"
        print(f"  {tag_dict(h).get(TAG_MACHINE, '?'):<10} {h['HostId']}  {itype:<17} {h['AvailabilityZone']}  "
              f"{h['State']:<10} allocated {fmt_time(h['AllocationTime'])} ({hours:.1f}h{cost}), {rel_s}")
    if total:
        print(f"  Estimated host cost of current allocations: ~${total:.0f} (approximate)")

    print("\nInstances:")
    insts = machine_instances(ctx, name)
    if not insts:
        print("  none")
    for i in insts:
        print(f"  {tag_dict(i).get(TAG_MACHINE, '?'):<10} {i['InstanceId']}  {i['InstanceType']:<17} "
              f"{i['State']['Name']:<10} ip {i.get('PublicIpAddress', '-'):<15} launched {fmt_time(i['LaunchTime'])}")

    print("\nParked images (snapshot storage is billed, a few $/month each):")
    images = machine_images(ctx, name)
    if not images:
        print("  none")
    for im in images:
        size = sum(b["Ebs"].get("VolumeSize", 0) for b in im.get("BlockDeviceMappings", []) if "Ebs" in b)
        print(f"  {tag_dict(im).get(TAG_MACHINE, '?'):<10} {im['ImageId']}  {im['State']:<10} "
              f"{im['CreationDate'][:16].replace('T', ' ')} UTC  {size} GB disk  {im['Name']}")

    # Anything Mac-shaped in this region that this tool doesn't manage is still billing.
    all_hosts = []
    for page in ctx.ec2.get_paginator("describe_hosts").paginate(
            Filters=[{"Name": "state", "Values": ACTIVE_HOST_STATES}]):
        all_hosts += page["Hosts"]
    strays = [h for h in all_hosts if tag_dict(h).get(TAG_MANAGED) != "true"
              and h["HostProperties"].get("InstanceType", "").startswith("mac")]
    if strays:
        print("\nWARNING: Mac hosts in this region NOT managed by pomme (still billing):")
        for h in strays:
            print(f"  {h['HostId']}  {h['HostProperties']['InstanceType']}  {h['State']}  "
                  f"allocated {fmt_time(h['AllocationTime'])}")


# ---------------------------------------------------------------- ssh / vnc / setup

def cmd_ssh(ctx: Ctx, args) -> None:
    cmd = ssh_cmd(ctx, current_ip(ctx)) + args.command
    os.execvp(cmd[0], cmd)


def cmd_vnc(ctx: Ctx, args) -> None:
    port = args.port or int(ctx.cfg["vnc_local_port"])
    print(f"Screen Sharing tunnel open: point a VNC client at localhost:{port}\n"
          f"Log in as {ctx.cfg['ssh_user']} with the password set by `pomme bootstrap`. Ctrl-C to close.")
    cmd = ssh_cmd(ctx, current_ip(ctx), "-N", "-L", f"{port}:localhost:5900")
    os.execvp(cmd[0], cmd)


def cmd_bootstrap(ctx: Ctx, args) -> None:
    run_remote_script(ctx, "bootstrap.sh", ["--no-password"] if args.no_password else [])


def cmd_display(ctx: Ctx, args) -> None:
    run_remote_script(ctx, "display.sh", [args.resolution])


def cmd_xcode(ctx: Ctx, args) -> None:
    run_remote_script(ctx, "install-xcode.sh", [args.version] if args.version else [])


def github_token(kind: str, args) -> str:
    if args.token:
        return args.token
    owner = f"repos/{args.repo}" if args.repo else f"orgs/{args.org}"
    r = subprocess.run(["gh", "api", "-X", "POST", f"{owner}/actions/runners/{kind}", "--jq", ".token"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise Fail(f"Could not get a runner token with the gh CLI (needs admin on {args.repo or args.org}):\n"
                   f"{r.stderr.strip()}\nOr pass --token from the repo's Settings > Actions > Runners page.")
    return r.stdout.strip()


def cmd_runner(ctx: Ctx, args) -> None:
    if args.action == "status":
        run_remote_script(ctx, "runner.sh", ["status"])
        return
    if not (args.repo or args.org):
        raise Fail("Give --repo OWNER/REPO or --org ORG.")
    if args.action == "install":
        url = f"https://github.com/{args.repo or args.org}"
        name = args.name or f"pomme-{ctx.name}"
        labels = args.labels or f"pomme,pomme-{ctx.name}"
        run_remote_script(ctx, "runner.sh",
                          ["install", url, github_token("registration-token", args), name, labels])
    else:
        run_remote_script(ctx, "runner.sh", ["remove", github_token("remove-token", args)])


# ---------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-m", "--machine", help="machine name (default from config: 'dev')")
    common.add_argument("--profile", help="AWS CLI profile")
    common.add_argument("--region", help="AWS region (default us-west-2)")

    p = argparse.ArgumentParser(prog="pomme", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, fn, help_):
        sp = sub.add_parser(name, parents=[common], help=help_, description=help_)
        sp.set_defaults(fn=fn)
        return sp

    sp = add("init", cmd_init, "one-time setup: SSH key, security group (SSH from this network), settings")
    sp.add_argument("--cidr", action="append", help="allowed network, e.g. 203.0.113.7/32 (repeatable; "
                                                    "default: this machine's public IP)")
    sp.add_argument("--instance-type", help="default Mac type, e.g. mac2.metal (M1), mac2-m2pro.metal")
    sp.add_argument("--volume-size", type=int, help="default disk size in GB")

    sp = add("allow-ip", cmd_allow_ip, "set which networks may SSH in (default: this machine's public IP)")
    sp.add_argument("--cidr", action="append", help="network to allow (repeatable)")
    sp.add_argument("--add", action="store_true", help="add to the current list instead of replacing it")

    sp = add("up", cmd_up, "bring a machine up: reuse or allocate a host, restore the parked disk or start fresh")
    sp.add_argument("--type", help="instance type for a new host, or a comma-separated list in order of preference, "
                                  "e.g. mac2.metal,mac2-m2.metal,mac-m4.metal (default from config)")
    sp.add_argument("--fresh", action="store_true", help="ignore parked images; start from AWS's macOS image")
    sp.add_argument("--volume-size", type=int, help="disk size in GB (can only grow)")
    sp.add_argument("-y", "--yes", action="store_true", help="don't ask before allocating a host")
    sp.add_argument("--retry", type=int, default=0, metavar="MINUTES",
                    help="if no zone has capacity, keep trying every 5 minutes for this long")

    add("status", cmd_status, "show hosts, instances, parked images, IPs and estimated cost")

    sp = add("park", cmd_park, "save the disk as an image, terminate the instance, release the host")
    sp.add_argument("--keep-host", action="store_true", help="don't release the host (e.g. back tomorrow)")
    sp.add_argument("--wait", action="store_true", help="wait (up to 24h) until the host can be released")

    sp = add("release", cmd_release, "release a machine's host once allowed (24h minimum, no instance)")
    sp.add_argument("--wait", action="store_true", help="wait until the host can be released")
    sp.add_argument("--all", action="store_true", help="all pomme machines")

    sp = add("destroy", cmd_destroy, "terminate without saving and release the host")
    sp.add_argument("--images", action="store_true", help="also delete the machine's parked images")
    sp.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    sp = add("ssh", cmd_ssh, "ssh to the machine (extra args after -- are run remotely)")
    sp.add_argument("command", nargs=argparse.REMAINDER)

    sp = add("vnc", cmd_vnc, "open an SSH tunnel for Screen Sharing (VNC)")
    sp.add_argument("--port", type=int, help="local port (default 5900)")

    sp = add("bootstrap", cmd_bootstrap,
             "set up the Mac: grow disk, Homebrew, xcodes, Screen Sharing, password and auto-login")
    sp.add_argument("--no-password", action="store_true", help="skip setting the ec2-user password")

    sp = add("display", cmd_display, "give the desktop (VNC) a bigger screen; run after bootstrap + reboot")
    sp.add_argument("resolution", nargs="?", default="1920x1080", help="WIDTHxHEIGHT (default 1920x1080)")

    sp = add("xcode", cmd_xcode, "install Xcode and the iOS simulator (interactive: asks for your Apple ID)")
    sp.add_argument("version", nargs="?", help="Xcode version, e.g. 16.4 (default: latest release)")

    sp = add("runner", cmd_runner, "install/remove a GitHub Actions self-hosted runner on the machine")
    sp.add_argument("action", choices=["install", "remove", "status"])
    sp.add_argument("--repo", help="OWNER/REPO to register with")
    sp.add_argument("--org", help="organization to register with (instead of --repo)")
    sp.add_argument("--token", help="registration/removal token (default: fetched with the gh CLI)")
    sp.add_argument("--name", help="runner name (default pomme-<machine>)")
    sp.add_argument("--labels", help="extra labels, comma separated (default pomme,pomme-<machine>)")
    return p


def main() -> None:
    args = build_parser().parse_args()
    if getattr(args, "command", None) and args.command[0] == "--":
        args.command = args.command[1:]
    try:
        args.fn(Ctx(args), args)
    except Fail as e:
        sys.exit(f"pomme: {e}")
    except (NoCredentialsError, ProfileNotFound) as e:
        sys.exit(f"pomme: AWS credentials problem: {e}\nSee README.md, 'AWS access'.")
    except ClientError as e:
        err = e.response["Error"]
        sys.exit(f"pomme: AWS refused {e.operation_name}: {err['Code']}: {err['Message']}")
    except KeyboardInterrupt:
        sys.exit("\npomme: interrupted. AWS operations already started carry on; check `pomme status`.")


if __name__ == "__main__":
    main()
