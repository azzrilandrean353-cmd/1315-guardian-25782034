import csv
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import yaml
from netmiko import ConnectHandler

INVENTORY = "inventory.yaml"
POLICY_FILE = "desired_state.yaml"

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

def main():
    policy = yaml.safe_load(open(POLICY_FILE))
    xyz = policy["npm_xyz"]
    interval = policy["guardian"]["poll_interval"]
    devices = load_devices()

    csv_file = "monitoring_log_%s.csv" % xyz
    if not os.path.exists(csv_file):
        with open(csv_file, "w", newline="") as f:
            csv.writer(f).writerow(CSV_COLS)

    print("[GUARDIAN-%s] monitoring %s every %ss (WATCH only)" %
          (xyz, ", ".join(d["name"] for d in devices), interval))
    cycle = 0

    try:
        while True:
            cycle += 1
            ts = now()
            print("\n[%s] === cycle %d ===" % (ts, cycle))
            t0 = time.time()
            polled = poll_all(devices, policy)

            rows = []
            for name, rs, err in polled:
                if err:
                    print("  [UNREACHABLE] %s: %s" % (name, err[:60]))
                    rows.append({"device": name, "code": "-", "item": "ssh",
                                 "expected": "reachable", "actual": "unreachable",
                                 "status": "UNREACHABLE", "action": "NONE"})
                    continue
                for r in rs:
                    r["device"] = name
                    r["action"] = "NONE"
                    rows.append(r)
                    if r["status"] == "DRIFT":
                        print("  [DRIFT] %s %s %s: expected %s, actual %s" %
                              (name, r["code"], r["item"], r["expected"], r["actual"]))
                    else:
                        print("  [OK]   %s %s %s" % (name, r["code"], r["item"]))
            print("  polled %d devices in %.1fs" % (len(devices), time.time() - t0))

            with open(csv_file, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=CSV_COLS)
                for r in rows:
                    w.writerow({"timestamp": ts, "cycle": cycle,
                                **{k: r[k] for k in CSV_COLS[2:]}})
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[GUARDIAN] stopped")

if __name__ == "__main__":
    main()
