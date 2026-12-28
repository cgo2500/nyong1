"""텔레그램 과거 메시지 수집 + 실시간 수신. 읽기만 하며 메시지를 보내지 않는다."""
import asyncio
from datetime import datetime, timezone

from telethon import TelegramClient, events, utils

POLL_SECONDS = 60


def log(text):
    print(f"{datetime.now():%m-%d %H:%M:%S} {text}", flush=True)


async def find_chat(client, name):
    """방 이름(정확히 일치) 또는 숫자 ID로 대화방을 찾는다."""
    dialogs = [d async for d in client.iter_dialogs()]
    found = [
        d for d in dialogs
        if d.name.strip() == name.strip() or name.strip() in (str(d.id), str(utils.resolve_id(d.id)[0]))
    ]
    if len(found) == 1:
        return found[0].entity
    lines = "\n".join(f"  {d.id}  {d.name}" for d in (found or dialogs))
    why = "같은 이름의 방이 여러 개입니다" if found else f"'{name}' 방을 찾지 못했습니다"
    raise SystemExit(f"{why}. 아래에서 골라 .env의 TG_CHAT에 숫자 ID를 넣어 주세요.\n{lines}")


async def sync(client, chat, chat_id, store):
    """마지막 체크포인트 이후 메시지를 오래된 순으로 채운다. PC가 꺼져 있던 구간도 여기서 메워진다."""
    added = seen = 0
    async for m in client.iter_messages(chat, min_id=store.checkpoint(chat_id), reverse=True):
        if m.raw_text:
            added += store.add(chat_id, m.id, m.date, m.raw_text, "history", edited_at=m.edit_date)
        store.set_checkpoint(chat_id, m.id)
        seen += 1
        if seen % 500 == 0:
            store.commit()
            log(f"과거 메시지 {seen}개 확인 중...")
    store.commit()
    return added


async def collect(cfg, store):
    # connection_retries=-1: 인터넷이 끊겨도 계속 재접속
    client = TelegramClient(cfg["session"], cfg["api_id"], cfg["api_hash"], connection_retries=-1)
    await client.start()
    try:
        chat = await find_chat(client, cfg["chat"])
        chat_id = chat.id

        async def on_message(event):
            now = datetime.now(timezone.utc)
            m = event.message
            if not m.raw_text:
                return
            is_edit = isinstance(event, events.MessageEdited.Event)
            new = store.add(
                chat_id, m.id, m.date, m.raw_text, "live",
                received_at=None if is_edit else now, edited_at=m.edit_date,
            )
            store.commit()
            if new:
                log(m.raw_text.replace("\n", " "))

        client.add_event_handler(on_message, events.NewMessage(chats=chat))
        client.add_event_handler(on_message, events.MessageEdited(chats=chat))

        log(f"'{cfg['chat']}' 과거 메시지를 가져옵니다.")
        log(f"새로 저장 {await sync(client, chat, chat_id, store)}개. 실시간 수신 중 (종료: Ctrl+C)")
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                missed = await sync(client, chat, chat_id, store)
                if missed:
                    log(f"놓친 메시지 {missed}개를 보충했습니다.")
            except (OSError, asyncio.TimeoutError) as e:
                log(f"연결 문제, 재시도합니다: {e!r}")
    finally:
        await client.disconnect()
