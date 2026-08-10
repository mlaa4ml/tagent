"""
Живая самопроверка — не путать с tests/test_all.py. Там всё нарочно
подменено моками (чтобы тесты работали без ключей и не трогали
реальные сервисы). Здесь — наоборот: минимальные, но НАСТОЯЩИЕ вызовы
к каждому настроенному сервису прямо на текущем сервере — LLM,
поиск, GitHub, база, мониторинг — чтобы проверить, что всё реально
подключено и работает именно сейчас, с текущими ключами и
провайдерами. Отдельный репозиторий не нужен — это просто ещё один
модуль в том же проекте, вызывается командой /selftest.

/selftest и /selftest_all доступны ТОЛЬКО создателю (см.
telegram/router.py:_OWNER_ONLY_COMMANDS) — трогают инфраструктуру
сервера и тратят реальные деньги на вызовы, поэтому все проверки
здесь всегда идут от имени config.OWNER_CHAT_ID (это его собственные
ключи/провайдеры, не общие и не чужие).

Каждая проверка стоит немного реальных денег/лимитов (один вызов LLM,
один поисковый запрос) — специально не автоматизировано по расписанию,
запускается только вручную командой.
"""
import time

from config import config
from core.logger import get_logger

log = get_logger(__name__)

_OWNER = config.OWNER_CHAT_ID


class _Skip(Exception):
    """Проверка сознательно пропущена (например, GITHUB_TOKEN не задан) —
    это не сбой, поэтому в отчёте помечается отдельным значком, не ❌."""


def _run_check(name: str, fn) -> str:
    start = time.monotonic()
    try:
        detail = fn()
        elapsed = time.monotonic() - start
        suffix = f" — {detail}" if detail else ""
        return f"✅ {name}: OK ({elapsed:.1f}с){suffix}"
    except _Skip as e:
        return f"⏭️ {name}: пропущено ({e})"
    except Exception as e:
        elapsed = time.monotonic() - start
        return f"❌ {name}: {e} ({elapsed:.1f}с)"


def _check_db() -> str | None:
    from storage.db import set_setting, get_setting

    set_setting("_selftest_ping", "ok")
    if get_setting("_selftest_ping") != "ok":
        raise RuntimeError("запись прошла, но чтение вернуло не то, что записали")
    return None


def _check_llm() -> str:
    from llm.client import chat_completion, get_active_model

    reply = chat_completion(
        _OWNER, [{"role": "user", "content": "Ответь одним словом: тест"}], max_tokens=10
    )
    return f"модель {get_active_model(_OWNER)}, ответ: {reply.strip()[:40]!r}"


def _check_search() -> str:
    from modules.search import service as search_service

    provider = search_service.get_active_provider_name(_OWNER)
    results = search_service.search(_OWNER, "test", max_results=1)
    return f"провайдер {provider}, результатов: {len(results)}"


def _check_github() -> str:
    from modules.github import service as gh

    if not gh.get_token_for(_OWNER):
        raise _Skip("GitHub-токен не задан (ни свой, ни GITHUB_TOKEN в .env)")

    data = gh._request(_OWNER, "GET", "/rate_limit")
    remaining = data.get("rate", {}).get("remaining", "?")
    return f"токен рабочий, осталось запросов к GitHub API: {remaining}"


def _check_monitoring() -> None:
    from modules.monitoring import reporter

    reporter.build_report()  # само не бросит — если бросит, тест это и покажет
    return None


def _check_cron_health() -> str:
    """Ключевая диагностика для "напоминание не сработало": показывает,
    когда Railway Cron Job последний раз реально достучался до
    /internal/cron (по отметке last_monitoring_report_at, которую
    выставляет только scheduler.run_tick), и сколько просроченных,
    но недоставленных напоминаний висит прямо сейчас (по ВСЕМ
    пользователям — это инфраструктурная проверка, не персональная).
    Если тик был давно (или ни разу) и/или просроченных > 0 — Cron Job
    либо не настроен, либо не достучивается (неверный URL/секрет/
    расписание)."""
    from datetime import datetime, timezone
    from storage.db import get_setting
    from modules.reminders import service as reminders_service

    now = datetime.now(timezone.utc)
    last_report = get_setting("last_monitoring_report_at")
    overdue = reminders_service.get_due(now)

    if last_report is None:
        tick_info = "ни разу не отмечался (Cron Job ещё не срабатывал с последнего передеплоя базы)"
    else:
        last_dt = datetime.fromisoformat(last_report)
        age_hours = (now - last_dt).total_seconds() / 3600
        tick_info = f"последний тик {age_hours:.1f}ч назад"

    if overdue:
        raise RuntimeError(
            f"{len(overdue)} просроченных напоминаний НЕ доставлены "
            f"({tick_info}) — похоже, Railway Cron Job не срабатывает. "
            f"Проверьте в Railway: расписание, URL сервиса, "
            f"X-Cron-Secret совпадает с CRON_SECRET бота."
        )
    return f"просроченных недоставленных: 0, {tick_info}"


def _check_notes_roundtrip() -> str:
    """Создаёт/читает/удаляет заметку под служебным chat_id — не
    трогает ваши настоящие заметки (они у другого chat_id)."""
    from modules.notes import service as notes_service

    test_chat_id = "_selftest"
    note_id = notes_service.add_note(test_chat_id, "тестовая заметка от /selftest_all")
    items = notes_service.list_notes(test_chat_id)
    found = any(n["id"] == note_id for n in items)
    notes_service.delete_note(test_chat_id, note_id)
    if not found:
        raise RuntimeError("заметка не нашлась сразу после создания")
    return "создание/чтение/удаление работают"


def _check_dialogs_roundtrip() -> str:
    """То же самое для веток диалогов — под служебным chat_id."""
    from modules.conversations import service as conversations

    test_chat_id = "_selftest"
    conv_id = conversations.create_conversation(test_chat_id, title="selftest")
    switched = conversations.switch_conversation(test_chat_id, conv_id)
    closed = conversations.close_conversation(test_chat_id, conv_id)
    if not switched or not closed:
        raise RuntimeError("создание/переключение/закрытие диалога не сработали как ожидалось")
    return f"создание/переключение/закрытие работают (id={conv_id})"


def _check_models_list() -> str:
    from llm import models as llm_models

    items = llm_models.list_models(_OWNER)
    return f"получено моделей от провайдера: {len(items)}"


def _check_github_roundtrip() -> str:
    """В отличие от _check_github (только чтение /rate_limit), тут
    реальный цикл записи: создать ветку, закоммитить файл, убедиться,
    что всё прошло, и удалить ветку за собой. Требует ОТДЕЛЬНОГО
    тестового репозитория (GITHUB_TEST_REPO) — намеренно не трогает
    репозитории, которые вы не выделили специально под это."""
    import time as _time
    from modules.github import service as gh

    if not gh.get_token_for(_OWNER):
        raise _Skip("GitHub-токен не задан (ни свой, ни GITHUB_TOKEN в .env)")
    test_repo = gh.get_test_repo_for(_OWNER)
    if not test_repo:
        raise _Skip(
            "Тестовый репозиторий не задан — настройте командой боту: "
            "/setgithubtest ваш-логин/selftest-repo"
        )

    branch = f"selftest-{int(_time.time())}"
    result = gh.push_file_to_branch(
        _OWNER, test_repo, branch, "selftest.txt",
        "ping from /selftest_all", "Selftest ping (auto-cleanup)",
    )
    # Убираем за собой — тестовый репозиторий не должен зарастать ветками.
    gh.delete_branch(_OWNER, test_repo, branch)
    return f"branch+commit+delete прошли ({result.get('file_html_url', '')})"


# ── Полный жизненный цикл: отдельная тяжёлая проверка ──
# Не входит ни в /selftest, ни в /selftest_all — своя команда
# /selftest_github_full, потому что реально СОЗДАЁТ и УДАЛЯЕТ
# репозиторий целиком (нужны права Administration: Read and write),
# а не только ветку в уже выделенном тестовом репо, как
# _check_github_roundtrip выше. Между мутирующими вызовами — пауза,
# чтобы не упереться в secondary rate limit GitHub на создание/
# изменение репозиториев (у GitHub нет официального фиксированного
# лимита именно на создание репо, но практика показывает, что
# частые мутации подряд иногда ловят такие ограничения).
_LIFECYCLE_PAUSE_SECONDS = 2.5


def _check_github_full_lifecycle() -> str:
    import time as _time
    from modules.github import service as gh

    if not gh.get_token_for(_OWNER):
        raise _Skip("GitHub-токен не задан (ни свой, ни GITHUB_TOKEN в .env)")

    repo_name = f"selftest-lifecycle-{int(_time.time())}"
    steps = []

    repo_info = gh.create_repo(
        _OWNER, repo_name, private=True,
        description="Auto-created by /selftest_github_full — auto-deleted at the end of the same run",
    )
    repo = repo_info["full_name"]
    base = repo_info["default_branch"]
    steps.append(f"репозиторий создан ({repo})")
    _time.sleep(_LIFECYCLE_PAUSE_SECONDS)

    branch = "selftest-branch"
    gh.push_file_to_branch(
        _OWNER, repo, branch, "hello.py",
        "print('hello from /selftest_github_full')\n",
        "Add hello.py", base_branch=base,
    )
    steps.append("ветка создана, файл запушен")
    _time.sleep(_LIFECYCLE_PAUSE_SECONDS)

    gh.push_file_to_branch(
        _OWNER, repo, branch, "hello.py",
        "print('hello from /selftest_github_full — edited')\n",
        "Edit hello.py",
    )
    steps.append("файл поправлен вторым коммитом")
    _time.sleep(_LIFECYCLE_PAUSE_SECONDS)

    pr = gh.create_pull_request(_OWNER, repo, branch, base, "Selftest lifecycle PR")
    steps.append(f"PR #{pr['number']} открыт")
    _time.sleep(_LIFECYCLE_PAUSE_SECONDS)

    merge = gh.merge_pull_request(_OWNER, repo, pr["number"])
    if not merge["merged"]:
        raise RuntimeError(f"дошли до мержа, но PR не смержился: {merge['message']} (репозиторий {repo} НЕ удалён — приберите вручную)")
    steps.append("PR смержен")
    _time.sleep(_LIFECYCLE_PAUSE_SECONDS)

    gh.delete_repo(_OWNER, repo)
    steps.append("репозиторий удалён")

    return " → ".join(steps)


def run_selftest() -> str:
    checks = [
        ("База данных", _check_db),
        ("LLM", _check_llm),
        ("Поиск", _check_search),
        ("GitHub (токен)", _check_github),
        ("Мониторинг сервера", _check_monitoring),
    ]
    lines = [_run_check(name, fn) for name, fn in checks]
    return "🩺 Самопроверка (реальные вызовы, не моки):\n\n" + "\n".join(lines)


def run_selftest_all() -> str:
    """Расширенная версия — проходит по большинству функций бота, не
    только по базовому подключению. Отдельно, а не по умолчанию,
    потому что дороже (больше реальных вызовов) и дольше выполняется."""
    checks = [
        ("База данных", _check_db),
        ("LLM", _check_llm),
        ("Поиск", _check_search),
        ("GitHub (токен)", _check_github),
        ("Мониторинг сервера", _check_monitoring),
        ("Cron / напоминания", _check_cron_health),
        ("Заметки (round-trip)", _check_notes_roundtrip),
        ("Диалоги (round-trip)", _check_dialogs_roundtrip),
        ("Список моделей", _check_models_list),
        ("GitHub (round-trip на тестовом репо)", _check_github_roundtrip),
    ]
    lines = [_run_check(name, fn) for name, fn in checks]
    return "🩺 Полная самопроверка (реальные вызовы, не моки):\n\n" + "\n".join(lines)


def run_selftest_github_full() -> str:
    """Отдельная, самая тяжёлая GitHub-проверка — не входит ни в
    /selftest, ни в /selftest_all, запускается только явно командой
    /selftest_github_full. В отличие от _check_github_roundtrip (ветка
    в уже существующем тестовом репо), эта САМА создаёт репозиторий,
    правит в нём файл, открывает и мержит PR — и в конце удаляет
    репозиторий целиком. Нужны права токена Administration:
    Read and write в дополнение к Contents и Pull requests."""
    line = _run_check(
        "GitHub — полный цикл (репозиторий → ветка → правки → PR → merge → удаление)",
        _check_github_full_lifecycle,
    )
    return "🩺 Полный цикл GitHub (создаёт и затем удаляет реальный репозиторий):\n\n" + line
