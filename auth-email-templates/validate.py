# -*- coding: utf-8 -*-
"""Validates the generated templates: HTML tag balance, file size under
20 KB, and that every {{ .Var }} used in a file is on the allowed list
for that template per the Supabase docs."""
import json
import os
import re
from html.parser import HTMLParser

OUT = os.path.dirname(os.path.abspath(__file__))

# Void elements need no closing tag.
VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

ALLOWED = {
    "confirm-sign-up": {"ConfirmationURL", "Token", "TokenHash", "SiteURL", "RedirectTo", "Data", "Email"},
    "invite-user": {"ConfirmationURL", "Token", "TokenHash", "SiteURL", "RedirectTo", "Data", "Email"},
    "magic-link-otp": {"ConfirmationURL", "Token", "TokenHash", "SiteURL", "RedirectTo", "Data", "Email"},
    "change-email-address": {"ConfirmationURL", "Token", "TokenHash", "SiteURL", "RedirectTo", "Data", "Email", "NewEmail"},
    "reset-password": {"ConfirmationURL", "Token", "TokenHash", "SiteURL", "RedirectTo", "Data", "Email"},
    "reauthentication": {"Token", "SiteURL", "Data", "Email"},
    "password-changed": {"Email", "Data"},
    "email-address-changed": {"Email", "OldEmail", "Data"},
    "phone-number-changed": {"Phone", "OldPhone", "Data"},
    "sign-in-method-linked": {"Provider", "Email", "Data"},
    "sign-in-method-removed": {"Provider", "Email", "Data"},
    "mfa-method-added": {"FactorType", "Email", "Data"},
    "mfa-method-removed": {"FactorType", "Email", "Data"},
}


class BalanceChecker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass  # self-closed, fine either way

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if not self.stack:
            self.errors.append(f"unexpected closing </{tag}> with empty stack")
            return
        if self.stack[-1] == tag:
            self.stack.pop()
        elif tag in self.stack:
            # Mismatched but present -- pop until found, flag it.
            self.errors.append(f"mismatched closing </{tag}>, stack top was <{self.stack[-1]}>")
            while self.stack and self.stack[-1] != tag:
                self.stack.pop()
            if self.stack:
                self.stack.pop()
        else:
            self.errors.append(f"closing </{tag}> has no matching open tag")


VAR_RE = re.compile(r"\{\{\s*\.(\w+)\s*\}\}")

all_ok = True
manifest = json.load(open(os.path.join(OUT, "manifest.json"), encoding="utf-8"))

for entry in manifest:
    slug = entry["slug"]
    path = os.path.join(OUT, f"{slug}.html")
    with open(path, encoding="utf-8") as f:
        content = f.read()

    size = os.path.getsize(path)
    size_ok = size < 20 * 1024

    checker = BalanceChecker()
    checker.feed(content)
    checker.close()
    balance_ok = not checker.errors and not checker.stack

    used_vars = set(VAR_RE.findall(content))
    allowed = ALLOWED[slug]
    disallowed = used_vars - allowed
    manifest_vars = set(entry["variables"])
    manifest_mismatch = used_vars != manifest_vars

    status = "OK" if (size_ok and balance_ok and not disallowed and not manifest_mismatch) else "FAIL"
    print(f"[{status}] {slug}.html  size={size}B  vars={sorted(used_vars)}")
    if not size_ok:
        print(f"  ! size {size} >= 20480 bytes")
        all_ok = False
    if not balance_ok:
        print(f"  ! tag balance errors: {checker.errors}  unclosed stack: {checker.stack}")
        all_ok = False
    if disallowed:
        print(f"  ! variables not documented for this template: {sorted(disallowed)}")
        all_ok = False
    if manifest_mismatch:
        print(f"  ! manifest variables {sorted(manifest_vars)} != vars found in file {sorted(used_vars)}")
        all_ok = False

print()
print("ALL OK" if all_ok else "VALIDATION FAILED")
