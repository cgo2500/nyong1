# 미니 웨일헌터 신호 수집기 (로컬 실행용)

텔레그램 `BTC 알림` 방의 메시지를 내 PC의 `data/signals.db`에 저장합니다.
현재는 **1단계(신호 수집)** 만 있으며, 주문이나 메시지 전송 기능은 없습니다.

## 설치와 실행 (Windows)

1. [Python 3.10 이상](https://www.python.org/downloads/)을 설치합니다.
2. <https://my.telegram.org> → **API development tools**에서 `api_id`, `api_hash`를 발급받습니다.
3. `setup.bat`을 실행하고, 열린 메모장에 두 값을 넣어 저장합니다.
4. `collect.bat`을 실행합니다. 처음 한 번만 전화번호(`+8210...`)와 텔레그램 인증 코드를 입력합니다.

처음에는 방의 과거 메시지를 모두 가져오고, 이어서 실시간으로 받습니다.
PC를 껐다 켜도 `collect.bat`만 다시 실행하면 빠진 구간을 채웁니다. 현황은 `status.bat`으로 봅니다.

API 발급 없이 과거 신호만 모으려면: 텔레그램 데스크톱에서 방 메뉴 → 대화 내보내기 → 형식 **JSON**
→ 만들어진 `result.json`을 `import.bat` 위로 끌어다 놓습니다.

> `.env`와 `data/telegram.session`은 텔레그램 로그인 정보입니다. 누구에게도 보내지 마세요. (git에서는 제외됨)

## 저장하는 시각

| 항목 | 뜻 |
|---|---|
| `signal_at` | 메시지에 적힌 시각 |
| `posted_at` | 텔레그램에 게시된 시각 |
| `received_at` | 내 PC가 받은 시각 (실시간 수신분만) |

DB와 CSV의 시각은 UTC, 화면 표시는 KST입니다.

## 다른 명령

```
.venv\Scripts\python.exe main.py export    # data/signals.csv 저장
.venv\Scripts\python.exe main.py reparse   # parser.py 수정 후 원문 재해석
.venv\Scripts\python.exe -m unittest discover tests
```

## 단계

1. 신호 수집 ← 현재
2. 백테스트 (실제 수신 지연, 수수료, 슬리피지 반영)
3. 모의매매
4. 실거래
