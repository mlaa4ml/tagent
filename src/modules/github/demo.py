"""
Наглядная демонстрация GitHub-навыка — В ОТЛИЧИЕ от
/selftest_github_full (diagnostics/service.py), эта команда НИЧЕГО
не удаляет сама: результат должен остаться видимым в браузере
(репозиторий, ветка, открытый Pull Request), чтобы можно было
посмотреть, что бот реально сделал. Задача нарочно лёгкая: небольшой
Python-файл со "случайным советом дня", закоммиченный в новую ветку
отдельного демо-репозитория, и открытый (НЕ смерженный) PR.

Не привязано к владельцу бота — работает с личным токеном ЛЮБОГО
пользователя (chat_id), как и остальной модуль github/. Данные о
последнем созданном демо-репозитории сохраняются под chat_id, чтобы
cleanup_demo() потом знал, что убрать, без явного аргумента.

Между мутирующими вызовами (создание репо, пуш, PR) — пауза
_DEMO_PAUSE_SECONDS, по тем же соображениям, что и в
_check_github_full_lifecycle: не упереться в secondary rate limit
GitHub при быстрой серии мутаций подряд.
"""
import random
import time

from modules.github import service as github_service
from modules.github.service import GitHubError
from storage.db import get_setting, set_setting

_DEMO_PAUSE_SECONDS = 2.5

_TIPS = [
    "коммить чаще, чем кажется нужным — маленькие коммиты проще откатить",
    "ветка живёт ровно столько, сколько нужно её PR — не дольше",
    "имя ветки — это документация для будущего себя",
    "если PR стыдно показать ревьюеру, его стоит разбить на два",
    "автотесты пишутся не для машины, а для человека, который придёт после",
]


def _state_key(chat_id: int | str) -> str:
    return f"github_demo_last:{chat_id}"


def run_demo(chat_id: int | str) -> dict:
    """Создаёт демо-репозиторий, коммитит в новую ветку файл с советом
    дня и открывает (не мержит) PR. Возвращает данные для сообщения
    пользователю. Бросает GitHubError, если токен не настроен или
    что-то из шагов не удалось."""
    if not github_service.get_token_for(chat_id):
        raise GitHubError(
            "GitHub-токен не настроен для вас — /setgithub <токен> [базовая_ветка]"
        )

    ts = int(time.time())
    repo_name = f"bot-demo-{ts}"
    repo_info = github_service.create_repo(
        chat_id, repo_name, private=True,
        description="Демо-репозиторий от Telegram-бота — можно посмотреть и удалить командой /githubdemo_cleanup",
    )
    repo = repo_info["full_name"]
    base = repo_info["default_branch"]
    time.sleep(_DEMO_PAUSE_SECONDS)

    branch = "demo-tip-of-the-day"
    tip = random.choice(_TIPS)
    content = f'print("Совет дня от бота: {tip}")\n'
    github_service.push_file_to_branch(
        chat_id, repo, branch, "tip.py", content,
        "Add tip of the day", base_branch=base,
    )
    time.sleep(_DEMO_PAUSE_SECONDS)

    pr = github_service.create_pull_request(
        chat_id, repo, branch, base, "Demo: tip of the day",
        body=(
            "Открыт автоматически командой /githubdemo — просто "
            "показать, как бот создаёт репозиторий, ветку, коммит и PR. "
            "Можно смержить или закрыть вручную на GitHub, либо стереть "
            "весь демо-репозиторий разом командой /githubdemo_cleanup."
        ),
    )

    set_setting(_state_key(chat_id), repo)

    return {
        "repo": repo,
        "repo_url": repo_info["html_url"],
        "branch": branch,
        "tip": tip,
        "pr_number": pr["number"],
        "pr_url": pr["html_url"],
    }


def cleanup_demo(chat_id: int | str, repo: str | None = None) -> str:
    """Удаляет ЦЕЛИКОМ демо-репозиторий (последний, созданный run_demo
    для этого chat_id, либо явно указанный). Раз репозиторий создан
    специально под демонстрацию, удаление всего репозитория — самый
    надёжный способ убрать за собой (ветка и PR уходят вместе с ним,
    отдельно их закрывать не нужно)."""
    if repo:
        repo = github_service.parse_repo(repo)
    else:
        stored = get_setting(_state_key(chat_id))
        if not stored:
            raise GitHubError(
                "Нечего убирать — не нашёл сохранённый демо-репозиторий для вас. "
                "Если он был создан раньше, укажите явно: /githubdemo_cleanup owner/repo"
            )
        repo = stored

    github_service.delete_repo(chat_id, repo)
    if get_setting(_state_key(chat_id)) == repo:
        set_setting(_state_key(chat_id), "")
    return repo
