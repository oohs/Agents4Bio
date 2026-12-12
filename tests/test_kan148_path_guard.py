from __future__ import annotations

import bz2
import gzip
import hashlib
import importlib.util
import io
import json
import lzma
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time
import zipfile
import zlib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check_path_leaks.py"
ALLOWLIST_FILE = REPO_ROOT / "scripts" / "path_leak_allowlist.json"
SBATCH_FILE = REPO_ROOT / "scripts" / "build_registry_v1.sbatch"
TEST_FILE = Path(__file__).resolve()
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _posix(*parts: str) -> str:
    return "/" + "/".join(parts)


def _backslash(*parts: str) -> str:
    return "\\" + "\\".join(parts)


def _unc(*parts: str) -> str:
    return "\\\\" + "\\".join(parts)


def _json_escaped(*parts: str) -> str:
    return "\\/" + "\\/".join(parts)


def _win_user_path(*parts: str, drive: str = "C", root: str = "Users", sep: str = "\\") -> str:
    return f"{drive}:" + sep + root + sep + sep.join(parts)


def _tilde_path(*parts: str) -> str:
    return "~" + "/" + "/".join(parts)


def _tilde_user(user: str, *parts: str) -> str:
    if not parts:
        return "~" + user
    return "~" + user + "/" + "/".join(parts)


def _dollar_home(*parts: str, var: str = "HOME", braced: bool = False) -> str:
    prefix = "$" + "{" + var + "}" if braced else "$" + var
    return prefix + "/" + "/".join(parts)


def _email(user: str, *domain_parts: str) -> str:
    return user + "@" + ".".join(domain_parts)


def _host(*domain_parts: str) -> str:
    return ".".join(domain_parts)


def _load_guard_module():
    spec = importlib.util.spec_from_file_location("check_path_leaks", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_path_leaks"] = mod
    spec.loader.exec_module(mod)
    return mod


def _run_guard(
    *args: str,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "A4B_BLOCKED_TERMS"}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd or REPO_ROOT,
        text=True,
        capture_output=True,
        env=env,
    )


def test_catches_all_bypass_probe_categories(tmp_path: Path) -> None:
    u_slash = "\\" + "u002f"
    u8_slash = "\\" + "U0000002f"
    named_slash = "\\" + "N{SOLIDUS}"
    x_slash = "\\" + "x2f"
    oct_slash = "\\" + "057"
    h_proj = _posix("home", "alice", "proj")

    cases: dict[str, tuple[bytes, int, str]] = {
        "01_upper.md": ((_posix("N", "Groups", "lab", "x") + "/").encode("utf-8"), 1, "posix-n-mount"),
        "02_linebreak.md": ((_posix("n") + "/" + "\n" + "groups/lab/x").encode("utf-8"), 1, "posix-n-mount"),
        "02b_backslash_cont.sh": ((_posix("n") + "/\\" + "\n" + "  groups/lab/x").encode("utf-8"), 1, "posix-n-mount"),
        "02c_leading_slash_wrap.md": ((_posix("n") + "\n" + _posix("groups", "lab", "x")).encode("utf-8"), 1, "posix-n-mount"),
        "02d_hyphen_wrap.md": ((_posix("n", "gro") + "-\n" + "ups/lab/x").encode("utf-8"), 1, "posix-n-mount"),
        "03_json_escaped.json": (
            ('{"p": "' + _json_escaped("n", "groups", "lab", "x") + '"}').encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "03b_json_u002f.json": (
            ('{"p": "' + u_slash + "n" + u_slash + "groups" + u_slash + 'lab"}').encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "03b2_u8_escape.py": (
            ('p = "' + u8_slash + "n" + u8_slash + "groups" + u8_slash + 'lab"\n').encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "03b3_named_unicode.py": (
            ('p = "' + named_slash + "n" + named_slash + "groups" + named_slash + 'lab"\n').encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "03c_hex_escape.py": (
            ('p = "' + x_slash + "n" + x_slash + "groups" + x_slash + 'lab"\n').encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "03d_octal_escape.sh": (
            ("printf '" + oct_slash + "n" + oct_slash + "groups" + oct_slash + "lab'\n").encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "03e_html_entity.html": (("&#" + "47;" + "n" + "&#" + "47;" + "groups" + "&#" + "47;" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "03f_html_named.html": (("&" + "sol;" + "n" + "&" + "sol;" + "groups" + "&" + "sol;" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "03g_zero_width.md": ((_posix("n", "gro\u200bups", "lab", "x")).encode("utf-8"), 1, "posix-n-mount"),
        "03g2_word_joiner.md": ((_posix("n", "gro\u2060ups", "lab", "x")).encode("utf-8"), 1, "posix-n-mount"),
        "03g3_lrm.md": ((_posix("n", "gro\u200eups", "lab", "x")).encode("utf-8"), 1, "posix-n-mount"),
        "03h_fullwidth_slash.md": (("\uff0f" + "n" + "\uff0f" + "groups" + "\uff0f" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "03h2_division_slash.md": (("\u2215" + "n" + "\u2215" + "groups" + "\u2215" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "03h3_fraction_slash.md": (("\u2044" + "n" + "\u2044" + "groups" + "\u2044" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "03i_double_slash.md": (("//" + "n" + "//" + "groups" + "//" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "03j_dot_segment.md": ((_posix("n", ".", "groups", "lab")).encode("utf-8"), 1, "posix-n-mount"),
        "04_in_url.md": (
            ("https://host.example.org" + _posix("n", "groups", "lab", "x")).encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "05_url_comma.md": (
            ("https://example.org/a," + _posix("n", "groups", "lab", "x")).encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "06_no_trailing_slash.sh": (("cd " + _posix("n", "groups")).encode("utf-8"), 1, "posix-n-mount"),
        "07_other_mount.sh": ((_posix("n", "data1", "lab", "x") + " ").encode("utf-8"), 1, "posix-n-mount"),
        "07b_scratch3.sh": ((_posix("n", "scratch3", "users", "x")).encode("utf-8"), 1, "posix-n-mount"),
        "07c_no_backup2.sh": ((_posix("n", "no_backup2", "lab")).encode("utf-8"), 1, "posix-n-mount"),
        "07d_shared_db.sh": ((_posix("n", "shared_db", "mm10")).encode("utf-8"), 1, "posix-n-mount"),
        "07e_n_files.sh": ((_posix("n", "files", "lab", "x")).encode("utf-8"), 1, "posix-n-mount"),
        "07f_gpfs_home.sh": (("cd " + _posix("gpfs", "home", "alice", "x")).encode("utf-8"), 1, "posix-nested-mount"),
        "07g_lustre.sh": (("cd " + _posix("lustre", "scratch", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07h_net_home.sh": (("cd " + _posix("net", "fs01", "home", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07h2_net_scratch.sh": (("cd " + _posix("net", "fs01", "scratch", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07h3_net_users.sh": (("cd " + _posix("net", "fs01", "users", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07h4_net_groups.sh": (("cd " + _posix("net", "fs01", "groups", "somelab")).encode("utf-8"), 1, "posix-nested-mount"),
        "07h5_net_data2.sh": (("cd " + _posix("net", "fs01", "data2", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07i_private_var.txt": (('File "' + _posix("private", "var", "folders", "ab", "T", "x.py") + '"').encode("utf-8"), 1, "posix-nested-mount"),
        "07j_private_tmp.txt": ((_posix("private", "tmp", "alice", "x")).encode("utf-8"), 1, "posix-nested-mount"),
        "07k_sys_volumes.txt": ((_posix("System", "Volumes", "Data", "Users", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l_global_home.sh": (("cd " + _posix("global", "home", "users", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l2_afs_home.sh": ((_posix("afs", "example.edu", "user", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l3_nfs_home.sh": ((_posix("nfs", "home", "alice", "proj")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l4_export_home.sh": ((_posix("export", "home", "alice", "proj")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l5_shared_home.sh": ((_posix("shared", "home", "alice", "proj")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l6_var_tmp.sh": ((_posix("var", "tmp", "alice", "x")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l7_dev_shm.sh": ((_posix("dev", "shm", "alice", "x")).encode("utf-8"), 1, "posix-nested-mount"),
        "07l8_run_user.sh": ((_posix("run", "user", "1000", "alice")).encode("utf-8"), 1, "posix-nested-mount"),
        "07m_data_root.sh": (("cd " + _posix("data", "alice", "proj")).encode("utf-8"), 1, "posix-local-mount"),
        "07m2_data1_root.sh": ((_posix("data1", "alice", "x")).encode("utf-8"), 1, "posix-local-mount"),
        "07m3_scratch1_root.sh": ((_posix("scratch1", "alice", "x")).encode("utf-8"), 1, "posix-local-mount"),
        "07m4_project_root.sh": ((_posix("project", "somelab", "alice")).encode("utf-8"), 1, "posix-local-mount"),
        "07m5_projects_root.sh": ((_posix("projects", "somelab", "alice")).encode("utf-8"), 1, "posix-local-mount"),
        "07m6_media_root.sh": ((_posix("media", "alice", "USB")).encode("utf-8"), 1, "posix-local-mount"),
        "07n_unc_path.txt": ((_unc("fileserver", "lab", "alice", "x")).encode("utf-8"), 1, "unc-network-path"),
        "08_tilde.sh": (_tilde_path(".conda", "envs", "x", "bin", "python").encode("utf-8"), 1, "tilde-home"),
        "08a_tilde_rc_subpath.sh": (_tilde_path(".bashrc", "secret_subpath").encode("utf-8"), 1, "tilde-home"),
        "08b_tilde_user.sh": (("cd " + _tilde_user("alice", "proj")).encode("utf-8"), 1, "tilde-home"),
        "08c_tilde_bare_cd.sh": (("cd " + _tilde_user("alice") + "\n").encode("utf-8"), 1, "tilde-home"),
        "08d_expanduser.py": (
            ('p = os.path.expanduser' + '("~") + "' + _posix(".conda", "envs", "x") + '"\n').encode("utf-8"),
            1,
            "tilde-home",
        ),
        "09_mnt_users.md": (_posix("mnt", "c", "Users", "bob", "x").encode("utf-8"), 1, "posix-local-mount"),
        "10_lower_users.md": (_posix("users", "bob", "x").encode("utf-8"), 1, "posix-user-home"),
        "10b_home2.md": (_posix("home2", "alice", "x").encode("utf-8"), 1, "posix-user-home"),
        "10c_dash_I_home.sh": (("gcc -I" + h_proj + "/include x.c\n").encode("utf-8"), 1, "posix-user-home"),
        "10d_dash_L_users.sh": (("gcc -L" + _posix("Users", "alice", "lib") + " x.c\n").encode("utf-8"), 1, "posix-user-home"),
        "10e_underscore_home.txt": (("out_" + h_proj + "\n").encode("utf-8"), 1, "posix-user-home"),
        "10f_dot_home.txt": (("see ." + h_proj + "\n").encode("utf-8"), 1, "posix-user-home"),
        "10g_json_tab_home.json": (('{"log": "saved to:\\t' + h_proj + '"}\n').encode("utf-8"), 1, "posix-user-home"),
        "10h_json_newline_home.json": (('{"log": "saved to:\\n' + h_proj + '"}\n').encode("utf-8"), 1, "posix-user-home"),
        "10i_ansi_home.txt": (("\x1b[31m" + h_proj + "\x1b[0m\n").encode("utf-8"), 1, "posix-user-home"),
        "10j_nb_ansi_json.ipynb": (('{"tb": "File \\u001b[0;32m' + h_proj + ':12\\u001b[0m"}\n').encode("utf-8"), 1, "posix-user-home"),
        "11_hostname.md": (
            ("ssh " + _email("user", "login", "cluster", "example", "edu")).encode("utf-8"),
            1,
            "ssh-target",
        ),
        "11a_ssh_single_label.md": (("ssh " + "user" + "@" + "clusternode").encode("utf-8"), 1, "ssh-target"),
        "11a2_pwd_prompt.txt": (("[abc1234" + "@" + "login03 proj]$ ls\n").encode("utf-8"), 1, "ssh-target"),
        "11b_cluster_edu.md": (_host("login", "cluster", "example", "edu").encode("utf-8"), 1, "institutional-or-cluster-host"),
        "11b2_https_cluster_edu.md": (("https://" + _host("ood", "hpc", "example", "edu") + "/portal\n").encode("utf-8"), 1, "institutional-or-cluster-host"),
        "11c_rc_host.md": (_host("transfer", "rc", "example", "org").encode("utf-8"), 1, "institutional-or-cluster-host"),
        "11d_personal_email.md": (_email("alice", "personalmail", "org").encode("utf-8"), 1, "email-or-ssh-target"),
        "11e_schemeless_host_path.md": (("myhost:" + h_proj).encode("utf-8"), 1, "posix-user-home"),
        "11f_sbatch_account.sbatch": (("#SBATCH --account=somelab_abc\n").encode("utf-8"), 1, "slurm-account-or-user"),
        "12_percent.md": (("%2F" + "n" + "%2F" + "groups" + "%2F" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "12b_double_percent.md": (("%252F" + "n" + "%252F" + "groups" + "%252F" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "12c_triple_percent.md": (("%25252F" + "n" + "%25252F" + "groups" + "%25252F" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "12d_quad_percent.md": (("%2525252F" + "n" + "%2525252F" + "groups" + "%2525252F" + "lab").encode("utf-8"), 1, "posix-n-mount"),
        "15_scratch_root.sh": (_posix("scratch", "someuser", "x").encode("utf-8"), 1, "posix-local-mount"),
        "15b_volumes.sh": (_posix("Volumes", "ExtDrive", "x").encode("utf-8"), 1, "posix-local-mount"),
        "15c_work.sh": (_posix("work", "lab", "x").encode("utf-8"), 1, "posix-local-mount"),
        "15d_proj.sh": (_posix("proj", "lab", "x").encode("utf-8"), 1, "posix-local-mount"),
        "15e_cluster.sh": (_posix("cluster", "lab", "x").encode("utf-8"), 1, "posix-local-mount"),
        "16_tmp.sh": (_posix("tmp", "agent-123", "x").encode("utf-8"), 1, "posix-local-mount"),
        "16b_tmp_pytest.txt": (_posix("tmp", "pytest-of-alice").encode("utf-8"), 1, "posix-local-mount"),
        "16c_tmp_slurm.txt": (("TMPDIR=" + _posix("tmp", "slurm_job_alice") + "\n").encode("utf-8"), 1, "posix-local-mount"),
        "17_notebook.ipynb": (
            ('{"cells": [{"outputs": [{"text": ["saved to ' + _posix("n", "groups", "lab", "x") + '"]}]}]}').encode("utf-8"),
            1,
            "posix-n-mount",
        ),
        "18_yaml.yaml": (("raw: " + _posix("n", "scratch", "users", "x") + "\n").encode("utf-8"), 1, "posix-n-mount"),
        "19_backslash_posix.md": (_backslash("n", "groups", "lab", "x").encode("utf-8"), 1, "posix-n-mount"),
        "19a_backslash_home.md": (_backslash("home", "alice", "proj").encode("utf-8"), 1, "posix-user-home"),
        "19b_windows_users.md": (_win_user_path("carol", "proj").encode("utf-8"), 1, "windows-users"),
        "19b2_windows_fwd.md": (_win_user_path("carol", "proj", sep="/").lower().encode("utf-8"), 1, "windows-users"),
        "19b3_windows_docs_settings.md": (
            _win_user_path("carol", "proj", root="Documents and Settings").encode("utf-8"),
            1,
            "windows-users",
        ),
        "19b4_userprofile.md": (("%USER" + "PROFILE%\\proj\\x\n").encode("utf-8"), 1, "windows-users"),
        "19c_var_folders.md": (_posix("var", "folders", "ab", "cd", "T", "tmpfile").encode("utf-8"), 1, "macos-var-folders"),
        "20_dollar_home.sh": (_dollar_home("x").encode("utf-8"), 1, "dollar-home"),
        "20b_braced_home.sh": (_dollar_home("x", braced=True).encode("utf-8"), 1, "dollar-home"),
        "20c_root_path.sh": (_posix("root", "x").encode("utf-8"), 1, "posix-root-home"),
        "21_file_url.md": (("file://" + _posix("n", "groups", "lab", "x")).encode("utf-8"), 1, "posix-n-mount"),
    }

    for name, (payload, _, _) in cases.items():
        (tmp_path / name).write_bytes(payload)

    res = _run_guard("--json", str(tmp_path))
    assert res.returncode == 1, f"Expected probe hits:\n{res.stdout}\n{res.stderr}"
    data = json.loads(res.stdout)
    assert data["scanned_count"] == len(cases)
    assert data["skipped_count"] == 0
    hits_by_name: dict[str, list[tuple[int, str]]] = {}
    for hit in data["hits"]:
        hits_by_name.setdefault(Path(hit["path"]).name, []).append((hit["line"], hit["rule"]))
    for name, (_, expected_line, expected_rule) in cases.items():
        assert name in hits_by_name, f"Probe {name} was NOT caught"
        lines_seen = [ln for ln, _ in hits_by_name[name]]
        assert expected_line in lines_seen, (
            f"Probe {name} expected hit on line {expected_line}, got {hits_by_name[name]}"
        )
        rules_seen = [rl for _, rl in hits_by_name[name]]
        assert expected_rule in rules_seen, (
            f"Probe {name} expected rule {expected_rule!r}, got {rules_seen}"
        )


def test_edu_host_matching_is_linear_time_no_redos() -> None:
    guard = _load_guard_module()
    hostile_clean = "a." * 20000 + "x.edu"
    t0 = time.process_time()
    res_clean = guard._match_text(hostile_clean, None)
    dt_clean = time.process_time() - t0
    assert res_clean is None
    assert dt_clean < 0.05, f"Dotted .edu line took {dt_clean:.3f}s CPU (expected < 0.05s)"

    hostile_leak = "a." * 20000 + _host("login", "cluster", "example", "edu")
    t1 = time.process_time()
    res_leak = guard._match_text(hostile_leak, None)
    dt_leak = time.process_time() - t1
    assert res_leak is not None and res_leak[0] == "institutional-or-cluster-host"
    assert dt_leak < 0.05, f"Dotted cluster .edu line took {dt_leak:.3f}s CPU (expected < 0.05s)"


def test_false_alarms_pass_and_mixed_line_still_fails(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(
        "WORKDIR " + _posix("home", "app") + "\n"
        + "ENV HOME=" + _posix("home", "appuser") + "\n"
        + "WORKDIR " + _posix("work") + "\n"
        + "COPY . " + _posix("work", "src") + "\n",
        encoding="utf-8",
    )
    (tmp_path / "advice.md").write_text(
        "Never write to " + _posix("home") + "/ or " + _posix("Users") + "/ in docs.\n"
        + "e.g. " + _posix("home", "user", "project") + "\n"
        + "Add the line to " + _tilde_path(".bashrc") + "\n"
        + "write output to " + _posix("tmp", "out.tsv") + "\n"
        + "the test writes " + _posix("tmp", "a4b", "out.tsv") + "\n"
        + "mean/n/groups ratio and counts w/n/ab/c per group\n"
        + "cells were kept at 5% CO2 and 20% N2\n"
        + "R_LIBS=" + _posix("usr", "lib", "R", "library") + "\n"
        + "~/5 of samples and ~10/20 passed\n"
        + "the " + _posix("root", "node") + " of the ontology and " + _posix("home", "page") + "\n"
        + "put files under " + _posix("data", "raw") + " in the container\n"
        + "[plan](" + _posix("work", "plan.md") + ")\n"
        + "mount it under " + _posix("mnt", "data") + " or " + _posix("Volumes", "Disk") + "\n"
        + "GET " + _posix("users", "{id}") + " and POST " + _posix("users", "search") + "\n"
        + "POST " + _posix("data", "upload") + " and GET " + _posix("work", "items") + "\n",
        encoding="utf-8",
    )
    (tmp_path / "escapes.py").write_text(
        'print("a\\n\\tfoo\\nbar")\n'
        'pat = re.compile(r"\\n\\s+\\w+\\b")\n'
        'sep = "\\\\"; s = "a\\nb\\\\c\\\\d"\n',
        encoding="utf-8",
    )
    (tmp_path / "escaped.json").write_text(
        '{"t": "line one\\n\\tindented\\nline three", "corresponding_author": "j.doe@uni.ac.uk"}\n',
        encoding="utf-8",
    )
    (tmp_path / "compose.yml").write_text(
        "volumes:\n  - ./data:" + _posix("data", "db") + "\n",
        encoding="utf-8",
    )
    (tmp_path / "ci_doc.yml").write_text(
        "runs-on: ubuntu-latest\n"
        + "  - uses: actions/setup-python@v5.1.0\n"
        + "  path: " + _posix("home", "runner", "work", "x") + "\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg_and_git.md").write_text(
        "load react@18.3.1 from the CDN\n"
        + "git clone git@github.com:someorg/repo.git\n"
        + "rsync -avz user@host.example.org:src/ dst/\n"
        + "Commits use 123+someone@users.noreply.github.com\n"
        + "GET https://api.github.com" + _posix("users", "octocat") + "\n"
        + "https://example.org/a" + _posix("n", "items", "3") + "\n"
        + "http://ftp.ensembl.org/pub/release-110/gtf" + _posix("home", "sapiens") + "\n"
        + "https://doi.org/10.1016/j.cell.2020.01.001\n",
        encoding="utf-8",
    )
    (tmp_path / "hostpath.md").write_text(
        "see ftp.ncbi.nlm.nih.gov"
        + _posix("home", "about")
        + " and github.com"
        + _posix("Users", "x")
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "refs.txt").write_text(
        "https://www.ncbi.nlm.nih.gov"
        + _posix("home", "about", "policies")
        + "/\n"
        + "http://" + _host("anatomy", "uams", "edu") + "/anatomyhtml/kidney.html\n"
        + "ftp://" + _host("ftp", "someuni", "edu") + "/pub/data.tsv\n"
        + "rsync://" + _host("hgdownload", "cse", "ucsc", "edu") + "/x\n"
        + "Source: " + _host("anatomy", "example", "edu") + ", accessed 2026\n"
        + "[atlas](" + _host("www", "brain", "example", "edu") + "/atlas)\n"
        + 'raw_cache_dir: "' + _posix("scratch", "YOUR_USER", "a4b", "raw_cache") + '"\n'
        + "zero access to $" + "HOME or /scratch or /tmp in prose.\n",
        encoding="utf-8",
    )

    res = _run_guard(str(tmp_path))
    assert res.returncode == 0, f"Legitimate false-positive case triggered guard:\n{res.stdout}\n{res.stderr}"

    # An allowlisted path on the same line as a real leak must NOT mask the real leak.
    mixed = tmp_path / "mixed.txt"
    mixed.write_text(
        _posix("home", "runner", "work") + " and " + _posix("home", "alice", "secret") + "\n",
        encoding="utf-8",
    )
    res_mixed = _run_guard(str(mixed))
    assert res_mixed.returncode == 1


@pytest.mark.slow
def test_scans_compressed_streams_and_bom_text_and_never_counts_non_utf8_as_scanned(tmp_path: Path) -> None:
    leak_line = _posix("n", "groups", "example", "file") + "\n"
    clean_bytes = b"gene\tvalue\nACTB\t1.0\n"

    # Clean compressed streams (gzip, bzip2, xz, zlib) are decompressed, scanned, and counted.
    clean_streams = {
        "clean.txt.gz": gzip.compress(clean_bytes),
        "clean.txt.bz2": bz2.compress(clean_bytes),
        "clean.txt.xz": lzma.compress(clean_bytes),
        "clean_zlib.json": zlib.compress(clean_bytes),
    }
    for fname, raw in clean_streams.items():
        fpath = tmp_path / fname
        fpath.write_bytes(raw)
        res = _run_guard("--json", str(fpath))
        assert res.returncode == 0, f"Clean stream {fname} failed:\n{res.stdout}\n{res.stderr}"
        d = json.loads(res.stdout)
        assert d["scanned_count"] == 1 and d["skipped_count"] == 0

    # Leaky compressed streams (regardless of extension) are decompressed and caught.
    leaky_streams = {
        "leaky.tsv.gz": gzip.compress(leak_line.encode("utf-8")),
        "leaky.bgz": gzip.compress(leak_line.encode("utf-8")),
        "leaky.rds": gzip.compress(leak_line.encode("utf-8")),
        "leaky_bz2.txt": bz2.compress(leak_line.encode("utf-8")),
        "leaky_xz.txt": lzma.compress(leak_line.encode("utf-8")),
        "leaky_zlib.json": zlib.compress((leak_line * 20).encode("utf-8")),
        "leaky_zlib.dat": zlib.compress((leak_line * 20).encode("utf-8")),
    }
    for fname, raw in leaky_streams.items():
        fpath = tmp_path / fname
        fpath.write_bytes(raw)
        res = _run_guard("--json", str(fpath))
        assert res.returncode == 1, f"Failed to catch compressed leak in {fname}:\n{res.stdout}"
        d = json.loads(res.stdout)
        assert d["scanned_count"] == 1
        assert d["skipped_count"] == 0
        assert len(d["hits"]) >= 1

    # BOM-marked UTF-16LE, UTF-16BE, UTF-32LE, UTF-32BE, and UTF-8-BOM text files are scanned cleanly.
    bom_prefix = "\u0100" * 20 + "\n"
    bom_files = {
        "utf16_le_bom.dat": b"\xff\xfe" + (bom_prefix + leak_line).encode("utf-16-le"),
        "utf16_be_bom.dat": b"\xfe\xff" + (bom_prefix + leak_line).encode("utf-16-be"),
        "utf32_le_bom.dat": b"\xff\xfe\x00\x00" + (bom_prefix + leak_line).encode("utf-32-le"),
        "utf32_be_bom.dat": b"\x00\x00\xfe\xff" + (bom_prefix + leak_line).encode("utf-32-be"),
        "utf8_bom.txt": b"\xef\xbb\xbf" + leak_line.encode("utf-8"),
    }
    for fname, raw in bom_files.items():
        fpath = tmp_path / fname
        fpath.write_bytes(raw)
        res = _run_guard("--json", str(fpath))
        assert res.returncode == 1, f"Failed to catch BOM leak in {fname}:\n{res.stdout}"
        d = json.loads(res.stdout)
        assert d["scanned_count"] == 1
        assert d["skipped_count"] == 0
        assert len(d["hits"]) >= 1

    # Non-BOM UTF-16, NUL-injected text, and invalid UTF-8 (plain and inside .gz):
    # Hits ARE still caught, AND the files are NEVER counted in scanned_count (recorded as skipped).
    impure_leaky_files = {
        "nul_byte.tsv": b"a\x00b\n" + (_posix("n", "gro") + "\x00ups/lab/x\n").encode("utf-8"),
        "utf16_le_nobom.dat": leak_line.encode("utf-16-le"),
        "utf16_be_nobom.dat": leak_line.encode("utf-16-be"),
        "utf16_cjk_nobom.dat": ("\u65e5\u672c\u8a9e " + leak_line).encode("utf-16-le"),
        "utf8_then_utf16.txt": b"a" * 9000 + b"\n" + leak_line.encode("utf-16-le"),
        "bad_utf8.txt": b"prefix \xff " + (_posix("home", "your_") + "\xffuser/secret\n").encode("latin-1"),
        "bad_utf8.txt.gz": gzip.compress(b"prefix \xff " + (_posix("home", "your_") + "\xffuser/secret\n").encode("latin-1")),
    }
    for fname, raw in impure_leaky_files.items():
        fpath = tmp_path / fname
        fpath.write_bytes(raw)
        res = _run_guard("--json", str(fpath))
        assert res.returncode == 1, f"Failed on impure leaky file {fname}:\n{res.stdout}"
        d = json.loads(res.stdout)
        assert d["scanned_count"] == 0, f"{fname} must not be counted in scanned_count"
        assert d["skipped_count"] == 1
        assert len(d["hits"]) >= 1, f"Expected secondary hit extraction on {fname}"

    # UTF-16LE without BOM carrying a non-Latin-1 blocked term (kills utf16_nobom_off)
    # and UTF-16LE without BOM carrying a lone surrogate inside your_user (kills fallback_errors_ignore).
    utf16_greek = tmp_path / "utf16_greek_nobom.dat"
    utf16_greek.write_bytes(("owner header: \u03a9megaLab\n").encode("utf-16-le"))
    res_greek = _run_guard("--json", str(utf16_greek), extra_env={"A4B_BLOCKED_TERMS": "\u03a9megaLab"})
    assert res_greek.returncode == 1
    assert len(json.loads(res_greek.stdout)["hits"]) == 1

    utf16_surr = tmp_path / "utf16_surrogate_nobom.dat"
    utf16_surr.write_bytes(
        ("header text\n" + _posix("home", "your_")).encode("utf-16-le")
        + b"\x00\xd8"
        + ("user/secret\n").encode("utf-16-le")
    )
    res_surr = _run_guard("--json", str(utf16_surr))
    assert res_surr.returncode == 1
    assert len(json.loads(res_surr.stdout)["hits"]) == 1

    # Random binary bytes under .csv, concatenated gzip text+gzip, and gzip text+binary after 8KB
    # must NEVER be counted as scanned=1 with status=OK! Default --fail-on-unlisted-skips fails them.
    unreadable_blobs = {
        "random.csv": b"\x81\xfe\x90\x00\xff" * 400,
        "gz_text_then_gz.txt.gz": gzip.compress(b"clean\n") + gzip.compress(gzip.compress(leak_line.encode("utf-8"))),
        "gz_text_then_bin.txt.gz": gzip.compress(b"clean line\n" * 1000 + zlib.compress(leak_line.encode("utf-8") * 20)),
    }
    for fname, raw in unreadable_blobs.items():
        fpath = tmp_path / fname
        fpath.write_bytes(raw)
        res = _run_guard("--json", str(fpath))
        assert res.returncode == 1, f"Unreadable blob {fname} must fail by default:\n{res.stdout}"
        d = json.loads(res.stdout)
        assert d["status"] == "FAILED"
        assert d["scanned_count"] == 0
        assert d["skipped_count"] == 1
        assert d["unlisted_skipped_count"] == 1


def test_corrupt_and_misnamed_compressed_files_fail_loudly(tmp_path: Path) -> None:
    clean = tmp_path / "clean.md"
    clean.write_text("clean content\n", encoding="utf-8")

    corrupt = tmp_path / "bad.tsv.gz"
    corrupt.write_bytes(b"\x1f\x8b\x08\x00garbage-bytes-here")

    # Scan corrupt.gz alongside clean.md so scanned_count == 1 (kills exit errors_do_not_fail mutant!).
    res_json = _run_guard("--json", str(clean), str(corrupt))
    assert res_json.returncode == 1
    assert "Traceback" not in res_json.stderr
    data = json.loads(res_json.stdout)
    assert data["status"] == "FAILED"
    assert data["scanned_count"] == 1
    assert len(data["errors"]) == 1
    assert "bad.tsv.gz" in data["errors"][0]["path"]

    res_text = _run_guard(str(clean), str(corrupt))
    assert res_text.returncode == 1
    assert "Traceback" not in res_text.stderr
    assert "error: " in res_text.stdout and "bad.tsv.gz" in res_text.stdout

    # Mid-stream truncated gzip must fail cleanly naming the file.
    good_gz = gzip.compress(b"gene\tval\n" * 5000)
    truncated = tmp_path / "truncated.tsv.gz"
    truncated.write_bytes(good_gz[: len(good_gz) // 2])
    res_trunc = _run_guard("--json", str(truncated))
    assert res_trunc.returncode == 1
    assert len(json.loads(res_trunc.stdout)["errors"]) == 1

    # Corrupt xz and corrupt bzip2 also produce ScanError.
    bad_xz = tmp_path / "corrupt.xz"
    bad_xz.write_bytes(b"\xfd7zXZ\x00garbage-xz-stream")
    assert len(json.loads(_run_guard("--json", str(bad_xz)).stdout)["errors"]) == 1

    bad_bz2 = tmp_path / "corrupt.bz2"
    bad_bz2.write_bytes(b"BZh9\x31\x41\x59\x26\x53\x59garbage-bz2-stream")
    assert len(json.loads(_run_guard("--json", str(bad_bz2)).stdout)["errors"]) == 1

    # Binary file misnamed .gz (missing gzip magic) produces ScanError, not silent skip.
    misnamed_bin_gz = tmp_path / "not_really_gz.gz"
    misnamed_bin_gz.write_bytes(b"\x01\x02\x03\x04\xff\xfe_not_magic")
    res_mis_bin = _run_guard("--json", str(clean), str(misnamed_bin_gz))
    assert res_mis_bin.returncode == 1
    assert len(json.loads(res_mis_bin.stdout)["errors"]) == 1

    # Plain UTF-8 text file misnamed .gz is scanned as text and caught without crashing.
    misnamed_txt = tmp_path / "plain_named.gz"
    misnamed_txt.write_text(_posix("n", "groups", "lab", "x") + "\n", encoding="utf-8")
    res_mis = _run_guard("--json", str(misnamed_txt))
    assert res_mis.returncode == 1
    mis_data = json.loads(res_mis.stdout)
    assert mis_data["scanned_count"] == 1
    assert len(mis_data["hits"]) == 1


def test_all_magic_signatures_binary_extensions_control_threshold_and_symlinks(tmp_path: Path) -> None:
    unlisted_txt = tmp_path / "notes.foo"
    unlisted_txt.write_text("docs/PROJECT_PLAN.md\n", encoding="utf-8")

    # ~3% control bytes in pure ASCII (kills looks_binary threshold mutants).
    ctrl_3pct = tmp_path / "ctrl_3pct.txt"
    ctrl_3pct.write_bytes(b"\x01" * 3 + b"a" * 96 + b"\n")

    # Pure ASCII under .txt so ONLY magic byte inspection catches each signature!
    pad = b"A" * 300
    magic_cases: dict[str, tuple[bytes, str]] = {
        "m_pdf.txt": (b"%PDF-1.4\n" + pad, "binary content (PDF)"),
        "m_png.txt": (b"\x89PNG\r\n\x1a\n" + pad, "binary content (PNG)"),
        "m_jpeg.txt": (b"\xff\xd8\xff" + pad, "binary content (JPEG)"),
        "m_gif87.txt": (b"GIF87a" + pad, "binary content (GIF)"),
        "m_gif89.txt": (b"GIF89a" + pad, "binary content (GIF)"),
        "m_zip0304.txt": (b"PK\x03\x04" + pad, "binary archive (ZIP)"),
        "m_zip0506.txt": (b"PK\x05\x06" + pad, "binary archive (ZIP)"),
        "m_zip0708.txt": (b"PK\x07\x08" + pad, "binary archive (ZIP)"),
        "m_7z.txt": (b"7z\xbc\xaf\x27\x1c" + pad, "binary archive (7z)"),
        "m_lz4.txt": (b"\x04\x22\x4d\x18" + pad, "binary archive (lz4)"),
        "m_compZ.txt": (b"\x1f\x9d\x90" + pad, "binary archive (compress .Z)"),
        "m_rar.txt": (b"Rar!\x1a\x07\x00" + pad, "binary archive (RAR)"),
        "m_zstd.txt": (b"\x28\xb5\x2f\xfd" + pad, "binary archive (zstd)"),
        "m_webp.txt": (b"RIFF____WEBPVP8 " + pad, "binary content (RIFF/WebP)"),
        "m_tiff_le.txt": (b"II*\x00" + pad, "binary content (TIFF)"),
        "m_tiff_be.txt": (b"MM\x00*" + pad, "binary content (TIFF)"),
        "m_pickle.txt": (b"\x80\x04\x95" + pad, "binary content (Python pickle)"),
        "m_ole2.txt": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + pad, "binary content (OLE2 document)"),
        "m_elf.txt": (b"\x7fELF" + pad, "binary content (ELF)"),
        "m_macho.txt": (b"\xfe\xed\xfa\xcf" + pad, "binary content (Mach-O)"),
        "m_parquet.txt": (b"PAR1" + pad, "binary content (Parquet)"),
        "m_arrow.txt": (b"ARROW1\x00\x00" + pad, "binary content (Arrow)"),
        "m_feather.txt": (b"FEA1" + pad, "binary content (Feather)"),
        "m_hdf5.txt": (b"\x89HDF\r\n\x1a\n" + pad, "binary content (HDF5)"),
        "m_sqlite.txt": (b"SQLite format 3\x00" + pad, "binary content (SQLite)"),
        "m_numpy.txt": (b"\x93NUMPY" + pad, "binary content (NumPy)"),
        "m_rdx2.txt": (b"RDX2\n" + pad, "binary content (RData)"),
        "m_rdx3.txt": (b"RDX3\n" + pad, "binary content (RData)"),
        "m_rda2.txt": (b"RDA2\n" + pad, "binary content (RData)"),
        "m_rda3.txt": (b"RDA3\n" + pad, "binary content (RData)"),
        "m_bam.txt": (b"BAM\x01" + pad, "binary content (BAM)"),
        "m_wasm.txt": (b"\x00asm" + pad, "binary content (Wasm)"),
        "m_woff2.txt": (b"wOF2" + pad, "binary content (WOFF2 font)"),
        "m_woff.txt": (b"wOFF" + pad, "binary content (WOFF font)"),
    }
    for fname, (payload, _) in magic_cases.items():
        (tmp_path / fname).write_bytes(payload)

    # Pure ASCII content with binary extension (.pyc) -> skipped solely via BINARY_EXTENSIONS.
    (tmp_path / "ascii_only.pyc").write_bytes(b"pure ascii content\n")

    # .tar and .tar.gz archives, binary-in-gzip, and nested gzip-in-gzip.
    tar_path = tmp_path / "plain.tar"
    with tarfile.open(tar_path, "w") as tf:
        payload = b"hello from tar\n"
        ti = tarfile.TarInfo("readme.txt")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))

    tar_gz_path = tmp_path / "archive.tar.gz"
    with tarfile.open(tar_gz_path, "w:gz") as tf:
        payload = b"hello from tar gz\n"
        ti = tarfile.TarInfo("readme.txt")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))

    (tmp_path / "binary_payload.dat.gz").write_bytes(gzip.compress(b"\x01\x02\x03\x04" * 200))
    (tmp_path / "nested.txt.gz").write_bytes(gzip.compress(gzip.compress(b"hello\n")))
    (tmp_path / "clean_link").symlink_to("notes.foo")

    # Default run FAILS because skips are unlisted; --allow-unlisted-skips opts out.
    res_default = _run_guard("--json", str(tmp_path))
    assert res_default.returncode == 1
    d_def = json.loads(res_default.stdout)
    assert d_def["status"] == "FAILED"
    assert d_def["scanned_count"] == 1
    assert len(d_def["unlisted_skipped"]) == d_def["skipped_count"]

    res_opt_out = _run_guard("--allow-unlisted-skips", "--json", str(tmp_path))
    assert res_opt_out.returncode == 0, res_opt_out.stdout + res_opt_out.stderr
    data = json.loads(res_opt_out.stdout)
    assert data["scanned_count"] == 1
    skipped_by_name = {Path(s["path"]).name: s["reason"] for s in data["skipped"]}
    for fname, (_, expected_reason) in magic_cases.items():
        assert skipped_by_name.get(fname) == expected_reason, (
            f"Expected {fname} reason {expected_reason!r}, got {skipped_by_name.get(fname)!r}"
        )
    assert skipped_by_name["ascii_only.pyc"] == "binary extension (.pyc)"
    assert skipped_by_name["ctrl_3pct.txt"] == "binary or control-byte content"
    assert skipped_by_name["plain.tar"] == "binary archive (tar)"
    assert skipped_by_name["archive.tar.gz"] == "binary archive (tar) inside gzip"
    assert skipped_by_name["nested.txt.gz"] == "nested gzip archive"
    assert skipped_by_name["clean_link"] == "symlink"
    assert "inside gzip" in skipped_by_name["binary_payload.dat.gz"]

    # Non-regular file (directory / FIFO) returns SkippedFile and never counts as scanned.
    guard = _load_guard_module()
    hits, al_hits, skip_entry, err = guard.scan_target(tmp_path, "a_dir")
    assert hits == [] and al_hits == [] and err is None
    assert skip_entry is not None and skip_entry.reason == "not a regular file"

    fifo = tmp_path / "pipe.fifo"
    os.mkfifo(fifo)
    fifo_data = json.loads(_run_guard("--allow-unlisted-skips", "--json", str(fifo)).stdout)
    assert fifo_data["scanned_count"] == 0 and fifo_data["skipped_count"] == 1

    # Symlink pointing to an absolute system path or relative leaky target is caught AND skipped.
    abs_link = tmp_path / "abs_etc_link"
    abs_link.symlink_to(_posix("etc", "hostname"))
    res_abs = _run_guard("--json", str(abs_link))
    assert res_abs.returncode == 1
    abs_data = json.loads(res_abs.stdout)
    assert abs_data["scanned_count"] == 0 and abs_data["skipped_count"] == 1
    assert abs_data["hits"][0]["rule"] == "symlink-target:absolute-symlink"

    rel_leak_link = tmp_path / "rel_leak_link"
    rel_leak_link.symlink_to(_tilde_user("alice", "proj"))
    res_rel_link = _run_guard("--json", str(rel_leak_link))
    assert res_rel_link.returncode == 1
    rel_link_data = json.loads(res_rel_link.stdout)
    assert rel_link_data["hits"][0]["rule"] == "symlink-target:tilde-home"


@pytest.mark.slow
def test_blocked_names_strict_parsing_selftest_last_first_wraps_and_full_redaction(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean.md"
    clean_file.write_text(
        "AQ9B and FakeLabNameill and PreFakeLabName are harmless substrings.\n"
        "Jane Goodall and the Doe lab are fine when only full name is blocked.\n"
        "RedOak concatenated and aXb with X in middle are harmless.\n"
        "Example University and Medical School are separate phrases.\n",
        encoding="utf-8",
    )

    # Without blocked names configured, prints explicit not_run line.
    res_unconfigured = _run_guard(str(clean_file))
    assert res_unconfigured.returncode == 0
    assert "not_run: blocked_name_check (no --blocked-names-file or A4B_BLOCKED_TERMS supplied)" in res_unconfigured.stdout

    # With --require-blocked-names and no config (or empty/comment-only env), exits non-zero.
    for extra in (None, {"A4B_BLOCKED_TERMS": ""}, {"A4B_BLOCKED_TERMS": "# comment only\n"}):
        res_req = _run_guard("--require-blocked-names", str(clean_file), extra_env=extra)
        assert res_req.returncode == 1
        assert "not_run: blocked_name_check" in res_req.stdout

    # Missing or empty blocked-names file fails hard.
    assert _run_guard("--blocked-names-file", str(tmp_path / "does_not_exist.txt"), str(clean_file)).returncode != 0
    empty_terms = tmp_path / "empty_terms.txt"
    empty_terms.write_text("# comment only\n\n", encoding="utf-8")
    assert _run_guard("--blocked-names-file", str(empty_terms), str(clean_file)).returncode != 0

    # Strict blocked-names syntax validation: reject inline comments, quotes, semicolons, YAML, commas, tabs, empty items,
    # naming only the line number and NEVER echoing the secret term!
    for bad_lineno, bad_input in (
        (1, "Jane Doe  # inline owner comment\n"),
        (1, '"Jane Doe"\n'),
        (1, "'Jane Doe'\n"),
        (1, "name: Jane Doe\n"),
        (1, "TERM=Jane Doe\n"),
        (1, "- Jane Doe\n"),
        (1, "* Jane Doe\n"),
        (1, "Jane Doe; Zquuxlab\n"),
        (1, "Jane Doe,\n"),
        (2, "# comment line\nZquuxlab, Example Medical School\n"),
        (2, "FirstTerm\nZquuxlab\tExample Medical School\n"),
        (1, "\tZquuxlab\n"),
        (1, "Doe, Jane\n"),
        (1, "---\n"),
    ):
        res_bad = _run_guard("--require-blocked-names", str(clean_file), extra_env={"A4B_BLOCKED_TERMS": bad_input})
        assert res_bad.returncode != 0
        combined_err = (res_bad.stdout + "\n" + res_bad.stderr).lower()
        assert "zquuxlab" not in combined_err
        assert "example medical school" not in combined_err
        if "," in bad_input or "\t" in bad_input:
            assert f"line {bad_lineno}" in combined_err

    # UTF-8 BOM at start of blocked terms (both file and env) is stripped cleanly so the first term matches!
    leak_one = tmp_path / "leak_bom.md"
    leak_one.write_text("written by Jane Doe\n", encoding="utf-8")
    bom_terms_file = tmp_path / "bom_terms.txt"
    bom_terms_file.write_bytes("\ufeffJane Doe\n".encode("utf-8"))
    assert _run_guard("--blocked-names-file", str(bom_terms_file), "--require-blocked-names", str(leak_one)).returncode == 1
    res_bom = _run_guard("--require-blocked-names", str(leak_one), extra_env={"A4B_BLOCKED_TERMS": "\ufeffJane Doe\n"})
    assert res_bom.returncode == 1
    assert "forbidden leak (blocked-term): [redacted]" in res_bom.stdout

    # One-per-line "Jane Doe" matches both "Jane Doe" and "Doe, Jane", NEVER blocking "Doe" or "Jane" alone!
    assert _run_guard("--require-blocked-names", str(clean_file), extra_env={"A4B_BLOCKED_TERMS": "Jane Doe\n"}).returncode == 0
    assert _run_guard("--require-blocked-names", str(leak_one), extra_env={"A4B_BLOCKED_TERMS": "Jane Doe\n"}).returncode == 1
    leak_rev = tmp_path / "leak_rev.md"
    leak_rev.write_text("author: Doe, Jane\n", encoding="utf-8")
    assert _run_guard("--require-blocked-names", str(leak_rev), extra_env={"A4B_BLOCKED_TERMS": "Jane Doe\n"}).returncode == 1

    # Startup self-test raises ValueError if compiled matcher fails to match any loaded term.
    guard = _load_guard_module()
    with pytest.raises(ValueError, match="self-test"):
        guard.verify_blocked_terms(["Jane Doe"], re.compile(r"never_matches_anything"))

    terms_file = tmp_path / "terms.txt"
    terms_file.write_text(
        "# Fake placeholder terms, one per line\n"
        "Q9\n"
        "FakeLabName\n"
        "Jane Doe\n"
        "Red Oak\n"
        "a.b\n"
        "Example Medical School\n"
        "Zquuxlab\n",
        encoding="utf-8",
    )

    res_clean_checked = _run_guard("--blocked-names-file", str(terms_file), "--require-blocked-names", str(clean_file))
    assert res_clean_checked.returncode == 0, res_clean_checked.stdout + res_clean_checked.stderr
    assert "blocked_name_check: ran (7 term(s))" in res_clean_checked.stdout

    # First-line two-line wrap (kills two_line_wrap_off because prev2_line is None at line 1!).
    wrap2_first = tmp_path / "wrap2_line1.md"
    wrap2_first.write_text("Jane\nDoe\n", encoding="utf-8")
    res_w2 = _run_guard("--blocked-names-file", str(terms_file), str(wrap2_first))
    assert res_w2.returncode == 1
    assert f"{wrap2_first}:1: forbidden leak (blocked-term): [redacted]" in res_w2.stdout

    # Whole words, underscore/hyphen/CSV phrases, literal dot, comment/blockquote/blank-line wraps.
    leaky_terms = tmp_path / "leaky_terms.md"
    leaky_terms.write_text(
        "\n".join(
            [
                "line 1: clean",
                "line 2: run on Q9 cluster",
                "line 3: job_q9_out",
                "line 4: owned by fakelabname",
                "line 5: encoded Fake%4CabName",
                "line 6: wrapped FakeLab\\",
                "Name",
                "line 8: hyphen FakeLab-",
                "Name",
                "line 10: underscore Jane_Doe and hyphen Jane-Doe",
                "line 11: literal dot a.b token",
                "# comment wrap Jane",
                "# Doe in header",
                "line 14: three-word Example",
                "Medical",
                "",
                "School across blank line",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res_file_hits = _run_guard("--blocked-names-file", str(terms_file), str(leaky_terms))
    assert res_file_hits.returncode == 1
    for lineno in (2, 3, 4, 5, 6, 8, 10, 11, 12, 14):
        assert f"{leaky_terms}:{lineno}: forbidden leak (blocked-term): [redacted]" in res_file_hits.stdout
    for secret in ("FakeLabName", "fakelabname", "Q9", "Jane", "Doe", "Example Medical School"):
        assert secret not in res_file_hits.stdout

    # Full redaction across hit.path, error.path, skipped.path, unlisted_skipped.path, and match snippets!
    red_repo = tmp_path / "red_repo"
    red_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=red_repo, check=True)
    (red_repo / "report_Zquuxlab.md").write_text("clean\n", encoding="utf-8")
    (red_repo / "notes_Zquuxlab").mkdir()
    (red_repo / "notes_Zquuxlab" / "readme.md").write_text("clean\n", encoding="utf-8")
    (red_repo / "fig_Zquuxlab.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"A" * 40)
    (red_repo / "bad_Zquuxlab.tsv.gz").write_bytes(b"\x1f\x8b\x08\x00garbage")
    (red_repo / "ok.md").write_text(
        "\n".join(
            [
                _posix("home", "zquuxlab"),
                _email("zquuxlab", "example", "org"),
                _host("login", "zquuxlab", "edu"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=red_repo, check=True)

    for mode_args in ((), ("--json",)):
        res_r = _run_guard(
            *mode_args,
            "--git",
            "--repo-root",
            str(red_repo),
            "--blocked-names-file",
            str(terms_file),
        )
        assert res_r.returncode == 1
        assert "zquuxlab" not in res_r.stdout.lower(), (
            f"Blocked term leaked in stdout ({mode_args}):\n{res_r.stdout}"
        )

    # Relative directory target whose own directory name contains a blocked term is caught and redacted.
    rel_dir = tmp_path / "dir_Zquuxlab"
    rel_dir.mkdir()
    (rel_dir / "x.md").write_text("clean\n", encoding="utf-8")
    res_reldir = _run_guard("--json", "dir_Zquuxlab", cwd=tmp_path, extra_env={"A4B_BLOCKED_TERMS": "Zquuxlab"})
    assert res_reldir.returncode == 1
    assert "zquuxlab" not in res_reldir.stdout.lower()
    assert len(json.loads(res_reldir.stdout)["hits"]) == 1


def test_allowlist_auditing_sha256_skips_stale_detection_and_base_ref(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "docs").mkdir()
    (repo / "scripts").mkdir()

    quoted_line = 'Licence: BSD 2-Clause ("Copyright (c) 2018, Demo Developers, FakeInst").'
    quote_sha = hashlib.sha256(quoted_line.encode("utf-8")).hexdigest()
    (repo / "docs" / "quoted.md").write_text("Intro line.\n" + quoted_line + "\n", encoding="utf-8")

    # Also verify allowlist works inside gzipped text files (kills gz_ignores_allowlist!).
    gz_quote_bytes = gzip.compress(("Header\n" + quoted_line + "\n").encode("utf-8"))
    (repo / "docs" / "quoted.txt.gz").write_bytes(gz_quote_bytes)

    parquet_bytes = b"PAR1\x00\x01\x02PAR1"
    parquet_sha = hashlib.sha256(parquet_bytes).hexdigest()
    (repo / "docs" / "expected.parquet").write_bytes(parquet_bytes)

    link_target = "PAR1_target_dir"
    (repo / "scripts" / "PAR1_target_dir").mkdir()
    link_sha = hashlib.sha256(link_target.encode("utf-8")).hexdigest()
    (repo / "scripts" / "docs_link").symlink_to(link_target)

    # Minimal guard placeholder so --base-ref treats HEAD as post-bootstrap.
    (repo / "scripts" / "check_path_leaks.py").write_text("# guard\n", encoding="utf-8")

    al_obj = {
        "version": 2,
        "allowed_lines": [
            {"path": "docs/quoted.md", "sha256": quote_sha, "reason": "BSD quote"},
            {"path": "docs/quoted.txt.gz", "sha256": quote_sha, "reason": "BSD quote in gz"},
        ],
        "expected_skips": [
            {"path": "docs/expected.parquet", "sha256": parquet_sha, "symlink": False, "reason": "fixture"},
            {"path": "scripts/docs_link", "sha256": link_sha, "symlink": True, "reason": "symlink"},
        ],
    }
    al_path = repo / "scripts" / "path_leak_allowlist.json"
    al_path.write_text(json.dumps(al_obj, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=" + _email("user", "example", "org"), "commit", "-qm", "base"],
        cwd=repo,
        check=True,
    )

    # Full --git scan passes AND explicitly names & counts both allowlisted lines!
    res_ok = _run_guard("--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert f"ALLOWLISTED: docs/quoted.md:2 (sha256={quote_sha[:12]})" in res_ok.stdout
    assert f"ALLOWLISTED: docs/quoted.txt.gz:2 (sha256={quote_sha[:12]})" in res_ok.stdout
    assert "allowlisted_lines=2" in res_ok.stdout

    res_ok_json = _run_guard("--json", "--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_ok_json.returncode == 0
    j_ok = json.loads(res_ok_json.stdout)
    assert j_ok["allowlisted_line_count"] == 2
    assert j_ok["stale_allowlist_entries"] == []

    # Legitimate PR adding a clean file passes with --base-ref HEAD!
    (repo / "docs" / "clean_pr.md").write_text("Completely clean note.\n", encoding="utf-8")
    subprocess.run(["git", "add", "docs/clean_pr.md"], cwd=repo, check=True)
    res_clean_pr = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD", extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_clean_pr.returncode == 0, res_clean_pr.stdout + res_clean_pr.stderr

    # Self-allowlisting PR (adds new leak + adds sha256 to allowlist + adds bundle.zip to expected_skips)
    # MUST FAIL under --base-ref HEAD!
    pr_leak = "data at " + _posix("n", "groups", "somelab", "raw")
    (repo / "docs" / "pr_leak.md").write_text("# leak\n" + pr_leak + "\n", encoding="utf-8")
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("a.txt", pr_leak + "\n")
    zip_bytes = zbuf.getvalue()
    (repo / "docs" / "bundle.zip").write_bytes(zip_bytes)

    tampered_al = json.loads(al_path.read_text(encoding="utf-8"))
    tampered_al["allowed_lines"].append(
        {"path": "docs/pr_leak.md", "sha256": hashlib.sha256(pr_leak.encode("utf-8")).hexdigest(), "reason": "self"}
    )
    tampered_al["expected_skips"].append(
        {"path": "docs/bundle.zip", "sha256": hashlib.sha256(zip_bytes).hexdigest(), "symlink": False, "reason": "self"}
    )
    al_path.write_text(json.dumps(tampered_al, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)

    res_self_al = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD", extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_self_al.returncode == 1
    assert "allowlist modified relative to HEAD" in res_self_al.stdout
    assert "docs/pr_leak.md:2: forbidden leak" in res_self_al.stdout
    assert "unlisted_skip: docs/bundle.zip" in res_self_al.stdout

    # Restore clean PR state and verify modifying scripts/check_path_leaks.py fails --base-ref HEAD
    # unless --allow-guard-changes is explicitly passed.
    subprocess.run(["git", "checkout", "-q", "HEAD", "--", "scripts/path_leak_allowlist.json"], cwd=repo, check=True)
    for extra_f in ("docs/pr_leak.md", "docs/bundle.zip"):
        subprocess.run(["git", "rm", "-f", "-q", extra_f], cwd=repo, check=True)
    (repo / "scripts" / "check_path_leaks.py").write_text("# modified guard\n", encoding="utf-8")
    res_mod_guard = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD")
    assert res_mod_guard.returncode == 1
    assert "protected guard/workflow file modified relative to HEAD" in res_mod_guard.stdout
    res_owner_ok = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD", "--allow-guard-changes")
    assert res_owner_ok.returncode == 0
    subprocess.run(["git", "checkout", "-q", "HEAD", "--", "scripts/check_path_leaks.py"], cwd=repo, check=True)

    # Trailing whitespace on an allowlisted line breaks exact verbatim SHA-256 and triggers a hit!
    (repo / "docs" / "quoted.md").write_text("Intro line.\n" + quoted_line + " \n", encoding="utf-8")
    res_ws = _run_guard("--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_ws.returncode == 1
    assert "docs/quoted.md:2: forbidden leak" in res_ws.stdout
    (repo / "docs" / "quoted.md").write_text("Intro line.\n" + quoted_line + "\n", encoding="utf-8")

    # Swapping content under a listed expected_skips path (different bytes or symlink) MUST fail!
    (repo / "docs" / "expected.parquet").write_bytes(b"PAR1_MODIFIED_PAYLOAD_PAR1")
    res_swap_bytes = _run_guard("--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_swap_bytes.returncode == 1
    assert "sha256 or type mismatch against expected_skips" in res_swap_bytes.stdout

    # Even if a regular skipped binary file (starts with PAR1) has exact bytes equal to symlink target,
    # symlink=True vs actual_symlink=False mismatch catches it!
    (repo / "docs" / "expected.parquet").write_bytes(parquet_bytes)
    (repo / "scripts" / "docs_link").unlink()
    (repo / "scripts" / "docs_link").write_bytes(link_target.encode("utf-8"))
    res_swap_type = _run_guard("--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_swap_type.returncode == 1
    assert "sha256 or type mismatch against expected_skips" in res_swap_type.stdout
    (repo / "scripts" / "docs_link").unlink()
    (repo / "scripts" / "docs_link").symlink_to(link_target)

    # Stale allowed_lines and stale expected_skips fail loudly in --git scans!
    stale_al = json.loads(al_path.read_text(encoding="utf-8"))
    stale_al["allowed_lines"].append({"path": "docs/quoted.md", "sha256": "0" * 64, "reason": "stale line"})
    stale_al["expected_skips"].append({"path": "docs/gone.parquet", "sha256": "1" * 64, "reason": "stale skip"})
    al_path.write_text(json.dumps(stale_al), encoding="utf-8")
    res_stale = _run_guard("--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_stale.returncode == 1
    assert "stale_allowlist: allowed_lines:docs/quoted.md" in res_stale.stdout
    assert "stale_allowlist: expected_skips:docs/gone.parquet" in res_stale.stdout

    # Path normalization bug check: './.docs/quoted.md' must NEVER excuse 'docs/quoted.md'!
    dot_al = dict(al_obj, allowed_lines=[{"path": "./.docs/quoted.md", "sha256": quote_sha, "reason": "dot"}])
    al_path.write_text(json.dumps(dot_al), encoding="utf-8")
    res_dot = _run_guard("--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "FakeInst"})
    assert res_dot.returncode == 1
    assert "docs/quoted.md:2: forbidden leak" in res_dot.stdout

    # Invalid JSON, unknown top-level keys, bad paths, bad hashes, and missing allowlist all fail loudly.
    assert _run_guard("--allowlist-file", str(tmp_path / "missing.json"), str(repo / "docs" / "clean_pr.md")).returncode != 0
    for invalid_content in (
        "{not valid json",
        '{"allowed_skipped_paths": []}',
        '{"allowed_lines": [{"path": "../escape.md", "sha256": "' + "a" * 64 + '"}]}',
        '{"allowed_lines": [{"path": "/abs.md", "sha256": "' + "a" * 64 + '"}]}',
        '{"allowed_lines": [{"path": "a.md", "sha256": "not-a-hash"}]}',
        '{"expected_skips": [{"path": "a.bin"}]}',
    ):
        bad_f = tmp_path / "bad_al.json"
        bad_f.write_text(invalid_content, encoding="utf-8")
        assert _run_guard("--allowlist-file", str(bad_f), str(repo / "docs" / "clean_pr.md")).returncode != 0


def test_tracked_path_names_git_errors_and_empty_repo(tmp_path: Path) -> None:
    # Missing explicit target fails loudly.
    res_missing = _run_guard(str(tmp_path / "does_not_exist.md"))
    assert res_missing.returncode != 0
    assert "does not exist" in res_missing.stderr

    # --git combined with positional paths fails loudly.
    f_ok = tmp_path / "ok.md"
    f_ok.write_text("clean\n", encoding="utf-8")
    assert _run_guard("--git", str(f_ok)).returncode != 0

    # Non-git directory fails loudly on git ls-files.
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()
    res_nongit = _run_guard(
        "--git",
        "--repo-root",
        str(non_git),
        extra_env={"GIT_CEILING_DIRECTORIES": str(tmp_path)},
    )
    assert res_nongit.returncode != 0
    assert "git ls-files failed" in res_nongit.stderr

    # Empty git repo (0 scanned files) fails loudly.
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=empty_repo, check=True)
    res_empty = _run_guard("--git", "--repo-root", str(empty_repo))
    assert res_empty.returncode == 1
    assert "zero files scanned" in res_empty.stdout

    # Tracked file and directory names carrying cluster paths or blocked terms are caught AND redacted!
    repo = tmp_path / "names_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "n" / "groups" / "somelab").mkdir(parents=True)
    (repo / "n" / "groups" / "somelab" / "x.md").write_text("clean\n", encoding="utf-8")
    (repo / "notes_Zquuxlab").mkdir()
    (repo / "notes_Zquuxlab" / "readme.md").write_text("clean\n", encoding="utf-8")
    (repo / "report_Zquuxlab.md").write_text("clean\n", encoding="utf-8")
    (repo / "n%2Fgroups%2Fsomelab%2Fenc.md").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)

    res_names = _run_guard("--json", "--git", "--repo-root", str(repo), extra_env={"A4B_BLOCKED_TERMS": "Zquuxlab"})
    assert res_names.returncode == 1
    assert "zquuxlab" not in res_names.stdout.lower()
    names_data = json.loads(res_names.stdout)
    flagged = {h["path"]: h["rule"] for h in names_data["hits"]}
    assert flagged["n/groups/somelab/x.md"] == "path-name:posix-n-mount"
    assert flagged["notes_[redacted]/readme.md"] == "path-name:blocked-term"
    assert flagged["report_[redacted].md"] == "path-name:blocked-term"
    assert flagged["n%2Fgroups%2Fsomelab%2Fenc.md"] == "path-name:posix-n-mount"


def test_git_repo_mode_scans_tracked_files_only(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    tracked_clean = tmp_path / "clean.txt"
    tracked_clean.write_text("docs/PROJECT_PLAN.md\n", encoding="utf-8")
    untracked_leaky = tmp_path / "untracked.txt"
    untracked_leaky.write_text(_posix("home", "alice", "secret") + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "clean.txt"], cwd=tmp_path, check=True)

    ok = _run_guard("--git", "--repo-root", str(tmp_path))
    assert ok.returncode == 0, ok.stdout + ok.stderr

    tracked_leaky = tmp_path / "notes.md"
    tracked_leaky.write_text("see " + _posix("n", "groups", "example", "data") + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "notes.md"], cwd=tmp_path, check=True)

    bad = _run_guard("--git", "--repo-root", str(tmp_path))
    assert bad.returncode != 0
    assert "notes.md:1:" in (bad.stdout + bad.stderr)


def test_guard_script_allowlist_and_test_file_contain_zero_forbidden_prefixes_and_pin_allowlist() -> None:
    res = _run_guard(str(SCRIPT), str(ALLOWLIST_FILE), str(TEST_FILE))
    assert res.returncode == 0, f"Guard, allowlist, or test file triggered leak check:\n{res.stdout}\n{res.stderr}"

    forbidden_literals = (
        _posix("n", "groups") + "/",
        _posix("n", "scratch") + "/",
        _posix("home") + "/",
        _posix("Users") + "/",
        _posix("var", "folders") + "/",
        "C:" + "\\" + "Users" + "\\",
        "C:" + "\\\\" + "Users" + "\\\\",
        "~" + "/.conda",
    )
    for path in (SCRIPT, ALLOWLIST_FILE, TEST_FILE):
        text = path.read_text(encoding="utf-8")
        for token in forbidden_literals:
            assert token not in text, f"{path.name} must not contain literal {token!r}"

    # Pin exact committed allowlist entries so no PR can silently append self-allowlist entries without failing tests.
    al_data = json.loads(ALLOWLIST_FILE.read_text(encoding="utf-8"))
    assert [e["path"] for e in al_data["allowed_lines"]] == [
        "docs/prior_art_indra_emmaa.md",
        "docs/SPONSORS.md",
        "web/build.py",
    ]
    expected_skip_paths = {e["path"] for e in al_data["expected_skips"]}
    assert expected_skip_paths == {
        "examples/concepts",
        "examples/registry",
        "examples/schema",
        "examples/signatures",
        "tests/data/demo_reference/GSE_DEMO_01.rapa_vs_veh_liver.parquet",
        "tests/fixtures/kan109_gene_summary.txt.gz",
        "web/assets/fonts/Inter-latin.woff2",
        "web/assets/fonts/JetBrainsMono-latin.woff2",
        "web/assets/fonts/Newsreader-latin.woff2",
        "web/assets/og-card.png",
        "web/assets/pmc9556320_fig2.png",
    }


def test_build_registry_sbatch_fails_loudly_without_a4b_python() -> None:
    syntax = subprocess.run(["bash", "-n", str(SBATCH_FILE)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr
    env = {k: v for k, v in os.environ.items() if k != "A4B_PYTHON"}
    res = subprocess.run(["bash", str(SBATCH_FILE), "/nonexistent"], capture_output=True, text=True, env=env)
    assert res.returncode != 0
    assert "Set A4B_PYTHON" in res.stderr


def _assert_exact_guard_command(run_cmd: str, expected_flags: set[str]) -> None:
    stripped = run_cmd.strip()
    assert "\n" not in stripped, f"Guard run command must be a single line: {run_cmd!r}"
    for forbidden_op in ("||", "&&", ";", "|", ">", "<", "$("):
        assert forbidden_op not in stripped, (
            f"Guard run command must not contain shell operator {forbidden_op!r}: {run_cmd!r}"
        )
    tokens = shlex.split(stripped)
    assert len(tokens) == 3 + len(expected_flags), f"Unexpected arguments in guard command: {tokens!r}"
    assert tokens[0] in {"python", "python3"}, f"Expected python interpreter, got {tokens[0]!r}"
    assert tokens[1] == "-I", f"Guard command must invoke python with -I: {tokens!r}"
    assert tokens[2] == "scripts/check_path_leaks.py", f"Expected guard script, got {tokens[2]!r}"
    flags = tokens[3:]
    assert len(flags) == len(set(flags)), f"Duplicate flags in guard command: {flags!r}"
    assert set(flags) == expected_flags, f"Expected exact flags {expected_flags!r}, got {flags!r}"


def _assert_clean_job_and_steps(job: dict, job_name: str, *, max_timeout: int = 30) -> None:
    assert not job.get("continue-on-error", False), f"{job_name} must not set continue-on-error"
    assert "defaults" not in job, f"{job_name} must not override defaults.run.shell or working-directory"
    assert "env" not in job, f"{job_name} must not set job-level env overrides"
    timeout = job.get("timeout-minutes")
    assert isinstance(timeout, int) and not isinstance(timeout, bool) and 1 <= timeout <= max_timeout, (
        f"{job_name} must have a positive timeout-minutes <= {max_timeout}"
    )
    for idx, step in enumerate(job.get("steps", [])):
        assert "if" not in step, f"{job_name} step {idx} must not be conditional"
        assert not step.get("continue-on-error", False), f"{job_name} step {idx} must not ignore errors"
        assert "shell" not in step, f"{job_name} step {idx} must not override shell"
        assert "working-directory" not in step, f"{job_name} step {idx} must not change working-directory"


def test_ci_and_blocked_names_workflows(tmp_path: Path) -> None:
    assert CI_WORKFLOW.is_file(), "ci.yml must exist"
    assert not (REPO_ROOT / ".github" / "workflows" / "blocked_names.yml").exists(), (
        "blocked_names.yml was retired so CI checks paths only"
    )

    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    assert "defaults" not in ci
    assert "env" not in ci
    assert "secrets." not in ci_text
    ci_triggers = ci[True]
    assert set(ci_triggers) == {"push", "pull_request"}
    assert ci_triggers["push"] == {"branches": ["main"]}, "ci.yml push trigger must target main only without path filters"
    assert ci_triggers["pull_request"] == {"paths-ignore": ["papers/**"]}, (
        "ci.yml pull_request trigger may skip only pull requests that touch nothing but papers/"
    )

    # 1. Verify tests job in ci.yml
    tests_job = ci["jobs"]["tests"]
    assert "if" not in tests_job, "tests job must run unconditionally on push and PR"
    _assert_clean_job_and_steps(tests_job, "tests", max_timeout=60)
    tests_steps = tests_job["steps"]
    assert tests_steps[0]["uses"].startswith("actions/checkout@") and tests_steps[0].get("with") == {"fetch-depth": 0}, (
        "tests job must check out default PR/push ref with full tree and full history (no ref or sparse-checkout override)"
    )
    assert tests_steps[1]["uses"].startswith("actions/setup-python@")

    leak_indices = [
        i for i, step in enumerate(tests_steps) if "scripts/check_path_leaks.py" in step.get("run", "")
    ]
    assert leak_indices == [2], (
        "path-leak check must be step 2 immediately after checkout and setup-python, with no prior run steps"
    )
    for pre_step in tests_steps[:2]:
        assert "run" not in pre_step
    leak_step = tests_steps[2]
    assert set(leak_step.keys()) <= {"name", "run"}, f"Unexpected keys on leak_step: {set(leak_step.keys())}"
    _assert_exact_guard_command(
        leak_step["run"],
        expected_flags={"--git", "--fail-on-unlisted-skips"},
    )

    # 2. Verify leak-guard job in ci.yml (runs base branch guard + allowlist against PR tree)
    leak_guard_job = ci["jobs"]["leak-guard"]
    assert leak_guard_job.get("if") == "github.event_name == 'pull_request'"
    _assert_clean_job_and_steps(leak_guard_job, "leak-guard")
    lg_steps = leak_guard_job["steps"]
    assert len(lg_steps) == 5
    assert lg_steps[0]["uses"].startswith("actions/checkout@") and lg_steps[0].get("with") == {"path": "pr", "fetch-depth": 0}
    assert lg_steps[1]["uses"].startswith("actions/checkout@") and lg_steps[1].get("with") == {
        "ref": "${{ github.event.pull_request.base.ref }}",
        "path": "trusted",
    }
    assert lg_steps[2]["uses"].startswith("actions/setup-python@")
    select_step = lg_steps[3]
    assert select_step["id"] == "select_leak_guard"
    for has_base, expected_out in (
        (True, "script=trusted/scripts/check_path_leaks.py"),
        (False, "script=pr/scripts/check_path_leaks.py"),
    ):
        sub = tmp_path / f"sel_{has_base}"
        (sub / "trusted" / "scripts").mkdir(parents=True)
        if has_base:
            (sub / "trusted" / "scripts" / "check_path_leaks.py").write_text("# base\n", encoding="utf-8")
        gh_out = sub / "gh_out"
        proc = subprocess.run(
            ["bash", "-e", "-c", select_step["run"]],
            cwd=sub,
            env={"GITHUB_OUTPUT": str(gh_out), "PATH": "/usr/bin:/bin"},
            text=True,
            capture_output=True,
            check=True,
        )
        assert gh_out.read_text(encoding="utf-8").strip() == expected_out
        assert ("::warning::" in proc.stdout) is (not has_base)

    run_lg_step = lg_steps[4]
    assert run_lg_step["id"] == "run_leak_guard"
    assert run_lg_step["env"] == {
        "LEAK_GUARD": "${{ steps.select_leak_guard.outputs.script }}",
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
    }
    assert (
        run_lg_step["run"].strip()
        == 'python -I "$LEAK_GUARD" --git --repo-root pr --base-ref "$BASE_SHA" --fail-on-unlisted-skips'
    )


@pytest.mark.slow
def test_clean_repo_passes_and_reports_allowlisted_skipped_and_not_run() -> None:
    res = _run_guard("--git", "--json")
    assert res.returncode == 0, f"Unexpected path leak hits:\n{res.stdout}\n{res.stderr}"
    data = json.loads(res.stdout)
    assert data["status"] == "OK"
    assert data["scanned_count"] > 150
    assert data["skipped_count"] == len(data["skipped"]) == 11
    assert data["unlisted_skipped_count"] == 0
    assert data["unlisted_skipped"] == []
    assert data["allowlisted_line_count"] == 3
    assert [item["path"] for item in data["allowlisted_lines"]] == [
        "docs/SPONSORS.md",
        "docs/prior_art_indra_emmaa.md",
        "web/build.py",
    ]
    assert data["stale_allowlist_entries"] == []
    assert data["errors"] == []
    skipped_paths = {item["path"]: item["reason"] for item in data["skipped"]}
    assert "tests/data/demo_reference/GSE_DEMO_01.rapa_vs_veh_liver.parquet" in skipped_paths
    assert "tests/fixtures/kan109_gene_summary.txt.gz" in skipped_paths
    assert skipped_paths["web/assets/fonts/Newsreader-latin.woff2"] == "binary content (WOFF2 font)"
    assert skipped_paths["web/assets/og-card.png"] == "binary content (PNG)"
    assert skipped_paths["web/assets/pmc9556320_fig2.png"] == "binary content (PNG)"
    assert skipped_paths["examples/concepts"] == "symlink"
    assert "not_run: blocked_name_check" in data["blocked_name_check"]

    res_text = _run_guard("--git")
    assert res_text.returncode == 0, res_text.stdout + res_text.stderr
    assert "ALLOWLISTED: docs/SPONSORS.md:" in res_text.stdout
    assert "ALLOWLISTED: docs/prior_art_indra_emmaa.md:" in res_text.stdout
    assert "ALLOWLISTED: web/build.py:" in res_text.stdout
    assert "allowlisted_lines=3" in res_text.stdout
    assert "skipped: examples/concepts (symlink)" in res_text.stdout
    assert "skipped: tests/data/demo_reference/GSE_DEMO_01.rapa_vs_veh_liver.parquet" in res_text.stdout
    assert "not_run: blocked_name_check" in res_text.stdout


def test_round5_b1_protected_paths_base_ref_allowlist_and_redaction_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = _load_guard_module()
    # Explicit membership check ensures PROTECTED_GUARD_PATHS keeps the three canonical paths (kills g06a, g06c)
    assert guard.PROTECTED_GUARD_PATHS == (
        "scripts/check_path_leaks.py",
        "scripts/path_leak_allowlist.json",
        ".github/workflows/ci.yml",
    )

    repo = tmp_path / "r5_repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "scripts" / "check_path_leaks.py").write_text("# guard\n", encoding="utf-8")
    base_al = {"version": 2, "allowed_lines": [], "expected_skips": []}
    al_path = repo / "scripts" / "path_leak_allowlist.json"
    al_path.write_text(json.dumps(base_al, indent=2) + "\n", encoding="utf-8")
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    (repo / "docs" / "note.md").write_text("clean content\n", encoding="utf-8")

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=" + _email("user", "example", "org"), "commit", "-qm", "base"],
        cwd=repo,
        check=True,
    )

    # 1) Modifying ci.yml, adding any .github/* file, or adding stdlib scripts/*.py fails --base-ref HEAD
    for rel_mod, new_txt in (
        (".github/workflows/ci.yml", "name: CI edited\n"),
        (".github/workflows/zz_extra.yml", "on: push\n"),
        (".github/CODEOWNERS", "* @owner\n"),
        ("scripts/html.py", "x = 1\n"),
        ("scripts/json/__init__.py", "y = 2\n"),
    ):
        target = repo / rel_mod
        target.parent.mkdir(parents=True, exist_ok=True)
        existed = rel_mod == ".github/workflows/ci.yml"
        target.write_text(new_txt, encoding="utf-8")
        subprocess.run(["git", "add", rel_mod], cwd=repo, check=True)
        res_prot = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD")
        assert res_prot.returncode == 1, f"Expected {rel_mod} to fail as protected:\n{res_prot.stdout}"
        assert "protected guard/workflow file modified relative to HEAD" in res_prot.stdout
        if existed:
            subprocess.run(["git", "checkout", "-q", "HEAD", "--", rel_mod], cwd=repo, check=True)
        else:
            subprocess.run(["git", "rm", "-f", "-q", rel_mod], cwd=repo, check=True)

    # Non-stdlib helper script in scripts/ is allowed under --base-ref HEAD
    (repo / "scripts" / "non_stdlib_helper_xyz.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "scripts/non_stdlib_helper_xyz.py"], cwd=repo, check=True)
    assert _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD").returncode == 0
    subprocess.run(["git", "rm", "-f", "-q", "scripts/non_stdlib_helper_xyz.py"], cwd=repo, check=True)

    # 2) Adding ONLY allowed_lines (kills g02_added_and_changed and g03_added_lines_ignored)
    al_only_line = {
        "version": 2,
        "allowed_lines": [{"path": "docs/note.md", "sha256": "a" * 64, "reason": "only line added"}],
        "expected_skips": [],
    }
    al_path.write_text(json.dumps(al_only_line, indent=2) + "\n", encoding="utf-8")
    res_only_line = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD")
    assert res_only_line.returncode == 1
    assert "added_lines=1, changed_skips=0" in res_only_line.stdout

    # 3) Adding ONLY expected_skips (kills g02_added_and_changed and g04_changed_skips_ignored)
    al_only_skip = {
        "version": 2,
        "allowed_lines": [],
        "expected_skips": [{"path": "docs/f.bin", "sha256": "b" * 64, "symlink": False, "reason": "only skip added"}],
    }
    al_path.write_text(json.dumps(al_only_skip, indent=2) + "\n", encoding="utf-8")
    res_only_skip = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD")
    assert res_only_skip.returncode == 1
    assert "added_lines=0, changed_skips=1" in res_only_skip.stdout
    subprocess.run(["git", "checkout", "-q", "HEAD", "--", "scripts/path_leak_allowlist.json"], cwd=repo, check=True)

    # 4) --allowlist-file under --base-ref without --allow-guard-changes fails even on clean repo (kills g09)
    ext_al = tmp_path / "external_allowlist.json"
    ext_al.write_text(json.dumps(base_al), encoding="utf-8")
    res_ext_al = _run_guard("--git", "--repo-root", str(repo), "--base-ref", "HEAD", "--allowlist-file", str(ext_al))
    assert res_ext_al.returncode == 1
    assert "--allowlist-file cannot override --base-ref without --allow-guard-changes" in res_ext_al.stdout

    # 5) SSH command target redacts blocked term in match snippet (kills g37a_ssh_not_redacted)
    ssh_file = tmp_path / "ssh_cmd.md"
    ssh_file.write_text("connect with ssh " + "zquuxlab" + "@" + "clusternode\n", encoding="utf-8")
    for mode_args in ((), ("--json",)):
        res_ssh = _run_guard(*mode_args, str(ssh_file), extra_env={"A4B_BLOCKED_TERMS": "Zquuxlab"})
        assert res_ssh.returncode == 1
        assert "ssh-target" in res_ssh.stdout
        assert "zquuxlab" not in res_ssh.stdout.lower()

    # 6) Unreadable file OSError redacts blocked term from exception message (kills g38_unreadable_error_not_redacted)
    blocked_re = guard.compile_blocked_pattern(["Zquuxlab"])
    unreadable_target = tmp_path / "unreadable_Zquuxlab.txt"
    unreadable_target.write_text("clean\n", encoding="utf-8")
    orig_open = Path.open

    def _deny_target(self: Path, *a, **kw):
        if self == unreadable_target:
            raise PermissionError(13, "Permission denied", str(unreadable_target))
        return orig_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", _deny_target)
    _, _, _, scan_err = guard.scan_target(unreadable_target, "docs/unreadable_Zquuxlab.txt", blocked_re=blocked_re)
    monkeypatch.undo()
    assert scan_err is not None
    assert "unreadable file:" in scan_err.error
    assert "zquuxlab" not in scan_err.error.lower()
    assert "zquuxlab" not in scan_err.path.lower()

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        unreadable_target.chmod(0o000)
        try:
            res_perm = _run_guard(str(repo / "docs" / "note.md"), str(unreadable_target), extra_env={"A4B_BLOCKED_TERMS": "Zquuxlab"})
            assert res_perm.returncode == 1
            assert "unreadable file:" in res_perm.stdout
            assert "zquuxlab" not in res_perm.stdout.lower()
        finally:
            unreadable_target.chmod(0o600)

    # 7) Stale allowed_lines path redacts blocked term in output (kills g39_stale_entry_not_redacted)
    stale_secret_al = {
        "version": 2,
        "allowed_lines": [{"path": "docs/stale_Zquuxlab.md", "sha256": "0" * 64, "reason": "stale secret path"}],
        "expected_skips": [],
    }
    al_path.write_text(json.dumps(stale_secret_al, indent=2) + "\n", encoding="utf-8")
    for mode_args in ((), ("--json",)):
        res_stale_sec = _run_guard(
            *mode_args,
            "--git",
            "--repo-root",
            str(repo),
            extra_env={"A4B_BLOCKED_TERMS": "Zquuxlab"},
        )
        assert res_stale_sec.returncode == 1
        assert "allowed_lines:docs/stale_[redacted].md" in res_stale_sec.stdout
        assert "zquuxlab" not in res_stale_sec.stdout.lower()


def test_round5_task_a_remaining_five_mutants(tmp_path: Path) -> None:
    # 1) Base commit has check_path_leaks.py WITHOUT path_leak_allowlist.json -> NOT bootstrap (kills g07)
    partial_repo = tmp_path / "partial_base_repo"
    (partial_repo / "scripts").mkdir(parents=True)
    (partial_repo / "docs").mkdir()
    (partial_repo / "scripts" / "check_path_leaks.py").write_text("# guard\n", encoding="utf-8")
    (partial_repo / "docs" / "clean.md").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=partial_repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=partial_repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=" + _email("user", "example", "org"), "commit", "-qm", "base"],
        cwd=partial_repo,
        check=True,
    )
    (partial_repo / "scripts" / "check_path_leaks.py").write_text("# modified guard\n", encoding="utf-8")
    subprocess.run(["git", "add", "scripts/check_path_leaks.py"], cwd=partial_repo, check=True)
    res_g07 = _run_guard("--git", "--repo-root", str(partial_repo), "--base-ref", "HEAD")
    assert res_g07.returncode == 1
    assert "protected guard/workflow file modified relative to HEAD" in res_g07.stdout

    # 2) Truncated zlib stream is NOT accepted as clean text (kills g24_zlib_truncated_accepted)
    z_full = zlib.compress(("clean line without leaks\n" * 40).encode("utf-8"))
    z_trunc = tmp_path / "truncated_zlib.bin"
    z_trunc.write_bytes(z_full[:-6])
    res_z_trunc = _run_guard("--json", str(z_trunc))
    assert res_z_trunc.returncode == 1
    assert json.loads(res_z_trunc.stdout)["scanned_count"] == 0

    # 3) Nested bzip2 inside gzip is reported with exact nested bzip2 skip reason AND printed in text mode (kills g26 and b_skip_text_skip_lines_off)
    clean_txt = tmp_path / "plain.txt"
    clean_txt.write_text("clean text\n", encoding="utf-8")
    nested_bz2_in_gz = tmp_path / "nested_bzip2.gz"
    nested_bz2_in_gz.write_bytes(gzip.compress(bz2.compress(b"inner text\n")))

    res_nested_txt = _run_guard("--allow-unlisted-skips", str(clean_txt), str(nested_bz2_in_gz))
    assert res_nested_txt.returncode == 0, res_nested_txt.stdout + res_nested_txt.stderr
    assert f"skipped: {nested_bz2_in_gz} (nested bzip2 archive inside gzip)" in res_nested_txt.stdout

    # 4) A URL earlier on the same line separated only by whitespace never excuses a later home path (kills g49)
    url_then_path = tmp_path / "url_then_path.md"
    url_then_path.write_text(
        "See https://example.org/docs and also " + _posix("home", "zquux", "secret") + "\n",
        encoding="utf-8",
    )
    res_g49 = _run_guard(str(url_then_path))
    assert res_g49.returncode == 1
    assert "posix-user-home" in res_g49.stdout


def test_woff2_and_woff_magic_skip_pinned_vs_plain_text_woff2(tmp_path: Path) -> None:
    assert ".woff2" not in _load_guard_module().BINARY_EXTENSIONS

    # 1) Real WOFF2 magic header holding tilde-home bytes inside is skipped by magic (0 hits),
    # fails --fail-on-unlisted-skips until pinned, and passes once pinned by sha256.
    font_repo = tmp_path / "font_repo"
    (font_repo / "fonts").mkdir(parents=True)
    (font_repo / "scripts").mkdir(parents=True)
    (font_repo / "README.md").write_text("clean text\n", encoding="utf-8")

    woff2_payload = b"wOF2\x00\x01\x00\x00" + (b"\x00" * 64) + b"~" + b"/U\n"
    woff2_file = font_repo / "fonts" / "sample.woff2"
    woff2_file.write_bytes(woff2_payload)
    woff2_sha = hashlib.sha256(woff2_payload).hexdigest()

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=font_repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=font_repo, check=True)

    res_unpinned = _run_guard("--json", "--git", "--repo-root", str(font_repo), "--fail-on-unlisted-skips")
    assert res_unpinned.returncode == 1
    d_unpinned = json.loads(res_unpinned.stdout)
    assert d_unpinned["hits"] == []
    assert d_unpinned["unlisted_skipped_count"] == 1
    assert d_unpinned["skipped"] == [{"path": "fonts/sample.woff2", "reason": "binary content (WOFF2 font)"}]

    (font_repo / "scripts" / "path_leak_allowlist.json").write_text(
        json.dumps(
            {
                "version": 2,
                "allowed_lines": [],
                "expected_skips": [
                    {
                        "path": "fonts/sample.woff2",
                        "sha256": woff2_sha,
                        "symlink": False,
                        "reason": "test WOFF2 font",
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "scripts/path_leak_allowlist.json"], cwd=font_repo, check=True)

    res_pinned = _run_guard("--json", "--git", "--repo-root", str(font_repo), "--fail-on-unlisted-skips")
    assert res_pinned.returncode == 0, res_pinned.stdout + res_pinned.stderr
    d_pinned = json.loads(res_pinned.stdout)
    assert d_pinned["status"] == "OK"
    assert d_pinned["hits"] == []
    assert d_pinned["unlisted_skipped_count"] == 0
    assert d_pinned["skipped"] == [{"path": "fonts/sample.woff2", "reason": "binary content (WOFF2 font)"}]

    # 2) A plain-text file renamed x.woff2 holding a cluster-style home path is still scanned and flagged.
    plain_woff2 = tmp_path / "x.woff2"
    plain_woff2.write_text(
        "leaked path: " + _posix("home", "zquux", "secret") + "\n",
        encoding="utf-8",
    )
    res_text_woff2 = _run_guard("--json", "--fail-on-unlisted-skips", str(plain_woff2))
    assert res_text_woff2.returncode == 1
    d_text_woff2 = json.loads(res_text_woff2.stdout)
    assert d_text_woff2["scanned_count"] == 1
    assert d_text_woff2["skipped_count"] == 0
    assert len(d_text_woff2["hits"]) == 1
    assert d_text_woff2["hits"][0]["rule"] == "posix-user-home"
