#!/usr/bin/env python3
"""Test that the playbooks reach central through monitoring_central_url.

Standard library only; run from anywhere:

    python3 -I ansible/tests/central-url-test.py

Checks:
  * group_vars/all/main.yml derives monitoring_central_url from
    monitoring_ingest_base_url with monitoring_domain as the fallback, and
    both write URLs are built from it
  * no playbook or role builds a URL from https://{{ monitoring_domain }}:
    a site whose public name is gone (or never existed) must still pass
    its own arrival checks
  * monitoring_central_ca_file is defined without reference to the host's
    push URL (central pushes over loopback but is checked through the ingest)
  * every task that calls monitoring_central_url passes ca_path from
    monitoring_central_ca_file, so a private https ingest is verified against
    the homelab CA rather than failing on the system trust store
  * docs/reference/variables.md documents both variables
"""
import pathlib
import re
import sys

ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
errors = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


main = (ANSIBLE / "inventory" / "group_vars" / "all" / "main.yml").read_text()
check(
    re.search(
        r"""^monitoring_central_url: "\{\{ monitoring_ingest_base_url \| default\('https://' ~ monitoring_domain, true\) \}\}"$""",
        main,
        re.M,
    ),
    "group_vars/all/main.yml: monitoring_central_url must fall back from monitoring_ingest_base_url to https:// + monitoring_domain",
)
for var, path in (("prometheus_remote_write_url", "/prometheus/api/v1/write"), ("loki_write_url", "/loki/api/v1/push")):
    check(
        re.search(rf'^{var}: "\{{\{{ monitoring_central_url \}}\}}{re.escape(path)}"$', main, re.M),
        f"group_vars/all/main.yml: {var} must be monitoring_central_url + {path}",
    )

block = re.search(r"^monitoring_central_ca_file: >-\n((?:  .*\n)+)", main, re.M)
check(block, "group_vars/all/main.yml: define monitoring_central_ca_file")
if block:
    check("monitoring_ingest_ca_file" in block.group(1), "monitoring_central_ca_file must come from monitoring_ingest_ca_file")
    check("remote_write_url" not in block.group(1), "monitoring_central_ca_file must not depend on the host's push URL")

yml = sorted(list((ANSIBLE / "playbooks").glob("*.yml")) + list((ANSIBLE / "roles").rglob("*.yml")))
callers = 0
for f in yml:
    text = f.read_text()
    rel = f.relative_to(ANSIBLE)
    for m in re.finditer(r"https://\{\{\s*monitoring_domain\s*\}\}", text):
        line = text.count("\n", 0, m.start()) + 1
        check(False, f"{rel}:{line}: builds a URL from monitoring_domain; use monitoring_central_url")
    # A task is the text from one "- name:" to the next at the same indent or less.
    for m in re.finditer(r'^(\s*)url: "\{\{ monitoring_central_url \}\}', text, re.M):
        callers += 1
        start = text.rfind("- name:", 0, m.start())
        nxt = text.find("- name:", m.end())
        task = text[start : nxt if nxt != -1 else len(text)]
        line = text.count("\n", 0, m.start()) + 1
        check(
            'ca_path: "{{ (monitoring_central_ca_file | trim) or omit }}"' in task,
            f"{rel}:{line}: a call to monitoring_central_url needs ca_path from monitoring_central_ca_file",
        )
check(callers >= 3, f"expected at least 3 calls to monitoring_central_url (onboard x2, rotate x1), found {callers}")

variables = (ANSIBLE / "docs" / "reference" / "variables.md").read_text()
for v in ("monitoring_central_url", "monitoring_central_ca_file"):
    check(f"| `{v}` |" in variables, f"docs/reference/variables.md: document {v}")

if errors:
    print("FAIL central-url-test")
    for e in errors:
        print("  " + e)
    sys.exit(1)
print(f"ok central-url-test ({callers} calls checked)")
