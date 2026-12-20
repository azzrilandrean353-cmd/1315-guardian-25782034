import csv
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import yaml
from netmiko import ConnectHandler

INVENTORY = "inventory.yaml"
POLICY_FILE = "desired_state.yaml"
PLAYBOOK = "deploy_golden.yaml"
HEAL_ENABLED = True
CSV_COLS = ["timestamp", "cycle", "device", "code", "item",
            "expected", "actual", "status", "action"]

def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def load_devices():
    inv = yaml.safe_load(open(INVENTORY))["all"]
    gvars = inv.get("vars", {})
    devices = []
    for group, grp in inv["children"].items():
        for name, hv in grp["hosts"].items():
            v = {**gvars, **(hv or {})}
            devices.append({
                "name": name,
                "role": "router" if group == "routers" else "switch",
                "netmiko": {
                    "device_type": "cisco_ios",
                    "host": v["ansible_host"],
                    "username": v["ansible_user"],
                    "password": v["ansible_password"],
                    "secret": v.get("ansible_become_password", ""),
                },
            })
    return devices

# ---------- 4 fungsi check ----------
def res(code, item, expected, actual, ok):
    return {"code": code, "item": item, "expected": expected, "actual": actual,

            "status": "COMPLIANT" if ok else "DRIFT"}

def check_hostname(conn, name, xyz):
    exp = "%s-%s" % (name, xyz)
    act = conn.find_prompt().rstrip("#>")
    ok = act == exp
    return res("GS-01", "hostname", exp, exp if ok else "renamed to " + act, ok)


def check_syslog(conn, ip):
    out = conn.send_command("show running-config | include logging host")
    ok = re.search(r"logging host %s\b" % re.escape(ip), out) is not None
    return res("GS-02", "syslog", "logging host " + ip,
               "present" if ok else "missing", ok)

def check_loopback(conn, lb):
    out = conn.send_command("show running-config interface " + lb["name"])
    if ("interface " + lb["name"]) not in out:
        actual = "missing"
    elif re.search(r"^\s*shutdown\s*$", out, re.M):
        actual = "shutdown"
    elif ("ip address %s %s" % (lb["ip"], lb["mask"])) not in out:
        actual = "wrong ip"
    elif not re.search(r"^\s*description %s\s*$" % re.escape(lb["description"]),

                       out, re.M):
        m = re.search(r"^\s*description (.*)$", out, re.M)
        actual = ("description " + m.group(1)) if m else "description missing"
    else:
        actual = "OK"
    return res("GS-03", lb["name"], "up + ip + description", actual, actual == "OK")

def check_vlan(conn, v):
    out = conn.send_command("show vlan id %s" % v["id"])
    m = re.search(r"^%s\s+(\S+)" % v["id"], out, re.M)
    actual = m.group(1) if m else "missing"
    return res("GS-04", "VLAN %s" % v["id"], v["name"], actual, actual == v["name"])

# ---------- polling paralel ----------
def poll_device(dev, policy):
    """Tidak boleh raise: error dikembalikan sebagai nilai."""
    try:
        with ConnectHandler(**dev["netmiko"]) as c:
            if not c.check_enable_mode():
                c.enable()
            rs = [check_hostname(c, dev["name"], policy["npm_xyz"]),
                  check_syslog(c, policy["syslog_server"])]
            if dev["role"] == "router":
                rs.append(check_loopback(c, policy["router_policy"]["loopback"]))
            else:
                rs.append(check_vlan(c, policy["switch_policy"]["critical_vlan"]))
        return dev["name"], rs, None
    except Exception as e:
        return dev["name"], None, str(e)

def poll_all(devices, policy):
    with ThreadPoolExecutor(max_workers=len(devices)) as pool:
       return list(pool.map(lambda d: poll_device(d, policy), devices))  

def run_ansible(hosts):
    cmd = ["ansible-playbook", "-i", INVENTORY, PLAYBOOK,
           "--limit", ",".join(hosts)]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=300)
        text = (p.stdout + p.stderr).strip()
        if "PLAY RECAP" in text:
            text = text.split("PLAY RECAP")[-1]
        return p.returncode, text.strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout after 300 s"

def report(xyz, text):
    with open("incident_report_%s.md" % xyz, "a") as f:
        f.write(text + "\n")

def main():
    policy = yaml.safe_load(open(POLICY_FILE))
    xyz = policy["npm_xyz"]
    interval = policy["guardian"]["poll_interval"]
    max_heal = policy["guardian"]["max_heal_attempts"]
    devices = load_devices()

    csv_file = "monitoring_log_%s.csv" % xyz
    if not os.path.exists(csv_file):
        with open(csv_file, "w", newline="") as f:
            csv.writer(f).writerow(CSV_COLS)

    print("[GUARDIAN-%s] monitoring %s every %ss" %
          (xyz, ", ".join(d["name"] for d in devices), interval))
    cycle, incident, n_inc = 0, None, 0

    try:
        while True:
            cycle += 1
            ts = now()
            print("\n[%s] === cycle %d ===" % (ts, cycle))
            t0 = time.time()
            polled = poll_all(devices, policy)

            rows, drift_hosts, down = [], set(), []
            for name, rs, err in polled:
                if err:
                    down.append(name)
                    print("  [UNREACHABLE] %s: %s" % (name, err[:60]))
                    rows.append({"device": name, "code": "-", "item": "ssh",
                                 "expected": "reachable", "actual": "unreachable",
                                 "status": "UNREACHABLE"})
                    continue
                for r in rs:
                    r["device"] = name
                    rows.append(r)
                    if r["status"] == "DRIFT":
                        drift_hosts.add(name)
                        print("  [DRIFT] %s %s %s: expected %s, actual %s" %
                              (name, r["code"], r["item"], r["expected"], r["actual"]))
                    else:
                        print("  [OK]   %s %s %s" % (name, r["code"], r["item"]))
            print("  polled %d devices in %.1fs" % (len(devices), time.time() - t0))
            drifted = sorted(drift_hosts)
            if HEAL_ENABLED and drifted:
                if incident is None:
                    n_inc += 1
                    incident = {"id": n_inc, "start": time.time(), "attempts": 0,
                                "escalated": False, "keys": set()}
                    table = "\n".join(
                        "| %s | %s | %s | %s |" %
                        (r["device"], r["code"], r["item"], r["actual"])
                        for r in rows if r["status"] == "DRIFT")
                    report(xyz, "\n## Incident #%d - detected %s\n"
                                "| Device | Code | Item | Actual |\n"
                                "| --- | --- | --- | --- |\n%s" % (n_inc, ts, table))
                incident["keys"] |= {(r["device"], r["code"])
                                     for r in rows if r["status"] == "DRIFT"}

                if incident["attempts"] < max_heal:
                    incident["attempts"] += 1
                    a = incident["attempts"]
                    lim = ",".join(drifted)
                    print("  [AUTO-HEAL] attempt %d/%d: %s --limit %s" %
                          (a, max_heal, PLAYBOOK, lim))
                    rc, recap = run_ansible(drifted)
                    print("  " + recap.replace("\n", "\n  "))
                    report(xyz, "### Remediation attempt %d\n"
                                "%s --limit %s -> exit %d\n```\n%s\n```" %
                                (a, PLAYBOOK, lim, rc, recap))
                    action = "TRIGGER_ANSIBLE"
                else:
                    if not incident["escalated"]:
                        report(xyz, "### Escalation (%s)\n"
                                    "Still drifting after %d remediation attempts." %

                                    (ts, max_heal))
                        incident["escalated"] = True
                    print("  [ESCALATE] auto-heal limit reached, waiting for a human")
                    action = "ESCALATE_HUMAN"
                for r in rows:
                    if r["status"] == "DRIFT":
                        r["action"] = action

            elif HEAL_ENABLED and incident and not down:
                secs = int(time.time() - incident["start"])
                print("  [RECOVERED] incident #%d closed, time to recover %ds" %
                      (incident["id"], secs))
                report(xyz, "### Verified recovered (%s)\n"
                            "Time to recover: %d s after %d attempt(s)." %
                            (ts, secs, incident["attempts"]))
                for r in rows:
                    if (r["device"], r["code"]) in incident["keys"]:
                        r["action"] = "VERIFIED_RECOVERED"
                incident = None

            with open(csv_file, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=CSV_COLS)
                for r in rows:
                    r.setdefault("action", "NONE")
                    w.writerow({"timestamp": ts, "cycle": cycle,
                                **{k: r[k] for k in CSV_COLS[2:]}})
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[GUARDIAN] stopped")

if __name__ == "__main__":
    main()
