"""
Обёртка над GitHub REST API (api.github.com) — чтобы код, который
присылает бот, попадал не только текстом в чат, но и полноценным
коммитом в отдельную ветку репозитория.

Мультипользовательский слой: токен и базовая ветка теперь ЛИЧНЫЕ на
chat_id (команда /setgithub <токен> [базовая_ветка]). Создатель
(config.OWNER_CHAT_ID) — единственный, для кого есть запасной
вариант: если он не задавал себе токен через /setgithub, используется
GITHUB_TOKEN/GITHUB_BASE_BRANCH из .env — это его собственный токен,
настроенный при деплое. У всех остальных пользователей такого отката
нет — без /setgithub любая функция ниже кидает понятную ошибку.

Нужен персональный токен (fine-grained). Права зависят от того, какими
командами вы пользуетесь:
  - Contents: Read and write — обязателен для всего (чтение/пуш файлов,
    удаление, ветки).
  - Pull requests: Read and write — для /makepr и /mergepr.
  - Issues: Read and write — для /newissue и /issuecomment.
  - Checks: Read-only — для /checks.
  - Administration: Read and write на аккаунте/организации — только
    для /newrepo (создание репозитория как такового; отдельно от
    прав на конкретный уже существующий репозиторий).
https://github.com/settings/personal-access-tokens.

Реализация: push_file_to_branch — через Contents API (один файл, один
коммит, самый простой путь). push_files_to_branch — через Git Data
API (blobs/tree/commit/ref), несколько файлов ОДНИМ атомарным
коммитом — используется modules/github/editor.py, когда правки
затрагивают больше одного файла.
"""
import base64
import json
import re
import urllib.request
import urllib.parse
import urllib.error

from config import config
from core.logger import get_logger
from modules.users import service as users_service
from storage.db import get_setting, set_setting

log = get_logger(__name__)

API_BASE = "https://api.github.com"


class GitHubError(RuntimeError):
    pass


# ── Валидация пользовательского ввода ──
# Типичная опечатка: в /setgithub <токен> [базовая_ветка] вторым
# аргументом по невнимательности вставляют ссылку на репозиторий
# вместо имени ветки (main), а в /setgithubtest — наоборот, забывают
# убрать https://github.com/. Обе команды раньше сохраняли что дали,
# без проверки — ошибка всплывала только потом, в виде непонятного
# 404/409 от GitHub API. Проверяем сразу на входе.

_REPO_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$"
)


def parse_repo(text: str) -> str:
    """Принимает "владелец/репозиторий" или ссылку вида
    https://github.com/владелец/репозиторий и возвращает нормализованный
    "владелец/репозиторий". Бросает ValueError, если формат не распознан
    (например, вставили ссылку на конкретный файл или ветку)."""
    text = text.strip()
    m = _REPO_URL_RE.match(text)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    if text and " " not in text and "://" not in text and text.count("/") == 1:
        owner, name = text.split("/", 1)
        if owner and name:
            return f"{owner}/{name}"
    raise ValueError(
        "Не удалось распознать репозиторий — нужен формат владелец/репозиторий "
        "(например octocat/hello-world) или ссылка вида "
        "https://github.com/владелец/репозиторий."
    )


def is_valid_branch_name(name: str) -> bool:
    """Грубая защита от типичной опечатки — вставили ссылку или
    владелец/репозиторий туда, где ожидалось короткое имя ветки
    (например main)."""
    name = name.strip()
    if not name:
        return False
    if "://" in name or "github.com" in name or " " in name:
        return False
    return True


def _token_key(chat_id: int | str) -> str:
    return f"github_token:{chat_id}"


def _base_branch_key(chat_id: int | str) -> str:
    return f"github_base_branch:{chat_id}"


def _test_repo_key(chat_id: int | str) -> str:
    return f"github_test_repo:{chat_id}"


def set_test_repo(chat_id: int | str, repo: str) -> None:
    set_setting(_test_repo_key(chat_id), repo.strip())


def get_test_repo_for(chat_id: int | str) -> str:
    stored = get_setting(_test_repo_key(chat_id))
    if stored:
        return stored
    if users_service.is_owner(chat_id):
        return config.GITHUB_TEST_REPO
    return ""


def set_credentials(chat_id: int | str, token: str, base_branch: str = "") -> None:
    set_setting(_token_key(chat_id), token.strip())
    if base_branch.strip():
        set_setting(_base_branch_key(chat_id), base_branch.strip())


def get_token_for(chat_id: int | str) -> str:
    stored = get_setting(_token_key(chat_id))
    if stored:
        return stored
    if users_service.is_owner(chat_id):
        return config.GITHUB_TOKEN
    return ""


def get_base_branch_for(chat_id: int | str) -> str:
    stored = get_setting(_base_branch_key(chat_id))
    if stored:
        return stored
    return config.GITHUB_BASE_BRANCH


def _request(chat_id: int | str, method: str, path: str, body: dict | None = None, quiet_404: bool = False) -> dict:
    token = get_token_for(chat_id)
    if not token:
        raise GitHubError(
            "GitHub-токен не настроен для вас — добавьте свой личный "
            "fine-grained токен (права Contents: Read and write): "
            "/setgithub <токен> [базовая_ветка]"
        )
    url = f"{API_BASE}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        body_text = e.read().decode("utf-8", errors="replace")
        if quiet_404 and e.code == 404:
            # Ожидаемая проверка "существует ли уже branch/файл?" — 404
            # тут означает "ещё нет, надо создать", а не сбой. INFO,
            # а не ERROR, чтобы не пугать по логам зря (см. _ensure_branch,
            # _get_existing_file_sha — они сами ловят и обрабатывают это).
            log.info("GitHub API %s %s (chat_id=%s) -> HTTP 404 (ожидаемо, объект ещё не существует)", method, path, chat_id)
        else:
            log.error("GitHub API %s %s (chat_id=%s) -> HTTP %s: %s", method, path, chat_id, e.code, body_text)
        hint = ""
        if e.code == 409 and "git repository is empty" in body_text.lower():
            hint = (
                " — в репозитории нет ни одного коммита, GitHub API не может "
                "создать ветку в пустом репозитории. Сделайте в нём один "
                "коммит вручную (например, кнопкой «Add a README» на GitHub) "
                "и повторите."
            )
        elif e.code == 403 and "admin rights" in body_text.lower():
            hint = (
                " — у токена нет права Administration: Read and write на "
                "этот репозиторий (нужно отдельно от Contents — для "
                "удаления/переименования репозитория). Добавьте это право "
                "токену на https://github.com/settings/personal-access-tokens "
                "и заново пришлите его через /setgithub."
            )
        raise GitHubError(f"GitHub вернул {e.code}: {body_text[:200]}{hint}") from e
    except urllib.error.URLError as e:
        log.error("GitHub network error (chat_id=%s): %s", chat_id, e)
        raise GitHubError("Не удалось связаться с GitHub API") from e


def _get_branch_sha(chat_id: int | str, repo: str, branch: str, quiet_404: bool = False) -> str:
    branch_q = urllib.parse.quote(branch, safe="")
    data = _request(chat_id, "GET", f"/repos/{repo}/git/ref/heads/{branch_q}", quiet_404=quiet_404)
    return data["object"]["sha"]


def branch_exists(chat_id: int | str, repo: str, branch: str) -> bool:
    try:
        _get_branch_sha(chat_id, repo, branch, quiet_404=True)
        return True
    except GitHubError:
        return False


def _ensure_branch(chat_id: int | str, repo: str, branch: str, base_branch: str) -> bool:
    """Возвращает True, если ветку пришлось создать."""
    try:
        _get_branch_sha(chat_id, repo, branch, quiet_404=True)  # просто проверка "уже есть?" — 404 тут ожидаем
        return False  # уже существует, ничего не создаём
    except GitHubError:
        pass
    base_sha = _get_branch_sha(chat_id, repo, base_branch)
    _request(
        chat_id,
        "POST",
        f"/repos/{repo}/git/refs",
        {"ref": f"refs/heads/{branch}", "sha": base_sha},
    )
    return True


def _get_existing_file_sha(chat_id: int | str, repo: str, branch: str, path: str) -> str | None:
    path_q = urllib.parse.quote(path)
    branch_q = urllib.parse.quote(branch, safe="")
    try:
        data = _request(chat_id, "GET", f"/repos/{repo}/contents/{path_q}?ref={branch_q}", quiet_404=True)
        return data.get("sha")
    except GitHubError:
        return None


def get_file_content(chat_id: int | str, repo: str, branch: str, path: str) -> str | None:
    """Текущее содержимое файла в данной ветке, или None, если файла
    нет (используется modules/github/editor.py, чтобы дать модели
    исходник для правки)."""
    path_q = urllib.parse.quote(path)
    branch_q = urllib.parse.quote(branch, safe="")
    try:
        data = _request(chat_id, "GET", f"/repos/{repo}/contents/{path_q}?ref={branch_q}")
    except GitHubError:
        return None
    if data.get("encoding") == "base64":
        return base64.b64decode(data["content"]).decode("utf-8")
    return data.get("content", "")


def push_file_to_branch(
    chat_id: int | str,
    repo: str,
    branch: str,
    path: str,
    content: str,
    message: str,
    base_branch: str | None = None,
) -> dict:
    """Создаёт branch от base_branch, если её ещё нет, и создаёт/обновляет
    в ней один файл одним коммитом. repo — вида "owner/name"."""
    base_branch = base_branch or get_base_branch_for(chat_id)
    created_branch = _ensure_branch(chat_id, repo, branch, base_branch)
    existing_sha = _get_existing_file_sha(chat_id, repo, branch, path)

    body = {
        "message": message,
        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        "branch": branch,
    }
    if existing_sha:
        body["sha"] = existing_sha

    path_q = urllib.parse.quote(path)
    result = _request(chat_id, "PUT", f"/repos/{repo}/contents/{path_q}", body)

    return {
        "created_branch": created_branch,
        "file_html_url": result.get("content", {}).get("html_url", ""),
        "branch_url": f"https://github.com/{repo}/tree/{branch}",
    }


# ── Git Data API — несколько файлов одним атомарным коммитом ──
# Подтверждено по документации GitHub (docs.github.com/en/rest/git):
# blob -> tree (base_tree + новые записи) -> commit (tree + parent) ->
# обновление ref. Пока не сделан последний шаг (update ref), в самой
# ветке ничего не меняется — если что-то упадёт по пути, ветка
# остаётся как была, никаких "недокоммиченных" следов.

def _create_blob(chat_id: int | str, repo: str, content: str) -> str:
    data = _request(chat_id, "POST", f"/repos/{repo}/git/blobs", {"content": content, "encoding": "utf-8"})
    return data["sha"]


def _get_commit_tree_sha(chat_id: int | str, repo: str, commit_sha: str) -> str:
    data = _request(chat_id, "GET", f"/repos/{repo}/git/commits/{commit_sha}")
    return data["tree"]["sha"]


def _create_tree(chat_id: int | str, repo: str, base_tree_sha: str, entries: list[dict]) -> str:
    data = _request(chat_id, "POST", f"/repos/{repo}/git/trees", {"base_tree": base_tree_sha, "tree": entries})
    return data["sha"]


def _create_commit(chat_id: int | str, repo: str, message: str, tree_sha: str, parent_sha: str) -> str:
    data = _request(
        chat_id,
        "POST",
        f"/repos/{repo}/git/commits",
        {"message": message, "tree": tree_sha, "parents": [parent_sha]},
    )
    return data["sha"]


def _update_ref(chat_id: int | str, repo: str, branch: str, commit_sha: str) -> None:
    branch_q = urllib.parse.quote(branch, safe="")
    _request(
        chat_id,
        "PATCH",
        f"/repos/{repo}/git/refs/heads/{branch_q}",
        {"sha": commit_sha, "force": False},
    )


def push_files_to_branch(
    chat_id: int | str,
    repo: str,
    branch: str,
    files: dict[str, str | None],
    message: str,
    base_branch: str | None = None,
) -> dict:
    """Создаёт/обновляет НЕСКОЛЬКО файлов ОДНИМ атомарным коммитом —
    для случая, когда правки затрагивают больше одного файла разом.
    Значение None для файла означает "удалить этот путь" (Git Data API
    удаляет запись из дерева, если у неё sha: None)."""
    base_branch = base_branch or get_base_branch_for(chat_id)
    created_branch = _ensure_branch(chat_id, repo, branch, base_branch)

    parent_sha = _get_branch_sha(chat_id, repo, branch)
    base_tree_sha = _get_commit_tree_sha(chat_id, repo, parent_sha)

    entries = []
    for path, content in files.items():
        if content is None:
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
        else:
            blob_sha = _create_blob(chat_id, repo, content)
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})

    new_tree_sha = _create_tree(chat_id, repo, base_tree_sha, entries)
    new_commit_sha = _create_commit(chat_id, repo, message, new_tree_sha, parent_sha)
    _update_ref(chat_id, repo, branch, new_commit_sha)

    return {
        "created_branch": created_branch,
        "commit_url": f"https://github.com/{repo}/commit/{new_commit_sha}",
        "branch_url": f"https://github.com/{repo}/tree/{branch}",
    }


def delete_file(
    chat_id: int | str,
    repo: str,
    branch: str,
    path: str,
    message: str,
) -> dict:
    """Удаляет один файл в ветке одним коммитом (DELETE через Contents
    API — для нескольких файлов разом используйте push_files_to_branch
    с content=None по нужным путям)."""
    existing_sha = _get_existing_file_sha(chat_id, repo, branch, path)
    if not existing_sha:
        raise GitHubError(f"Файл {path} не найден в ветке {branch} — нечего удалять.")
    path_q = urllib.parse.quote(path)
    result = _request(
        chat_id,
        "DELETE",
        f"/repos/{repo}/contents/{path_q}",
        {"message": message, "sha": existing_sha, "branch": branch},
    )
    return {
        "commit_url": f"https://github.com/{repo}/commit/{result.get('commit', {}).get('sha', '')}",
        "branch_url": f"https://github.com/{repo}/tree/{branch}",
    }


# ── Создание репозитория и первый коммит в пустой репозиторий ──

def create_repo(
    chat_id: int | str,
    name: str,
    private: bool = True,
    description: str = "",
    org: str | None = None,
) -> dict:
    """Создаёт новый репозиторий на GitHub (POST /user/repos, или
    /orgs/{org}/repos, если задан org). auto_init=True — GitHub сам
    делает первый коммит (README), поэтому в новом репозитории сразу
    есть дефолтная ветка и в неё можно пушить как обычно."""
    body = {"name": name, "private": private, "description": description, "auto_init": True}
    path = f"/orgs/{org}/repos" if org else "/user/repos"
    data = _request(chat_id, "POST", path, body)
    return {
        "full_name": data.get("full_name", ""),
        "html_url": data.get("html_url", ""),
        "default_branch": data.get("default_branch", "main"),
    }


def init_empty_repo(chat_id: int | str, repo: str, path: str = "README.md", content: str = "") -> dict:
    """Для УЖЕ СУЩЕСТВУЮЩЕГО, но полностью пустого репозитория (0
    коммитов) — создаёт самый первый коммит через Contents API без
    указания branch. Именно это не может сделать _ensure_branch: в
    пустом репозитории нет ref, от которого можно ответвиться, а
    Contents API без branch создаёт коммит прямо в дефолтную ветку."""
    body = {
        "message": "Initial commit (via Telegram bot)",
        "content": base64.b64encode((content or f"# {repo}\n").encode("utf-8")).decode("ascii"),
    }
    path_q = urllib.parse.quote(path)
    result = _request(chat_id, "PUT", f"/repos/{repo}/contents/{path_q}", body)
    return {"file_html_url": result.get("content", {}).get("html_url", "")}


# ── Просмотр репозитория: ветки и дерево файлов ──

def list_branches(chat_id: int | str, repo: str) -> list[str]:
    data = _request(chat_id, "GET", f"/repos/{repo}/branches?per_page=100")
    return [b["name"] for b in data]


def list_tree(chat_id: int | str, repo: str, branch: str) -> list[str]:
    """Плоский список путей всех файлов в ветке (рекурсивно)."""
    commit_sha = _get_branch_sha(chat_id, repo, branch)
    tree_sha = _get_commit_tree_sha(chat_id, repo, commit_sha)
    data = _request(chat_id, "GET", f"/repos/{repo}/git/trees/{tree_sha}?recursive=1")
    return [item["path"] for item in data.get("tree", []) if item.get("type") == "blob"]


# ── Pull Request'ы ──

def create_pull_request(
    chat_id: int | str,
    repo: str,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str = "",
) -> dict:
    data = _request(
        chat_id,
        "POST",
        f"/repos/{repo}/pulls",
        {"title": title, "head": head_branch, "base": base_branch, "body": body},
    )
    return {"number": data["number"], "html_url": data["html_url"]}


def merge_pull_request(chat_id: int | str, repo: str, number: int, method: str = "squash") -> dict:
    data = _request(
        chat_id,
        "PUT",
        f"/repos/{repo}/pulls/{number}/merge",
        {"merge_method": method},
    )
    return {"merged": data.get("merged", False), "message": data.get("message", "")}


def close_pull_request(chat_id: int | str, repo: str, number: int) -> None:
    _request(chat_id, "PATCH", f"/repos/{repo}/pulls/{number}", {"state": "closed"})


def delete_branch(chat_id: int | str, repo: str, branch: str) -> None:
    branch_q = urllib.parse.quote(branch, safe="")
    _request(chat_id, "DELETE", f"/repos/{repo}/git/refs/heads/{branch_q}")


def delete_repo(chat_id: int | str, repo: str) -> None:
    """Требует права Administration: Read and write. Необратимо —
    вызывающий код должен сам решать, когда это уместно (используется
    в /selftest_github_full и /githubdemo_cleanup, где репозиторий был
    создан этим же ботом специально под тест/демо)."""
    _request(chat_id, "DELETE", f"/repos/{repo}")


def get_check_status(chat_id: int | str, repo: str, ref: str) -> dict:
    """Статус проверок GitHub Actions для коммита/ветки/PR-head'а —
    удобно вызвать перед /mergepr, чтобы не мержить сломанный CI."""
    data = _request(chat_id, "GET", f"/repos/{repo}/commits/{ref}/check-runs")
    runs = data.get("check_runs", [])
    summary = {}
    for run in runs:
        summary[run["name"]] = run.get("conclusion") or run.get("status", "unknown")
    return summary


# ── Issues ──

def create_issue(chat_id: int | str, repo: str, title: str, body: str = "") -> dict:
    data = _request(chat_id, "POST", f"/repos/{repo}/issues", {"title": title, "body": body})
    return {"number": data["number"], "html_url": data["html_url"]}


def comment_issue(chat_id: int | str, repo: str, number: int, body: str) -> dict:
    data = _request(chat_id, "POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})
    return {"html_url": data.get("html_url", "")}
