#!/bin/bash
set -u

echo "🔍 크롬의 탭 그룹 버튼·메뉴 이름을 확인합니다..."

osascript <<'APPLESCRIPT'
tell application "Google Chrome" to activate
delay 0.4

tell application "System Events"
	tell process "Google Chrome"
		log "=== WINDOWS ==="
		repeat with w in windows
			try
				log ("WIN: " & (name of w) & " / role=" & (role of w))
			end try
		end repeat

		log "=== FRONT WINDOW MATCHING ELEMENTS ==="
		try
			set allElems to entire contents of front window
			repeat with el in allElems
				set nm to ""
				set ds to ""
				set rl to ""
				try
					set rl to role of el
				end try
				try
					set nm to name of el
				end try
				try
					set ds to description of el
				end try
				if nm contains "✅" or nm contains "그룹" or nm contains "Group" or nm contains "group" or ds contains "✅" or ds contains "그룹" or ds contains "Group" or ds contains "group" then
					log (rl & " | name=" & nm & " | desc=" & ds)
				end if
			end repeat
		on error errMsg
			log ("ERR front window: " & errMsg)
		end try
	end tell
end tell
APPLESCRIPT
