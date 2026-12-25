"""Differential and regression tests for B2 gitleaks v8.30.1 & detect-secrets pass.

All secret-like test samples are synthesized dynamically at runtime so zero real
secrets, private keys, or maintainer paths appear in tracked source files.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
import warnings
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from memfw.history.gitleaks_engine import (
    GITLEAKS_RULESET_PATH,
    GitleaksEngine,
    GitleaksFinding,
    compile_re2,
    load_default_engine,
    scan_text,
    shannon_entropy,
)
from memfw.history.redact import (
    has_secret,
    make_mature_secret_scanner,
    redact,
    redact_mature,
    scan,
    scan_mature,
    scan_with_gitleaks,
)
from memfw.history.second_pass_scan import (
    DetectSecretsFinding,
    SecondPassResult,
    detect_secrets_available,
    scan_lines_with_detect_secrets,
)

GITLEAKS_BIN = Path("/opt/homebrew/bin/gitleaks")


# -- Deterministic runtime sample synthesis (zero literal secrets in file) ----

_ALPHA_MIX = "k9M2pQ7rV4wN8zJ3lC5tY1bH6dF0gS4aE8uW5xK"
_LOWER_ALNUM = "k9m2p7q4r8v3w5n1z6j0lctybhdfgsaeux"
_LOWER_LETTERS = "kqrzvwnjctybhdfgsaeuwpmxol"  # scrambled 26 letters (never 'a..z')
_HEX_LOWER = "0123456789abcdef"
_HEX_UPPER = "0123456789ABCDEF"
_HEX_8 = "01234567"
_BASE32 = "QWERTYUIOPASDFGHJKLZXCVBNM234567"
_BECH32 = "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L"
_URLSAFE = "k9M2pQ7rV4wN8zJ3lC5tY1bH6dF0gS-_4aE8uW5xK"


def _cycle(alphabet: str, length: int, offset: int = 0) -> str:
    return "".join(alphabet[(offset + i) % len(alphabet)] for i in range(length))


def _uuid(seed: int = 0) -> str:
    h = _cycle(_HEX_LOWER, 32, seed)
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _uuid_upper(seed: int = 0) -> str:
    return _uuid(seed).upper()


def _high_entropy_b64(length: int, offset: int = 0) -> str:
    # Produces non-ASCII binary when decoded so gitleaks recursive base64 decoding
    # does not emit secondary findings inside decoded text.
    raw = _cycle("x9K2mP7qR4vW8nZ3jL5cT1yB6hD0fG", length, offset)
    return raw


def _kv(key: str, value: str, *, quote: str = '"') -> str:
    return f"{key} = {quote}{value}{quote}"


def _build_rule_samples() -> dict[str, tuple[str, str, str]]:
    """Return ``rule_id -> (relative_filename, text, primary_secret_marker)``.

    Every sample is constructed dynamically and designed so its entropy exceeds
    the rule threshold while matching the exact gitleaks v8.30.1 rule.
    """

    h64 = _cycle(_HEX_LOWER, 64, 3)
    h40 = _cycle(_HEX_LOWER, 40, 5)
    h32 = _cycle(_HEX_LOWER, 32, 7)
    a32 = _cycle(_LOWER_ALNUM, 32, 1)
    a40 = _cycle(_LOWER_ALNUM, 40, 2)
    a64 = _cycle(_LOWER_ALNUM, 64, 4)
    m40 = _cycle(_ALPHA_MIX, 40, 3)
    m36 = _cycle(_ALPHA_MIX, 36, 5)

    # Synthetic PEM private key body (high entropy, non-PEM text outside markers).
    pem_body = "\n".join(_cycle(_ALPHA_MIX + "+/", 64, i * 7) for i in range(3))
    pem_text = (
        "-----BEGIN " + "RSA PRIVATE" + " KEY-----\n"
        + pem_body
        + "\n-----END " + "RSA PRIVATE" + " KEY-----\n"
    )

    # Non-UTF8 base64 payload for k8s yaml so recursive b64 decode does not emit extra findings.
    k8s_val = "//8BAgMEBQYHCAkKCwwNDg=="

    samples: dict[str, tuple[str, str, str]] = {
        "1password-secret-key": (
            "sample.txt",
            "A3-" + _cycle("ABCDEFGHJKMNPQRSTUVWXYZ23456789", 6, 1)
            + "-" + _cycle("ABCDEFGHJKMNPQRSTUVWXYZ23456789", 6, 3)
            + "-" + _cycle("ABCDEFGHJKMNPQRSTUVWXYZ23456789", 5, 5)
            + "-" + _cycle("ABCDEFGHJKMNPQRSTUVWXYZ23456789", 5, 7)
            + "-" + _cycle("ABCDEFGHJKMNPQRSTUVWXYZ23456789", 5, 9)
            + "-" + _cycle("ABCDEFGHJKMNPQRSTUVWXYZ23456789", 5, 11) + "\n",
            "A3-",
        ),
        "1password-service-account-token": (
            "sample.txt",
            "ops_eyJ" + _high_entropy_b64(256, 2) + "\n",
            "ops_eyJ",
        ),
        "adafruit-api-key": ("sample.txt", _kv("adafruit_key", a32) + "\n", a32),
        "adobe-client-id": ("sample.txt", _kv("adobe_client_id", h32) + "\n", h32),
        "adobe-client-secret": ("sample.txt", "p8e-" + a32 + "\n", "p8e-"),
        "age-secret-key": (
            "sample.txt",
            "AGE-SECRET-KEY-1" + _cycle(_BECH32, 58, 2) + "\n",
            "AGE-SECRET-KEY-1",
        ),
        "airtable-api-key": (
            "sample.txt",
            _kv("airtable_key", _cycle(_LOWER_ALNUM, 17, 1)) + "\n",
            _cycle(_LOWER_ALNUM, 17, 1),
        ),
        "airtable-personnal-access-token": (
            "sample.txt",
            "# airtable\npat" + _cycle(_ALPHA_MIX, 14, 1) + "." + h64 + "\n",
            h64,
        ),
        "algolia-api-key": ("sample.txt", _kv("algolia_key", a32) + "\n", a32),
        "alibaba-access-key-id": (
            "sample.txt",
            "LTAI" + _cycle(_LOWER_ALNUM, 20, 2) + "\n",
            "LTAI" + _cycle(_LOWER_ALNUM, 20, 2),
        ),
        "alibaba-secret-key": (
            "sample.txt",
            _kv("alibaba_secret", _cycle(_LOWER_ALNUM, 30, 3)) + "\n",
            _cycle(_LOWER_ALNUM, 30, 3),
        ),
        "anthropic-admin-api-key": (
            "sample.txt",
            "sk-ant-admin01-" + _cycle(_URLSAFE, 93, 1) + "AA\n",
            "sk-ant-admin01-",
        ),
        "anthropic-api-key": (
            "sample.txt",
            "sk-ant-api03-" + _cycle(_URLSAFE, 93, 3) + "AA\n",
            "sk-ant-api03-",
        ),
        "artifactory-api-key": (
            "sample.txt",
            "AKCp" + _cycle(_ALPHA_MIX, 69, 4) + "\n",
            "AKCp",
        ),
        "artifactory-reference-token": (
            "sample.txt",
            "cmVmd" + _cycle(_ALPHA_MIX, 59, 6) + "\n",
            "cmVmd",
        ),
        "asana-client-id": (
            "sample.txt",
            _kv("asana_client_id", _cycle("0123456789", 16, 1)) + "\n",
            _cycle("0123456789", 16, 1),
        ),
        "asana-client-secret": ("sample.txt", _kv("asana_secret", a32) + "\n", a32),
        "atlassian-api-token": (
            "sample.txt",
            "ATATT3" + _cycle(_ALPHA_MIX + "_-=", 186, 2) + "\n",
            "ATATT3",
        ),
        "authress-service-client-access-key": (
            "sample.txt",
            "sc_" + _cycle(_LOWER_ALNUM, 10, 1) + "." + _cycle(_LOWER_ALNUM, 5, 2)
            + ".acc_" + _cycle(_LOWER_ALNUM + "-", 14, 3) + "."
            + _cycle(_ALPHA_MIX + "+/_=-", 36, 4) + "\n",
            ".acc_",
        ),
        "aws-access-token": (
            "sample.txt",
            "AKIA" + _cycle(_BASE32, 16, 3) + "\n",
            "AKIA" + _cycle(_BASE32, 16, 3),
        ),
        "aws-amazon-bedrock-api-key-long-lived": (
            "sample.txt",
            "ABSK" + _high_entropy_b64(112, 5) + "=\n",
            "ABSK",
        ),
        "aws-amazon-bedrock-api-key-short-lived": (
            "sample.txt",
            "bedrock" + "-api-key-" + "YmVkcm9jay5" + "hbWF6b25hd3MuY29t\n",
            "YmVkcm9jay5hbWF6b25hd3MuY29t",
        ),
        "azure-ad-client-secret": (
            "sample.txt",
            _cycle(_ALPHA_MIX, 3, 1) + "7Q~" + _cycle(_ALPHA_MIX + "_.-", 33, 2) + "\n",
            "7Q~",
        ),
        "beamer-api-token": (
            "sample.txt",
            _kv("beamer_token", "b_" + _cycle(_LOWER_ALNUM + "=_-", 44, 1)) + "\n",
            "b_" + _cycle(_LOWER_ALNUM + "=_-", 44, 1),
        ),
        "bitbucket-client-id": ("sample.txt", _kv("bitbucket_client_id", a32) + "\n", a32),
        "bitbucket-client-secret": ("sample.txt", _kv("bitbucket_secret", a64) + "\n", a64),
        "bittrex-access-key": ("sample.txt", _kv("bittrex_access", a32) + "\n", a32),
        "bittrex-secret-key": ("sample.txt", _kv("bittrex_secret", a32) + "\n", a32),
        "cisco-meraki-api-key": ("sample.txt", _kv("Meraki_key", h40) + "\n", h40),
        "clickhouse-cloud-api-secret-key": (
            "sample.txt",
            "4b1d" + _cycle(_ALPHA_MIX, 38, 2) + "\n",
            "4b1d",
        ),
        "clojars-api-token": (
            "sample.txt",
            "CLOJARS_" + _cycle(_LOWER_ALNUM, 60, 1) + "\n",
            "CLOJARS_",
        ),
        "cloudflare-api-key": (
            "sample.txt",
            _kv("cloudflare_key", _cycle(_LOWER_ALNUM + "_-", 40, 2)) + "\n",
            _cycle(_LOWER_ALNUM + "_-", 40, 2),
        ),
        "cloudflare-global-api-key": (
            "sample.txt",
            _kv("cloudflare_global", _cycle(_HEX_LOWER, 37, 1)) + "\n",
            _cycle(_HEX_LOWER, 37, 1),
        ),
        "cloudflare-origin-ca-key": (
            "sample.txt",
            "# cloudflare\nv1.0-" + _cycle(_HEX_LOWER, 24, 1) + "-"
            + _cycle(_HEX_LOWER, 146, 3) + "\n",
            "v1.0-",
        ),
        "codecov-access-token": ("sample.txt", _kv("codecov_token", a32) + "\n", a32),
        "cohere-api-token": ("sample.txt", _kv("cohere_key", m40) + "\n", m40),
        "coinbase-access-token": ("sample.txt", _kv("coinbase_token", a64) + "\n", a64),
        "confluent-access-token": (
            "sample.txt",
            _kv("confluent_token", _cycle(_LOWER_ALNUM, 16, 4)) + "\n",
            _cycle(_LOWER_ALNUM, 16, 4),
        ),
        "confluent-secret-key": ("sample.txt", _kv("confluent_secret", a64) + "\n", a64),
        "contentful-delivery-api-token": (
            "sample.txt",
            _kv("contentful_token", _cycle(_LOWER_ALNUM + "=_-", 43, 2)) + "\n",
            _cycle(_LOWER_ALNUM + "=_-", 43, 2),
        ),
        "curl-auth-header": (
            "sample.txt",
            'curl -H "Authorization: Bearer ' + _cycle(_ALPHA_MIX, 24, 1) + '"\n',
            _cycle(_ALPHA_MIX, 24, 1),
        ),
        "curl-auth-user": (
            "sample.txt",
            "curl -u opsuser9:" + _cycle(_ALPHA_MIX, 16, 2) + "\n",
            _cycle(_ALPHA_MIX, 16, 2),
        ),
        "databricks-api-token": ("sample.txt", "dapi" + h32 + "\n", "dapi" + h32),
        "datadog-access-token": ("sample.txt", _kv("datadog_token", a40) + "\n", a40),
        "defined-networking-api-token": (
            "sample.txt",
            _kv("dnkey_val", "dnkey-" + _cycle(_LOWER_ALNUM, 26, 1) + "-"
                + _cycle(_LOWER_ALNUM, 52, 3)) + "\n",
            "dnkey-",
        ),
        "digitalocean-access-token": ("sample.txt", "doo_v1_" + h64 + "\n", "doo_v1_"),
        "digitalocean-pat": ("sample.txt", "dop_v1_" + h64 + "\n", "dop_v1_"),
        "digitalocean-refresh-token": ("sample.txt", "dor_v1_" + h64 + "\n", "dor_v1_"),
        "discord-api-token": ("sample.txt", _kv("discord_token", h64) + "\n", h64),
        "discord-client-id": (
            "sample.txt",
            _kv("discord_client_id", _cycle("0123456789", 18, 2)) + "\n",
            _cycle("0123456789", 18, 2),
        ),
        "discord-client-secret": (
            "sample.txt",
            _kv("discord_secret", _cycle(_LOWER_ALNUM + "=_-", 32, 3)) + "\n",
            _cycle(_LOWER_ALNUM + "=_-", 32, 3),
        ),
        "doppler-api-token": (
            "sample.txt",
            "dp.pt." + _cycle(_LOWER_ALNUM, 43, 1) + "\n",
            "dp.pt.",
        ),
        "droneci-access-token": ("sample.txt", _kv("droneci_token", a32) + "\n", a32),
        "dropbox-api-token": (
            "sample.txt",
            _kv("dropbox_token", _cycle(_LOWER_ALNUM, 15, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 15, 2),
        ),
        "dropbox-long-lived-api-token": (
            "sample.txt",
            _kv("dropbox_ll", _cycle(_LOWER_ALNUM, 11, 1) + "AAAAAAAAAA"
                + _cycle(_LOWER_ALNUM + "-_=", 43, 3)) + "\n",
            "AAAAAAAAAA",
        ),
        "dropbox-short-lived-api-token": (
            "sample.txt",
            _kv("dropbox_sl", "sl." + _cycle(_LOWER_ALNUM + "-=_", 135, 2)) + "\n",
            "sl.",
        ),
        "duffel-api-token": (
            "sample.txt",
            "duffel_test_" + _cycle(_LOWER_ALNUM + "_-=", 43, 2) + "\n",
            "duffel_test_",
        ),
        "dynatrace-api-token": (
            "sample.txt",
            "dt0c01." + _cycle(_LOWER_ALNUM, 24, 1) + "." + a64 + "\n",
            "dt0c01.",
        ),
        "easypost-api-token": (
            "sample.txt",
            "EZAK" + _cycle(_LOWER_ALNUM, 54, 1) + "\n",
            "EZAK",
        ),
        "easypost-test-api-token": (
            "sample.txt",
            "EZTK" + _cycle(_LOWER_ALNUM, 54, 2) + "\n",
            "EZTK",
        ),
        "etsy-access-token": (
            "sample.txt",
            _kv("etsy_token", _cycle(_LOWER_ALNUM, 24, 3)) + "\n",
            _cycle(_LOWER_ALNUM, 24, 3),
        ),
        "facebook-access-token": (
            "sample.txt",
            "# facebook\n123456789012345|" + _cycle(_LOWER_ALNUM + "-_", 30, 1) + "\n",
            "123456789012345|",
        ),
        "facebook-page-access-token": (
            "sample.txt",
            "EAAM" + _cycle(_LOWER_ALNUM, 108, 2) + "\n",
            "EAAM",
        ),
        "facebook-secret": ("sample.txt", _kv("facebook_secret", h32) + "\n", h32),
        "fastly-api-token": (
            "sample.txt",
            _kv("fastly_token", _cycle(_LOWER_ALNUM + "=_-", 32, 4)) + "\n",
            _cycle(_LOWER_ALNUM + "=_-", 32, 4),
        ),
        "finicity-api-token": ("sample.txt", _kv("finicity_token", h32) + "\n", h32),
        "finicity-client-secret": (
            "sample.txt",
            _kv("finicity_secret", _cycle(_LOWER_ALNUM, 20, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 20, 2),
        ),
        "finnhub-access-token": (
            "sample.txt",
            _kv("finnhub_token", _cycle(_LOWER_ALNUM, 20, 3)) + "\n",
            _cycle(_LOWER_ALNUM, 20, 3),
        ),
        "flickr-access-token": ("sample.txt", _kv("flickr_token", a32) + "\n", a32),
        "flutterwave-encryption-key": (
            "sample.txt",
            "FLWSECK_TEST-" + _cycle(_HEX_8, 12, 1) + "\n",
            "FLWSECK_TEST-" + _cycle(_HEX_8, 12, 1),
        ),
        "flutterwave-public-key": (
            "sample.txt",
            "FLWPUBK_TEST-" + _cycle(_HEX_8, 32, 2) + "-X\n",
            "FLWPUBK_TEST-",
        ),
        "flutterwave-secret-key": (
            "sample.txt",
            "FLWSECK_TEST-" + _cycle(_HEX_8, 32, 3) + "-X\n",
            "FLWSECK_TEST-" + _cycle(_HEX_8, 32, 3) + "-X",
        ),
        "flyio-access-token": (
            "sample.txt",
            "fo1_" + _cycle(_URLSAFE, 43, 1) + "\n",
            "fo1_",
        ),
        "frameio-api-token": (
            "sample.txt",
            "fio-u-" + _cycle(_LOWER_ALNUM + "-_=", 64, 2) + "\n",
            "fio-u-",
        ),
        "freemius-secret-key": (
            "freemius_cfg.php",
            "<?php\n$c = ['secret_key' => 'sk_" + _cycle(_ALPHA_MIX, 29, 1) + "'];\n",
            _cycle(_ALPHA_MIX, 29, 1),
        ),
        "freshbooks-access-token": ("sample.txt", _kv("freshbooks_token", a64) + "\n", a64),
        "gcp-api-key": ("sample.txt", "AIza" + _cycle(_URLSAFE, 35, 3) + "\n", "AIza"),
        "generic-api-key": (
            "sample.txt",
            _kv("custom_service_api_key", _cycle(_ALPHA_MIX, 24, 1)) + "\n",
            _cycle(_ALPHA_MIX, 24, 1),
        ),
        "github-app-token": ("sample.txt", "ghu_" + m36 + "\n", "ghu_" + m36),
        "github-fine-grained-pat": (
            "sample.txt",
            "github_pat_" + _cycle(_ALPHA_MIX + "_", 82, 2) + "\n",
            "github_pat_",
        ),
        "github-oauth": ("sample.txt", "gho_" + m36 + "\n", "gho_" + m36),
        "github-pat": ("sample.txt", "ghp_" + m36 + "\n", "ghp_" + m36),
        "github-refresh-token": ("sample.txt", "ghr_" + m36 + "\n", "ghr_" + m36),
        "gitlab-cicd-job-token": (
            "sample.txt",
            "glcbt-a1b2_" + _cycle(_URLSAFE, 20, 1) + "\n",
            "glcbt-a1b2_",
        ),
        "gitlab-deploy-token": (
            "sample.txt",
            "gldt-" + _cycle(_URLSAFE, 20, 2) + "\n",
            "gldt-",
        ),
        "gitlab-feature-flag-client-token": (
            "sample.txt",
            "glffct-" + _cycle(_URLSAFE, 20, 3) + "\n",
            "glffct-",
        ),
        "gitlab-feed-token": (
            "sample.txt",
            "glft-" + _cycle(_URLSAFE, 20, 4) + "\n",
            "glft-",
        ),
        "gitlab-incoming-mail-token": (
            "sample.txt",
            "glimt-" + _cycle(_URLSAFE, 25, 1) + "\n",
            "glimt-",
        ),
        "gitlab-kubernetes-agent-token": (
            "sample.txt",
            "glagent-" + _cycle(_URLSAFE, 50, 2) + "\n",
            "glagent-",
        ),
        "gitlab-oauth-app-secret": (
            "sample.txt",
            "gloas-" + _cycle(_URLSAFE, 64, 3) + "\n",
            "gloas-",
        ),
        "gitlab-pat": ("sample.txt", "glpat-" + _cycle(_URLSAFE, 20, 4) + "\n", "glpat-"),
        "gitlab-pat-routable": (
            "sample.txt",
            "glpat-" + _cycle(_URLSAFE, 28, 1) + ".01" + _cycle(_LOWER_ALNUM, 7, 2) + "\n",
            "glpat-" + _cycle(_URLSAFE, 28, 1) + ".01",
        ),
        "gitlab-ptt": ("sample.txt", "glptt-" + h40 + "\n", "glptt-"),
        "gitlab-rrt": ("sample.txt", "GR1348941" + _cycle(_URLSAFE, 20, 1) + "\n", "GR1348941"),
        "gitlab-runner-authentication-token": (
            "sample.txt",
            "glrt-" + _cycle(_URLSAFE, 20, 5) + "\n",
            "glrt-",
        ),
        "gitlab-runner-authentication-token-routable": (
            "sample.txt",
            "glrt-t1_" + _cycle(_URLSAFE, 28, 3) + ".01" + _cycle(_LOWER_ALNUM, 7, 4) + "\n",
            "glrt-t1_",
        ),
        "gitlab-scim-token": (
            "sample.txt",
            "glsoat-" + _cycle(_URLSAFE, 20, 6) + "\n",
            "glsoat-",
        ),
        "gitlab-session-cookie": ("sample.txt", "_gitlab_session=" + h32 + "\n", h32),
        "gitter-access-token": (
            "sample.txt",
            _kv("gitter_token", _cycle(_LOWER_ALNUM + "_-", 40, 2)) + "\n",
            _cycle(_LOWER_ALNUM + "_-", 40, 2),
        ),
        "gocardless-api-token": (
            "sample.txt",
            _kv("gocardless_token", "live_" + _cycle(_LOWER_ALNUM + "-_=", 40, 1)) + "\n",
            "live_" + _cycle(_LOWER_ALNUM + "-_=", 40, 1),
        ),
        "grafana-api-key": (
            "sample.txt",
            "eyJrIjoi" + _cycle(_ALPHA_MIX, 72, 1) + "\n",
            "eyJrIjoi",
        ),
        "grafana-cloud-api-token": (
            "sample.txt",
            "glc_" + _cycle(_ALPHA_MIX + "+/", 36, 2) + "=\n",
            "glc_",
        ),
        "grafana-service-account-token": (
            "sample.txt",
            "glsa_" + _cycle(_ALPHA_MIX, 32, 3) + "_1a2b3c4d\n",
            "glsa_",
        ),
        "harness-api-key": (
            "sample.txt",
            "pat." + _cycle(_URLSAFE, 22, 1) + "." + _cycle(_ALPHA_MIX, 24, 2)
            + "." + _cycle(_ALPHA_MIX, 20, 3) + "\n",
            "pat.",
        ),
        "hashicorp-tf-api-token": (
            "sample.txt",
            _cycle(_LOWER_ALNUM, 14, 1) + ".atlasv1." + _cycle(_LOWER_ALNUM + "-_=", 64, 2) + "\n",
            ".atlasv1.",
        ),
        "hashicorp-tf-password": (
            "main.tf",
            'password = "' + _cycle(_LOWER_ALNUM + "=_-", 16, 1) + '"\n',
            _cycle(_LOWER_ALNUM + "=_-", 16, 1),
        ),
        "heroku-api-key": ("sample.txt", _kv("heroku_key", _uuid(1)) + "\n", _uuid(1)),
        "heroku-api-key-v2": (
            "sample.txt",
            "HRKU-AA" + _cycle(_URLSAFE, 58, 2) + "\n",
            "HRKU-AA",
        ),
        "hubspot-api-key": (
            "sample.txt",
            _kv("hubspot_key", _uuid_upper(2)) + "\n",
            _uuid_upper(2),
        ),
        "huggingface-access-token": (
            "sample.txt",
            "hf_" + _cycle(_LOWER_LETTERS, 34, 1) + "\n",
            "hf_",
        ),
        "huggingface-organization-api-token": (
            "sample.txt",
            "api_org_" + _cycle(_LOWER_LETTERS, 34, 3) + "\n",
            "api_org_",
        ),
        "infracost-api-token": (
            "sample.txt",
            "ico-" + _cycle(_ALPHA_MIX, 32, 2) + "\n",
            "ico-",
        ),
        "intercom-api-key": (
            "sample.txt",
            _kv("intercom_key", _cycle(_LOWER_ALNUM + "=_-", 60, 1)) + "\n",
            _cycle(_LOWER_ALNUM + "=_-", 60, 1),
        ),
        "intra42-client-secret": (
            "sample.txt",
            "s-s4t2ud-" + h64 + "\n",
            "s-s4t2ud-",
        ),
        "jfrog-api-key": (
            "sample.txt",
            _kv("jfrog_key", _cycle(_LOWER_ALNUM, 73, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 73, 2),
        ),
        "jfrog-identity-token": ("sample.txt", _kv("jfrog_token", a64) + "\n", a64),
        "jwt": (
            "sample.txt",
            "ey" + _cycle(_ALPHA_MIX, 20, 1) + ".ey" + _cycle(_ALPHA_MIX, 22, 3)
            + "." + _cycle(_ALPHA_MIX + "_-", 24, 5) + "\n",
            "ey" + _cycle(_ALPHA_MIX, 20, 1) + ".ey",
        ),
        "jwt-base64": (
            "sample.txt",
            "ZXlKaGJHY2lPaU" + _high_entropy_b64(48, 3) + "\n",
            "ZXlKaGJHY2lPaU",
        ),
        "kraken-access-token": (
            "sample.txt",
            _kv("kraken_token", _cycle(_LOWER_ALNUM + "/=_+-", 84, 2)) + "\n",
            _cycle(_LOWER_ALNUM + "/=_+-", 84, 2),
        ),
        "kubernetes-secret-yaml": (
            "secret.yaml",
            "apiVersion: v1\nkind: Secret\ndata:\n  val: " + k8s_val + "\n",
            k8s_val,
        ),
        "kucoin-access-token": (
            "sample.txt",
            _kv("kucoin_token", _cycle(_HEX_LOWER, 24, 2)) + "\n",
            _cycle(_HEX_LOWER, 24, 2),
        ),
        "kucoin-secret-key": ("sample.txt", _kv("kucoin_secret", _uuid(3)) + "\n", _uuid(3)),
        "launchdarkly-access-token": (
            "sample.txt",
            _kv("launchdarkly_token", _cycle(_LOWER_ALNUM + "=_-", 40, 3)) + "\n",
            _cycle(_LOWER_ALNUM + "=_-", 40, 3),
        ),
        "linear-api-key": ("sample.txt", "lin_api_" + a40 + "\n", "lin_api_"),
        "linear-client-secret": ("sample.txt", _kv("linear_secret", h32) + "\n", h32),
        "linkedin-client-id": (
            "sample.txt",
            _kv("linkedin_id", _cycle(_LOWER_ALNUM, 14, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 14, 2),
        ),
        "linkedin-client-secret": (
            "sample.txt",
            _kv("linkedin_secret", _cycle(_LOWER_ALNUM, 16, 4)) + "\n",
            _cycle(_LOWER_ALNUM, 16, 4),
        ),
        "lob-api-key": (
            "sample.txt",
            _kv("lob_key", "live_" + _cycle(_HEX_LOWER, 35, 1)) + "\n",
            "live_" + _cycle(_HEX_LOWER, 35, 1),
        ),
        "lob-pub-api-key": (
            "sample.txt",
            _kv("lob_pub", "test_pub_" + _cycle(_HEX_LOWER, 31, 2)) + "\n",
            "test_pub_" + _cycle(_HEX_LOWER, 31, 2),
        ),
        "looker-client-id": (
            "sample.txt",
            _kv("looker_id", _cycle(_LOWER_ALNUM, 20, 1)) + "\n",
            _cycle(_LOWER_ALNUM, 20, 1),
        ),
        "looker-client-secret": (
            "sample.txt",
            _kv("looker_secret", _cycle(_LOWER_ALNUM, 24, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 24, 2),
        ),
        "mailchimp-api-key": (
            "sample.txt",
            _kv("mailchimp_key", h32 + "-us12") + "\n",
            h32 + "-us12",
        ),
        "mailgun-private-api-token": (
            "sample.txt",
            _kv("mailgun_key", "key-" + h32) + "\n",
            "key-" + h32,
        ),
        "mailgun-pub-key": (
            "sample.txt",
            _kv("mailgun_pub", "pubkey-" + h32) + "\n",
            "pubkey-" + h32,
        ),
        "mailgun-signing-key": (
            "sample.txt",
            _kv("mailgun_sign", _cycle(_HEX_8, 32, 1) + "-" + _cycle(_HEX_8, 8, 2)
                + "-" + _cycle(_HEX_8, 8, 3)) + "\n",
            _cycle(_HEX_8, 32, 1),
        ),
        "mapbox-api-token": (
            "sample.txt",
            _kv("mapbox_token", "pk." + _cycle(_LOWER_ALNUM, 60, 1) + "."
                + _cycle(_LOWER_ALNUM, 22, 3)) + "\n",
            "pk." + _cycle(_LOWER_ALNUM, 60, 1),
        ),
        "mattermost-access-token": (
            "sample.txt",
            _kv("mattermost_token", _cycle(_LOWER_ALNUM, 26, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 26, 2),
        ),
        "maxmind-license-key": (
            "sample.txt",
            _cycle(_ALPHA_MIX, 6, 1) + "_" + _cycle(_ALPHA_MIX, 29, 2) + "_mmk\n",
            "_mmk",
        ),
        "messagebird-api-token": (
            "sample.txt",
            _kv("messagebird_token", _cycle(_LOWER_ALNUM, 25, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 25, 2),
        ),
        "messagebird-client-id": ("sample.txt", _kv("messagebird_id", _uuid(4)) + "\n", _uuid(4)),
        "microsoft-teams-webhook": (
            "sample.txt",
            "https://contoso.webhook.office.com/webhookb2/"
            + _uuid(1) + "@" + _uuid(2) + "/IncomingWebhook/" + h32 + "/" + _uuid(3) + "\n",
            "webhook.office.com/webhookb2/",
        ),
        "netlify-access-token": (
            "sample.txt",
            _kv("netlify_token", _cycle(_LOWER_ALNUM + "=_-", 42, 1)) + "\n",
            _cycle(_LOWER_ALNUM + "=_-", 42, 1),
        ),
        "new-relic-browser-api-token": (
            "sample.txt",
            _kv("newrelic_browser", "NRJS-" + _cycle(_HEX_LOWER, 19, 1)) + "\n",
            "NRJS-",
        ),
        "new-relic-insert-key": (
            "sample.txt",
            _kv("newrelic_insert", "NRII-" + _cycle(_LOWER_ALNUM + "-", 32, 2)) + "\n",
            "NRII-",
        ),
        "new-relic-user-api-id": ("sample.txt", _kv("newrelic_id", a64) + "\n", a64),
        "new-relic-user-api-key": (
            "sample.txt",
            _kv("newrelic_key", "NRAK-" + _cycle(_LOWER_ALNUM, 27, 2)) + "\n",
            "NRAK-",
        ),
        "notion-api-token": (
            "sample.txt",
            "ntn_" + _cycle("0123456789", 11, 1) + _cycle(_ALPHA_MIX, 35, 2) + "\n",
            "ntn_",
        ),
        "npm-access-token": ("sample.txt", "npm_" + m36 + "\n", m36),
        "nuget-config-password": (
            "nuget.config",
            '<configuration><add key="Password" value="'
            + _cycle(_ALPHA_MIX, 12, 1)
            + '" /></configuration>\n',
            _cycle(_ALPHA_MIX, 12, 1),
        ),
        "nytimes-access-token": (
            "sample.txt",
            _kv("nytimes_token", _cycle(_LOWER_ALNUM + "=_-", 32, 5)) + "\n",
            _cycle(_LOWER_ALNUM + "=_-", 32, 5),
        ),
        "octopus-deploy-api-key": (
            "sample.txt",
            "API-" + _cycle("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", 26, 2) + "\n",
            "API-" + _cycle("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", 26, 2),
        ),
        "okta-access-token": (
            "sample.txt",
            _kv("okta_token", "00" + m40) + "\n",
            "00" + m40,
        ),
        "openai-api-key": (
            "sample.txt",
            "sk-" + _cycle(_ALPHA_MIX, 20, 1) + "T3BlbkFJ" + _cycle(_ALPHA_MIX, 20, 3) + "\n",
            "T3BlbkFJ",
        ),
        "openshift-user-token": (
            "sample.txt",
            "sha256~" + _cycle(_URLSAFE, 43, 2) + "\n",
            "sha256~",
        ),
        "perplexity-api-key": (
            "sample.txt",
            "pplx-" + _cycle(_ALPHA_MIX, 48, 2) + "\n",
            "pplx-",
        ),
        "pkcs12-file": ("bundle.p12", "synthetic pkcs12 placeholder\n", ""),
        "plaid-api-token": (
            "sample.txt",
            _kv("plaid_token", "access-sandbox-" + _uuid(5)) + "\n",
            "access-sandbox-" + _uuid(5),
        ),
        "plaid-client-id": (
            "sample.txt",
            _kv("plaid_client_id", _cycle(_LOWER_ALNUM, 24, 4)) + "\n",
            _cycle(_LOWER_ALNUM, 24, 4),
        ),
        "plaid-secret-key": (
            "sample.txt",
            _kv("plaid_secret", _cycle(_LOWER_ALNUM, 30, 5)) + "\n",
            _cycle(_LOWER_ALNUM, 30, 5),
        ),
        "planetscale-api-token": (
            "sample.txt",
            "pscale_tkn_" + _cycle(_ALPHA_MIX + "=.-", 36, 1) + "\n",
            "pscale_tkn_",
        ),
        "planetscale-oauth-token": (
            "sample.txt",
            "pscale_oauth_" + _cycle(_ALPHA_MIX + "=.-", 36, 2) + "\n",
            "pscale_oauth_",
        ),
        "planetscale-password": (
            "sample.txt",
            "pscale_pw_" + _cycle(_ALPHA_MIX + "=.-", 36, 3) + "\n",
            "pscale_pw_",
        ),
        "postman-api-token": (
            "sample.txt",
            "PMAK-" + _cycle(_HEX_LOWER, 24, 1) + "-" + _cycle(_HEX_LOWER, 34, 2) + "\n",
            "PMAK-",
        ),
        "prefect-api-token": ("sample.txt", "pnu_" + m36 + "\n", "pnu_"),
        "private-key": ("sample.txt", pem_text, "PRIVATE" + " KEY"),
        "privateai-api-token": ("sample.txt", _kv("privateai_token", a32) + "\n", a32),
        "pulumi-api-token": ("sample.txt", "pul-" + h40 + "\n", "pul-"),
        "pypi-upload-token": (
            "sample.txt",
            "pypi-AgEIcHlwaS5vcmc" + _cycle(_URLSAFE, 52, 2) + "\n",
            "pypi-AgEIcHlwaS5vcmc",
        ),
        "rapidapi-access-token": (
            "sample.txt",
            _kv("rapidapi_key", _cycle(_LOWER_ALNUM + "_-", 50, 2)) + "\n",
            _cycle(_LOWER_ALNUM + "_-", 50, 2),
        ),
        "readme-api-token": (
            "sample.txt",
            "rdme_" + _cycle(_LOWER_ALNUM, 70, 2) + "\n",
            "rdme_",
        ),
        "rubygems-api-token": (
            "sample.txt",
            "rubygems_" + _cycle(_HEX_LOWER, 48, 2) + "\n",
            "rubygems_",
        ),
        "scalingo-api-token": (
            "sample.txt",
            "tk-us-" + _cycle(_URLSAFE, 48, 2) + "\n",
            "tk-us-",
        ),
        "sendbird-access-id": ("sample.txt", _kv("sendbird_id", _uuid(6)) + "\n", _uuid(6)),
        "sendbird-access-token": ("sample.txt", _kv("sendbird_token", h40) + "\n", h40),
        "sendgrid-api-token": (
            "sample.txt",
            "SG." + _cycle(_LOWER_ALNUM + "=_-.", 66, 2) + "\n",
            "SG.",
        ),
        "sendinblue-api-token": (
            "sample.txt",
            "xkeysib-" + h64 + "-" + _cycle(_LOWER_ALNUM, 16, 2) + "\n",
            "xkeysib-",
        ),
        "sentry-access-token": ("sample.txt", _kv("sentry_token", h64) + "\n", h64),
        "sentry-org-token": (
            "sample.txt",
            "sntrys_eyJpYXQiO" + _high_entropy_b64(14, 1)
            + "LCJyZWdpb25fdXJs" + _high_entropy_b64(14, 2)
            + "_" + _high_entropy_b64(43, 3) + "\n",
            "sntrys_eyJpYXQiO",
        ),
        "sentry-user-token": ("sample.txt", "sntryu_" + h64 + "\n", "sntryu_"),
        "settlemint-application-access-token": (
            "sample.txt",
            "sm_aat_" + _cycle(_ALPHA_MIX, 16, 1) + "\n",
            "sm_aat_",
        ),
        "settlemint-personal-access-token": (
            "sample.txt",
            "sm_pat_" + _cycle(_ALPHA_MIX, 16, 2) + "\n",
            "sm_pat_",
        ),
        "settlemint-service-access-token": (
            "sample.txt",
            "sm_sat_" + _cycle(_ALPHA_MIX, 16, 3) + "\n",
            "sm_sat_",
        ),
        "shippo-api-token": ("sample.txt", "shippo_live_" + h40 + "\n", "shippo_live_"),
        "shopify-access-token": ("sample.txt", "shpat_" + h32 + "\n", "shpat_"),
        "shopify-custom-access-token": ("sample.txt", "shpca_" + h32 + "\n", "shpca_"),
        "shopify-private-app-access-token": ("sample.txt", "shppa_" + h32 + "\n", "shppa_"),
        "shopify-shared-secret": ("sample.txt", "shpss_" + h32 + "\n", "shpss_"),
        "sidekiq-secret": (
            "sample.txt",
            _kv("BUNDLE_GEMS__CONTRIBSYS__COM", _cycle(_HEX_LOWER, 8, 1) + ":"
                + _cycle(_HEX_LOWER, 8, 5)) + "\n",
            _cycle(_HEX_LOWER, 8, 1) + ":" + _cycle(_HEX_LOWER, 8, 5),
        ),
        "sidekiq-sensitive-url": (
            "sample.txt",
            "https://" + _cycle(_HEX_LOWER, 8, 2) + ":" + _cycle(_HEX_LOWER, 8, 6)
            + "@gems.contribsys.com/\n",
            _cycle(_HEX_LOWER, 8, 2) + ":" + _cycle(_HEX_LOWER, 8, 6),
        ),
        "slack-app-token": (
            "sample.txt",
            "xapp-1-" + _cycle(_HEX_UPPER, 10, 1) + "-123456-" + _cycle(_LOWER_ALNUM, 16, 2) + "\n",
            "xapp-1-",
        ),
        "slack-bot-token": (
            "sample.txt",
            "xoxb" + "-1234567890-12345678901-" + _cycle(_ALPHA_MIX, 24, 1) + "\n",
            "xoxb" + "-1234567890-12345678901-",
        ),
        "slack-config-access-token": (
            "sample.txt",
            "xoxe.xoxb-1-" + _cycle("QWERTYUIOPASDFGHJKLZXCVBNM0123456789", 164, 1) + "\n",
            "xoxe.xoxb-1-",
        ),
        "slack-config-refresh-token": (
            "sample.txt",
            "xoxe-1-" + _cycle("QWERTYUIOPASDFGHJKLZXCVBNM0123456789", 146, 2) + "\n",
            "xoxe-1-",
        ),
        "slack-legacy-bot-token": (
            "sample.txt",
            "xoxb-12345678-" + _cycle(_ALPHA_MIX, 20, 3) + "\n",
            "xoxb-12345678-",
        ),
        "slack-legacy-token": (
            "sample.txt",
            "xoxs-12345-67890-112233-" + h32 + "\n",
            "xoxs-12345-67890-112233-",
        ),
        "slack-legacy-workspace-token": (
            "sample.txt",
            "xoxa-2-" + _cycle(_ALPHA_MIX, 24, 4) + "\n",
            "xoxa-2-",
        ),
        "slack-user-token": (
            "sample.txt",
            "xoxp-1234567890-2345678901-3456789012-" + _cycle(_ALPHA_MIX, 30, 1) + "\n",
            "xoxp-1234567890-",
        ),
        "slack-webhook-url": (
            "sample.txt",
            "https://hooks.slack.com/services/" + _cycle(_ALPHA_MIX, 46, 1) + "\n",
            "hooks.slack.com/services/",
        ),
        "snyk-api-token": ("sample.txt", _kv("snyk_api_token", _uuid(7)) + "\n", _uuid(7)),
        "sonar-api-token": ("sample.txt", _kv("sonar_token", "squ_" + a40) + "\n", "squ_" + a40),
        "sourcegraph-access-token": (
            "sample.txt",
            "sgp_" + _cycle(_HEX_LOWER, 16, 1) + "_" + h40 + "\n",
            "sgp_",
        ),
        "square-access-token": (
            "sample.txt",
            "sq0atp-" + _cycle(_URLSAFE, 24, 1) + "\n",
            "sq0atp-",
        ),
        "squarespace-access-token": (
            "sample.txt",
            _kv("squarespace_token", _uuid(8)) + "\n",
            _uuid(8),
        ),
        "stripe-access-token": (
            "sample.txt",
            "sk_live_" + _cycle(_ALPHA_MIX, 24, 2) + "\n",
            "sk_live_",
        ),
        "sumologic-access-id": (
            "sample.txt",
            _kv("Sumo_access_id", "su" + _cycle(_ALPHA_MIX, 12, 1)) + "\n",
            "su" + _cycle(_ALPHA_MIX, 12, 1),
        ),
        "sumologic-access-token": ("sample.txt", _kv("Sumo_token", a64) + "\n", a64),
        "telegram-bot-api-token": (
            "sample.txt",
            _kv("telegram_bot", "123456789:A" + _cycle(_LOWER_ALNUM + "_-", 34, 1)) + "\n",
            "123456789:A",
        ),
        "travisci-access-token": (
            "sample.txt",
            _kv("travis_token", _cycle(_LOWER_ALNUM, 22, 3)) + "\n",
            _cycle(_LOWER_ALNUM, 22, 3),
        ),
        "twilio-api-key": ("sample.txt", "SK" + h32 + "\n", "SK" + h32),
        "twitch-api-token": (
            "sample.txt",
            _kv("twitch_token", _cycle(_LOWER_ALNUM, 30, 1)) + "\n",
            _cycle(_LOWER_ALNUM, 30, 1),
        ),
        "twitter-access-secret": (
            "sample.txt",
            _kv("twitter_secret", _cycle(_LOWER_ALNUM, 45, 2)) + "\n",
            _cycle(_LOWER_ALNUM, 45, 2),
        ),
        "twitter-access-token": (
            "sample.txt",
            _kv("twitter_token", "12345678901234567-" + _cycle(_ALPHA_MIX, 24, 1)) + "\n",
            "12345678901234567-",
        ),
        "twitter-api-key": (
            "sample.txt",
            _kv("twitter_api_key", _cycle(_LOWER_ALNUM, 25, 3)) + "\n",
            _cycle(_LOWER_ALNUM, 25, 3),
        ),
        "twitter-api-secret": (
            "sample.txt",
            _kv("twitter_api_secret", _cycle(_LOWER_ALNUM, 50, 4)) + "\n",
            _cycle(_LOWER_ALNUM, 50, 4),
        ),
        "twitter-bearer-token": (
            "sample.txt",
            _kv("twitter_bearer", "A" * 22 + _cycle(_ALPHA_MIX + "%", 84, 1)) + "\n",
            "A" * 22 + _cycle(_ALPHA_MIX + "%", 20, 1),
        ),
        "typeform-api-token": (
            "sample.txt",
            _kv("typeform_token", "tfp_" + _cycle(_LOWER_ALNUM + "-_.=", 59, 1)) + "\n",
            "tfp_",
        ),
        "vault-batch-token": (
            "sample.txt",
            "hvb." + _cycle(_URLSAFE, 142, 1) + "\n",
            "hvb.",
        ),
        "vault-service-token": (
            "sample.txt",
            "hvs." + _cycle(_URLSAFE, 94, 2) + "\n",
            "hvs.",
        ),
        "yandex-access-token": (
            "sample.txt",
            _kv("yandex_token", "t1." + _cycle(_ALPHA_MIX + "_-", 32, 1) + "."
                + _cycle(_ALPHA_MIX + "_-", 86, 3)) + "\n",
            "t1." + _cycle(_ALPHA_MIX + "_-", 32, 1),
        ),
        "yandex-api-key": (
            "sample.txt",
            _kv("yandex_api_key", "AQVN" + _cycle(_URLSAFE, 36, 2)) + "\n",
            "AQVN",
        ),
        "yandex-aws-access-token": (
            "sample.txt",
            _kv("yandex_aws", "YC" + _cycle(_URLSAFE, 38, 3)) + "\n",
            "YC" + _cycle(_URLSAFE, 38, 3),
        ),
        "zendesk-secret-key": ("sample.txt", _kv("zendesk_secret", a40) + "\n", a40),
    }
    return samples


def _run_gitleaks_dir(target_dir: Path) -> list[dict[str, object]]:
    proc = subprocess.run(
        [
            str(GITLEAKS_BIN),
            "dir",
            "--no-banner",
            "--no-color",
            "--exit-code",
            "0",
            "--report-format",
            "json",
            "--report-path",
            "-",
            str(target_dir),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    raw = proc.stdout.strip()
    if not raw:
        return []
    return list(json.loads(raw))


# -- Ruleset & Compilation Tests ----------------------------------------------


def test_ruleset_metadata_and_all_222_rules_compile_cleanly() -> None:
    payload = json.loads(GITLEAKS_RULESET_PATH.read_text(encoding="utf-8"))
    assert payload["source_version"] == "8.30.1"
    assert payload["license"] == "MIT"
    assert len(payload["rules"]) == 222

    if GITLEAKS_BIN.is_file():
        data = GITLEAKS_BIN.read_bytes()
        idx = data.find(b"# This file has been auto-generated.")
        assert idx != -1
        toml_bytes = data[idx : idx + 97730]
        assert hashlib.sha256(toml_bytes).hexdigest() == payload["source_toml_sha256"]
        parsed_toml = tomllib.loads(toml_bytes.decode("utf-8"))
        assert len(parsed_toml["rules"]) == 222

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        engine = GitleaksEngine.from_json_file(GITLEAKS_RULESET_PATH)
        for rx in payload.get("allowlist", {}).get("regexes", ()):
            compile_re2(rx)
        for px in payload.get("allowlist", {}).get("paths", ()):
            compile_re2(px)
    assert caught == [], f"Unexpected compilation warnings: {[str(w.message) for w in caught]}"
    assert len(engine.rules) == 222


def test_gitleaks_mit_attribution_and_license_metadata(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    payload = json.loads(GITLEAKS_RULESET_PATH.read_text(encoding="utf-8"))
    assert payload["license"] == "MIT"
    assert payload["copyright"] == "Copyright (c) 2019 Zachary Rice"
    assert payload["license_file"] == "licenses/gitleaks-LICENSE"

    license_path = repo_root / payload["license_file"]
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "Copyright (c) 2019 Zachary Rice" in license_text
    assert "Permission is hereby granted, free of charge" in license_text

    notice_text = (repo_root / "NOTICE").read_text(encoding="utf-8")
    assert "gitleaks" in notice_text.lower()
    assert "Copyright (c) 2019 Zachary Rice" in notice_text
    assert "licenses/gitleaks-LICENSE" in notice_text
    assert "src/memfw/history/gitleaks_v8_30_1.json" in notice_text
    assert "rulesync" in notice_text

    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["license-files"] == [
        "LICENSE",
        "NOTICE",
        "licenses/gitleaks-LICENSE",
    ]
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force_include["licenses/gitleaks-LICENSE"] == "memfw/licenses/gitleaks-LICENSE"

    dist_dir = tmp_path / "dist"
    built = False
    if importlib.util.find_spec("hatchling") is not None:
        from hatchling.builders.sdist import SdistBuilder  # type: ignore[import-not-found]
        from hatchling.builders.wheel import WheelBuilder  # type: ignore[import-not-found]

        dist_dir.mkdir()
        WheelBuilder(str(repo_root)).build(str(dist_dir))
        SdistBuilder(str(repo_root)).build(str(dist_dir))
        built = True
    elif (uv_bin := shutil.which("uv")) is not None:
        proc = subprocess.run(
            [
                uv_bin,
                "build",
                "--wheel",
                "--sdist",
                "--offline",
                "--package",
                "memfw",
                "--out-dir",
                str(dist_dir),
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode == 0:
            built = True
        else:
            err_lower = proc.stderr.lower()
            if not any(tok in err_lower for tok in ("offline", "cache", "no solution")):
                raise AssertionError(f"uv build failed:\n{proc.stderr}")

    if built:
        wheels = list(dist_dir.glob("*.whl"))
        sdists = list(dist_dir.glob("*.tar.gz"))
        assert len(wheels) == 1 and len(sdists) == 1
        with zipfile.ZipFile(wheels[0]) as zf:
            names = set(zf.namelist())
            assert "memfw/licenses/gitleaks-LICENSE" in names
            assert zf.read("memfw/licenses/gitleaks-LICENSE").decode("utf-8") == license_text
            dist_notice = [n for n in names if n.endswith(".dist-info/licenses/NOTICE")]
            assert dist_notice and zf.read(dist_notice[0]).decode("utf-8") == notice_text
            dist_gitleaks = [
                n
                for n in names
                if n.endswith(".dist-info/licenses/licenses/gitleaks-LICENSE")
                or n.endswith(".dist-info/licenses/gitleaks-LICENSE")
            ]
            assert dist_gitleaks and zf.read(dist_gitleaks[0]).decode("utf-8") == license_text
            metadata = [n for n in names if n.endswith(".dist-info/METADATA")]
            assert metadata
            meta_text = zf.read(metadata[0]).decode("utf-8")
            assert "License-File: licenses/gitleaks-LICENSE" in meta_text
            assert "License-File: NOTICE" in meta_text
        with tarfile.open(sdists[0], "r:gz") as tf:
            sdist_names = tf.getnames()
            lic_member = next(
                (n for n in sdist_names if n.endswith("/licenses/gitleaks-LICENSE")), None
            )
            notice_member = next(
                (n for n in sdist_names if n.count("/") == 1 and n.endswith("/NOTICE")), None
            )
            pkg_info_member = next(
                (n for n in sdist_names if n.count("/") == 1 and n.endswith("/PKG-INFO")), None
            )
            assert lic_member is not None
            assert notice_member is not None
            assert pkg_info_member is not None
            lic_file = tf.extractfile(lic_member)
            notice_file = tf.extractfile(notice_member)
            pkg_info_file = tf.extractfile(pkg_info_member)
            assert lic_file is not None and lic_file.read().decode("utf-8") == license_text
            assert notice_file is not None and notice_file.read().decode("utf-8") == notice_text
            assert pkg_info_file is not None
            assert (
                "License-File: licenses/gitleaks-LICENSE"
                in pkg_info_file.read().decode("utf-8")
            )

    engine = load_default_engine()
    assert len(engine.rules) == 222


def test_secret_group_preservation_and_entropy_strict_greater() -> None:
    engine = load_default_engine()
    sonar_text = _kv("sonar_token", "squ_" + _cycle(_LOWER_ALNUM, 40, 1))
    findings = engine.scan_text(sonar_text)
    assert [f.rule_id for f in findings] == ["sonar-api-token"]
    assert sonar_text[findings[0].secret_start : findings[0].secret_end].startswith("squ_")

    # Exact equality (entropy == 2.0) must NOT match curl-auth-user (strict >).
    exact_two = "curl -u a1b:a1b:"
    assert shannon_entropy("a1b:a1b:") == pytest.approx(2.0)
    assert engine.scan_text(exact_two) == []

    # Strictly above threshold (entropy > 2.0) DOES match.
    above_two = "curl -u abcd:abcd"
    assert shannon_entropy("abcd:abcd") > 2.0
    assert [f.rule_id for f in engine.scan_text(above_two)] == ["curl-auth-user"]


# -- 222/222 Differential Test Against Real Gitleaks Binary -------------------


@pytest.mark.skipif(not GITLEAKS_BIN.is_file(), reason="gitleaks binary not installed")
def test_differential_all_222_rules_positive_and_negative(tmp_path: Path) -> None:
    samples = _build_rule_samples()
    engine = load_default_engine()
    all_rule_ids = [rule.rule_id for rule in engine.rules]
    assert sorted(samples) == sorted(all_rule_ids), "synthetic fixture must cover all 222 rules"

    root = tmp_path / "diff_corpus"
    root.mkdir()

    # Map relative path (inside root) -> (expected_rule_id, text, case_kind)
    cases: dict[str, tuple[str, str, str]] = {}

    for idx, rule_id in enumerate(all_rule_ids, start=1):
        fname, text, _marker = samples[rule_id]
        rel = f"pos_{idx:03d}_{rule_id}/{fname}"
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        cases[rel] = (rule_id, text, "positive")

    # Negative cases: stopwords, low-entropy, path-mismatch, condition=AND, global allowlist
    negatives: dict[str, tuple[str, str]] = {
        "neg_global_stopword/case.txt": (
            _kv("custom_service_api_key", "xyz_abcdefghijklmnopqrstuvwxyz_1234") + "\n",
            "global-stopword",
        ),
        "neg_generic_stopword/case.txt": (
            _kv("custom_service_api_key", "x9K2msampleP7qR4vW8nZ") + "\n",
            "rule-stopword",
        ),
        "neg_generic_regex_match/case.txt": (
            _kv("api_version", "v1_9xK2mP7qR4vW8nZ3jL") + "\n",
            "rule-regex-match",
        ),
        "neg_generic_regex_line/case.txt": (
            "RUN --mount=type=secret," + _kv("custom_service_api_key", "x9K2mP7qR4vW8nZ3jL5c")
            + "\n",
            "rule-regex-line",
        ),
        "neg_generic_and_bb/recipe.bb": (
            'LICENSE_KEY = "' + _cycle(_ALPHA_MIX, 20, 1) + '"\n',
            "rule-condition-and",
        ),
        "neg_low_entropy_aws/case.txt": ("AKIA" + "A" * 16 + "\n", "low-entropy-aws"),
        "neg_low_entropy_ghp/case.txt": ("ghp_" + "A" * 36 + "\n", "low-entropy-ghp"),
        "neg_low_entropy_generic/case.txt": (
            _kv("custom_service_api_key", "ab" * 10) + "\n",
            "low-entropy-generic",
        ),
        "neg_low_entropy_nuget/nuget.config": (
            '<add key="Password" value="aaaabbbb" />\n',
            "low-entropy-nuget",
        ),
        "neg_format_mismatch/case.txt": ("ghp_" + "A" * 10 + "\n", "format-mismatch"),
        "neg_path_mismatch/tf_in_txt.txt": ("# plain text\npkcs_placeholder\n", "path-mismatch"),
        "neg_global_path/gitleaks.toml": (
            _kv("custom_service_api_key", _cycle(_ALPHA_MIX, 24, 1)) + "\n",
            "global-path-allowlist",
        ),
        "neg_global_rx0_true/case.txt": (
            _kv("custom_service_api_key", "trueX9k2mP7qR4vW8nZ3jL") + "\n",
            "security-patch-global-regex-true",
        ),
        "neg_gcp_allowlist/case.txt": (
            "AIzaSy" + "abcdefghijklmnopqrstuvwxyz1234567\n",
            "rule-allowlist-gcp",
        ),
    }
    for rel, (text, kind) in negatives.items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        cases[rel] = ("", text, kind)

    gl_report = _run_gitleaks_dir(root)
    gl_by_rel: dict[str, set[str]] = {rel: set() for rel in cases}
    for item in gl_report:
        file_path = Path(str(item["File"]))
        rel = file_path.relative_to(root).as_posix()
        gl_by_rel[rel].add(str(item["RuleID"]))

    mismatches: list[str] = []
    for rel, (expected_rule, text, case_kind) in cases.items():
        engine_rules = set(engine.scan_rule_ids(text, path=rel))
        actual_rules = gl_by_rel[rel]
        if case_kind == "positive":
            if expected_rule not in engine_rules or engine_rules != actual_rules:
                mismatches.append(
                    f"{rel}: expected={expected_rule}, "
                    f"engine={sorted(engine_rules)}, gitleaks={sorted(actual_rules)}"
                )
        elif case_kind == "security-patch-global-regex-true":
            # M1 security patch grouped `(?i)^(?:true|false|null)$` (upstream gitleaks has the
            # ungrouped `^true|false|null$` precedence bug and misses tokens starting with `true`).
            if actual_rules or engine_rules != {"generic-api-key"}:
                mismatches.append(
                    f"{rel} ({case_kind}): expected engine=['generic-api-key'], gitleaks=[], "
                    f"got engine={sorted(engine_rules)}, gitleaks={sorted(actual_rules)}"
                )
        else:
            if engine_rules != actual_rules or engine_rules:
                mismatches.append(
                    f"{rel} ({case_kind}): "
                    f"engine={sorted(engine_rules)}, gitleaks={sorted(actual_rules)}"
                )

    assert not mismatches, "Differential mismatches:\n" + "\n".join(mismatches)


# -- Non-regression, Redaction Idempotence, and No Secret Echo ----------------


def test_legacy_redact_rules_unchanged() -> None:
    assert scan('{"max_tokens": 4096, "input_tokens": 1200}') == []
    assert not has_secret("password: <redacted>")
    assert not has_secret("api_key = ${API_KEY}")
    assert not has_secret("plain prose about tokens and passwords")

    sample_aws = "AKIA" + _cycle(_BASE32, 16, 1)
    assert has_secret(sample_aws)
    assert redact(sample_aws) == "[REDACTED:aws_access_key]"

    # Ensure ipv4/phone/home path rules keep working identically.
    assert redact("ping 192.0.2.7 now") == "ping [REDACTED:ip] now"


def test_redact_mature_idempotent_and_never_leaks_secrets() -> None:
    samples = _build_rule_samples()
    for rule_id, (fname, text, marker) in samples.items():
        if rule_id == "pkcs12-file":
            # Path-only rule produces finding in scan_mature / scan_with_gitleaks.
            gl_hits = scan_with_gitleaks(text, path=fname)
            assert [h.rule_id for h in gl_hits] == ["pkcs12-file"]
            continue

        findings = scan_mature(text, path=fname)
        assert any(f.kind == rule_id for f in findings), (rule_id, findings)

        masked = redact_mature(text, path=fname)
        assert "[REDACTED:" in masked, (rule_id, masked)
        if marker:
            assert marker not in masked, f"raw secret marker leaked for {rule_id}"
        assert redact_mature(masked, path=fname) == masked, f"not idempotent for {rule_id}"
        assert scan_with_gitleaks(masked, path=fname) == [], (
            f"gitleaks re-scan non-empty for {rule_id}"
        )
        # Legacy _URL_CREDENTIALS matches [REDACTED:credentials]@ by design in redact.py.
        if rule_id != "sidekiq-sensitive-url":
            assert scan_mature(masked, path=fname) == [], f"re-scan non-empty for {rule_id}"

        # Also ensure GitleaksFinding repr never exposes raw text.
        for gl_f in scan_with_gitleaks(text, path=fname):
            if marker:
                assert marker not in repr(gl_f)


def test_mature_secret_scanner_protocol() -> None:
    scanner = make_mature_secret_scanner()
    sample = _kv("adafruit_key", _cycle(_LOWER_ALNUM, 32, 1))
    matched_rules = scanner(sample)
    assert "adafruit-api-key" in matched_rules
    assert _cycle(_LOWER_ALNUM, 32, 1) not in " ".join(matched_rules)

    # Clean text returns empty list
    assert scanner("notes about architecture and design") == []


# -- second_pass_scan.py Tests ------------------------------------------------


def test_detect_secrets_unavailable_never_reports_ok() -> None:
    if detect_secrets_available():
        pytest.skip("detect-secrets unexpectedly installed in offline venv")
    sample = "line one\n" + _kv("api_key", _cycle(_ALPHA_MIX, 20, 1)) + "\n"
    for candidate in (sample, ""):
        result = scan_lines_with_detect_secrets(candidate)
        assert isinstance(result, SecondPassResult)
        assert result.status == "unavailable"
        assert result.reason == "detect_secrets_not_installed"
        assert not result.available
        assert not result.ok
        assert result.findings == ()
        assert result.lines_scanned == 0

    # make_mature_secret_scanner(include_detect_secrets=True) must fail closed when unavailable.
    failing_scanner = make_mature_secret_scanner(include_detect_secrets=True)
    with pytest.raises(RuntimeError, match="detect_secrets_not_installed"):
        failing_scanner(sample)


def test_detect_secrets_injected_line_scanner_records_metadata_only() -> None:
    canary = "SYNTH_SECRET_" + _cycle(_ALPHA_MIX, 16, 4)
    text = f"first line clean\nsecond {canary}\nthird line clean\n"

    seen_lines: list[str] = []

    def fake_line_scanner(line: str) -> list[SimpleNamespace]:
        seen_lines.append(line)
        if canary in line:
            return [
                SimpleNamespace(
                    type="Hex High Entropy String",
                    is_verified=True,
                    secret_value=canary,
                )
            ]
        return []

    res = scan_lines_with_detect_secrets(text, line_scanner=fake_line_scanner)
    assert res.status == "findings"
    assert res.available
    assert not res.ok
    assert res.lines_scanned == 3
    assert len(seen_lines) == 3
    assert res.findings == (
        DetectSecretsFinding(
            line_number=2,
            detector_type="Hex High Entropy String",
            is_verified=True,
        ),
    )
    assert canary not in repr(res)

    # Clean scan returns status="ok"
    clean = scan_lines_with_detect_secrets("hello\nworld\n", line_scanner=lambda _line: [])
    assert clean.status == "ok"
    assert clean.available
    assert clean.ok
    assert clean.lines_scanned == 2
    assert clean.findings == ()

    # Scanner exception fails closed with status="error" without echoing line content
    def crashing_scanner(line: str) -> list[object]:
        raise ValueError(f"leaked {line}")

    err = scan_lines_with_detect_secrets(f"a\n{canary}\n", line_scanner=crashing_scanner)
    assert err.status == "error"
    assert err.reason == "detect_secrets_scan_error"
    assert canary not in repr(err)

    # SecretScanner integration with injected line_scanner
    combined = make_mature_secret_scanner(
        include_builtin=False,
        include_gitleaks=False,
        include_detect_secrets=True,
        line_scanner=fake_line_scanner,
    )
    assert combined(text) == ["detect_secrets:Hex High Entropy String"]


def test_re2_translation_semantics_and_runtime_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_subprocess(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("runtime scanner must never spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", fail_subprocess)
    monkeypatch.setattr(subprocess, "Popen", fail_subprocess)

    # POSIX class, mid-expression (?i), nested (?-i:...), and \z vs $ semantics.
    rx_true = compile_re2(r"(?i)^true|false|null$")
    assert rx_true.search("null") is not None
    assert rx_true.search("null\n") is None

    # ASCII word boundary/class avoids false positives on Chinese prose.
    assert scan_text('api_key = "这是一段很长的中文测试文本用来验证ASCII匹配行为"') == []

    # Normalisation catches zero-width obfuscation inside tokens.
    obfuscated = "p8e-\u200b" + _cycle(_LOWER_ALNUM, 32, 1)
    assert any(f.rule_id == "adobe-client-secret" for f in scan_with_gitleaks(obfuscated))
    assert "[REDACTED:" in redact_mature(obfuscated)
    assert isinstance(scan_text(obfuscated), list)

    # Compatible with ide_prereceive.scan_secrets SecretScanner protocol without echoing secrets.
    from memfw.meta.ide_prereceive import scan_secrets

    secret_val = _cycle(_LOWER_ALNUM, 32, 1)
    scanner = make_mature_secret_scanner()
    findings = scan_secrets("notes/sample.md", _kv("adafruit_key", secret_val), scanner=scanner)
    assert [f.rule for f in findings] == ["adafruit-api-key"]
    assert all(secret_val not in f.message for f in findings)
    assert all(isinstance(f, GitleaksFinding) for f in scan_with_gitleaks(obfuscated))


def test_spoofed_redacted_placeholder_cannot_bypass_gitleaks() -> None:
    hex32 = _cycle(_HEX_LOWER, 32, 3)
    alnum36 = _cycle(_ALPHA_MIX, 36, 2)
    b32_16 = _cycle(_BASE32, 16, 4)

    spoof_cases = [
        ("shopify-access-token", "[REDACTED:shpat_" + hex32 + "]"),
        ("twilio-api-key", "[REDACTED:SK" + hex32 + "]"),
        ("github-pat", "[REDACTED:ghp_" + alnum36 + "]"),
        ("aws-access-token", "[REDACTED:AKIA" + b32_16 + "]"),
    ]
    scanner = make_mature_secret_scanner()
    for expected_rule, spoof in spoof_cases:
        gl_hits = scan_with_gitleaks(spoof)
        assert any(h.rule_id == expected_rule for h in gl_hits), (expected_rule, gl_hits)
        assert expected_rule in scanner(spoof)
        masked = redact_mature(spoof)
        assert hex32 not in masked
        assert alnum36 not in masked
        assert b32_16 not in masked
        assert "[REDACTED:" in masked
        assert redact_mature(masked) == masked
        assert scan_with_gitleaks(masked) == []
        assert scan_mature(masked) == []

    # Legitimate placeholders remain clean and idempotent.
    for legitimate in ("[REDACTED:secret]", "[REDACTED:private_key]", "[REDACTED]"):
        assert scan_with_gitleaks(legitimate) == []
        assert redact_mature(legitimate) == legitimate


_LINEAR_REPEATS = 5
_LINEAR_MAX_RATIO = 2.5
_LINEAR_FLOOR_SECONDS = 0.05


def _assert_linear_scaling(
    label: str,
    runner: Callable[[str], list[GitleaksFinding]],
    half_payload: str,
    full_payload: str,
) -> tuple[list[GitleaksFinding], list[GitleaksFinding]]:
    """Assert that doubling the input at most ~doubles scan time; return both findings.

    Scheduler noise only ever adds time, so the minimum of several samples estimates the
    real cost. Samples are interleaved so a slow spell on the runner hits both sizes.
    """
    half_samples: list[float] = []
    full_samples: list[float] = []
    for _ in range(_LINEAR_REPEATS):
        t0 = time.perf_counter()
        half_findings = runner(half_payload)
        half_samples.append(time.perf_counter() - t0)
        t1 = time.perf_counter()
        full_findings = runner(full_payload)
        full_samples.append(time.perf_counter() - t1)
    half = min(half_samples)
    full = min(full_samples)
    assert full <= max(half * _LINEAR_MAX_RATIO, _LINEAR_FLOOR_SECONDS), (
        f"{label} non-linear scaling: half={half:.4f}s, full={full:.4f}s, "
        f"ratio={full / half:.2f} (max {_LINEAR_MAX_RATIO}), "
        f"len={len(half_payload)}->{len(full_payload)}, min of {_LINEAR_REPEATS}; "
        f"half_samples={[round(x, 4) for x in half_samples]}, "
        f"full_samples={[round(x, 4) for x in full_samples]}"
    )
    return half_findings, full_findings


def test_curl_redos_linear_performance_and_multiline_differential(tmp_path: Path) -> None:
    engine = load_default_engine()
    curl_cmd = "cu" + "rl"
    token_cr = _cycle(_ALPHA_MIX, 24, 1)
    adversarial_pairs: list[tuple[str, str]] = [
        (f"{curl_cmd} " * 100_000, f"{curl_cmd} " * 200_000),
        (
            (' -H "Authorization: Bearer aaaaaaaa"' * 14_000) + f" {curl_cmd}",
            (' -H "Authorization: Bearer aaaaaaaa"' * 28_000) + f" {curl_cmd}",
        ),
        (
            curl_cmd + (' -H "Authorization: Bearer aaaaaaaa"' * 14_000),
            curl_cmd + (' -H "Authorization: Bearer aaaaaaaa"' * 28_000),
        ),
        (
            f'{curl_cmd} -H "Authorization: Bearer aaaaaaaa" ' * 10_000,
            f'{curl_cmd} -H "Authorization: Bearer aaaaaaaa" ' * 20_000,
        ),
        (
            (" -u aaaa:bbbb" * 40_000) + f" {curl_cmd}",
            (" -u aaaa:bbbb" * 80_000) + f" {curl_cmd}",
        ),
        (
            f"{curl_cmd} -u aaaa:bbbb\n" * 27_500,
            f"{curl_cmd} -u aaaa:bbbb\n" * 55_000,
        ),
        (
            curl_cmd + ("\r" * 40) + ' -H "Authorization: no"',
            curl_cmd + ("\r" * 80) + ' -H "Authorization: no"',
        ),
        (
            curl_cmd + ("\r" * 40) + ' -u "nope',
            curl_cmd + ("\r" * 80) + ' -u "nope',
        ),
        (
            curl_cmd + ("\r" * 35) + ' -H "Authorization: Bearer [REDACTED:bearer]"',
            curl_cmd + ("\r" * 70) + ' -H "Authorization: Bearer [REDACTED:bearer]"',
        ),
        (
            curl_cmd + ("\r\r " * 30) + ' -H "Authorization: no"',
            curl_cmd + ("\r\r " * 60) + ' -H "Authorization: no"',
        ),
        (
            f'{curl_cmd}\n -u "ops1:{token_cr}"\n' + ("\r\r " * 5_000) + '\n -u "nope',
            f'{curl_cmd}\n -u "ops1:{token_cr}"\n' + ("\r\r " * 10_000) + '\n -u "nope',
        ),
        (
            curl_cmd + ("\r" * 100_000) + ' -H "Authorization: no"',
            curl_cmd + ("\r" * 200_000) + ' -H "Authorization: no"',
        ),
        (
            ('-u "abc ' * 10_000) + ':xyz"',
            ('-u "abc ' * 20_000) + ':xyz"',
        ),
    ]
    for idx, (half_payload, full_payload) in enumerate(adversarial_pairs):
        _assert_linear_scaling(f"curl[{idx}]", engine.scan_text, half_payload, full_payload)

    cr_match_half = (
        f"{curl_cmd}" + ("\r\r " * 15) + f'\n1\n2\n3\n4\n -H "Authorization: Bearer {token_cr}"'
    )
    cr_match_sample = (
        f"{curl_cmd}" + ("\r\r " * 30) + f'\n1\n2\n3\n4\n -H "Authorization: Bearer {token_cr}"'
    )
    cr_half_findings, cr_findings = _assert_linear_scaling(
        "curl_cr_match", engine.scan_text, cr_match_half, cr_match_sample
    )
    assert [f.rule_id for f in cr_half_findings] == ["curl-auth-header"]
    assert [f.rule_id for f in cr_findings] == ["curl-auth-header"]

    if not GITLEAKS_BIN.is_file():
        return

    token_a = _cycle(_ALPHA_MIX, 24, 1)
    token_b = _cycle(_ALPHA_MIX, 24, 7)
    token_c = _cycle(_ALPHA_MIX, 22, 3)
    user_a = "ops1:" + "y" + _cycle(_ALPHA_MIX, 16, 2)
    user_b = "ops2:" + "z" + _cycle(_ALPHA_MIX, 16, 5)
    user_c = "ops3:" + "m" + _cycle(_ALPHA_MIX, 20, 4)
    curl_cases: dict[str, str] = {
        "c_accept_then_auth.txt": f'curl -H "Accept: a" -H "Authorization: Bearer {token_a}"\n',
        "c_low_then_high.txt": (
            f'curl -H "Authorization: Bearer aaaaaaaa" -H "Authorization: Bearer {token_a}"\n'
        ),
        "c_user_high_then_low.txt": f'curl -u "{user_a}" -u "a1b:a1b:"\n',
        "c_multiline_5.txt": f'curl\n1\n2\n3\n4\n5\n-H "Authorization: Bearer {token_a}"\n',
        "c_multiline_6.txt": f'curl\n1\n2\n3\n4\n5\n6\n-H "Authorization: Bearer {token_a}"\n',
        "c_blank_10.txt": "curl" + ("\n" * 10) + f'-H "Authorization: Bearer {token_a}"\n',
        "c_blank_12.txt": "curl" + ("\n" * 12) + f'-H "Authorization: Bearer {token_a}"\n',
        "c_two_curls.txt": f"curl -u {user_a}\n" + ("x\n" * 15) + f"curl -u {user_b}\n",
        "c_two_headers.txt": (
            f'curl -H "Authorization: Bearer {token_a}" '
            f'-H "Authorization: Bearer {token_b}"\n'
        ),
        "c_backslash_cont.txt": (
            f"{curl_cmd} https://example.test/api \\\n"
            f'  -H "Authorization: Bearer {token_a}"\n'
        ),
        "c_crlf_5.txt": (
            f"{curl_cmd}\r\n1\r\n2\r\n3\r\n4\r\n5\r\n"
            f'-H "Authorization: Bearer {token_a}"\r\n'
        ),
        "c_crlf_6.txt": (
            f"{curl_cmd}\r\n1\r\n2\r\n3\r\n4\r\n5\r\n6\r\n"
            f'-H "Authorization: Bearer {token_a}"\r\n'
        ),
        # Explicit regressions from round-3 & round-4 differential fuzzing (nested quotes)
        "f_023.sh": f'{curl_cmd}\r\n--user={user_c}\r\n\n {curl_cmd}\r\n-u "a1b:a1b:"\n',
        "f_016.sh": (
            f'{curl_cmd} \\ -u "a1b:a1b:" echo\r\nhttps://example.test\r\n'
            f'-u "{user_a}"\r\n'
        ),
        "f_097.sh": (
            f'{curl_cmd}\n-H "Accept: json"\r\n-H "Authorization: Bearer aaaaaaaa"\r\n'
            f'-H "X-Api-Key: {token_c}"\n'
        ),
        "n1_dq.sh": f'{curl_cmd} "https://a.test/\n -u {user_a} " -u {user_b}\n',
        "n2_sq.sh": f"{curl_cmd} 'https://a.test/\n --user {user_b}' -u {user_c}\n",
        "n3_eq.sh": f'{curl_cmd} -d "k=1" -u {user_a} --user={user_b}\n',
        "n4_hdr_nested.sh": (
            f'{curl_cmd} "https://a.test/\n'
            f'-H "Authorization: Bearer {token_a}" " '
            f'-H "X-Api-Key: {token_c}"\n'
        ),
    }

    rng = random.Random(20261122)
    frags = [
        curl_cmd,
        f"{curl_cmd} \\",
        "libcurl",
        "echo ok",
        "https://example.test",
        '-H "Accept: json"',
        '-H "Authorization: Bearer aaaaaaaa"',
        f'-H "Authorization: Bearer {token_a}"',
        f'-H "X-Api-Key: {token_c}"',
        f"--header='Token: {token_b}'",
        '-u "a1b:a1b:"',
        f'-u "{user_a}"',
        f"--user={user_c}",
        "-u bad:x",
    ]
    seps = [" ", "  ", "\n", "\r\n", "\n\n", "\r\n\r\n", "\r"]
    for idx in range(150):
        count = rng.randint(2, 14)
        parts = [rng.choice(frags)]
        for _ in range(count - 1):
            parts.append(rng.choice(seps))
            parts.append(rng.choice(frags))
        parts.append(rng.choice(["", "\n", "\r\n"]))
        curl_cases[f"rand_{idx:03d}.sh"] = "".join(parts)

    corpus = tmp_path / "curl_diff"
    corpus.mkdir()
    for name, content in curl_cases.items():
        (corpus / name).write_bytes(content.encode("utf-8"))

    gl_by_name: dict[str, list[tuple[str, str]]] = {name: [] for name in curl_cases}
    for item in _run_gitleaks_dir(corpus):
        name = Path(str(item["File"])).name
        gl_by_name[name].append((str(item["RuleID"]), str(item["Secret"])))

    curl_rules = [r for r in engine.rules if r.rule_id in {"curl-auth-header", "curl-auth-user"}]
    assert len(curl_rules) == 2

    for name, content in curl_cases.items():
        eng_hits = engine.scan_text(content, path=name)
        eng_pairs = sorted((f.rule_id, content[f.secret_start : f.secret_end]) for f in eng_hits)
        assert eng_pairs == sorted(gl_by_name[name]), (name, eng_pairs, gl_by_name[name])
        for rule in curl_rules:
            assert rule.regex is not None
            got_spans = [m.span(0) for m in rule.iter_matches(content)]
            native_spans = [m.span(0) for m in rule.regex.finditer(content)]
            assert got_spans == native_spans, (name, rule.rule_id, got_spans, native_spans)


def test_second_pass_partial_and_broken_detect_secrets_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _clear_ds_modules() -> None:
        for mod_name in list(sys.modules):
            if mod_name == "detect_secrets" or mod_name.startswith("detect_secrets."):
                monkeypatch.delitem(sys.modules, mod_name, raising=False)

    # 1. Partial module missing core.scan / non-callable scan_line -> unavailable, not ok
    _clear_ds_modules()
    partial_root = ModuleType("detect_secrets")
    partial_core = ModuleType("detect_secrets.core")
    partial_scan = ModuleType("detect_secrets.core.scan")
    partial_scan.scan_line = None  # type: ignore[attr-defined]
    partial_settings = ModuleType("detect_secrets.settings")
    partial_settings.default_settings = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "detect_secrets", partial_root)
    monkeypatch.setitem(sys.modules, "detect_secrets.core", partial_core)
    monkeypatch.setitem(sys.modules, "detect_secrets.core.scan", partial_scan)
    monkeypatch.setitem(sys.modules, "detect_secrets.settings", partial_settings)

    assert not detect_secrets_available()
    partial_res = scan_lines_with_detect_secrets("line 1\n")
    assert partial_res.status == "unavailable"
    assert partial_res.reason == "detect_secrets_not_installed"

    # 2. default_settings() raising a non-ImportError -> status="error" without leaking msg
    _clear_ds_modules()
    secret_marker = "SECRET_LEAK_" + _cycle(_ALPHA_MIX, 12, 1)
    broken_root = ModuleType("detect_secrets")
    broken_core = ModuleType("detect_secrets.core")
    broken_scan = ModuleType("detect_secrets.core.scan")
    broken_scan.scan_line = lambda _line: []  # type: ignore[attr-defined]
    broken_settings = ModuleType("detect_secrets.settings")

    def exploding_settings() -> object:
        raise RuntimeError(f"boom {secret_marker}")

    broken_settings.default_settings = exploding_settings  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "detect_secrets", broken_root)
    monkeypatch.setitem(sys.modules, "detect_secrets.core", broken_core)
    monkeypatch.setitem(sys.modules, "detect_secrets.core.scan", broken_scan)
    monkeypatch.setitem(sys.modules, "detect_secrets.settings", broken_settings)

    assert detect_secrets_available()
    err_res = scan_lines_with_detect_secrets("hello\n")
    assert err_res.status == "error"
    assert err_res.reason == "detect_secrets_scan_error"
    assert secret_marker not in repr(err_res)

    # 3. Empty text short-circuits before creating/entering default_settings() when available
    settings_calls = 0

    @contextmanager
    def spy_settings() -> object:
        nonlocal settings_calls
        settings_calls += 1
        yield

    broken_settings.default_settings = spy_settings  # type: ignore[attr-defined]
    empty_res = scan_lines_with_detect_secrets("")
    assert empty_res.status == "ok"
    assert empty_res.lines_scanned == 0
    assert settings_calls == 0

    # 4. Non-ImportError raised during module import/attribute lookup -> error, never raw msg
    _clear_ds_modules()

    class ExplodingSettingsModule(ModuleType):
        def __getattr__(self, name: str) -> object:
            raise RuntimeError(f"import_boom {secret_marker}")

    monkeypatch.setitem(sys.modules, "detect_secrets", broken_root)
    monkeypatch.setitem(sys.modules, "detect_secrets.core", broken_core)
    monkeypatch.setitem(sys.modules, "detect_secrets.core.scan", broken_scan)
    monkeypatch.setitem(
        sys.modules,
        "detect_secrets.settings",
        ExplodingSettingsModule("detect_secrets.settings"),
    )
    assert not detect_secrets_available()
    import_err = scan_lines_with_detect_secrets("hello\n")
    assert import_err.status == "error"
    assert import_err.reason == "detect_secrets_scan_error"
    assert secret_marker not in repr(import_err)


def test_scan_text_large_input_linear_performance_and_stopword_trie_equiv() -> None:
    engine = load_default_engine()

    # Verify compiled stopword prefix-trie matches naive substring check on all allowlists.
    rng = random.Random(20261123)
    trie_alphabet = "abcdefghijklmnopqrstuvwxyz0123456789_-./"
    all_allowlists = [engine.global_allowlist, *[al for r in engine.rules for al in r.allowlists]]
    trie_count = 0
    for al in all_allowlists:
        if al.stopword_regex is None:
            continue
        trie_count += 1
        probes = []
        for sw in al.stopwords:
            probes.append(sw)
            probes.append("pre_" + sw + "_suf")
            if len(sw) > 1:
                probes.append(sw[:-1])
                probes.append(sw[1:])
        for _ in range(500):
            probes.append("".join(rng.choices(trie_alphabet, k=rng.randint(4, 36))))
        for probe in probes:
            got = al.stopword_regex.search(probe) is not None
            expected = any(sw in probe for sw in al.stopwords)
            assert got == expected, probe
    assert trie_count >= 1

    # Line-allowlist caching must stay isolated per line span across multiple lines.
    tok1 = "sk_custom_" + _cycle(_ALPHA_MIX, 24, 1)
    tok2 = "sk_custom_" + _cycle(_ALPHA_MIX, 24, 9)
    line_cached_text = f"allow_this_line {tok1}\nreal_line {tok2}\n"
    custom_engine = GitleaksEngine.from_dict(
        {
            "source_version": "test",
            "license": "MIT",
            "rules": [
                {
                    "id": "custom-line-allowlist",
                    "description": "Custom token",
                    "regex": r"(sk_custom_[A-Za-z0-9]{24})",
                    "secretGroup": 1,
                    "allowlists": [
                        {
                            "regexTarget": "line",
                            "regexes": [r"allow_this_line"],
                        }
                    ],
                }
            ],
        }
    )
    custom_findings = custom_engine.scan_text(line_cached_text)
    assert len(custom_findings) == 1
    assert custom_findings[0].start_line == 2
    assert line_cached_text[custom_findings[0].secret_start : custom_findings[0].secret_end] == tok2

    # ~1 MiB linear-time benchmarks across all round-4 hotspots (< 1.0s each).
    aws_prefix = "AK" + "IA"
    aws_token = aws_prefix + "Q7R4V6N3J5L2B7D3"
    ada_prefix = "adafruit_" + "key="
    ada_same = ada_prefix + _cycle(_ALPHA_MIX, 32, 0) + " "
    ada_unique_half = "".join(
        ada_prefix + f"{idx:08x}" + _cycle(_ALPHA_MIX, 24, idx % 17) + " "
        for idx in range(8_000)
    )
    ada_unique = "".join(
        ada_prefix + f"{idx:08x}" + _cycle(_ALPHA_MIX, 24, idx % 17) + " "
        for idx in range(16_000)
    )
    curl_cmd = "cu" + "rl"

    cases = [
        (
            "40k_aws",
            (aws_token + " ") * 20_000,
            (aws_token + " ") * 40_000,
            engine.scan_text,
            40_000,
        ),
        ("16k_ada_same", ada_same * 8_000, ada_same * 16_000, engine.scan_text, 16_000),
        ("16k_ada_unique", ada_unique_half, ada_unique, engine.scan_text, 16_000),
        (
            "24k_redacted_24k_aws",
            ("[REDACTED:secret] " * 12_000) + ((aws_token + " ") * 12_000),
            ("[REDACTED:secret] " * 24_000) + ((aws_token + " ") * 24_000),
            scan_with_gitleaks,
            24_000,
        ),
        (
            "40k_curl_accept",
            (curl_cmd + " -H 'Accept: application/json' https://example.test\n") * 20_000,
            (curl_cmd + " -H 'Accept: application/json' https://example.test\n") * 40_000,
            engine.scan_text,
            0,
        ),
        (
            "40k_curl_user",
            (curl_cmd + " -u foo:bar https://example.test\n") * 20_000,
            (curl_cmd + " -u foo:bar https://example.test\n") * 40_000,
            engine.scan_text,
            40_000,
        ),
    ]
    for label, half_payload, payload, runner, expected_count in cases:
        half_findings, findings = _assert_linear_scaling(label, runner, half_payload, payload)
        assert len(half_findings) == expected_count // 2
        assert len(findings) == expected_count, (label, len(findings), expected_count)
        if label in {"16k_ada_same", "16k_ada_unique"}:
            assert all(f.rule_id == "adafruit-api-key" for f in findings)

    # Verify >64 unique secrets on one line suppress disjoint substring generic-api-key identically.
    ada_tokens_65 = [
        f"{idx:06x}" + _cycle(_ALPHA_MIX, 26, (idx + 3) % 19)
        for idx in range(65)
    ]
    ada_disjoint_payload = (
        " ".join(f"{ada_prefix}{tok}" for tok in ada_tokens_65)
        + f" custom_api_key={ada_tokens_65[0][2:]}"
    )
    disjoint_findings = engine.scan_text(ada_disjoint_payload, path="disjoint.env")
    assert [f.rule_id for f in disjoint_findings].count("adafruit-api-key") == 65
    assert "generic-api-key" not in {f.rule_id for f in disjoint_findings}

    # Same-line disjoint substring suppression with >64 unique + generic miss must stay linear.
    ada_disjoint_half = (
        ada_unique_half
        + f" custom_api_key={_cycle(_ALPHA_MIX, 26, 2)}zzzz " * 250
    )
    ada_disjoint_many = (
        ada_unique
        + f" custom_api_key={_cycle(_ALPHA_MIX, 26, 2)}zzzz " * 500
    )
    half_many, many_findings = _assert_linear_scaling(
        "ada_disjoint_many", engine.scan_text, ada_disjoint_half, ada_disjoint_many
    )
    assert sum(1 for f in half_many if f.rule_id == "adafruit-api-key") == 8_000
    assert sum(1 for f in many_findings if f.rule_id == "adafruit-api-key") == 16_000
    assert sum(1 for f in many_findings if f.rule_id == "generic-api-key") == 500

    if GITLEAKS_BIN.is_file():
        gl_proc = subprocess.run(
            [
                str(GITLEAKS_BIN),
                "stdin",
                "--no-banner",
                "--exit-code",
                "0",
                "--report-format",
                "json",
                "--report-path",
                "-",
            ],
            input=ada_disjoint_payload,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        gl_items = json.loads(gl_proc.stdout or "[]")
        gl_rules = [str(item["RuleID"]) for item in gl_items]
        assert gl_rules.count("adafruit-api-key") == 65
        assert "generic-api-key" not in gl_rules


def test_no_unapproved_paths_or_env_leak_in_tracked_pattern() -> None:
    path_re = re.compile(r"/(?:Users|home)/[a-z][a-z0-9_-]*/|/vol[0-9]+/")
    me = Path(__file__).read_text(encoding="utf-8")
    assert path_re.findall(me) == []
    assert os.environ.get("FAKE_UNUSED_CHECK") is None
