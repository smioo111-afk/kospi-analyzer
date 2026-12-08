#!/usr/bin/env bash
# 텔레그램 봇 + 스케줄러 재시작 (PID 파일 기반).
#
#   scripts/restart_bot.sh            # 종료 → 기동 → 생존·잡 등록 확인
#   scripts/restart_bot.sh --force    # 15:30~16:15 금지 시간대 무시
#
# - PID 파일: data/bot.pid (gitignore). 이 스크립트가 기동할 때 쓴다.
# - 종료 대상은 PID 파일의 PID뿐. 그 PID의 /proc/<pid>/cmdline·cwd가 이 봇
#   (main.py --bot, 작업 디렉토리 = 저장소)인지 확인한 뒤에만 신호를 보낸다.
#   프로세스 이름 패턴으로 찾지 않는다 (패턴이 호출한 셸까지 잡는 사고 방지).
# - PID 파일이 없을 때만 중복 기동 방지용으로 /proc를 훑어 같은 cmdline+cwd의
#   봇이 있는지 본다. 있으면 기동하지 않고 실패한다 (PID 파일을 직접 만들어야 함).
# - 확인: 프로세스 생존 + 이번 기동 이후 로그에 기대 잡 6개가 "등록된 잡"으로 찍힘.
# 종료 코드: 0 성공, 1 실패 (메시지 참고).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd -P)"
PIDFILE="$REPO/data/bot.pid"
LOG="$REPO/logs/kospi_analyzer.log"
STDOUT_LOG="$REPO/logs/bot.stdout.log"
PY="../venv/bin/python"
STOP_TIMEOUT=30
START_TIMEOUT=60
EXPECTED_JOBS=(
  market_snapshot_1545 market_snapshot_1650 daily_auto_backup
  us_snapshot_0630 us_snapshot_0830 market_data_token_check
)

log() { printf '[restart_bot] %s\n' "$*"; }
die() { log "실패: $*"; exit 1; }

FORCE=0
[[ "${1:-}" == "--force" ]] && FORCE=1

# 한국장 수집(15:45) ~ 마감 후 처리 구간은 피한다
hm=$(TZ=Asia/Seoul date +%H%M)
if (( FORCE == 0 )) && (( 10#$hm >= 1530 && 10#$hm < 1615 )); then
  die "15:30~16:15 KST에는 재시작하지 않는다 (--force로 무시)"
fi

# PID가 이 저장소의 봇 프로세스인가 (cmdline + cwd)
is_our_bot() {
  local pid="$1" cmd cwd
  [[ -r "/proc/$pid/cmdline" ]] || return 1
  cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline")
  cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
  [[ "$cmd" == *"python"*" main.py --bot"* && "$cwd" == "$REPO" ]]
}

# ---------------------------------------------------------------- 종료
if [[ -f "$PIDFILE" ]]; then
  old=$(tr -dc '0-9' < "$PIDFILE")
  if [[ -n "$old" ]] && is_our_bot "$old"; then
    log "종료: PID $old (SIGTERM)"
    kill -TERM "$old"
    for ((i = 0; i < STOP_TIMEOUT * 2; i++)); do
      kill -0 "$old" 2>/dev/null || break
      sleep 0.5
    done
    if kill -0 "$old" 2>/dev/null; then
      log "${STOP_TIMEOUT}초 내 미종료 → SIGKILL"
      kill -KILL "$old"
      sleep 1
    fi
    kill -0 "$old" 2>/dev/null && die "PID $old 종료 실패"
  else
    log "PID 파일의 PID(${old:-없음})는 실행 중인 봇이 아님 → 오래된 PID 파일로 보고 무시"
  fi
  rm -f "$PIDFILE"
else
  # 중복 기동 방지: 같은 cmdline+cwd 봇이 이미 있으면 중단
  for d in /proc/[0-9]*; do
    p=${d#/proc/}
    [[ "$p" == "$$" ]] && continue
    if is_our_bot "$p"; then
      die "PID 파일 없이 실행 중인 봇 발견 (PID $p). 확인 후 'echo $p > $PIDFILE' 하고 다시 실행"
    fi
  done
  log "PID 파일 없음, 실행 중인 봇 없음 → 바로 기동"
fi

# ---------------------------------------------------------------- 기동
cd "$REPO"
offset=$(( $(stat -c %s "$LOG" 2>/dev/null || echo 0) + 1 ))
nohup "$PY" main.py --bot </dev/null >> "$STDOUT_LOG" 2>&1 &
new=$!
disown "$new" 2>/dev/null || true
echo "$new" > "$PIDFILE"
log "기동: PID $new (PID 파일 $PIDFILE)"

# ---------------------------------------------------------------- 확인
missing=("${EXPECTED_JOBS[@]}")
for ((i = 0; i < START_TIMEOUT; i++)); do
  kill -0 "$new" 2>/dev/null || die "PID $new 기동 직후 종료됨 (logs/bot.stdout.log 확인)"
  recent=$(tail -c "+$offset" "$LOG" 2>/dev/null || true)
  missing=()
  for j in "${EXPECTED_JOBS[@]}"; do
    grep -q "등록된 잡: id=$j " <<<"$recent" || missing+=("$j")
  done
  (( ${#missing[@]} == 0 )) && break
  sleep 1
done
(( ${#missing[@]} == 0 )) || die "${START_TIMEOUT}초 내 미등록 잡: ${missing[*]}"

sleep 3   # 텔레그램 polling 초기화 실패로 바로 죽는 경우 확인
kill -0 "$new" 2>/dev/null || die "PID $new 잡 등록 후 종료됨"
log "정상: PID $new 생존, 잡 ${#EXPECTED_JOBS[@]}개 등록"
tail -c "+$offset" "$LOG" | grep "등록된 잡" | sed 's/^/  /'
