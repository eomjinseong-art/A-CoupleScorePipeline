"""Append data/reconcile_episodes.json when remaining slots fall below 3 weeks. Gemini only."""
from __future__ import annotations

import json, os, re, sys, urllib.error, urllib.request
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
QUEUE = ROOT / "data" / "reconcile_episodes.json"
START = date(2026, 10, 16)
SLOTS_PER_DAY = 2
THRESHOLD_DAYS = 21
BANNED = ("진성", "로빈", "엄진성", "엄소연")
MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def _mask(v: str) -> None:
    if v and os.environ.get("GITHUB_ACTIONS"):
        print("::add-mask::" + v.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A"))


def current_slot(now: datetime | None = None) -> int:
    utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    days = (utc.date() - START).days
    return days * 2 + (1 if utc.hour >= 12 else 0)


def remaining_items(queue: list, slot: int | None = None) -> int:
    s = current_slot() if slot is None else slot
    return max(0, len(queue) - max(s, 0))


def next_id(queue: list) -> str:
    nums = [int(m.group(1)) for x in queue if (m := re.match(r"R(\d+)$", str(x.get("id") or "")))]
    return f"R{(max(nums) if nums else 0) + 1:03d}"


def gemini_json(prompt: str, key: str):
    _mask(key)
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.9, "responseMimeType": "application/json"},
    }).encode()
    url = API.format(model=MODEL)
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": key,
            "User-Agent": "nadoo-queue-refill",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            payload = json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Gemini HTTP {e.code}") from None
    parts = (((payload or {}).get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text") or "" for p in parts if isinstance(p, dict))
    if not text.strip():
        raise RuntimeError("Gemini returned empty text")
    return json.loads(text)



def build_prompt(n: int, existing: list) -> str:
    topics = [str(x.get("topic") or "") for x in existing[-40:]]
    samples = existing[-3:]
    sample_txt = json.dumps(samples, ensure_ascii=False, indent=2)
    return f"""한국어 연인 갈등·화해 에피소드 {n}개를 만든다. 콘셉트는 '우리 오늘 화해했어요'.
규칙:
- 전부 익명. 실명 금지.
- hook는 갈등 한 줄로 시작한다.
- fight는 2~4문장, 줄바꿈으로 나눈다. 첫 문장은 '저희 오늘'으로 싸움을 알린다.
- makeup은 화해 장면 3~5문장. 옷(outfit)이 자연스럽게 등장한다. 아브아르 광고 문장/URL은 넣지 않는다.
- warm은 따뜻한 한 줄.
- question에는 반드시 '화해'가 들어간다. 예: 여러분은 어떻게 화해해요?
- speaker는 '남자' 또는 '여자'만.
- shop은 넣지 마라. 코드가 지정한다.
이미 있는 주제와 겹치지 말 것: {', '.join(topics)}
톤 예시: {sample_txt}
출력 JSON 하나: {{"episodes":[{{"speaker":"여자","topic":"...","hook":"...","fight":"...","makeup":"...","warm":"...","question":"...","outfit":"크림 니트"}}]}} 정확히 {n}개.
"""


def validate(ep: dict, topics: set[str]) -> str | None:
    for k in ("speaker", "topic", "hook", "fight", "makeup", "warm", "question", "outfit"):
        if not str(ep.get(k) or "").strip():
            return f"missing {k}"
    if ep["speaker"] not in ("남자", "여자"):
        return "speaker"
    blob = " ".join(str(ep.get(k) or "") for k in ep)
    if any(b and b in blob for b in BANNED):
        return "banned"
    if "화해" not in ep["question"]:
        return "question"
    topic = ep["topic"].strip()
    if topic in topics or len(topic) < 2:
        return "dup topic"
    if "http://" in blob or "https://" in blob:
        return "url"
    if "저희 오늘" not in ep["fight"]:
        return "fight start"
    return None


def shop_flag(queue: list) -> bool:
    # roughly every 4th is shop true
    recent = [bool(x.get("shop")) for x in queue[-3:]]
    return not any(recent) and len(queue) >= 3


def main() -> int:
    force = os.environ.get("FORCE", "").lower() in {"1", "true", "yes"}
    try:
        count = int(os.environ.get("COUNT") or "0")
    except ValueError:
        count = 0
    queue = json.loads(QUEUE.read_text(encoding="utf-8"))
    slot = current_slot()
    left = remaining_items(queue, slot)
    days = left / SLOTS_PER_DAY
    print(f"slot={slot} remaining={left} ({days:.1f} days), threshold={THRESHOLD_DAYS}")
    if not force and days >= THRESHOLD_DAYS:
        print("above threshold; no generation")
        return 0
    if count <= 0:
        count = SLOTS_PER_DAY * 14
    key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    _mask(key)
    if not key:
        print("::error::GEMINI_API_KEY is missing")
        return 1
    added = []
    topics = {str(x.get("topic") or "").strip() for x in queue}
    want = count
    while want > 0:
        n = min(6, want)
        try:
            data = gemini_json(build_prompt(n, queue + added), key)
        except Exception as e:
            print(f"::error::Gemini failed: {e}")
            break
        eps = data.get("episodes") if isinstance(data, dict) else data
        if not isinstance(eps, list):
            break
        nid = int(next_id(queue + added)[1:])
        for ep in eps:
            err = validate(ep, topics)
            if err:
                print(f"skip ({err})")
                continue
            rec = {
                "id": f"R{nid:03d}",
                "speaker": ep["speaker"].strip(),
                "topic": ep["topic"].strip(),
                "hook": ep["hook"].strip(),
                "fight": ep["fight"].strip(),
                "makeup": ep["makeup"].strip(),
                "warm": ep["warm"].strip(),
                "question": ep["question"].strip(),
                "outfit": ep["outfit"].strip(),
                "shop": shop_flag(queue + added),
            }
            queue.append(rec)
            added.append(rec)
            topics.add(rec["topic"])
            nid += 1
        want -= n
        if not added:
            break
    if not added:
        print("::error::no episodes added")
        return 1
    QUEUE.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"added {len(added)} last={added[-1]['id']} remaining now {remaining_items(queue)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
