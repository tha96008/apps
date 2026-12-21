#!/bin/sh
# 문자봇 실행기 - 맥 기본 python3 로 로컬 서버를 켠다.
# python3 가 CLT(개발자 도구) 스텁인 맥에서는 설치 창을 안내한다. 터미널은 필요 없다.
RES="$(cd "$(dirname "$0")/../Resources" && pwd)"

if ! /usr/bin/xcode-select -p >/dev/null 2>&1; then
  # 개발자 도구가 없으면 /usr/bin/python3 는 설치 안내만 뜨는 스텁이다.
  CHOICE=$(/usr/bin/osascript -e 'button returned of (display dialog "문자봇을 처음 켜려면 맥 개발자 도구(무료, 애플 공식)를 한 번만 설치해야 해요. 설치 창을 열까요?" buttons {"닫기", "설치 창 열기"} default button 2 with title "문자봇")' 2>/dev/null)
  if [ "$CHOICE" = "설치 창 열기" ]; then
    /usr/bin/xcode-select --install >/dev/null 2>&1
  fi
  exit 0
fi

exec /usr/bin/python3 "$RES/server.py"
