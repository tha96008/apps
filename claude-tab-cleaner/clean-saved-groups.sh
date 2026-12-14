#!/bin/bash
set -u

echo "🧹 크롬 '저장된 탭 그룹' 중 ✅ / Claude 그룹 일괄 삭제를 시작합니다..."
echo "   (처음 실행 시 macOS '손쉬운 사용' 권한 허용이 필요할 수 있습니다.)"
echo ""

osascript <<'APPLESCRIPT'
tell application "Google Chrome" to activate
delay 0.4

tell application "System Events"
	tell process "Google Chrome"
		set deletedCount to 0
		set maxRounds to 60
		
		repeat maxRounds times
			set foundTarget to false
			
			-- 1) 북마크바의 '탭 그룹' / 'Tab groups' 버튼 또는 직접 노출된 그룹 찾기
			try
				set win1 to front window
				set allButtons to every UI element of win1
			on error
				exit repeat
			end try
			
			-- 북마크바에 직접 나온 ✅ 그룹 버튼 먼저 확인
			set directBtn to missing value
			try
				set directBtn to first button of (every toolbar of front window) whose name starts with "✅"
			end try
			
			-- '탭 그룹' / 'Tab groups' 팝업 버튼 열기 시도
			set tgButton to missing value
			try
				set allElems to entire contents of front window
				repeat with el in allElems
					try
						set nm to name of el
						if nm is "✅" or nm starts with "✅" then
							if (role of el) is "AXButton" or (role of el) is "AXMenuButton" then
								set tgButton to el
								exit repeat
							end if
						end if
					end try
				end repeat
			end try
			
			if tgButton is missing value then
				-- '탭 그룹' / 'Tab groups' 버튼 찾아서 열기
				set menuBtn to missing value
				try
					set allElems to entire contents of front window
					repeat with el in allElems
						try
							set nm to name of el
							set desc to description of el
							if nm contains "탭 그룹" or nm contains "Tab groups" or desc contains "탭 그룹" or desc contains "Tab groups" then
								set menuBtn to el
								exit repeat
							end if
						end try
					end repeat
				end try
				
				if menuBtn is not missing value then
					click menuBtn
					delay 0.35
					-- 열린 메뉴/팝오버 안에서 ✅ 또는 Claude 항목 찾기
					set targetItem to missing value
					try
						set popElems to entire contents of front window
						repeat with pel in popElems
							try
								set pnm to name of pel
								if pnm starts with "✅" or pnm contains "Claude" then
									if (role of pel) is "AXMenuItem" or (role of pel) is "AXButton" then
										set targetItem to pel
										exit repeat
									end if
								end if
							end try
						end repeat
					end try
					
					if targetItem is not missing value then
						perform action "AXShowMenu" of targetItem
						delay 0.25
						-- 컨텍스트 메뉴에서 '그룹 삭제' / 'Delete group' 클릭
						try
							set ctxElems to entire contents of front window
							repeat with cel in ctxElems
								try
									set cnm to name of cel
									if cnm is "그룹 삭제" or cnm is "Delete group" or cnm contains "그룹 삭제" or cnm contains "Delete group" then
										click cel
										set deletedCount to deletedCount + 1
										set foundTarget to true
										delay 0.25
										exit repeat
									end if
								end try
							end repeat
						end try
					end if
				end if
			else
				perform action "AXShowMenu" of tgButton
				delay 0.25
				try
					set ctxElems to entire contents of front window
					repeat with cel in ctxElems
						try
							set cnm to name of cel
							if cnm is "그룹 삭제" or cnm is "Delete group" or cnm contains "그룹 삭제" or cnm contains "Delete group" then
								click cel
								set deletedCount to deletedCount + 1
								set foundTarget to true
								delay 0.25
								exit repeat
							end if
						end try
					end repeat
				end try
			end if
			
			if not foundTarget then
				-- 열려 있을 수 있는 메뉴 닫기
				key code 53
				exit repeat
			end if
		end repeat
		
		return deletedCount
	end tell
end tell
APPLESCRIPT

echo ""
echo "✅ 작업이 끝났습니다! 창을 닫아도 됩니다."
