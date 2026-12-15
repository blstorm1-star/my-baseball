@echo off
rem 안양리그(alb.or.kr)는 해외(GitHub 서버) 접속을 막아서, 이 PC 에서 기록을 가져와 홈페이지에 올린다.
rem 작업 스케줄러가 정해진 시간에 실행한다. 직접 더블클릭해도 된다. 결과는 update_pc.log 에 남는다.
chcp 65001 > nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
echo [%date% %time%] 시작 > update_pc.log
git pull --rebase --autostash -q >> update_pc.log 2>&1
py update.py >> update_pc.log 2>&1
git add data.js data.json docs unique_play_cache.json >> update_pc.log 2>&1
git diff --cached --quiet || git commit -q -m "기록 업데이트 (PC, 안양리그 포함)" >> update_pc.log 2>&1
git push -q >> update_pc.log 2>&1 || (git pull --rebase -q >> update_pc.log 2>&1 && git push -q >> update_pc.log 2>&1)
echo [%date% %time%] 끝 >> update_pc.log
