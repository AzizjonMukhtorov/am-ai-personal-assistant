#!/usr/bin/env bash
# Autopilot: one feature from docs/PLAN.md = one fresh Claude session.
#
# The agent works in headless mode. When it needs the owner's decision it
# writes the question to $STATE/QUESTION and ends its turn; this script shows
# the question in the terminal, reads the answer and resumes the same session.
#
# Usage:
#   ./scripts/autopilot.sh            # up to MAX features (default 3)
#   MAX=1 ./scripts/autopilot.sh      # exactly one feature
#   ONLY=F-15 ./scripts/autopilot.sh  # a specific feature (must be unchecked)
set -euo pipefail

cd "$(dirname "$0")/.."

MAX=${MAX:-3}
STATE=.autopilot
LOGS=$STATE/logs
REVIEWS=$STATE/reviews
FIXES=$STATE/fixes
QUESTION=$STATE/QUESTION
mkdir -p "$LOGS" "$REVIEWS" "$FIXES"
# The review hook stays silent: this script runs the tester itself.
export AM_AUTOPILOT=1

if [ -x .venv/bin/pytest ]; then
  PYTEST=.venv/bin/pytest
else
  PYTEST=pytest
fi

ALLOWED_TOOLS=(
  Read Edit Write Glob Grep
  "Bash(pytest:*)" "Bash(.venv/bin/pytest:*)"
  "Bash(ruff:*)" "Bash(.venv/bin/ruff:*)"
  "Bash(mypy:*)" "Bash(.venv/bin/mypy:*)"
  "Bash(alembic:*)" "Bash(.venv/bin/alembic:*)"
  "Bash(git status:*)" "Bash(git diff:*)" "Bash(git log:*)" "Bash(git show:*)"
  "Bash(git add:*)" "Bash(git commit:*)" "Bash(git push:*)"
  "Bash(ls:*)" "Bash(cat:*)" "Bash(grep:*)" "Bash(mkdir:*)"
)

# The tester only reads, runs the checks and writes probes to a temporary folder.
REVIEW_TOOLS=(
  Read Glob Grep "Write(//tmp/**)"
  "Bash(env -u TEST_DATABASE_URL .venv/bin/python -m pytest:*)"
  "Bash(.venv/bin/python -m ruff check:*)" "Bash(.venv/bin/python -m ruff format --check:*)"
  "Bash(.venv/bin/python -m mypy:*)"
  "Bash(git status:*)" "Bash(git diff:*)" "Bash(git log:*)" "Bash(git show:*)"
  "Bash(ls:*)" "Bash(cat:*)" "Bash(grep:*)"
)

c_bold=$'\e[1m'; c_yellow=$'\e[33m'; c_red=$'\e[31m'; c_green=$'\e[32m'; c_dim=$'\e[2m'; c_off=$'\e[0m'

say() { printf '%s\n' "$*"; }

# Reads one answer from the owner. Multi-line: finish with an empty line.
ask_owner() {
  local prompt=$1 line answer=""
  printf '%s%s%s\n' "$c_yellow" "$prompt" "$c_off" >/dev/tty
  printf '%s(ответ; пустая строка — конец ввода)%s\n' "$c_dim" "$c_off" >/dev/tty
  while IFS= read -r line </dev/tty; do
    [ -z "$line" ] && [ -n "$answer" ] && break
    [ -z "$line" ] && continue
    answer+="$line"$'\n'
  done
  printf '%s' "$answer"
}

# Runs one Claude turn, streams a short progress view, prints the session id.
# $1 = prompt, $2 = log file, $3 = session id to resume (optional).
run_claude() {
  local prompt=$1 log=$2 resume=${3:-}
  local args=(-p "$prompt" --output-format stream-json --verbose
              --allowedTools "${ALLOWED_TOOLS[@]}")
  [ -n "$resume" ] && args+=(--resume "$resume")

  claude "${args[@]}" </dev/null 2>&1 | tee -a "$log" | jq -rj --unbuffered '
    if .type == "assistant" then
      (.message.content[]? |
        if .type == "text" then .text + "\n"
        elif .type == "tool_use" then "  → " + .name + " " +
          ((.input.command // .input.file_path // .input.pattern // "") | tostring | .[0:100]) + "\n"
        else empty end)
    elif .type == "result" then "\n[" + (.subtype // "done") + "]\n"
    else empty end' >/dev/tty 2>/dev/null || true

  jq -r 'select(.type == "result") | .session_id' "$log" 2>/dev/null | tail -n1
}

# Prints the error of the last Claude turn in the log, if that turn failed.
last_error() {
  jq -rs 'map(select(.type == "result")) | last // {} |
    if .is_error then (.result // .subtype // "unknown error") else empty end' "$1" 2>/dev/null
}

feature_prompt() {
  local f=$1
  cat <<EOF
Ты работаешь в режиме автопилота: без чата с владельцем, в отдельной сессии на одну фичу.

Задача: выполни $f из docs/PLAN.md строго по AGENTS.md — прочитай PROJECT_STATE.md,
раздел $f в PLAN.md и нужные документы, затем полный цикл TDD:
test-коммит и push → код → pytest, ruff check, ruff format --check, mypy app →
feat-коммит и push → отметить [x] в PLAN.md, обновить PROJECT_STATE.md, CHANGELOG.md
(и DATABASE.md / API.md / DECISIONS.md, если нужно) → docs-коммит и push.
Делай только $f, к следующей фиче не переходи.

Когда нужно решение владельца — НЕ угадывай. Это, например:
- закоммиченный тест кажется неверным или его нужно поменять;
- спецификация неоднозначна или противоречит другим документам;
- выбор, который меняет поведение продукта, UX, схему БД или добавляет зависимость;
- нужны секреты, внешние аккаунты или что-то вне репозитория;
- тесты не проходят и ты не понимаешь почему.
Тогда запиши вопрос в файл $QUESTION (коротко: контекст, вопрос, варианты с
твоей рекомендацией первым) и сразу закончи ход, ничего не коммитя по спорной
части. Владелец ответит, и эта же сессия продолжится с его ответом.
EOF
}

feature_done() { grep -qE "^### \[x\] $1\." docs/PLAN.md; }

next_feature() {
  if [ -n "${ONLY:-}" ]; then
    grep -qE "^### \[ \] $ONLY\." docs/PLAN.md && echo "$ONLY"
    return
  fi
  grep -m1 -oE '^### \[ \] F-[0-9]+' docs/PLAN.md | grep -oE 'F-[0-9]+'
}

do_feature() {
  local f=$1 log=$LOGS/$f-$(date +%Y%m%d-%H%M%S).jsonl sid answer choice err
  rm -f "$QUESTION"
  say "${c_bold}=== $f: новая сессия ===${c_off}"
  sid=$(run_claude "$(feature_prompt "$f")" "$log")

  while :; do
    err=$(last_error "$log")
    if [ -n "$err" ]; then
      say "${c_red}Claude завершился с ошибкой: $err${c_off}"
      say "Лог: $log${sid:+ | продолжить вручную: claude --resume $sid}"
      exit 1
    fi
    if [ -z "$sid" ]; then
      say "${c_red}Не удалось получить id сессии. Лог: $log${c_off}"
      return 1
    fi

    if [ -f "$QUESTION" ]; then
      say ""
      say "${c_bold}${c_yellow}❓ $f: нужно ваше решение${c_off}"
      cat "$QUESTION"
      say ""
      answer=$(ask_owner "Ваш ответ (или 'стоп' — прервать автопилот):")
      rm -f "$QUESTION"
      case "${answer,,}" in
        стоп|stop|q) say "Остановлено. Продолжить сессию вручную: claude --resume $sid"; exit 1 ;;
      esac
      sid=$(run_claude "Ответ владельца:
$answer
Продолжай $f с учётом ответа. Тот же протокол: новый вопрос — снова в $QUESTION." "$log" "$sid")
      continue
    fi

    if feature_done "$f" && "$PYTEST" -q >/dev/null 2>&1; then
      say "${c_green}✓ $f готова${c_off}"
      return 0
    fi

    say ""
    if feature_done "$f"; then
      say "${c_red}$f отмечена, но pytest красный.${c_off}"
    else
      say "${c_red}Сессия закончилась, а $f не отмечена в PLAN.md.${c_off}"
    fi
    say "Лог: $log | сессия: $sid"
    choice=$(ask_owner "Что делать? 'дальше' — пусть агент доделает, 'стоп' — прервать, или напишите указание агенту:")
    case "${choice,,}" in
      стоп|stop|q) say "Остановлено. Продолжить вручную: claude --resume $sid"; exit 1 ;;
      дальше|continue|c) choice="Фича $f не закрыта или тесты красные. Разберись и доведи до конца." ;;
    esac
    sid=$(run_claude "Указание владельца:
$choice
Тот же протокол: вопрос — в $QUESTION." "$log" "$sid")
  done
}

# Reviews a finished feature in a fresh session and prints the report.
# Leaves the report path in REPORT, empty if the review failed.
review_feature() {
  local f=$1 report
  REPORT=""
  report=$REVIEWS/$f-$(date +%Y%m%d-%H%M%S).md
  say "${c_bold}=== $f: ревью в новой сессии ===${c_off}"
  if claude -p "Проверь функцию $f, коммит $(git rev-parse HEAD). Ты в основной папке проекта, интерпретатор — .venv/bin/python." \
      --agent tester --allowedTools "${REVIEW_TOOLS[@]}" </dev/null >"$report"; then
    cat "$report"
    say "${c_dim}Отчёт: $report${c_off}"
    REPORT=$report
  else
    say "${c_red}Ревью $f не удалось. Вывод: $report${c_off}"
  fi
}

# Gives the tester's report to the fixer. Stops the autopilot if the fixer
# leaves uncommitted changes or red tests: the next feature needs a clean base.
fix_feature() {
  local f=$1 review=$2 report
  if ! grep -qiE '\[(критично|важно|мелочь)\]|требования без теста|не принято' "$review"; then
    say "${c_green}Находок нет, исправлять нечего.${c_off}"
    return 0
  fi
  report=$FIXES/$f-$(date +%Y%m%d-%H%M%S).md
  say "${c_bold}=== $f: исправление находок в новой сессии ===${c_off}"
  if claude -p "Исправь находки тестировщика по $f. Его отчёт: $review. Ты в основной папке проекта." \
      --agent fixer --allowedTools "${ALLOWED_TOOLS[@]}" </dev/null >"$report"; then
    cat "$report"
    say "${c_dim}Отчёт: $report${c_off}"
  else
    say "${c_red}Исправление $f не удалось. Вывод: $report${c_off}"
  fi
  if [ -n "$(git status --porcelain --untracked-files=no)" ] || ! "$PYTEST" -q >/dev/null 2>&1; then
    say "${c_red}После исправлений остались незакоммиченные изменения или pytest красный. Автопилот остановлен.${c_off}"
    exit 1
  fi
}

command -v claude >/dev/null || { say "Не найден claude CLI"; exit 1; }
command -v jq >/dev/null || { say "Не найден jq"; exit 1; }

if ! claude auth status 2>/dev/null | jq -e '.loggedIn' >/dev/null; then
  say "${c_red}CLI claude не авторизован. Выполните: claude auth login (или claude, затем /login)${c_off}"
  exit 1
fi

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  say "${c_red}Рабочее дерево не чистое — закоммитьте или уберите изменения перед автопилотом.${c_off}"
  git status --short
  exit 1
fi

for _ in $(seq 1 "$MAX"); do
  f=$(next_feature) || true
  if [ -z "$f" ]; then
    say "Нечего делать: ${ONLY:-все функции плана} уже отмечены."
    exit 0
  fi
  do_feature "$f"
  review_feature "$f"
  if [ -n "$REPORT" ]; then fix_feature "$f" "$REPORT"; fi
  if [ -n "${ONLY:-}" ]; then break; fi
done

say "${c_bold}Готово. Проверьте: git log --oneline -10${c_off}"
