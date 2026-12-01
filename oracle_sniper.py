"""
OCI Always Free A1 "sniper" (2 OCPU / 12 GB only, private-subnet capable).

Keeps trying to launch a VM.Standard.A1.Flex (2 OCPU / 12 GB) instance until
Oracle has capacity, then emails you the details. Designed to run from GitHub
Actions on a cron, or on any Linux/Cloud Shell box.

SAFE FOR PUBLIC REPOS: GitHub Actions logs of a public repo are public, so this
script redacts OCIDs, IPs, emails and resource identifiers before printing, and
sends instance details only by email.
"""

import os
import re
import smtplib
import sys
import time
from email.message import EmailMessage

import oci

IN_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"

# --------------------------------------------------------------------------- #
# Redaction - nothing identifying may reach the (public) log
# --------------------------------------------------------------------------- #

_REDACT_PATTERNS = [
    (re.compile(r"ocid1\.[A-Za-z0-9._-]+"), "ocid1.***"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "x.x.x.x"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    (re.compile(r"\b[A-Za-z0-9]{4}:[A-Z]{2}-[A-Z]+-\d-(AD-\d)\b"), r"****:\1"),
    (re.compile(r"(?:[0-9a-f]{2}:){15}[0-9a-f]{2}", re.I), "**:**"),
    (re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----"), "[private key]"),
    (re.compile(r"https?://\S+"), "[url]"),
]


def redact(text):
    text = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask(value):
    """Ask GitHub to mask a value we discovered at runtime."""
    if IN_GITHUB and value:
        print(f"::add-mask::{value}", flush=True)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {redact(msg)}", flush=True)


def fail(msg):
    log(f"ERROR: {msg}")
    sys.exit(1)


def describe_error(err):
    """Short, safe description of an OCI ServiceError."""
    return redact(f"HTTP {err.status} {err.code}: {err.message}")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def env(name, default=None, required=False):
    value = os.environ.get(name, "").strip()
    if not value:
        if required:
            fail(f"Missing required setting: {name}")
        return default
    return value


def parse_bool(raw, default=False):
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


DEFAULT_TENANCY = "ocid1.tenancy.oc1..aaaaaaaazy6j7daecclekbizn5m5vvrf75f2grpnzsqeo5k75xwnxuaccbuq"
DEFAULT_AD = "AlDv:AP-MUMBAI-1-AD-1"
DEFAULT_SUBNET = "ocid1.subnet.oc1.ap-mumbai-1.aaaaaaaa6762tk2m3vlx7yb4cxohcpm7sspnmzexx3du2psmndaiodld2vfq"
DEFAULT_IMAGE = "ocid1.image.oc1.ap-mumbai-1.aaaaaaaa4sogqgbnshyvaejsymmzrq424rjlxzp2rdmmi3dftvd4tiqvoifq"

TENANCY = env("OCI_TENANCY_OCID", DEFAULT_TENANCY, required=True)
OCI_CONFIG = {
    "user": env("OCI_USER_OCID", required=True),
    "tenancy": TENANCY,
    "fingerprint": env("OCI_FINGERPRINT", required=True),
    "key_content": env("OCI_PRIVATE_KEY", required=True),
    "region": env("OCI_REGION", "ap-mumbai-1"),
}
if env("OCI_KEY_PASSPHRASE"):
    OCI_CONFIG["pass_phrase"] = env("OCI_KEY_PASSPHRASE")

COMPARTMENT = env("OCI_COMPARTMENT_OCID", TENANCY)
SSH_PUBLIC_KEY = env("SSH_PUBLIC_KEY", required=True)
if "PRIVATE KEY" in SSH_PUBLIC_KEY or not SSH_PUBLIC_KEY.startswith(("ssh-", "ecdsa-", "sk-")):
    fail(
        "SSH_PUBLIC_KEY must be the contents of your .pub file. "
        "Never pass a private key here."
    )

SUBNET_OCID = env("OCI_SUBNET_OCID", DEFAULT_SUBNET)
IMAGE_OCID = env("OCI_IMAGE_OCID", DEFAULT_IMAGE)
AVAILABILITY_DOMAIN = env("OCI_AVAILABILITY_DOMAIN", DEFAULT_AD)

# Strictly VM.Standard.A1.Flex at 2 OCPU / 12 GB RAM only.
SHAPE = "VM.Standard.A1.Flex"
OCPUS = float(env("OCPUS", "2"))
MEMORY_GB = float(env("MEMORY_IN_GBS", "12"))
if (OCPUS, MEMORY_GB) != (2.0, 12.0):
    log(f"Overriding requested shape config ({OCPUS:g} OCPU/{MEMORY_GB:g} GB) -> enforcing 2 OCPU/12 GB only.")
    OCPUS, MEMORY_GB = 2.0, 12.0

# Default False for private subnets; set ASSIGN_PUBLIC_IP=true only for a public subnet.
ASSIGN_PUBLIC_IP = parse_bool(env("ASSIGN_PUBLIC_IP", "false"), default=False)

BOOT_VOLUME_GB = int(env("BOOT_VOLUME_GB", "100"))
DISPLAY_NAME = env("DISPLAY_NAME", "Ubuntu")

RETRY_INTERVAL = int(env("RETRY_INTERVAL_SECONDS", "60"))
RUN_MINUTES = float(env("RUN_MINUTES", "25"))

SMTP_HOST = env("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(env("SMTP_PORT", "465"))
SMTP_USER = env("SMTP_USER")
SMTP_PASS = env("SMTP_PASS")
EMAIL_TO = env("EMAIL_TO", SMTP_USER)

NO_RETRY = oci.retry.NoneRetryStrategy()

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def set_github_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def send_email(subject, body):
    if not (SMTP_USER and SMTP_PASS and EMAIL_TO):
        log("Email not configured (SMTP_USER / SMTP_PASS / EMAIL_TO) - skipping email.")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = EMAIL_TO
    msg.set_content(body)
    try:
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as s:
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
                s.starttls()
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
        log("Email sent.")
    except Exception as exc:
        log(f"Email failed: {type(exc).__name__}: {redact(exc)}")


def is_capacity_error(err):
    return "capacity" in f"{err.code} {err.message}".lower()


def find_existing_instance(compute):
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances, compartment_id=COMPARTMENT, display_name=DISPLAY_NAME
    ).data
    for inst in instances:
        if inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst
    return None


def get_private_ip_and_public_ip(compute, network, instance_id):
    private_ip = None
    public_ip = None
    atts = compute.list_vnic_attachments(
        compartment_id=COMPARTMENT, instance_id=instance_id
    ).data
    for att in atts:
        if att.lifecycle_state == "ATTACHED":
            vnic = network.get_vnic(att.vnic_id).data
            if not private_ip and vnic.private_ip:
                private_ip = vnic.private_ip
            if not public_ip and vnic.public_ip:
                public_ip = vnic.public_ip
    return private_ip, public_ip


def wait_until_running(compute, instance_id, timeout=600):
    end = time.time() + timeout
    state = None
    while time.time() < end:
        state = compute.get_instance(instance_id).data.lifecycle_state
        if state in ("RUNNING", "TERMINATED", "TERMINATING"):
            return state
        time.sleep(10)
    return state


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def run():
    if not SUBNET_OCID or not IMAGE_OCID or not AVAILABILITY_DOMAIN:
        fail("AVAILABILITY_DOMAIN, SUBNET_OCID, and IMAGE_OCID must be set.")

    compute = oci.core.ComputeClient(OCI_CONFIG)
    network = oci.core.VirtualNetworkClient(OCI_CONFIG)

    if find_existing_instance(compute):
        log("Instance already exists. Nothing to do.")
        set_github_output("done", "true")
        return

    log(
        f"Region {OCI_CONFIG['region']} | {SHAPE} ({OCPUS:g} OCPU/{MEMORY_GB:g} GB) | "
        f"assign_public_ip={ASSIGN_PUBLIC_IP}"
    )

    deadline = time.time() + RUN_MINUTES * 60
    attempt = 0
    while True:
        attempt += 1
        wait = RETRY_INTERVAL
        size = f"{OCPUS:g} OCPU/{MEMORY_GB:g} GB"

        details = oci.core.models.LaunchInstanceDetails(
            compartment_id=COMPARTMENT,
            availability_domain=AVAILABILITY_DOMAIN,
            display_name=DISPLAY_NAME,
            shape=SHAPE,
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=OCPUS, memory_in_gbs=MEMORY_GB
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=IMAGE_OCID, boot_volume_size_in_gbs=BOOT_VOLUME_GB
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=SUBNET_OCID, assign_public_ip=ASSIGN_PUBLIC_IP
            ),
            metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
        )

        try:
            inst = compute.launch_instance(details, retry_strategy=NO_RETRY).data
        except oci.exceptions.ServiceError as err:
            if is_capacity_error(err):
                log(f"#{attempt} {size}: out of capacity")
            elif err.status == 429:
                log(f"#{attempt} rate limited (429) - backing off")
                wait = RETRY_INTERVAL * 3
            elif err.code == "LimitExceeded" or "limit" in (err.message or "").lower():
                log(f"#{attempt} {size}: service limit exceeded")
                send_email(
                    "OCI sniper stopped: limit exceeded",
                    f"Launch was refused with a limit error:\n{err.message}\n\n"
                    "Check your OCI Free Tier A1 quota or existing instances.",
                )
                set_github_output("done", "true")
                return
            else:
                raise
        else:
            mask(inst.id)
            log(f"Launch accepted with {size}! Waiting for RUNNING...")
            state = wait_until_running(compute, inst.id)
            if state in ("TERMINATED", "TERMINATING"):
                log(f"Instance went to {state} (capacity reclaimed). Retrying.")
                continue

            priv_ip, pub_ip = get_private_ip_and_public_ip(compute, network, inst.id)
            mask(priv_ip)
            mask(pub_ip)
            priv_text = priv_ip or "(not assigned yet)"
            pub_text = pub_ip or ("none (private subnet)" if not ASSIGN_PUBLIC_IP else "(not assigned yet)")

            log(f"SUCCESS: instance is {state}. Details sent by email (not logged).")
            send_email(
                "OCI instance created",
                f"Your Oracle Cloud instance is ready.\n\n"
                f"Name:       {DISPLAY_NAME}\n"
                f"Shape:      {SHAPE} ({OCPUS:g} OCPU / {MEMORY_GB:g} GB)\n"
                f"Region:     {OCI_CONFIG['region']}\n"
                f"State:      {state}\n"
                f"Private IP: {priv_text}\n"
                f"Public IP:  {pub_text}\n"
                f"OCID:       {inst.id}\n\n"
                f"SSH user:   ubuntu (from inside VCN / VPN / bastion on {priv_text})\n\n"
                f"The GitHub workflow will now disable itself.\n",
            )
            set_github_output("done", "true")
            return

        if time.time() + wait > deadline:
            log(f"No capacity this run ({attempt} attempt(s)). Next scheduled run will retry.")
            return
        time.sleep(wait)


def main():
    try:
        run()
    except oci.exceptions.ServiceError as err:
        hint = ""
        if err.status in (401, 404):
            hint = " (check OCI_USER_OCID / OCI_TENANCY_OCID / OCI_FINGERPRINT / OCI_PRIVATE_KEY and policies)"
        fail(describe_error(err) + hint)
    except oci.exceptions.InvalidConfig as err:
        fields = err.args[0] if err.args and isinstance(err.args[0], dict) else {}
        fail(f"Invalid OCI config, check these secrets: {', '.join(fields) or 'unknown'}")
    except Exception as err:
        fail(f"{type(err).__name__}: {redact(err)}")


if __name__ == "__main__":
    main()
