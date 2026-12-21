#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""문자봇 - 맥 메시지 앱(아이폰 문자 메시지 전달)으로 한 명씩 자동 발송.

- 맥에 기본 있는 것만 사용: /usr/bin/python3 로컬 서버 + 브라우저 GUI + osascript.
- 발송은 공식 메시지 앱이 하고, 발신자는 본인 아이폰 번호. 업체 비용 없음.
- 통신사 제한 때문에 하루 상한(기본 250명)을 앱에서 강제한다.
- 상태는 ~/Library/Application Support/문자봇/state.json 에 저장(원본 파일은 건드리지 않음).
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree as ET

APP_ID = "kr.kappbox.munjabot"
VERSION = "5"
RES_DIR = Path(__file__).resolve().parent
# AppTranslocation(다운로드 폴더에서 격리 실행)에서도 깨지지 않도록
# AppleScript를 파일이 아닌 코드에 내장한다. 번호·내용은 argv로만 전달한다.
SEND_APPLESCRIPT = """
on run argv
    if (count of argv) < 2 then error "번호와 내용이 필요해요."
    set phoneNumber to item 1 of argv
    set messageText to item 2 of argv
    tell application "Messages"
        set smsService to first service whose service type is SMS
        set targetBuddy to buddy phoneNumber of smsService
        send messageText to targetBuddy
    end tell
end run
""".strip()
OSASCRIPT = os.environ.get("MUNJA_OSASCRIPT", "/usr/bin/osascript")
NO_BROWSER = os.environ.get("MUNJA_NO_BROWSER") == "1"
SEND_TIMEOUT = 40

SMS_GUIDE = (
    "아이폰 문자 메시지 전달이 꺼져 있는 것 같아요. "
    "아이폰 설정 → 앱 → 메시지 → 문자 메시지 전달에서 이 맥을 켜고, "
    "맥 메시지 앱에서 내 번호로 문자가 보내지는지 먼저 확인해주세요. "
    "(아이폰과 맥이 같은 Apple 계정이어야 해요.)"
)


def state_dir() -> Path:
    env = os.environ.get("MUNJA_STATE_DIR")
    if env:
        return Path(env)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "문자봇"
    return Path.home() / ".munja-bot"


# ---------------------------------------------------------------- 명단 파싱
PHONE_RE = re.compile(
    r"(?:\+?82[-\s]?0?|0)(?:1[016789]|2|[3-9]\d)[-\s]?\d{3,4}[-\s]?\d{4}"
)


def normalize_number(raw: str):
    digits = re.sub(r"\D", "", str(raw))
    if digits.startswith("82") and len(digits) >= 11:
        digits = "0" + digits[2:]
    # 엑셀 숫자 셀은 앞자리 0이 사라진다. 1012345678 -> 01012345678
    if len(digits) == 10 and digits.startswith("1"):
        digits = "0" + digits
    if not (9 <= len(digits) <= 11) or not digits.startswith("0"):
        return None
    return digits


def parse_list(text: str):
    """(recipients, duplicates, invalid) 반환. recipients=[{name, number}]"""
    recipients, seen, duplicates, invalid = [], set(), 0, 0
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = PHONE_RE.search(line)
        number = normalize_number(m.group(0)) if m else None
        if not number:
            invalid += 1
            continue
        if number in seen:
            duplicates += 1
            continue
        seen.add(number)
        name = (line[: m.start()] + " " + line[m.end():]).strip(" \t,|/·-")
        name = re.sub(r"\s+", " ", name).strip()
        recipients.append({"name": name, "number": number})
    return recipients, duplicates, invalid


NAME_HEADERS = ("이름", "성명", "고객명", "회원명", "수신자", "담당자", "name")
PHONE_HEADERS = ("전화", "휴대폰", "핸드폰", "연락처", "번호", "모바일",
                 "phone", "mobile", "tel", "cell")
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED = 100 * 1024 * 1024
MAX_FILE_ROWS = 20000


def _cell_text(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    # 엑셀 숫자 셀의 1.012345678E10 같은 표기를 원래 숫자로 되돌린다.
    if re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", text):
        try:
            text = str(int(float(text)))
        except ValueError:
            pass
    elif re.fullmatch(r"\d+\.0", text):
        text = text[:-2]
    return text


def _phone_from_cell(value):
    text = _cell_text(value)
    m = PHONE_RE.search(text)
    if m:
        return normalize_number(m.group(0))
    # 숫자 셀이라 하이픈·앞자리 0이 없는 경우
    if re.fullmatch(r"\+?[\d\s\-()]+", text or ""):
        return normalize_number(text)
    return None


def _header_kind(value):
    text = re.sub(r"\s+", "", _cell_text(value)).lower()
    if not text:
        return None
    if any(h in text for h in PHONE_HEADERS):
        return "phone"
    if any(h in text for h in NAME_HEADERS):
        return "name"
    return None


def rows_to_recipients(rows):
    """표(행 목록)에서 이름/전화번호 열을 찾아 명단으로 바꾼다.

    반환: (recipients, duplicates, invalid, info)
    """
    rows = [[_cell_text(c) for c in row] for row in rows]
    rows = [r for r in rows if any(c for c in r)][:MAX_FILE_ROWS]
    if not rows:
        raise ValueError("파일에서 명단을 찾지 못했어요. 빈 파일인지 확인해주세요.")
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]

    header_row = name_col = phone_col = None
    for i, row in enumerate(rows[:10]):
        kinds = [_header_kind(c) for c in row]
        if "phone" in kinds:
            header_row = i
            phone_col = kinds.index("phone")
            name_col = kinds.index("name") if "name" in kinds else None
            break
    if phone_col is None:
        # 헤더가 없으면 전화번호 패턴이 가장 많은 열을 고른다.
        scores = [sum(1 for r in rows if _phone_from_cell(r[c]))
                  for c in range(width)]
        if not scores or max(scores) == 0:
            raise ValueError("파일에서 전화번호를 찾지 못했어요. "
                             "전화번호 열이 있는지 확인해주세요.")
        phone_col = scores.index(max(scores))
        # 이름 열: 전화번호 열이 아닌 열 중 글자가 가장 많은 열
        name_scores = []
        for c in range(width):
            if c == phone_col:
                name_scores.append(-1)
            else:
                name_scores.append(sum(
                    1 for r in rows
                    if r[c] and not _phone_from_cell(r[c])
                    and re.search(r"[가-힣A-Za-z]", r[c])))
        if name_scores and max(name_scores) > 0:
            name_col = name_scores.index(max(name_scores))
    data_rows = rows[header_row + 1:] if header_row is not None else rows

    recipients, seen, duplicates, invalid = [], set(), 0, 0
    for row in data_rows:
        if header_row is None and _header_kind(row[phone_col]) == "phone":
            continue
        number = _phone_from_cell(row[phone_col])
        if not number:
            if any(c for c in row):
                invalid += 1
            continue
        if number in seen:
            duplicates += 1
            continue
        seen.add(number)
        name = ""
        if name_col is not None and name_col != phone_col:
            name = re.sub(r"\s+", " ", row[name_col]).strip()
            if _phone_from_cell(name):
                name = ""
        recipients.append({"name": name, "number": number})
    if not recipients:
        raise ValueError("파일에서 전화번호를 찾지 못했어요. "
                         "전화번호 열이 있는지 확인해주세요.")
    info = {"header": header_row is not None,
            "name_column": (name_col + 1) if name_col is not None else None,
            "phone_column": phone_col + 1}
    return recipients, duplicates, invalid, info


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _parse_delimited(data: bytes):
    text = _decode_text(data)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = "\t" if "\t" in sample else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    if rows and max(len(r) for r in rows) <= 1:
        # 표가 아니라 한 줄씩 적은 명단이면 기존 명단 파싱으로
        recipients, dup, invalid = parse_list(text)
        if recipients:
            return recipients, dup, invalid, {"header": False,
                                              "name_column": None,
                                              "phone_column": 1}
    return rows_to_recipients(rows)


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _column_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        return 0
    n = 0
    for ch in letters.group(0):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _parse_xlsx(data: bytes):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("엑셀 파일을 읽지 못했어요. .xlsx 파일인지 확인해주세요.")
    total = sum(i.file_size for i in archive.infolist())
    if total > MAX_XLSX_UNCOMPRESSED:
        raise ValueError("엑셀 파일이 너무 커요. 명단만 남긴 파일로 다시 저장해주세요.")
    names = set(archive.namelist())

    shared = []
    if "xl/sharedStrings.xml" in names:
        root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
        for si in root:
            if _xml_local(si.tag) != "si":
                continue
            shared.append("".join(
                node.text or "" for node in si.iter()
                if _xml_local(node.tag) == "t"))

    # workbook.xml + rels 로 시트 순서/경로를 찾는다. 실패하면 sheets 폴더 순서.
    sheet_paths = []
    try:
        wb = ET.fromstring(archive.read("xl/workbook.xml"))
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rel_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root:
                rels[rel.get("Id")] = rel.get("Target") or ""
        rid_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        for node in wb.iter():
            if _xml_local(node.tag) != "sheet":
                continue
            target = rels.get(node.get(rid_attr), "")
            if target:
                path = target.lstrip("/")
                if not path.startswith("xl/"):
                    path = "xl/" + path
                sheet_paths.append(path)
    except Exception:
        sheet_paths = []
    if not sheet_paths:
        sheet_paths = sorted(n for n in names
                             if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
    if not sheet_paths:
        raise ValueError("엑셀 파일에서 시트를 찾지 못했어요.")

    best = None
    for path in sheet_paths:
        if path not in names:
            continue
        root = ET.fromstring(archive.read(path))
        rows = []
        for row_node in root.iter():
            if _xml_local(row_node.tag) != "row":
                continue
            cells = {}
            for cell in row_node:
                if _xml_local(cell.tag) != "c":
                    continue
                col = _column_index(cell.get("r") or "")
                cell_type = cell.get("t")
                value = ""
                for child in cell:
                    kind = _xml_local(child.tag)
                    if kind == "v":
                        value = child.text or ""
                        if cell_type == "s":
                            try:
                                value = shared[int(value)]
                            except (ValueError, IndexError):
                                value = ""
                    elif kind == "is":
                        value = "".join(
                            node.text or "" for node in child.iter()
                            if _xml_local(node.tag) == "t")
                cells[col] = value
            if cells:
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
            if len(rows) >= MAX_FILE_ROWS:
                break
        try:
            result = rows_to_recipients(rows)
        except ValueError:
            continue
        if best is None or len(result[0]) > len(best[0]):
            best = result
    if best is None:
        raise ValueError("엑셀 파일에서 전화번호를 찾지 못했어요. "
                         "이름/전화번호 열이 있는지 확인해주세요.")
    return best


def parse_uploaded_file(filename: str, data: bytes):
    """첨부 파일 -> (list_text, total, duplicates, invalid, info). 맥 안에서만 처리."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("파일이 너무 커요. 20MB 이하 명단 파일로 올려주세요.")
    ext = Path(filename or "").suffix.lower()
    if ext == ".xls":
        raise ValueError("구형 .xls 파일은 바로 못 읽어요. 엑셀에서 "
                         "'다른 이름으로 저장 → Excel 통합 문서(.xlsx)'로 "
                         "저장한 뒤 다시 첨부해주세요.")
    if ext == ".xlsx":
        recipients, dup, invalid, info = _parse_xlsx(data)
    elif ext in (".csv", ".txt", ".tsv"):
        recipients, dup, invalid, info = _parse_delimited(data)
    else:
        raise ValueError("엑셀(.xlsx), CSV(.csv), 텍스트(.txt) 파일만 첨부할 수 있어요.")
    list_text = "\n".join(
        ((r["name"] + " ") if r["name"] else "") + pretty(r["number"])
        for r in recipients)
    return list_text, len(recipients), dup, invalid, info


def render(template: str, name: str) -> str:
    text = template or ""
    clean_name = re.sub(r"\s+", " ", (name or "")).strip()
    if clean_name:
        return text.replace("{이름}", clean_name)

    # 이름이 없으면 '고객님' 같은 대체 호칭을 만들지 않는다.
    # "{이름}님 안녕하세요" -> "안녕하세요"처럼 호칭과 뒤 조사·쉼표까지 빼고,
    # "{이름}에게"처럼 조사만 붙은 경우도 조사까지 함께 정리한다.
    text = re.sub(
        r"\{이름\}(?:님|씨)?"
        r"(?:께서는|께|에게서는|에게는|에게|께서|은|는|이|가|을|를|도|만|의|와|과|랑|하고)?"
        r"[,.!?~…]*[ \t]*",
        "",
        text,
    )
    # 단독 {이름}이 남아 있으면 빈칸으로 바꾸고 공백·구두점 앞 공백을 정리한다.
    text = text.replace("{이름}", "")
    text = re.sub(r"[ \t]+([,.!?~…])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = "\n".join(line.strip(" \t") for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def sent_key(number: str, rendered: str) -> str:
    return hashlib.sha256((number + "\0" + rendered).encode("utf-8")).hexdigest()


def pretty(number: str) -> str:
    if len(number) == 11:
        return "%s-%s-%s" % (number[:3], number[3:7], number[7:])
    if len(number) == 10:
        return "%s-%s-%s" % (number[:3], number[3:6], number[6:])
    return number


# ---------------------------------------------------------------- 상태 저장
class Store:
    def __init__(self, directory: Path):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "state.json"
        self.lock = threading.Lock()
        self.data = {
            "list_text": "", "message": "", "per_day": 250, "interval": 4,
            "fail_mode": "stop", "my_number": "", "sent": {}, "tests": [],
            "exclude_sent": True, "send_log": [],
        }
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception:
                pass  # 깨진 상태 파일이면 새로 시작(원본은 그대로 둠)
        if not isinstance(self.data.get("send_log"), list):
            self.data["send_log"] = []
        if not self.data["send_log"] and self.data.get("sent"):
            # 옛 버전 기록을 발송 횟수 로그로 옮긴다(상한 계산 유지).
            self.data["send_log"] = [v.get("date") for v in
                                     self.data["sent"].values()
                                     if v.get("date")]

    def save(self):
        with self.lock:
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            os.replace(tmp, self.path)  # 원자적 교체, 반쪽 파일 없음

    def today_sent_count(self) -> int:
        # 같은 사람에게 다시 보내도 발송 횟수로는 센다(하루 상한 우회 방지).
        today = date.today().isoformat()
        n = sum(1 for d in self.data.get("send_log", []) if d == today)
        n += sum(1 for d in self.data.get("tests", []) if d == today)
        return n

    def record_sent(self, key, number, name):
        today = date.today().isoformat()
        self.data["sent"][key] = {
            "number": number, "name": name,
            "date": today, "ts": time.time(),
        }
        self.data.setdefault("send_log", []).append(today)
        self.save()

    def record_test(self):
        self.data.setdefault("tests", []).append(date.today().isoformat())
        self.save()


def compute_batch(store: Store, recipients, template, per_day,
                  exclude_sent=True):
    """오늘 상한 적용. exclude_sent가 켜져 있으면 이미 보낸 사람을 뺀다.

    반환: (batch, already_sent, today_sent, excluded_sent, resend_in_batch)
    명단 안 중복 번호는 parse_list에서 이미 하나로 합쳐진 상태다.
    """
    sent = store.data["sent"]
    pending, already = [], 0
    for r in recipients:
        key = sent_key(r["number"], render(template, r["name"]))
        was_sent = key in sent
        if not was_sent and not (r["name"] or "").strip():
            # v3까지는 이름 없으면 '고객'으로 나갔다. 그 기록도 같은 발송으로 본다.
            legacy_key = sent_key(
                r["number"], (template or "").replace("{이름}", "고객"))
            was_sent = legacy_key in sent
        if was_sent:
            already += 1
            if exclude_sent:
                continue
        pending.append((r, key, was_sent))
    today = store.today_sent_count()
    room = max(0, per_day - today)
    selected = pending[:room]
    batch = [(r, key) for r, key, _ in selected]
    resend = sum(1 for _, _, was_sent in selected if was_sent)
    excluded = already if exclude_sent else 0
    return batch, already, today, excluded, resend


# ---------------------------------------------------------------- 발송 엔진
class Bot:
    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.current_proc = None
        self.status = self._fresh_status("준비됐어요.")

    @staticmethod
    def _fresh_status(message):
        return {"running": False, "practice": False, "total": 0, "done": 0,
                "current": "", "success": [], "failed": [], "message": message}

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.status))

    def _set(self, **kw):
        with self.lock:
            self.status.update(kw)

    def send_one(self, number: str, text: str):
        """(ok, error_message). 인자는 argv로 전달해 셸 인젝션을 막는다."""
        try:
            proc = subprocess.Popen(
                [OSASCRIPT, "-e", SEND_APPLESCRIPT, number, text],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except Exception as e:
            return False, "메시지 앱을 부르지 못했어요: %s" % e
        self.current_proc = proc
        try:
            _, err = proc.communicate(timeout=SEND_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return False, "메시지 앱이 응답하지 않아요. 맥 메시지 앱을 열어 확인해주세요."
        finally:
            self.current_proc = None
        if proc.returncode == 0:
            return True, ""
        err = (err or "").strip()
        low = err.lower()
        if "sms" in low or "service" in low or "-1728" in err or "buddy" in low:
            return False, SMS_GUIDE
        if "-1743" in err or "not authorized" in low or "automation" in low:
            return False, ("자동화 권한이 거부됐어요. 맥 시스템 설정 → 개인정보 보호 및 보안 → "
                           "자동화에서 딸깍문자의 메시지 항목을 켜주세요.")
        return False, "발송 실패: " + (err.splitlines()[-1] if err else "알 수 없는 오류")

    def start(self, settings):
        with self.lock:
            if self.status["running"]:
                raise ValueError("이미 보내는 중이에요.")
        recipients, _, _ = parse_list(settings["list_text"])
        if not recipients:
            raise ValueError("명단에서 번호를 찾지 못했어요. 명단을 확인해주세요.")
        if not settings["message"].strip():
            raise ValueError("문자 내용을 먼저 넣어주세요.")
        exclude_sent = settings.get("exclude_sent", True)
        batch, already, today, excluded, resend = compute_batch(
            self.store, recipients, settings["message"], settings["per_day"],
            exclude_sent=exclude_sent)
        if not batch:
            if exclude_sent and already == len(recipients):
                raise ValueError("이 명단·이 내용은 이미 다 보냈어요. "
                                 "다시 보내려면 '이미 보낸 사람 제외'를 꺼주세요.")
            raise ValueError("오늘 상한(%d명)에 닿았어요. 내일 이어서 보내세요." % settings["per_day"])
        self.stop_event.clear()
        fresh = self._fresh_status("시작해요.")
        fresh.update(running=True, practice=settings["practice"],
                     total=len(batch))
        with self.lock:
            self.status = fresh
        self.thread = threading.Thread(
            target=self._run, args=(batch, settings), daemon=True)
        self.thread.start()
        return self.snapshot()

    def _run(self, batch, settings):
        practice = settings["practice"]
        interval = max(0.0, float(settings["interval"]))
        stopped = False
        for i, (r, key) in enumerate(batch):
            if self.stop_event.is_set():
                stopped = True
                break
            label = (r["name"] + " " if r["name"] else "") + pretty(r["number"])
            self._set(current=label)
            text = render(settings["message"], r["name"])
            if practice:
                time.sleep(0.05)
                ok, err = True, ""
            else:
                ok, err = self.send_one(r["number"], text)
            with self.lock:
                self.status["done"] = i + 1
                if ok:
                    self.status["success"].append(label)
                else:
                    self.status["failed"].append(label + " — " + err)
            if ok and not practice:
                self.store.record_sent(key, r["number"], r["name"])
            if not ok and settings["fail_mode"] == "stop":
                self._set(running=False, current="",
                          message="실패해서 멈췄어요. " + err)
                return
            if i < len(batch) - 1 and self.stop_event.wait(interval):
                stopped = True
                break
        s = self.snapshot()
        if stopped:
            msg = "중단했어요. %d명까지 처리했어요. 다시 시작하면 이어서 보내요." % s["done"]
        elif practice:
            msg = "연습 끝! %d명 순서가 맞아요. 연습 모드를 끄고 진짜로 보내세요." % s["done"]
        else:
            msg = "다 보냈어요. 성공 %d명, 실패 %d명." % (len(s["success"]), len(s["failed"]))
        self._set(running=False, current="", message=msg)

    def stop(self):
        self.stop_event.set()
        return self.snapshot()

    def test_send(self, settings):
        m = PHONE_RE.search(settings["my_number"] or "")
        number = normalize_number(m.group(0)) if m else None
        if not number:
            raise ValueError("내 번호를 정확히 넣어주세요. 예: 010-1234-5678")
        text = render(settings["message"], "테스트") if settings["message"].strip() \
            else "딸깍문자 테스트예요. 이 문자가 보이면 준비 완료!"
        if settings["practice"]:
            return "연습 모드라 실제로는 안 보냈어요. 연습을 끄면 진짜 테스트가 가요."
        ok, err = self.send_one(number, "[테스트] " + text)
        if not ok:
            raise ValueError(err)
        self.store.record_test()
        return "테스트를 보냈어요. 내 아이폰에 문자가 왔는지 확인하세요."


# ---------------------------------------------------------------- HTTP 서버
INDEX_HTML = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>딸깍문자(for Mac)</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:#f2f5f7;color:#111;font-size:17px}
  main{max-width:1120px;margin:0 auto;padding:8px 18px 16px}
  header{display:flex;align-items:center;gap:14px}
  h1{font-size:27px;margin:0}
  .ver{display:inline-block;background:#0a6cff;color:#fff;border-radius:99px;padding:3px 14px;font-size:20px;font-weight:900;vertical-align:middle;margin-left:8px}
  .sub{color:#444;margin:0 0 8px}
  .quit{margin-left:auto;flex:none;background:#e8edf1;border:0;border-radius:12px;padding:12px 18px;font-size:16px;font-weight:700;cursor:pointer}
  .warn{background:#fff4d6;border:2px solid #f0c94a;border-radius:16px;padding:8px 14px;line-height:1.45;margin:8px 0;font-size:15.5px}
  .warn b{color:#8a5b00}
  .grid{display:grid;grid-template-columns:1.15fr 1fr;gap:16px;align-items:start}
  @media(max-width:820px){.grid{grid-template-columns:1fr}}
  .card{background:#fff;border-radius:18px;padding:12px 16px;margin:0 0 10px;box-shadow:0 1px 6px rgba(0,0,0,.07)}
  label{font-weight:800;display:block;margin:0 0 8px;font-size:19px}
  textarea,input[type=text],select{width:100%;border:2px solid #d3dbe2;border-radius:12px;padding:12px;font-size:17px;line-height:1.5;font-family:inherit}
  textarea{resize:vertical}
  .hint{color:#666;margin:8px 0 0;line-height:1.5}
  .counts{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0 0}
  .chip{background:#eef3f7;border-radius:99px;padding:8px 14px;font-weight:700}
  .chip.good{background:#e2f6e9}.chip.bad{background:#fde8e8}.chip.today{background:#e3efff}
  .preview{background:#e9f7ee;border-radius:14px;padding:14px 16px;white-space:pre-wrap;line-height:1.55;min-height:56px}
  .row{display:flex;gap:12px}.row>*{flex:1}
  button.big{display:block;width:100%;border:0;border-radius:16px;padding:13px 14px;font-size:21px;font-weight:900;cursor:pointer;margin:12px 0 0}
  .start{background:#12a150;color:#fff}
  .start.practice{background:#f59e0b}
  .stop{background:#e03131;color:#fff}
  button.big:disabled{background:#c9d2da;color:#fff;cursor:default}
  .testbtn{background:#0a6cff;color:#fff;border:0;border-radius:14px;padding:13px;font-size:19px;font-weight:800;cursor:pointer;width:100%;margin-top:10px}
  .check{display:flex;align-items:center;gap:12px;background:#fff7e6;border:2px solid #f0c94a;border-radius:14px;padding:11px 16px;font-weight:800;font-size:19px;cursor:pointer}
  .check input{width:28px;height:28px;flex:none}
  .check small{display:block;font-size:14px;font-weight:600;color:#555;margin-top:2px}
  .check.off{background:#fde8e8;border-color:#e03131}
  .filebtn{display:block;width:100%;background:#0a6cff;color:#fff;border:0;border-radius:14px;padding:14px;font-size:19px;font-weight:900;cursor:pointer;margin:12px 0 0}
  .drop{border:3px dashed #b9c7d3;border-radius:14px;padding:8px;font-size:15px;text-align:center;color:#555;font-weight:700;margin-top:10px;background:#f7f9fb}
  .drop.over{border-color:#0a6cff;background:#e3efff;color:#0a4db3}
  .radios{display:flex;gap:10px}
  .radios label{flex:1;display:flex;align-items:center;gap:8px;border:2px solid #d3dbe2;border-radius:12px;padding:9px 12px;font-size:17px;cursor:pointer;margin:0}
  .radios input{width:22px;height:22px}
  .bar{height:20px;background:#e4e9ee;border-radius:99px;overflow:hidden;margin:12px 0}
  .bar i{display:block;height:100%;background:#12a150;width:0;transition:width .3s}
  .status{font-size:20px;font-weight:800;line-height:1.5}
  .lists{display:grid;grid-template-columns:1fr 1fr;gap:12px}
  .listbox{background:#f7f9fb;border-radius:12px;padding:8px 12px;max-height:78px;overflow:auto;line-height:1.6;font-size:15px}
  .listbox h3{margin:0 0 6px;font-size:16px}
  details{background:#fff;border-radius:16px;padding:14px 18px;line-height:1.65;margin:0 0 16px}
  summary{font-weight:800;font-size:18px;cursor:pointer}
  .toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);background:#111;color:#fff;padding:14px 22px;border-radius:14px;font-size:17px;font-weight:700;display:none;max-width:90vw;text-align:center;z-index:9}
  .overlay{position:fixed;inset:0;background:rgba(255,255,255,.96);display:none;align-items:center;justify-content:center;font-size:26px;font-weight:900;text-align:center;padding:20px;z-index:10}
</style>
</head>
<body>
<main>
  <header>
    <h1>💬 딸깍문자(for Mac)</h1>
    <button class="quit" id="quitBtn">앱 끄기</button>
  </header>
  <p class="sub">명단을 넣고 시작을 누르면, 맥 메시지 앱이 <b>내 아이폰 번호</b>로 한 명씩 자동으로 보내요. 업체 비용은 없지만, 통신사 요금제의 문자 기본제공 안에서 보낼 때만 건당 요금이 안 나가요.</p>
  <div class="warn">
    ⚠️ <b>보내기 전에 꼭 확인하세요</b> — 업체 비용은 없지만, 통신사 요금제의 문자 기본제공 안에서 보낼 때만 건당 요금이 안 나가요. 요금제에 문자 기본제공이 적으면 넘는 만큼 요금이 나올 수 있어요.<br>
    하루 총 문자(개인 문자 포함) 500건을 넘기면 제한·정상요금 부과가 될 수 있어요. KT·LG U+는 하루 150건 초과한 날이 한 달 10회를 넘거나 한 달 받는 번호가 2,000개를 넘으면 제한·정상요금 부과가 될 수 있고, SKT는 하루 200건 초과한 날이 한 달 10회를 넘으면 제한될 수 있어요.<br>
    광고·상업용으로 쓰거나 자동발송으로 판단되면 통신사가 제한할 수 있어요. 광고 문자용으로는 쓰지 마세요. 긴 문자는 장문(LMS), 사진은 MMS로 따로 요금이 붙을 수 있어요.<br>
    그래서 이 앱은 <b>하루 최대 250명</b>까지만 보내요. 500명은 이틀에 나눠 보내세요. 2초 간격 발송은 소수에게 보낼 때 권장해요.
  </div>
  <div class="grid">
    <div>
      <section class="card" id="listCard">
        <label for="list">1. 명단 붙여넣기 또는 파일 첨부</label>
        <textarea id="list" rows="4" placeholder="홍길동 010-1234-5678&#10;김영희 010-9876-5432&#10;010-1111-2222"></textarea>
        <button class="filebtn" id="fileBtn" type="button">📎 엑셀·CSV 파일 첨부하기</button>
        <input type="file" id="fileInput" accept=".xlsx,.xls,.csv,.txt,.tsv" hidden>
        <div class="drop" id="dropZone">엑셀(.xlsx)·CSV 파일을 여기로 끌어다 놓아도 돼요.<br>이름/전화번호 열은 자동으로 찾아요. 파일은 이 맥 안에서만 읽어요.</div>
        <p class="hint">한 줄에 한 명씩. 이름은 있어도 없어도 돼요. 명단 안 중복 번호는 하나로 합치고, 잘못된 줄은 자동으로 빼요.</p>
        <div class="counts" id="counts"></div>
      </section>
      <section class="card">
        <label for="msg">2. 문자 내용</label>
        <textarea id="msg" rows="2" placeholder="{이름}님, 안녕하세요. 이번 주 안내드립니다."></textarea>
        <p class="hint">{이름}이라고 쓰면 사람마다 이름이 바뀌어요. 이름이 없는 사람은 {이름}님 호칭이 빠지고 인사말만 나가요.</p>
        <label style="margin-top:14px">미리보기 (첫 번째 사람)</label>
        <div class="preview" id="preview">명단과 내용을 넣으면 여기에 보여요.</div>
      </section>
    </div>
    <div>
      <section class="card">
        <label>3. 설정</label>
        <div class="row">
          <div>
            <label for="perDay" style="font-size:16px">오늘 최대</label>
            <select id="perDay">
              <option value="150">150명</option>
              <option value="200">200명</option>
              <option value="250" selected>250명</option>
            </select>
          </div>
          <div>
            <label for="interval" style="font-size:16px">한 명 간격</label>
            <select id="interval">
              <option value="2">2초</option>
              <option value="4" selected>4초</option>
              <option value="6">6초</option>
              <option value="10">10초</option>
            </select>
          </div>
        </div>
        <label style="font-size:16px;margin-top:14px">실패하면</label>
        <div class="radios">
          <label><input type="radio" name="failMode" value="stop" checked> 멈추기</label>
          <label><input type="radio" name="failMode" value="continue"> 계속하기</label>
        </div>
        <div style="height:14px"></div>
        <label class="check" id="excludeWrap"><input type="checkbox" id="excludeSent" checked>
          <span>이미 보낸 사람 제외 <span id="excludeState">켜짐</span>
          <small id="excludeHint">같은 명단·같은 내용은 이미 보낸 사람에게 다시 안 보내요.</small></span></label>
        <div style="height:10px"></div>
        <label class="check"><input type="checkbox" id="practice"> 연습 모드 (실제로 안 보냄)</label>
      </section>
      <section class="card">
        <label for="myNumber">4. 먼저 내 번호로 테스트</label>
        <input type="text" id="myNumber" placeholder="내 번호 010-0000-0000" inputmode="tel">
        <button class="testbtn" id="testBtn">내 번호로 1건 테스트 보내기</button>
        <p class="hint">테스트 문자가 내 아이폰에 오면 준비 완료예요.</p>
      </section>
      <section class="card">
        <label>5. 자동 발송</label>
        <div class="status" id="status">준비됐어요.</div>
        <div class="bar"><i id="barFill"></i></div>
        <button class="big start" id="startBtn">▶ 자동 발송 시작</button>
        <button class="big stop" id="stopBtn" disabled>■ 중단하기</button>
        <div style="height:14px"></div>
        <div class="lists">
          <div class="listbox"><h3>✅ 보낸 사람 <span id="okCount"></span></h3><div id="okList"></div></div>
          <div class="listbox"><h3>❌ 실패 <span id="failCount"></span></h3><div id="failList"></div></div>
        </div>
        <p class="hint">보낸 기록은 자동 저장돼요. '이미 보낸 사람 제외'가 켜져 있으면 같은 명단·같은 내용은 다시 안 보내고, 끄면 이미 보낸 사람에게도 다시 보내요. 하루 상한은 어느 쪽이든 지켜요.</p>
      </section>
    </div>
  </div>
  <details>
    <summary>안 보내질 때 확인하기</summary>
    <ol>
      <li>아이폰 <b>설정 → 앱 → 메시지 → 문자 메시지 전달</b>에서 이 맥을 켜주세요. (아이폰과 맥이 같은 Apple 계정이어야 해요.)</li>
      <li>맥 메시지 앱을 열어 내 번호로 문자가 보내지는지 먼저 확인하세요.</li>
      <li>처음 실행 때 "메시지 앱을 제어하려고 합니다" 창이 뜨면 <b>허용</b>을 눌러주세요. 실수로 거부했다면 맥 <b>시스템 설정 → 개인정보 보호 및 보안 → 자동화</b>에서 딸깍문자의 메시지 항목을 켜주세요.</li>
      <li>맥과 아이폰이 같은 Wi-Fi에 있으면 더 안정적이에요. 발송 중에는 맥을 잠그지 마세요.</li>
    </ol>
  </details>
</main>
<div class="toast" id="toast"></div>
<div class="overlay" id="overlay">딸깍문자를 껐어요.<br>이 창은 닫아도 돼요.</div>
<script>
const TOKEN = "__TOKEN__";
const $ = id => document.getElementById(id);
let running = false, pollTimer = null, saveTimer = null, lastPreview = null;
async function api(path, body){
  const opt = {headers:{"X-Token":TOKEN,"Content-Type":"application/json"}};
  if(body !== undefined){ opt.method = "POST"; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  const data = await r.json().catch(()=>({}));
  if(!r.ok) throw new Error(data.error || "문제가 생겼어요.");
  return data;
}
function toast(msg){
  const t = $("toast"); t.textContent = msg; t.style.display = "block";
  clearTimeout(t._h); t._h = setTimeout(()=>t.style.display="none", 4200);
}
function settings(){
  return {
    list_text: $("list").value,
    message: $("msg").value,
    per_day: parseInt($("perDay").value,10),
    interval: parseFloat($("interval").value),
    fail_mode: document.querySelector('input[name=failMode]:checked').value,
    my_number: $("myNumber").value,
    practice: $("practice").checked,
    exclude_sent: $("excludeSent").checked
  };
}
function renderExclude(){
  const on = $("excludeSent").checked;
  $("excludeState").textContent = on ? "켜짐" : "꺼짐";
  $("excludeHint").textContent = on
    ? "같은 명단·같은 내용은 이미 보낸 사람에게 다시 안 보내요."
    : "꺼짐: 이미 보낸 사람에게도 다시 보내요. 하루 상한은 그대로 지켜요.";
  $("excludeWrap").classList.toggle("off", !on);
}
async function saveAndPreview(){
  try{
    const p = await api("/api/preview", settings());
    lastPreview = p;
    const c = [];
    c.push('<span class="chip">명단 ' + p.total + '명</span>');
    if(p.duplicates) c.push('<span class="chip bad">명단 안 중복 ' + p.duplicates + '개 합침</span>');
    if(p.invalid) c.push('<span class="chip bad">잘못된 줄 ' + p.invalid + '개 뺌</span>');
    if(p.exclude_sent && p.excluded_sent) c.push('<span class="chip good">이미 보내서 제외 ' + p.excluded_sent + '명</span>');
    if(!p.exclude_sent && p.resend_in_batch) c.push('<span class="chip bad">이미 보낸 사람에게 다시 보냄 ' + p.resend_in_batch + '명</span>');
    if(!p.exclude_sent && p.already_sent && !p.resend_in_batch) c.push('<span class="chip">이미 보낸 사람 ' + p.already_sent + '명 포함</span>');
    c.push('<span class="chip today">오늘 보낸 수 ' + p.today_sent + ' / ' + p.per_day + '</span>');
    c.push('<span class="chip today">이번에 보낼 수 ' + p.batch + '명</span>');
    $("counts").innerHTML = c.join("");
    $("preview").textContent = p.preview || "명단과 내용을 넣으면 여기에 보여요.";
    if(!running){
      $("startBtn").disabled = p.batch === 0;
      $("startBtn").textContent = $("practice").checked
        ? "▶ 연습 시작 (" + p.batch + "명, 실제로 안 보냄)"
        : "▶ 자동 발송 시작 (" + p.batch + "명)";
      $("startBtn").classList.toggle("practice", $("practice").checked);
    }
  }catch(e){}
}
function queueSave(){ clearTimeout(saveTimer); saveTimer = setTimeout(saveAndPreview, 350); }
["list","msg","myNumber"].forEach(id => $(id).addEventListener("input", queueSave));
["perDay","interval","practice"].forEach(id => $(id).addEventListener("change", queueSave));
$("excludeSent").addEventListener("change", () => { renderExclude(); queueSave(); });
document.querySelectorAll('input[name=failMode]').forEach(el => el.addEventListener("change", queueSave));
async function uploadFile(file){
  if(!file) return;
  if(file.size > 20 * 1024 * 1024){ toast("파일이 너무 커요. 20MB 이하로 올려주세요."); return; }
  $("fileBtn").disabled = true;
  $("fileBtn").textContent = "파일 읽는 중…";
  try{
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = "";
    for(let i = 0; i < bytes.length; i += 0x8000){
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    const r = await api("/api/upload", {filename: file.name, data_base64: btoa(binary)});
    $("list").value = r.list_text;
    await saveAndPreview();
    let msg = "명단 " + r.total + "명을 불러왔어요.";
    if(r.duplicates) msg += " 중복 " + r.duplicates + "개는 합쳤어요.";
    if(r.invalid) msg += " 잘못된 줄 " + r.invalid + "개는 뺐어요.";
    toast(msg);
  }catch(e){ toast(e.message); }
  $("fileBtn").disabled = false;
  $("fileBtn").textContent = "📎 엑셀·CSV 파일 첨부하기";
  $("fileInput").value = "";
}
$("fileBtn").addEventListener("click", () => $("fileInput").click());
$("fileInput").addEventListener("change", e => uploadFile(e.target.files[0]));
["dragenter","dragover"].forEach(ev => $("listCard").addEventListener(ev, e => {
  e.preventDefault(); $("dropZone").classList.add("over");
}));
["dragleave","drop"].forEach(ev => $("listCard").addEventListener(ev, e => {
  e.preventDefault(); $("dropZone").classList.remove("over");
}));
$("listCard").addEventListener("drop", e => {
  const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
  uploadFile(file);
});
function escapeHtml(s){ return s.replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch])); }
function renderStatus(s){
  running = s.running;
  $("stopBtn").disabled = !s.running;
  $("startBtn").disabled = s.running;
  const pct = s.total ? Math.round((s.done / s.total) * 100) : 0;
  $("barFill").style.width = pct + "%";
  let text = s.message || "준비됐어요.";
  if(s.running && s.current) text = (s.practice ? "연습 중" : "보내는 중") + ": " + s.current + " (" + s.done + "/" + s.total + ")";
  $("status").textContent = text;
  $("okCount").textContent = s.success.length ? "(" + s.success.length + ")" : "";
  $("failCount").textContent = s.failed.length ? "(" + s.failed.length + ")" : "";
  $("okList").innerHTML = s.success.map(x => "• " + escapeHtml(x)).join("<br>");
  $("failList").innerHTML = s.failed.map(x => "• " + escapeHtml(x)).join("<br>");
  if(!s.running && pollTimer){ clearInterval(pollTimer); pollTimer = null; saveAndPreview(); }
}
async function poll(){ try{ renderStatus(await api("/api/status")); }catch(e){} }
$("startBtn").addEventListener("click", async () => {
  const s = settings();
  if(!s.message.trim()){ toast("문자 내용을 먼저 넣어주세요."); return; }
  let confirmMsg = "지금부터 자동으로 문자를 보내요.\n발신자는 내 번호이고, 오늘 상한까지만 보내요.";
  if(lastPreview && !s.exclude_sent && lastPreview.resend_in_batch){
    confirmMsg += "\n이미 보낸 사람 " + lastPreview.resend_in_batch + "명에게도 다시 보내요.";
  }
  if(!s.practice && !confirm(confirmMsg + "\n시작할까요?")) return;
  try{
    renderStatus(await api("/api/start", s));
    pollTimer = setInterval(poll, 500);
  }catch(e){ toast(e.message); }
});
$("stopBtn").addEventListener("click", async () => {
  try{ renderStatus(await api("/api/stop", {})); toast("중단했어요. 보내던 한 건은 마치고 멈춰요."); }
  catch(e){ toast(e.message); }
});
$("testBtn").addEventListener("click", async () => {
  const s = settings();
  if(!s.my_number.trim()){ toast("내 번호를 먼저 넣어주세요."); return; }
  $("testBtn").disabled = true;
  try{
    const r = await api("/api/test", s);
    toast(r.message);
    saveAndPreview();
  }catch(e){ toast(e.message); }
  $("testBtn").disabled = false;
});
$("quitBtn").addEventListener("click", async () => {
  if(running && !confirm("보내는 중이에요. 그래도 끌까요?")) return;
  try{ await api("/api/quit", {}); }catch(e){}
  $("overlay").style.display = "flex";
});
(async function init(){
  try{
    const st = await api("/api/state");
    $("list").value = st.list_text || "";
    $("msg").value = st.message || "";
    $("perDay").value = String(st.per_day || 250);
    $("interval").value = String(st.interval || 4);
    $("myNumber").value = st.my_number || "";
    $("excludeSent").checked = st.exclude_sent !== false;
    document.querySelector('input[name=failMode][value="' + (st.fail_mode || "stop") + '"]').checked = true;
  }catch(e){}
  renderExclude();
  await saveAndPreview();
  await poll();
  if(running) pollTimer = setInterval(poll, 500);
})();
</script>
</body>
</html>
"""


def clean_settings(body, store):
    per_day = int(body.get("per_day", store.data["per_day"]))
    per_day = min(250, max(1, per_day))  # 하루 상한 250 강제
    interval = float(body.get("interval", store.data["interval"]))
    interval = min(60.0, max(0.0, interval))
    return {
        "list_text": str(body.get("list_text", "")),
        "message": str(body.get("message", "")),
        "per_day": per_day,
        "interval": interval,
        "fail_mode": "continue" if body.get("fail_mode") == "continue" else "stop",
        "my_number": str(body.get("my_number", "")),
        "practice": bool(body.get("practice")),
        "exclude_sent": body.get("exclude_sent", True) is not False,
    }


def make_handler(store, bot, token, server_ref):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send_json(self, obj, code=200):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self):
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                return False
            return secrets.compare_digest(self.headers.get("X-Token", ""), token)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 32 * 1024 * 1024:
                raise ValueError("파일이 너무 커요. 20MB 이하로 올려주세요.")
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self):
            if self.path == "/" or self.path.startswith("/?"):
                html = INDEX_HTML.replace("__TOKEN__", token).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if not self._authorized():
                return self._send_json({"error": "권한이 없어요."}, 403)
            if self.path == "/api/state":
                d = store.data
                return self._send_json({
                    "list_text": d.get("list_text", ""),
                    "message": d.get("message", ""),
                    "per_day": d.get("per_day", 250),
                    "interval": d.get("interval", 4),
                    "fail_mode": d.get("fail_mode", "stop"),
                    "my_number": d.get("my_number", ""),
                    "exclude_sent": d.get("exclude_sent", True) is not False,
                })
            if self.path == "/api/status":
                return self._send_json(bot.snapshot())
            if self.path == "/api/health":
                return self._send_json({
                    "ok": True, "app": APP_ID, "version": VERSION,
                    "pid": os.getpid()})
            return self._send_json({"error": "없는 주소예요."}, 404)

        def do_POST(self):
            if not self._authorized():
                return self._send_json({"error": "권한이 없어요."}, 403)
            try:
                body = self._body()
            except Exception:
                return self._send_json({"error": "입력을 읽지 못했어요."}, 400)
            try:
                if self.path == "/api/preview":
                    s = clean_settings(body, store)
                    store.data.update({k: s[k] for k in
                        ("list_text", "message", "per_day", "interval",
                         "fail_mode", "my_number", "exclude_sent")})
                    store.save()
                    recipients, dup, invalid = parse_list(s["list_text"])
                    batch, already, today, excluded, resend = compute_batch(
                        store, recipients, s["message"], s["per_day"],
                        exclude_sent=s["exclude_sent"])
                    preview = ""
                    if recipients and s["message"].strip():
                        first = recipients[0]
                        preview = render(s["message"], first["name"])
                    return self._send_json({
                        "total": len(recipients), "duplicates": dup,
                        "invalid": invalid, "already_sent": already,
                        "excluded_sent": excluded, "resend_in_batch": resend,
                        "exclude_sent": s["exclude_sent"],
                        "today_sent": today, "per_day": s["per_day"],
                        "batch": len(batch), "preview": preview})
                if self.path == "/api/upload":
                    filename = str(body.get("filename", ""))
                    try:
                        data = base64.b64decode(
                            str(body.get("data_base64", "")), validate=True)
                    except Exception:
                        raise ValueError("파일을 읽지 못했어요. 다시 첨부해주세요.")
                    list_text, total, dup, invalid, info = \
                        parse_uploaded_file(filename, data)
                    return self._send_json({
                        "list_text": list_text, "total": total,
                        "duplicates": dup, "invalid": invalid, "info": info})
                if self.path == "/api/start":
                    return self._send_json(bot.start(clean_settings(body, store)))
                if self.path == "/api/stop":
                    return self._send_json(bot.stop())
                if self.path == "/api/test":
                    msg = bot.test_send(clean_settings(body, store))
                    return self._send_json({"message": msg})
                if self.path == "/api/quit":
                    self._send_json({"ok": True})
                    bot.stop()
                    threading.Thread(target=server_ref[0].shutdown,
                                     daemon=True).start()
                    return
                return self._send_json({"error": "없는 주소예요."}, 404)
            except ValueError as e:
                return self._send_json({"error": str(e)}, 400)
            except Exception as e:
                return self._send_json({"error": "문제가 생겼어요: %s" % e}, 500)

    return Handler


def open_browser(url):
    if NO_BROWSER:
        print("URL " + url, flush=True)
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.Popen([opener, url],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        print("브라우저에서 이 주소를 여세요: " + url, flush=True)


def _pid_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False
    # 좀비 프로세스는 이미 죽은 것으로 본다.
    try:
        out = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "stat="],
            capture_output=True, text=True, timeout=2).stdout.strip()
        if not out or "Z" in out:
            return False
    except Exception:
        pass
    return True


def _process_command(pid):
    try:
        return subprocess.run(
            ["/bin/ps", "-p", str(int(pid)), "-o", "command="],
            capture_output=True, text=True, timeout=2).stdout.strip()
    except Exception:
        return ""


def _is_our_server_command(command):
    """문자봇.app 번들 안의 server.py 로 실행 중인 프로세스만 우리 것으로 본다."""
    return "문자봇.app/Contents/Resources/server.py" in (command or "")


def _wait_pid_dead(pid, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _terminate_pid(pid, verified=False):
    """우리 문자봇 서버 프로세스만 종료한다.

    verified=True 는 runtime 토큰으로 health 응답을 확인한 경우(우리 서버 확정).
    아니면 명령줄이 문자봇.app 안의 server.py 인 경우에만 종료한다.
    """
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 1 or pid == os.getpid() or not _pid_alive(pid):
        return False
    if not verified and not _is_our_server_command(_process_command(pid)):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except Exception:
        return False
    if _wait_pid_dead(pid, 3.0):
        return True
    try:
        os.kill(pid, signal.SIGKILL)
    except Exception:
        return False
    return _wait_pid_dead(pid, 2.0)


def _scan_old_servers():
    """runtime 기록이 없어도, 번들 경로로 떠 있는 옛 문자봇 서버를 찾는다."""
    found = []
    try:
        out = subprocess.run(
            ["/bin/ps", "-axo", "pid=,command="],
            capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return found
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        head, _, command = line.partition(" ")
        try:
            pid = int(head)
        except Exception:
            continue
        if pid == os.getpid():
            continue
        if _is_our_server_command(command):
            found.append(pid)
    return found


def _health(info):
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/health" % int(info["port"]),
            headers={"X-Token": str(info["token"])})
        with urllib.request.urlopen(req, timeout=1.5) as r:
            if r.status == 200:
                return json.loads(r.read().decode("utf-8"))
    except Exception:
        pass
    return None


def ensure_current_server(directory: Path):
    """같은 버전이 켜져 있으면 그 창을 다시 열고 True.

    옛 버전 서버가 살아 있으면(새 zip을 받아도 옛 화면이 뜨는 원인)
    종료하고 False를 돌려줘 새 서버가 시작되게 한다.
    """
    runtime = directory / "runtime.json"
    info = None
    if runtime.exists():
        try:
            info = json.loads(runtime.read_text(encoding="utf-8"))
        except Exception:
            info = None
    if info:
        health = _health(info)
        if health is not None:
            if str(health.get("version", "")) == VERSION:
                open_browser("http://127.0.0.1:%d/" % int(info["port"]))
                return True
            # 옛 버전: 토큰으로 확인된 우리 서버다. 먼저 정중히 끄고,
            # 안 꺼지면 프로세스를 종료한다.
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/api/quit" % int(info["port"]),
                    data=b"{}", method="POST",
                    headers={"X-Token": str(info["token"]),
                             "Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=2).read()
            except Exception:
                pass
            pid = health.get("pid") or info.get("pid")
            if pid and not _wait_pid_dead(pid, 3.0):
                _terminate_pid(pid, verified=True)
        elif info.get("pid"):
            # health는 안 되지만 프로세스가 살아 있으면, 명령줄이
            # 문자봇 번들의 server.py 일 때만 종료한다.
            _terminate_pid(info["pid"], verified=False)
    # runtime 기록과 무관하게 번들 경로로 떠 있는 옛 서버도 정리한다.
    for pid in _scan_old_servers():
        _terminate_pid(pid, verified=False)
    try:
        runtime.unlink()
    except Exception:
        pass
    return False


def main():
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    if ensure_current_server(directory):
        return
    store = Store(directory)
    bot = Bot(store)
    token = secrets.token_hex(16)
    server_ref = [None]
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(store, bot, token, server_ref))
    server_ref[0] = server
    port = server.server_address[1]
    runtime = directory / "runtime.json"
    runtime.write_text(json.dumps(
        {"app": APP_ID, "version": VERSION,
         "port": port, "token": token, "pid": os.getpid()}), encoding="utf-8")
    try:
        os.chmod(str(runtime), 0o600)
    except Exception:
        pass

    def on_signal(signum, frame):
        bot.stop()
        if bot.current_proc:
            try:
                bot.current_proc.kill()
            except Exception:
                pass
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    open_browser("http://127.0.0.1:%d/" % port)
    try:
        server.serve_forever()
    finally:
        bot.stop()
        # 새 서버가 이미 runtime을 덮어썼으면 지우지 않는다.
        try:
            current = json.loads(runtime.read_text(encoding="utf-8"))
            if int(current.get("pid", -1)) == os.getpid():
                runtime.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
