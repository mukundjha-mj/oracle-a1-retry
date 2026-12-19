"""GitHub Actions version of a1_retry.py.

Each run keeps trying to launch the Always Free A1 VM for RUN_MINUTES, then exits.
The workflow starts it again every hour, so it keeps trying with the PC off.
On success the workflow opens a GitHub issue (GitHub emails it to the repo owner) and,
if the Gmail secrets are set, also emails NOTIFY_TO directly.
Nothing secret is printed. All credentials come from environment variables (GitHub secrets):
  OCI_USER, OCI_FINGERPRINT, OCI_TENANCY, OCI_REGION, OCI_KEY (PEM text), SSH_PUBKEY,
  optional: GMAIL_USER, GMAIL_APP_PASSWORD, NOTIFY_TO
"""
import os, sys, time, random, datetime, smtplib, tempfile
from email.message import EmailMessage
import oci

NAME = "appcraft-server"
_env = os.environ.get("SHAPES")
SHAPES = ([tuple(int(v) for v in x.split("x")) for x in _env.split(",")] if _env else
          [(2, 12), (1, 6), (2, 8), (1, 4), (1, 2)])
FAULT_DOMAINS = [None, "FAULT-DOMAIN-1", "FAULT-DOMAIN-2", "FAULT-DOMAIN-3"]
SLEEP = (int(os.environ.get("SLEEP_MIN", "60")), int(os.environ.get("SLEEP_MAX", "90")))
DEADLINE = time.time() + int(os.environ.get("RUN_MINUTES", "54")) * 60
BOOT_GB, VPUS = 100, 10
PUBKEY = os.environ["SSH_PUBKEY"].strip()

_key = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
_key.write(os.environ["OCI_KEY"].strip() + "\n"); _key.close()
cfg = {"user": os.environ["OCI_USER"], "fingerprint": os.environ["OCI_FINGERPRINT"],
       "tenancy": os.environ["OCI_TENANCY"], "region": os.environ["OCI_REGION"], "key_file": _key.name}
oci.config.validate_config(cfg)
T = cfg["tenancy"]
idn = oci.identity.IdentityClient(cfg)
net = oci.core.VirtualNetworkClient(cfg)
cc = oci.core.ComputeClient(cfg)


def log(*a):
    print(datetime.datetime.utcnow().strftime("%H:%M:%S UTC"), *a, flush=True)


def email(subject, body):
    user, pw, to = (os.environ.get(k) for k in ("GMAIL_USER", "GMAIL_APP_PASSWORD", "NOTIFY_TO"))
    if not (user and pw and to):
        log("email not configured, skipping"); return
    m = EmailMessage(); m["Subject"], m["From"], m["To"] = subject, user, to; m.set_content(body)
    for i in range(3):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
                s.login(user, pw); s.send_message(m)
            log("email sent"); return
        except Exception as e:
            log(f"email failed ({type(e).__name__}), retry {i + 1}/3"); time.sleep(10)


def set_output(kind, body):
    # For the workflow: kind=done|error, plus the message in notify.md for the GitHub issue.
    with open("notify.md", "w") as f: f.write(body)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f: f.write(f"{kind}=true\n")


def public_ip(inst_id):
    # Wait for RUNNING, then read the VNIC's public IP.
    for _ in range(30):
        inst = cc.get_instance(inst_id).data
        if inst.lifecycle_state == "RUNNING":
            for a in cc.list_vnic_attachments(T, instance_id=inst_id).data:
                ip = net.get_vnic(a.vnic_id).data.public_ip
                if ip:
                    return inst, ip
        time.sleep(20)
    return cc.get_instance(inst_id).data, "not assigned yet"


def notify_success(inst_id, how):
    inst, ip = public_ip(inst_id)
    sc = inst.shape_config
    body = (f"Oracle Always Free VM is ready ({how}).\n\n"
            f"Name:   {inst.display_name}\nState:  {inst.lifecycle_state}\n"
            f"Shape:  {inst.shape} {sc.ocpus:g} OCPU / {sc.memory_in_gbs:g} GB\n"
            f"Region: {cfg['region']}\nIP:     {ip}\n\n"
            f"SSH:    ssh -i D:/keys/appcraft_server ubuntu@{ip}\n")
    log(f"instance {inst.lifecycle_state}, ip {ip}")
    email(f"Oracle VM ready: {ip}", body)
    set_output("done", body)  # workflow opens an issue (GitHub emails it) and disables its schedule


def first(items, name):
    return next((x for x in items if x.display_name == name and x.lifecycle_state not in ("TERMINATED", "TERMINATING")), None)


def wait(get, state):
    return oci.wait_until(net, get, "lifecycle_state", state, max_wait_seconds=300).data


def ensure_network():
    M = oci.core.models
    vcn = first(net.list_vcns(T).data, "appcraft-vcn")
    if not vcn:
        vcn = net.create_vcn(M.CreateVcnDetails(compartment_id=T, display_name="appcraft-vcn",
                                                cidr_blocks=["10.0.0.0/16"], dns_label="appcraft")).data
        vcn = wait(net.get_vcn(vcn.id), "AVAILABLE"); log("created VCN")
    igw = first(net.list_internet_gateways(T, vcn_id=vcn.id).data, "appcraft-igw")
    if not igw:
        igw = net.create_internet_gateway(M.CreateInternetGatewayDetails(
            compartment_id=T, vcn_id=vcn.id, display_name="appcraft-igw", is_enabled=True)).data
        igw = wait(net.get_internet_gateway(igw.id), "AVAILABLE"); log("created internet gateway")
    rt = net.get_route_table(vcn.default_route_table_id).data
    if not any(r.network_entity_id == igw.id for r in rt.route_rules):
        net.update_route_table(rt.id, M.UpdateRouteTableDetails(route_rules=rt.route_rules + [
            M.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=igw.id)]))
        log("added default route")
    sl = net.get_security_list(vcn.default_security_list_id).data
    have = {(r.tcp_options.destination_port_range.min if r.tcp_options and r.tcp_options.destination_port_range else None)
            for r in sl.ingress_security_rules}
    add = [M.IngressSecurityRule(protocol="6", source="0.0.0.0/0", tcp_options=M.TcpOptions(
        destination_port_range=M.PortRange(min=p, max=p))) for p in (22, 80, 443) if p not in have]
    if add:
        net.update_security_list(sl.id, M.UpdateSecurityListDetails(
            ingress_security_rules=sl.ingress_security_rules + add, egress_security_rules=sl.egress_security_rules))
        log("opened ports", [a.tcp_options.destination_port_range.min for a in add])
    sub = first(net.list_subnets(T, vcn_id=vcn.id).data, "appcraft-subnet")
    if not sub:
        sub = net.create_subnet(M.CreateSubnetDetails(compartment_id=T, vcn_id=vcn.id, display_name="appcraft-subnet",
                                                      cidr_block="10.0.0.0/24", dns_label="public",
                                                      prohibit_public_ip_on_vnic=False)).data
        sub = wait(net.get_subnet(sub.id), "AVAILABLE"); log("created public subnet")
    return sub.id


def existing():
    return first(cc.list_instances(T).data, NAME)


def main():
    inst = existing()
    if inst:
        # Launched by the PC script or an earlier run: still send the email (the workflow then disables itself).
        log("instance already exists:", inst.lifecycle_state, inst.shape)
        notify_success(inst.id, "found existing instance"); return 0
    subnet = ensure_network()
    ad = idn.list_availability_domains(T).data[0].name
    img = cc.list_images(T, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                         shape="VM.Standard.A1.Flex", sort_by="TIMECREATED", sort_order="DESC").data[0]
    log("image", img.display_name, "| shapes", SHAPES)
    M = oci.core.models
    n = 0
    while time.time() < DEADLINE:
        for ocpu, mem in SHAPES:
            if time.time() >= DEADLINE:
                break
            fd = FAULT_DOMAINS[n % len(FAULT_DOMAINS)]
            assert ocpu <= 2 and mem <= 12 and BOOT_GB <= 200  # Always Free limit: 2 OCPU / 12 GB
            n += 1
            try:
                inst = cc.launch_instance(M.LaunchInstanceDetails(
                    compartment_id=T, availability_domain=ad, display_name=NAME, fault_domain=fd,
                    shape="VM.Standard.A1.Flex",
                    shape_config=M.LaunchInstanceShapeConfigDetails(ocpus=ocpu, memory_in_gbs=mem),
                    source_details=M.InstanceSourceViaImageDetails(image_id=img.id, boot_volume_size_in_gbs=BOOT_GB,
                                                                   boot_volume_vpus_per_gb=VPUS),
                    create_vnic_details=M.CreateVnicDetails(subnet_id=subnet, assign_public_ip=True, hostname_label="appcraft"),
                    metadata={"ssh_authorized_keys": PUBKEY},
                    is_pv_encryption_in_transit_enabled=True)).data
                log(f"SUCCESS attempt {n}: {ocpu} OCPU / {mem} GB")
                notify_success(inst.id, f"launched on attempt {n}"); return 0
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "")[:90]
                if e.status == 429:
                    log(f"attempt {n}: rate limited, backing off 2 min"); time.sleep(120); continue
                if e.status in (500, 503) or "capacity" in msg.lower():
                    log(f"attempt {n} {ocpu}/{mem} {fd or 'any-FD'}: {e.status} {msg}")
                else:
                    log(f"attempt {n}: STOP on unexpected error {e.status} {e.code}: {msg}")
                    body = f"{e.status} {e.code}: {msg}\nCheck the GitHub Actions log."
                    email("Oracle VM retry stopped: unexpected error", body)
                    set_output("error", body); return 0
            except Exception as e:
                log(f"attempt {n}: {type(e).__name__}, retrying")
            found = existing()
            if found:
                notify_success(found.id, "instance appeared"); return 0
            time.sleep(random.randint(*SLEEP))
    log(f"no capacity this run ({n} attempts); next scheduled run will continue")
    return 0  # not a failure: the next scheduled run continues (avoids hourly "failed" emails)


if __name__ == "__main__":
    sys.exit(main())
