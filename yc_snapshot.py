"""
Точка входа для Yandex Cloud Functions: ежедневный снимок цен АШАН Симферополь.

Собирает `output/snapshots/ГГГГ-ММ-ДД.parquet`, обновляет `output/products.csv`
и `output/snapshots/_tree.json` во временной папке `/tmp` и делает один коммит
в GitHub через Git Data API (бинарник `git` внутри Cloud Function не нужен).

Переменные окружения функции:
  GITHUB_TOKEN   — токен GitHub с правом Contents: Read & Write на репозиторий
  GITHUB_REPO    — владелец/репо (по умолчанию le0sable/k2op243n)
  GITHUB_BRANCH  — ветка (по умолчанию main)

Точка входа в YC: yc_snapshot.handler
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import snapshot_prices

GH_API = "https://api.github.com"


def _gh_headers(token: str, accept: str = "application/vnd.github+json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "auchan-yc-snapshot",
    }


def _gh_get_raw(session: requests.Session, repo: str, branch: str, path: str, token: str) -> bytes | None:
    resp = session.get(
        f"{GH_API}/repos/{repo}/contents/{path}",
        params={"ref": branch},
        headers=_gh_headers(token, accept="application/vnd.github.raw+json"),
        timeout=30,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.content


def _gh_file_exists(session: requests.Session, repo: str, branch: str, path: str, token: str) -> bool:
    resp = session.head(
        f"{GH_API}/repos/{repo}/contents/{path}",
        params={"ref": branch},
        headers=_gh_headers(token),
        timeout=30,
    )
    if resp.status_code == 404:
        return False
    resp.raise_for_status()
    return True


def _gh_commit_files(
    session: requests.Session,
    repo: str,
    branch: str,
    token: str,
    message: str,
    files: dict[str, bytes],
) -> str:
    """Атомарный коммит набора файлов в ветку через GitHub Git Data API."""
    headers = _gh_headers(token)

    # 1. Заливаем блобы один раз (они не зависят от HEAD ветки).
    tree_entries: list[dict[str, str]] = []
    for repo_path, content in files.items():
        blob_resp = session.post(
            f"{GH_API}/repos/{repo}/git/blobs",
            headers=headers,
            json={
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            },
            timeout=60,
        )
        blob_resp.raise_for_status()
        tree_entries.append(
            {
                "path": repo_path,
                "mode": "100644",
                "type": "blob",
                "sha": blob_resp.json()["sha"],
            }
        )

    # 2. Создаём дерево, коммит и двигаем ref (с ретраем на случай гонки).
    for attempt in range(3):
        ref_resp = session.get(
            f"{GH_API}/repos/{repo}/git/ref/heads/{branch}",
            headers=headers,
            timeout=30,
        )
        ref_resp.raise_for_status()
        head_sha = ref_resp.json()["object"]["sha"]

        commit_resp = session.get(
            f"{GH_API}/repos/{repo}/git/commits/{head_sha}",
            headers=headers,
            timeout=30,
        )
        commit_resp.raise_for_status()
        base_tree_sha = commit_resp.json()["tree"]["sha"]

        tree_resp = session.post(
            f"{GH_API}/repos/{repo}/git/trees",
            headers=headers,
            json={"base_tree": base_tree_sha, "tree": tree_entries},
            timeout=30,
        )
        tree_resp.raise_for_status()
        new_tree_sha = tree_resp.json()["sha"]

        new_commit_resp = session.post(
            f"{GH_API}/repos/{repo}/git/commits",
            headers=headers,
            json={
                "message": message,
                "tree": new_tree_sha,
                "parents": [head_sha],
                "author": {
                    "name": "yandex-cloud-functions[bot]",
                    "email": "yandex-cloud-functions[bot]@users.noreply.github.com",
                },
            },
            timeout=30,
        )
        new_commit_resp.raise_for_status()
        new_commit_sha = new_commit_resp.json()["sha"]

        patch_resp = session.patch(
            f"{GH_API}/repos/{repo}/git/refs/heads/{branch}",
            headers=headers,
            json={"sha": new_commit_sha},
            timeout=30,
        )
        if patch_resp.status_code == 422 and attempt < 2:
            continue
        patch_resp.raise_for_status()
        return new_commit_sha

    raise RuntimeError("Не удалось обновить ветку GitHub после 3 попыток")


def run_snapshot(day: str | None = None, force: bool = False) -> dict:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Не задана переменная окружения GITHUB_TOKEN")

    repo = os.environ.get("GITHUB_REPO", "le0sable/k2op243n").strip()
    branch = os.environ.get("GITHUB_BRANCH", "main").strip()
    day = day or (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%d")

    parquet_repo_path = f"output/snapshots/{day}.parquet"
    tree_repo_path = "output/snapshots/_tree.json"
    products_repo_path = "output/products.csv"

    gh = requests.Session()
    if not force and _gh_file_exists(gh, repo, branch, parquet_repo_path, token):
        print(f"Снимок {parquet_repo_path} уже существует в {repo}@{branch} — пропускаю.")
        return {"status": "skipped", "date": day, "path": parquet_repo_path}

    orig_cwd = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="auchan-snapshot-") as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "output" / "snapshots").mkdir(parents=True, exist_ok=True)

        orig_tree = _gh_get_raw(gh, repo, branch, tree_repo_path, token)
        if orig_tree is not None:
            (tmp_path / tree_repo_path).write_bytes(orig_tree)

        orig_products = _gh_get_raw(gh, repo, branch, products_repo_path, token)
        if orig_products is not None:
            (tmp_path / products_repo_path).write_bytes(orig_products)

        old_argv = sys.argv
        try:
            os.chdir(tmp_path)
            sys.argv = ["snapshot_prices.py", "--date", day]
            rc = snapshot_prices.main()
            if rc != 0:
                raise RuntimeError(f"snapshot_prices.py завершился с кодом {rc}")
        finally:
            sys.argv = old_argv
            os.chdir(orig_cwd)

        parquet_local = tmp_path / parquet_repo_path
        if not parquet_local.exists():
            raise RuntimeError(f"Снимок {parquet_repo_path} не создан")

        files_to_commit: dict[str, bytes] = {
            parquet_repo_path: parquet_local.read_bytes(),
        }

        tree_local = tmp_path / tree_repo_path
        if tree_local.exists():
            tree_bytes = tree_local.read_bytes()
            if tree_bytes != orig_tree:
                files_to_commit[tree_repo_path] = tree_bytes

        products_local = tmp_path / products_repo_path
        if products_local.exists():
            products_bytes = products_local.read_bytes()
            if products_bytes != orig_products:
                files_to_commit[products_repo_path] = products_bytes

        commit_sha = _gh_commit_files(
            gh,
            repo,
            branch,
            token,
            message=f"data: снимок цен {day}",
            files=files_to_commit,
        )
        print(f"Закоммичено {len(files_to_commit)} файлов в {repo}@{branch}: {commit_sha[:7]}")
        return {
            "status": "committed",
            "date": day,
            "commit": commit_sha,
            "files": sorted(files_to_commit),
        }


def handler(event, context):
    """Точка входа Yandex Cloud Functions."""
    day = None
    force = False
    if isinstance(event, dict):
        day = event.get("date") or None
        force = bool(event.get("force", False))
        # Поддержка HTTP-вызова с JSON-телом или queryStringParameters
        qs = event.get("queryStringParameters")
        if isinstance(qs, dict):
            day = day or qs.get("date")
            force = force or qs.get("force") in ("1", "true", "yes")

    result = run_snapshot(day=day, force=force)
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(result, ensure_ascii=False),
    }


if __name__ == "__main__":
    print(json.dumps(run_snapshot(), ensure_ascii=False, indent=2))
