from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from dotenv import load_dotenv
from pydantic import BaseModel
from typing import Optional
from rapidfuzz import process as fuzzy_process, fuzz
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date
from urllib.parse import quote
import anthropic
import json
import math
import random
import unicodedata
import re
import requests
import os

from auth import get_user_from_auth_header
from search_catalog import load_catalog, normalize as ALIAS_CATALOG_NORMALIZE

# Last.fm의 artist.getCorrection은 영문 철자 간 편집 거리(edit distance) 기반이라
# 한글 입력("아이위" 등)엔 아예 안 맞음 — 한글 오타와 영문 정식명("아이위" ↔ "IU")은
# 글자 자체가 안 겹쳐서 전혀 엉뚱한 아티스트로 잘못 교정되는 걸 실제로 확인함.
# 대신 Last.fm은 한글 아티스트명 자체는(정확히 쓰면) 잘 찾아주므로("아이유" 검색은 정상 동작),
# 한글 오타는 자체 후보 목록에서 가장 비슷한 "정확한 한글 철자"를 찾아 그걸로 재검색하는 방식으로 처리.
HANGUL_PATTERN = re.compile(r"[가-힣]")

# 띄어쓰기가 아예 빠진 한글 검색어("꽃이피고지듯이" → "꽃이 피고 지듯이") 교정용(§45).
# 위의 KNOWN_KOREAN_ARTIST_NAMES 기반 교정은 "정확한 이름의 철자가 살짝 틀린" 경우만 잡고,
# 아예 목록에 없는 곡 제목이 띄어쓰기 없이 들어오는 경우는 못 잡아서 별도로 둠. PyKoSpacing은
# 사전 학습된 딥러닝 모델이라(TensorFlow 의존, 설치 용량이 꽤 큼) 매 요청마다 새로 로드하면
# 느려서 앱 시작 시 한 번만 로드해서 재사용 — 로드 자체가 실패해도(모델 파일 문제 등) 서비스
# 전체가 죽으면 안 되니 예외를 삼키고, 이후 교정 없이 원래 검색어로만 동작하도록 degrade.
try:
    from pykospacing import Spacing as _KoSpacing

    _korean_spacing_model = _KoSpacing()
except Exception as e:
    print(f"[search] PyKoSpacing 로드 실패 — 띄어쓰기 교정 없이 진행: {e}")
    _korean_spacing_model = None


def _correct_korean_spacing(text: str) -> Optional[str]:
    if _korean_spacing_model is None:
        return None
    try:
        corrected = _korean_spacing_model(text)
        return corrected if corrected and corrected != text else None
    except Exception as e:
        print(f"[search] 띄어쓰기 교정 실패 (무시하고 진행): {e}")
        return None


# (§52) 띄어쓰기 없는 영문 검색어("thatthat" → "that that") 교정용. §45의 PyKoSpacing과 같은
# 문제의 영문 버전 — "That That"(싸이 & 슈가)처럼 실제로 유명한 곡인데도 띄어쓰기를 빼고 검색하면
# Last.fm이 전혀 무관한 결과(THOTTWAT, Gurnazar Chattha 등 우연히 글자가 비슷한 아티스트)로
# 채워버리는 걸 실사용 중 발견함. PyKoSpacing 같은 딥러닝 모델 대신 `wordninja`(영어 단어
# 빈도 기반 동적계획법으로 이어붙은 단어를 가장 그럴듯하게 쪼개는 순수 파이썬 라이브러리, TensorFlow
# 같은 무거운 의존성 없음)를 씀 — 한글은 PyKoSpacing이, 영문은 wordninja가 담당하는 구조.
try:
    import wordninja
except Exception as e:
    print(f"[search] wordninja 로드 실패 — 영문 띄어쓰기 교정 없이 진행: {e}")
    wordninja = None


def _correct_english_spacing(text: str) -> Optional[str]:
    if wordninja is None:
        return None
    try:
        words = wordninja.split(text)
        corrected = " ".join(words)
        # wordninja는 숫자/기호가 섞이면 한 글자씩 쪼개버리는 등 이상하게 분리할 때가 있어서,
        # 결과 단어 수가 원래 글자 수만큼 잘게 쪼개졌으면(즉 의미 있는 분리가 아니면) 버림.
        if not corrected or corrected == text or len(words) >= len(text):
            return None
        return corrected
    except Exception as e:
        print(f"[search] 영문 띄어쓰기 교정 실패 (무시하고 진행): {e}")
        return None


# 오타 교정 후보로 쓸 한글 아티스트명 목록. Last.fm getCorrection처럼 전체 데이터베이스를
# 다 아는 게 아니라 이 목록 안에서만 가장 비슷한 철자를 찾아줌 — 커버리지는 좁지만
# "완전히 엉뚱한 결과보다는 아예 못 찾는 게 낫다"는 원칙으로 스코프를 의도적으로 좁힘.
KNOWN_KOREAN_ARTIST_NAMES = [
    "아이유", "아이브", "뉴진스", "르세라핌", "에스파", "블랙핑크", "방탄소년단",
    "세븐틴", "스트레이 키즈", "트와이스", "레드벨벳", "있지", "여자아이들",
    "엔하이픈", "투모로우바이투게더", "제니", "리사", "로제", "지수",
    "뉴이스트", "몬스타엑스", "갓세븐", "아이콘", "위너", "빅뱅", "샤이니",
    "슈퍼주니어", "동방신기", "소녀시대", "에이핑크", "다비치", "볼빨간사춘기",
    "악동뮤지션", "적재", "폴킴", "헤이즈", "크러쉬", "딘", "자이언티",
    "정은지", "양요섭", "허각", "임영웅", "청하", "선미", "화사",
]

# 한글 이름으로 자주 검색되는데 위 목록에 없던 팀/가수 — 없으면 철자가 비슷한 다른 아티스트로
# 잘못 교정됨(예: 라이즈 -> 헤이즈). 실사용에서 놓친 이름을 발견할 때마다 여기에 추가.
EXTRA_KOREAN_ARTIST_NAMES = [
    "라이즈", "엔믹스", "제로베이스원", "에이티즈", "투어스", "보이넥스트도어", "아일릿",
    "키스오브라이프", "하츠투하츠", "베이비몬스터", "트레저", "스테이씨", "케플러", "비비",
    "10cm", "잔나비", "혁오", "데이식스", "마마무", "에픽하이", "지코", "창모", "싸이",
    "태연", "백예린", "성시경", "아이들", "(여자)아이들", "오마이걸", "여자친구", "엑소",
    "엔시티", "엔시티 드림", "엔시티 127", "더보이즈", "아스트로", "빅스", "비투비",
]

# 무드 탐색 결과를 국내/해외로 나눌 때 쓰는 판별 기준. 국적을 알려주는 API가 따로 없어서
# 실용적으로 두 신호를 씀: (1) Last.fm 아티스트명에 한글이 포함돼 있으면 국내로 간주
# (국내 힙합/인디 아티스트는 실제로 한글명 그대로 등록된 경우가 많음 — 식케이/노윤하/김하온 등
# 실사용 중 확인함), (2) 로마자로 등록되는 경우가 많은 K팝 그룹은 별도 목록으로 보완.
# 완벽한 판별은 아니고(목록에 없는 로마자 아티스트는 놓칠 수 있음), 실사용하며 놓치는 아티스트를
# 발견하면 이 목록에 추가하는 식으로 커버리지를 넓혀갈 계획.
KNOWN_KOREAN_ARTIST_NAMES_LATIN = {
    "bts", "blackpink", "newjeans", "ive", "aespa", "twice", "stray kids",
    "seventeen", "itzy", "(g)i-dle", "g-idle", "gidle", "red velvet", "enhypen",
    "txt", "tomorrow x together", "le sserafim", "lesserafim", "nmixx", "riize",
    "zerobaseone", "zb1", "ateez", "exo", "nct", "nct dream", "nct 127", "nct u",
    "got7", "monsta x", "winner", "ikon", "bigbang", "big bang", "shinee",
    "super junior", "girls' generation", "girls generation", "snsd", "apink",
    "mamamoo", "iu", "psy", "epik high", "zico", "jay park", "crush", "dean",
    "hyukoh", "day6", "akmu", "kep1er", "billlie", "xg", "kara", "wonder girls",
    "2ne1", "sistar", "f(x)", "exid", "gfriend", "loona", "everglow", "oh my girl",
    "weki meki", "cignature", "dreamcatcher", "fromis_9", "stayc", "kep1er",
    "treasure", "victon", "ab6ix", "the boyz", "ncts", "xdinary heroes",
}


# (2026-10-22) "HYUKOH"/"CHANGMO"처럼 한국에서는 한글 이름(혁오/창모)이 훨씬 익숙한데 화면엔 로마자로
# 나온다는 피드백 — Claude에게 매번 물으면 "영문이 익숙하면 null" 규칙 때문에 보수적으로 null을
# 주고(그 null이 180일 캐싱까지 됨), 호출 지연도 생김. 자주 나오는 아티스트는 확정된 한글 표기를
# 직접 매핑해서 LLM 호출 없이 바로 적용함. 목록에 없는 아티스트만 아래 LLM 경로로 감.
KOREAN_ARTIST_NAME_OVERRIDES = {
    "hyukoh": "혁오", "changmo": "창모", "jannabi": "잔나비", "akmu": "악뮤",
    "day6": "데이식스", "mamamoo": "마마무", "zico": "지코", "epik high": "에픽하이",
    "winner": "위너", "ikon": "아이콘", "bigbang": "빅뱅", "big bang": "빅뱅", "shinee": "샤이니",
    "exo": "엑소", "bts": "방탄소년단", "blackpink": "블랙핑크", "newjeans": "뉴진스",
    "ive": "아이브", "aespa": "에스파", "twice": "트와이스", "stray kids": "스트레이 키즈",
    "seventeen": "세븐틴", "itzy": "있지", "red velvet": "레드벨벳", "(g)i-dle": "(여자)아이들",
    "g-idle": "(여자)아이들", "gidle": "(여자)아이들", "le sserafim": "르세라핌", "nmixx": "엔믹스",
    "enhypen": "엔하이픈", "txt": "투모로우바이투게더", "tomorrow x together": "투모로우바이투게더",
    "riize": "라이즈", "zerobaseone": "제로베이스원", "zb1": "제로베이스원", "ateez": "에이티즈",
    "got7": "갓세븐", "monsta x": "몬스타엑스", "super junior": "슈퍼주니어",
    "girls' generation": "소녀시대", "girls generation": "소녀시대", "snsd": "소녀시대",
    "apink": "에이핑크", "2ne1": "투애니원", "sistar": "씨스타", "wonder girls": "원더걸스",
    "gfriend": "여자친구", "oh my girl": "오마이걸", "stayc": "스테이씨", "kara": "카라",
    "psy": "싸이", "iu": "아이유", "dean": "딘", "heize": "헤이즈", "sunmi": "선미",
    "taeyeon": "태연", "sokodomo": "소코도모", "paul kim": "폴킴", "10cm": "10cm",
    "lee hi": "이하이", "baekhyun": "백현", "younha": "윤하", "bol4": "볼빨간사춘기",
    "melomance": "멜로망스", "car, the garden": "카더가든", "silica gel": "실리카겔",
    "se so neon": "세소년", "ahn ye-eun": "안예은", "sik-k": "식케이", "keem hyo eun": "김효은",
}


def _is_domestic_artist(artist_name: str) -> bool:
    if HANGUL_PATTERN.search(artist_name):
        return True
    return artist_name.strip().lower() in KNOWN_KOREAN_ARTIST_NAMES_LATIN


# Last.fm은 사용자가 스크로블러(예: 유튜브 확장 스크로블러)로 재생 기록을 남길 때, 유튜브
# 영상 제목("곡명 English Lyrics", "곡명(COVER)" 같은)이 파싱 오류로 그대로 "아티스트명"에
# 들어가버린 쓰레기 데이터를 실제로 갖고 있음(예: "As Flowers Bloom and Fall / 꽃이피고지듯이
# English Lyrics"라는 이름의 "아티스트"가 실존). 띄어쓰기 없이 붙여 쓴 한글 검색어(예: "꽃이피고지듯이",
# 원래 제목은 "꽃이 피고 지듯이")에서 track.search는 0건인데 artist.search는 이런 쓰레기 항목을
# 집어오는 걸 실제로 확인함 — 청취자 수가 극단적으로 적고, 이름에 "Lyrics"/"COVER"/"MV"처럼
# 유튜브 영상 제목에 흔한 표기가 섞여 있으면 진짜 아티스트가 아니라 이런 오염 데이터일 확률이
# 높다고 보고 걸러냄. 정교한 판별은 아니라서(이름이 우연히 겹치는 극소수 정상 아티스트를
# 놓칠 수 있음), 실사용 중 오탐이 발견되면 조건을 조정할 것.
#
# (§50) 원래는 "청취자 5명 이하 AND 이름에 lyrics/cover/mv 같은 키워드 포함"일 때만 걸러냈는데,
# "국보급 허스키 보이스로 몰입시키는😨 8호 가수의 <꽃이 피고 지듯이>♪"(청취자 2명)처럼 키워드가
# 하나도 없는 방송/영상 설명문 형태의 쓰레기 항목이 그대로 통과되는 걸 발견함. 실사용 중
# Last.fm에 진짜로 등록된 아티스트가 청취자 5명 이하인 경우는 사실상 못 봤고(전세계 서비스라
# 아무리 무명이어도 보통 수십 명 이상), 반대로 청취자 극소수인 항목은 거의 다 스크로블 오매칭/
# 영상 제목 오등록이었음 — 그래서 이름 키워드 조건을 없애고 "청취자 수만으로" 판단하도록 단순화.
# 트레이드오프: 아주 드물게 방금 등록된 진짜 신인 아티스트가 걸러질 수 있음 — 실사용 중 오탐이
# 늘어나면 다시 조정할 것.
JUNK_ARTIST_LISTENER_THRESHOLD = 5


def _is_junk_artist_match(item: dict) -> bool:
    try:
        listeners = int(item.get("listeners") or 0)
    except (TypeError, ValueError):
        listeners = 0
    return listeners <= JUNK_ARTIST_LISTENER_THRESHOLD or _looks_like_video_title(item.get("name") or "")


# (한글 검색 개선, 2026-11-16) 청취자 수가 많아도 이름이 유튜브 영상 제목인 가짜 "아티스트"가 있음 —
# "메테오" 검색 시 "POP과 KPOP의 대결 | Sing Off | BTS, Psycho, 메테오, ..."가 아티스트로 뜨고,
# "체포하겠어"엔 "ILLIT(아일릿) '체포하겠어 (You're Under Arrest)' (4K)"가 뜸. 프론트
# cleanSearchArtists가 일부 거르고 있었지만 백엔드 결과 자체를 깨끗하게 해서 "부실한 결과" 판단(아래
# _korean_results_poor)에도 쓰레기가 섞이지 않게 함. 진짜 이름과 겹치기 쉬운 규칙은 보수적으로:
# 따옴표는 2개 이상(Guns N' Roses는 통과), 쉼표는 뒤가 "the ..."가 아닐 때만(Car, the garden /
# Tyler, The Creator는 통과).
VIDEO_TITLE_ARTIST_PATTERN = re.compile(
    r"\||\(4K\)|\b4K\b|\bM/?V\b|official|직캠|킬링|티저|reaction|리액션|라이브|무대|영상",
    re.IGNORECASE,
)
ARTIST_NAME_MAX_LEN = 30


def _looks_like_video_title(name: str) -> bool:
    name = name.strip()
    if not name:
        return False
    if len(name) > ARTIST_NAME_MAX_LEN or VIDEO_TITLE_ARTIST_PATTERN.search(name):
        return True
    if len(re.findall(r"['\"‘’“”]", name)) >= 2:
        return True
    if re.search(r"\S\s*\([^)]*\)\s+\S", name):
        return True  # "TWS(투어스) 도훈"처럼 "이름(별칭)" 뒤에 말이 더 붙은 항목 — 멤버 직캠/영상 제목 ((G)I-DLE은 통과)
    parts = [p.strip() for p in name.split(",")]
    if len(parts) >= 2 and all(parts) and not any(p.lower().startswith("the ") for p in parts[1:]):
        return True  # "AKMU (악뮤), 아이유(IU)"처럼 여러 아티스트를 쉼표로 이어 붙인 항목
    return False


# /search에서 원래 검색어와 띄어쓰기 교정된 검색어(§45) 둘 다로 결과를 만들어야 해서,
# Last.fm 응답 -> 프론트에 내려줄 dict 변환 로직을 공용 함수로 뽑음(중복 방지).
def _build_artist_results(artist_matches: list) -> list:
    return [
        {
            "name": item["name"],
            "mbid": item.get("mbid"),
            "image": best_image(item.get("image", [])),
            "listeners": item.get("listeners"),
        }
        for item in artist_matches
        if not _is_junk_artist_match(item)
    ]


# (§54) 아티스트 검색에만 쓰레기 필터(_is_junk_artist_match)가 있고 트랙 검색엔 없어서, "댓댓"
# 같은 검색어가 팬캠/방송 영상 스크로블(예: 청취자 43명, 23명, 11명, 7명짜리 "[FANCAM] ...",
# "윤기 깜짝게스트 댓...")로 채워지는 걸 실사용 중 발견 — 이 쓰레기 매치들이 "결과 있음"으로
# 잡혀버려서 §53의 AI 폴백까지 아예 도달을 못 하는 문제로 이어짐. 처음엔 §50의 아티스트
# 필터처럼 "청취자 50명 이하는 쓰레기"로 잡았는데(v8), "동암역 2번 출구" 라이브 진단 중
# 장범준(버스커버스커, 실제 유명 가수)의 정식 발매곡 "신풍역 2번 출구 블루스"도 청취자
# 6~46명으로 똑같이 걸러지는 걸 실제로 확인함(§55). 즉 Last.fm의 한국 트랙 단위 스크로블이
# 워낙 얕아서, 무명 쓰레기와 유명 가수 정식곡이 청취자 수로는 구분이 안 됨 — 아티스트 청취자
# 수(그 아티스트의 모든 곡 합산)와 달리 트랙 청취자 수는 곡 하나만의 값이라 이 차이가 남.
# 그래서 숫자 임계값을 버리고 §45 이전 방식(패턴/키워드 기반)으로 돌아가되, 이번엔 트랙 제목/
# 아티스트 필드에 특화된 형식적 특징으로 판별: (1) 제목이 대괄호로 시작("[FANCAM] ...")하거나,
# (2) 아티스트 필드에 6자리 날짜가 박혀있거나(방송/이벤트명, 예: "220716 싸이 흠뻑쇼"),
# (3) 아티스트 이름이 "OO CH"/"OO TV"처럼 유튜브 채널명 패턴으로 끝나거나,
# (4) 팬캠/직캠/리액션 등 명시적 키워드가 포함된 경우.
# 트레이드오프: 이 패턴에 안 걸리는 애매한 쓰레기(예: 개인 커버 채널이 평범한 이름을 쓴 경우)는
# 여전히 통과할 수 있음 — 이건 아래 "저신뢰 트랙이면 AI로 한 번 더 확인"(§55) 로직이 보완함.
JUNK_TRACK_KEYWORD_MARKERS = (
    "팬캠", "직캠", "fancam", "reaction", "리액션", "깜짝게스트", "라이브클립", "무편집",
    # (버그 수정) "위대한 쇼맨 ost" 검색 중 "호야팀 K-WAVE 단체 무대 ♬ 위대한 쇼맨 OST"처럼
    # 댄스 서바이벌 방송("댄싱하이" 등)의 커버 무대 영상이 정식 곡처럼 섞여 나오는 걸 발견 —
    # 노래 자체가 아니라 그 노래에 맞춰 춘 참가팀 무대 영상이라 §54와 같은 원칙으로 필터링.
    "단체 무대",
)


def _is_junk_track_match(item: dict) -> bool:
    name = (item.get("name") or "").strip()
    artist = (item.get("artist") or "").strip()
    combined = f"{name} {artist}".lower()

    is_junk = (
        name.startswith("[")
        or any(marker in combined for marker in JUNK_TRACK_KEYWORD_MARKERS)
        # (2026-11-16) 영상 제목이 곡/아티스트 칸에 들어간 스크로블: "... | Sing Off | ...",
        # "창모 (CHANGMO) - 빌었어 [Boyhood]ㅣLyrics/가사" — 정식 곡명엔 '|'나 'lyrics'가 거의 없음
        or "|" in combined
        or "lyrics" in combined
        or len(artist) > 40
        or bool(re.search(r"\b\d{6}\b", artist))  # 방송/이벤트명에 흔한 6자리 날짜(YYMMDD)
        or bool(re.search(r"\b(CH|TV)$", artist, re.IGNORECASE))  # 유튜브 채널명 패턴
    )
    if is_junk:
        print(f"[search-junk-track-filter] 걸러짐: {artist!r} - {name!r}")
    return is_junk


def _first_search_thumbnail(artists: list, tracks: list) -> Optional[str]:
    """(UI 재구조화, 2026-10-14) '최근 검색어' 카드에 붙일 썸네일 — 그 검색의 첫 번째 트랙
    이미지를 우선 쓰고(검색은 보통 곡을 찾으려는 의도가 많아서), 트랙이 없으면 첫 번째
    아티스트 이미지로 대체. 둘 다 없으면 None(프론트가 플레이스홀더로 처리)."""
    if tracks and tracks[0].get("image"):
        return tracks[0]["image"]
    if artists and artists[0].get("image"):
        return artists[0]["image"]
    return None


def _build_track_results(track_matches: list, enrich_limit: Optional[int] = None) -> list:
    # (속도 개선, 2026-10-22) 검색이 너무 느리다는 피드백(5-1) — 원래는 곡마다 iTunes 이미지 조회
    # (resolve_track_image, 건당 최대 3초)를 리스트 컴프리헨션 안에서 "순서대로" 불러서 최대 8곡
    # 분량의 대기가 그대로 누적됐음(캐시가 죽어있으면 매 검색마다 반복). 스레드풀로 동시에 조회.
    # (2026-11-18) enrich_limit: /search가 후보를 30곡으로 늘리면서, 이미지 조회와 Claude 한글 보완은 기존처럼 앞쪽
    # enrich_limit곡(=예전 후보 수 8)에만 하고, 나머지는 캐시된 한글 이름만 붙여 둠(유료 호출/지연이 안 늘게).
    # 나머지 곡의 이미지는 정렬 후 상위 N곡에 든 것만 _fill_track_images로 채움("_imageArgs"에 조회 인자 보관).
    items = [item for item in track_matches if not _is_junk_track_match(item)]
    if enrich_limit is not None and len(items) > enrich_limit:
        head = _build_track_results(items[:enrich_limit]) if enrich_limit > 0 else []
        tail = []
        for item in items[enrich_limit:]:
            artist = _clean_artist_name(item.get("artist", ""))
            tail.append({
                "name": item["name"],
                "artist": artist,
                "listeners": item.get("listeners"),
                "url": item.get("url"),
                "image": None,
                "_imageArgs": [artist, item["name"], item.get("image", [])],
            })
        return head + _apply_cached_korean_names(tail)

    def build(item):
        return {
            "name": item["name"],
            # track.search만 예외적으로 artist가 dict가 아니라 문자열로 옴
            "artist": _clean_artist_name(item.get("artist", "")),
            "listeners": item.get("listeners"),
            "url": item.get("url"),
            "image": resolve_track_image(
                _clean_artist_name(item.get("artist", "")), item["name"], item.get("image", [])
            ),
        }

    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(len(items), 10)) as executor:
        tracks = list(executor.map(build, items))
    # 한글 제목/아티스트 보완(Claude 호출)은 최대 3초만 기다림 — 못 끝낸 곡은 원본 이름으로 먼저
    # 내려주고, 백그라운드에서 계속 돌아 캐시에 채워져서 다음 검색부터 한글로 나옴.
    return _apply_korean_titles(tracks, deadline=3.0)


# "2010년대 kpop"처럼 아티스트/곡 이름이 아니라 장르·연대 키워드로 검색하는 경우를 위해 추가.
# 무드 칩(MOODS)과 같은 아이디어 — 한국어 키워드를 Last.fm 크라우드 태그(영문)로 매핑함.
GENRE_KEYWORDS = {
    "케이팝": "k-pop", "kpop": "k-pop", "k-pop": "k-pop",
    "국힙": "korean hip hop", "힙합": "hip hop", "hiphop": "hip hop", "hip hop": "hip hop",
    "발라드": "ballad", "ballad": "ballad",
    "락": "rock", "rock": "rock",
    "재즈": "jazz", "jazz": "jazz",
    "알앤비": "r&b", "알엔비": "r&b", "r&b": "r&b", "rnb": "r&b",
    "인디": "indie", "indie": "indie",
    "일렉트로니카": "electronic", "일렉": "electronic", "electronic": "electronic", "edm": "edm",
    "댄스": "dance", "dance": "dance",
    "팝": "pop", "pop": "pop",
}

# "2010년대"/"2010s"/"90년대" 같은 연대 표현에서 10년 단위 태그(예: "2010s")를 뽑아냄.
# 두 자리 연도(예: "90년대")는 50 이상이면 19XX, 미만이면 20XX로 보는 관례를 따름.
DECADE_PATTERN = re.compile(r"(\d{2,4})\s*(?:년대|s)\b", re.IGNORECASE)


_GENRE_SUFFIXES = ("", "음악", "노래", "곡", "추천", "모음", "플리", "플레이리스트")


def _extract_genre_tag(query: str) -> Optional[str]:
    # (수정, 2026-11-18) 부분 문자열로 찾으면 "인디고"의 "인디", "락커"의 "락"처럼 다른 낱말 안의
    # 글자를 장르로 오인함. 검색어를 띄어쓰기로 나눈 낱말 단위로, 장르 낱말이거나 "발라드추천"/
    # "힙합음악"처럼 장르+흔한 접미사인 경우에만 장르로 인정함.
    lowered = query.lower()
    tokens = lowered.split()
    for keyword in sorted(GENRE_KEYWORDS, key=len, reverse=True):
        if " " in keyword:
            if keyword in lowered:
                return GENRE_KEYWORDS[keyword]
            continue
        for token in tokens:
            if any(token == keyword + suffix for suffix in _GENRE_SUFFIXES):
                return GENRE_KEYWORDS[keyword]
    return None


def _extract_decade_tag(query: str) -> Optional[str]:
    match = DECADE_PATTERN.search(query)
    if not match:
        return None
    num = int(match.group(1))
    if num >= 1000:
        year = num
    elif num >= 50:
        year = 1900 + num
    else:
        year = 2000 + num
    return f"{(year // 10) * 10}s"


load_dotenv()  # db 모듈이 환경변수를 읽기 전에 먼저 .env를 로드해야 함

from db import log_event, get_lyrics_requests
from cache import (
    get_cached,
    set_cached,
    delete_cached,
    push_search_history,
    get_search_history,
    remove_search_history,
    push_recent_play,
    get_recent_plays,
    add_next_track_override_index,
    remove_next_track_override_index,
    list_next_track_overrides,
)


class UTF8JSONResponse(JSONResponse):
    # FastAPI 기본 JSONResponse는 Content-Type에 charset을 안 붙여서
    # 브라우저가 직접 API 주소로 들어갔을 때 한글을 잘못된 인코딩으로 표시하는 문제가 있음 -> 명시적으로 고정
    media_type = "application/json; charset=utf-8"


app = FastAPI(default_response_class=UTF8JSONResponse)

# 로컬 개발용 기본값은 그대로 두고, 배포 환경(Vercel 등)의 실제 프론트 도메인은
# ALLOWED_ORIGINS 환경변수(콤마 구분)로 추가할 수 있게 함 — Vercel URL이 정해지면
# 코드 재배포 없이 Render 대시보드에서 환경변수만 추가하면 됨.
_default_origins = ["http://localhost:3000", "http://127.0.0.1:3000"]
_extra_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_default_origins + _extra_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

LASTFM_API_KEY = os.getenv("LASTFM_API_KEY")
LASTFM_BASE_URL = "https://ws.audioscrobbler.com/2.0/"

# 트랙 카드를 눌렀을 때 Last.fm 자체 페이지로 내보내는 대신, 사이트 안에서 바로 재생되는 것처럼
# 보이게 하려고 추가. Last.fm은 메타데이터/스크로블링 서비스라 오디오 스트리밍 자체가 없고,
# 우리도 자체 라이선스 스트리밍은 없으니 유튜브 영상을 찾아 그 영상만 사이트 안에 임베드하는 절충안.
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")
YOUTUBE_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"

# "빠른 선곡"을 실제 개인화 추천으로 바꾸기 위해 추가 — 이 프로젝트의 첫 유료 API 의존성.
# 그전까지는 즐겨찾기 아티스트 하나를 골라 artist.getSimilar로 후보를 넓히는 방식(§37)이었는데,
# 사용자가 "요즘 유튜브가 쓰는 방식을 해보고 싶다"고 해서 LLM에게 취향(즐겨찾기 목록)을 주고
# 새로운 곡을 추천받는 방식으로 전환. 키가 없으면 엔드포인트가 503을 내고, 프론트는 기존
# artist.getSimilar 방식으로 자동 폴백한다(신규 개발자가 API 키 없이 클론해도 앱 전체가 죽지 않게).
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = "claude-haiku-4-5-20251001"  # 추천 하나에 몇백 토큰이면 충분해서 저렴한 Haiku로 선택

# (2026-10-14 추가) 제목 한글 보완 기능. Last.fm은 전 세계 스크로블 기준 메타데이터라 한글 제목
# 필드가 아예 없음 — 국내 아티스트 곡도 전부 로마자/영어 표기로만 내려옴(예: 블랙핑크 "뚜두뚜두"가
# "DDU-DU DDU-DU"로만 나옴). 수동으로 전 곡을 매핑하는 건 현실적으로 불가능해서, Claude Haiku에게
# "이 아티스트·곡의 실제 한글 정식 제목이 뭐야?"를 물어보고 캐싱하는 방식으로 자동화함.
# 할루시네이션(모델이 없는 제목을 지어내는 것) 위험이 있어서: (1) 모르면 null로만 답하도록
# 프롬프트로 강하게 제약, (2) 결과에 한글이 안 섞여 있으면 무시, (3) 국내 아티스트(_is_domestic_artist)
# 곡 중 제목에 한글이 전혀 없는 경우에만 호출해서 불필요한 낭비를 줄임.
KOREAN_TITLE_TTL_SECONDS = 60 * 60 * 24 * 180  # 180일 — 곡 제목은 안 바뀌니 길게 캐싱(성공/실패 모두 캐싱)


def _korean_title_cache_key(artist: str, track_name: str) -> str:
    # v2: (버그 수정, 2026-10-14) Claude가 ```json 코드블록으로 감싸서 답하면 파싱이 실패해서
    # title=None이 180일 캐싱되는 버그가 있었음 — 그 실패 결과가 이미 캐싱돼있을 수 있어서
    # 버전업으로 무효화(파싱 수정 자체는 바로 위 resolve_korean_title에 반영함).
    # v3: 디버그 로그 추가 후 "모델이 null을 줬는지 vs 호출 자체가 실패했는지" 구분하려고
    # 다시 한 번 무효화 — v2로도 title=None이 캐싱됐을 수 있어서(원인 미확인 상태였음) 재시도 유도.
    return f"ko-title:v5:{artist.strip().lower()}:{track_name.strip().lower()}"


def resolve_korean_title(artist: str, track_name: str, assume_domestic: bool = False) -> Optional[str]:
    if not artist or not track_name:
        return None
    if not assume_domestic and not _is_domestic_artist(artist):
        return None
    if HANGUL_PATTERN.search(track_name):
        return None  # 이미 한글이 섞여 있으면 보완 불필요

    cache_key = _korean_title_cache_key(artist, track_name)
    cached = get_cached(cache_key)
    if cached is not None:
        return cached.get("title")

    if not ANTHROPIC_API_KEY:
        return None

    title = None
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=8.0, max_retries=0)
        message = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=100,
            messages=[{
                "role": "user",
                "content": (
                    f'아티스트 "{artist}"의 곡 "{track_name}"의 한국 공식 발매 제목(한글)이 뭔지 알려줘.\n\n'
                    '예시1: 아티스트 "BLACKPINK", 곡 "DDU-DU DDU-DU" → {"korean_title": "뚜두뚜두"}\n'
                    '예시2: 아티스트 "방탄소년단", 곡 "Spring Day" → {"korean_title": "봄날"}\n'
                    '예시3: 아티스트 "Dua Lipa", 곡 "Levitating" → {"korean_title": null} (국내 아티스트가 아니거나 별도 한글 제목이 없음)\n\n'
                    "위 예시들처럼, 잘 알려진 곡이면 망설이지 말고 한글 제목을 답해 — "
                    "완벽히 100% 확신이 없어도 네가 아는 한 가장 유력한 한글 제목이면 그걸로 답해도 돼. "
                    "정말 들어본 적 없는 곡이거나 애초에 한글 제목 없이 발매된 곡일 때만 null로 답해. "
                    '다른 설명 없이 JSON으로만 답해: {"korean_title": "한글 제목" 또는 null}'
                ),
            }],
        )
        raw_text = message.content[0].text.strip()
        # (버그 수정, 2026-10-14) Claude가 답을 ```json ... ``` 코드블록으로 감싸서 주는 경우가
        # 있어서 그대로 json.loads()하면 "Expecting value: line 1 column 1" 파싱 에러가 남 —
        # 실사용 중 로그로 직접 확인함(_ai_guess_query에선 이미 처리하고 있던 걸 여기선 빠뜨렸었음).
        if raw_text.startswith("```"):
            raw_text = raw_text.strip("`")
            if raw_text.startswith("json"):
                raw_text = raw_text[4:]
            raw_text = raw_text.strip()
        parsed = json.loads(raw_text)
        candidate = parsed.get("korean_title")
        if candidate and isinstance(candidate, str) and HANGUL_PATTERN.search(candidate):
            title = candidate.strip()
        # (디버그용 로그, 2026-10-14) 에러 없이 "그냥 null을 답한" 경우가 실패랑 구분이 안 돼서
        # 원인 진단이 안 되는 문제가 있었음 — 성공/실패 상관없이 항상 결과를 남겨서 "모델이
        # 호출됐는데 null을 줬다"와 "호출 자체가 실패했다"를 구분할 수 있게 함.
        print(f"[ko-title] '{artist} - {track_name}' -> Claude 원문: {raw_text[:150]!r} -> 최종 title={title!r}")
    except Exception as e:
        print(f"[anthropic] 한글 제목 보완 요청 실패 ({artist} - {track_name}): {e}")

    set_cached(cache_key, {"title": title}, ttl=KOREAN_TITLE_TTL_SECONDS)
    return title


def _korean_artist_cache_key(artist: str) -> str:
    # v4: (2026-10-22) 보수적으로 null이 캐싱된 결과("CHANGMO" 등)를 무효화 — 프롬프트도 완화함
    return f"ko-artist:v4:{artist.strip().lower()}"


# (버그 수정, 2026-10-14) 제목만 한글로 보완했더니 "뚜두뚜두 (DDU-DU DDU-DU) / BLACKPINK"처럼
# 아티스트명은 여전히 로마자로 남는 걸 발견 — Last.fm 아티스트명도 트랙 제목과 똑같은 이유
# (전 세계 스크로블 기준이라 한글 필드 자체가 없음)로 로마자뿐임. resolve_korean_title과 완전히
# 같은 패턴(할루시네이션 방지용 null 허용 + 캐싱)으로 아티스트명도 보완함 — 다만 아티스트명은
# 음원사이트 관례상 "한글 (영문)"으로 안 합치고 한글로만 교체함(블랙핑크/아이유처럼 국내
# 플랫폼에선 보통 영문 병기 없이 한글만 씀 — 제목과는 다른 표기 관례).
def resolve_korean_artist_name(artist: str, assume_domestic: bool = False) -> Optional[str]:
    if not artist:
        return None
    # (버그 수정, 2026-10-15) "Suzy"처럼 KNOWN_KOREAN_ARTIST_NAMES_LATIN 목록에 없는 국내 가수는
    # 한글이 없고 목록에도 없어서 여기서 막혀 LLM 호출 자체가 안 나갔음. 호출부가 이미 "국내 곡
    # 목록"임을 알고 있을 땐(무드 추천의 domestic 풀 등) assume_domestic=True로 이 게이트를 건너뜀.
    if not assume_domestic and not _is_domestic_artist(artist):
        return None
    if HANGUL_PATTERN.search(artist):
        return None  # 이미 한글이면 보완 불필요

    override = KOREAN_ARTIST_NAME_OVERRIDES.get(artist.strip().lower())
    if override:
        return override if override.lower() != artist.strip().lower() else None

    cache_key = _korean_artist_cache_key(artist)
    cached = get_cached(cache_key)
    if cached is not None:
        return cached.get("name")

    if not ANTHROPIC_API_KEY:
        return None

    name = None
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=8.0, max_retries=0)
        message = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=60,
            messages=[{
                "role": "user",
                "content": (
                    f'아티스트 "{artist}"가 한국에서 실제로 가장 많이 쓰이는 표기가 뭔지 알려줘.\n\n'
                    '규칙:\n'
                    '- 한국에서 한글 표기가 통용되는 아티스트면 그 한글 이름을 답해. '
                    '예: "BLACKPINK" → {"korean_name": "블랙핑크"}, "IU" → {"korean_name": "아이유"}, '
                    '"Zion.T" → {"korean_name": "자이언티"}\n'
                    '- 한국 아티스트는 한글 표기가 실제로 널리 쓰이면(예: HYUKOH → 혁오, CHANGMO → 창모, '
                    'JANNABI → 잔나비) 반드시 한글로 답해. 한글 표기가 거의 안 쓰이고 영문이 훨씬 익숙할 때만 null. '
                    '예: "Crush" → {"korean_name": null}, "Jay Park" → {"korean_name": null}\n'
                    '- 영어 이름을 소리 나는 대로 한글로 옮긴 음차(예: Zion.T → "지온티")는 절대 만들지 마. '
                    '실제로 한국에서 쓰이는 한글 표기를 아는 경우에만 답하고, 모르면 null.\n'
                    '- 한국 아티스트가 아니면 null. 예: "Dua Lipa" → {"korean_name": null}\n'
                    '다른 설명 없이 JSON으로만 답해: {"korean_name": "한글 이름" 또는 null}'
                ),
            }],
        )
        raw_text = message.content[0].text.strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.strip("`")
            if raw_text.startswith("json"):
                raw_text = raw_text[4:]
            raw_text = raw_text.strip()
        parsed = json.loads(raw_text)
        candidate = parsed.get("korean_name")
        if candidate and isinstance(candidate, str) and HANGUL_PATTERN.search(candidate):
            name = candidate.strip()
        print(f"[ko-artist] '{artist}' -> Claude 원문: {raw_text[:150]!r} -> 최종 name={name!r}")
    except Exception as e:
        print(f"[anthropic] 한글 아티스트명 보완 요청 실패 ({artist}): {e}")

    set_cached(cache_key, {"name": name}, ttl=KOREAN_TITLE_TTL_SECONDS)
    return name


def _apply_korean_titles(tracks: list, assume_domestic: bool = False, deadline: Optional[float] = None) -> list:
    """여러 트랙에 한글 제목+아티스트명을 병렬로 보완. 순차 호출하면 Claude 응답 지연이 곡
    수만큼 누적되니(아티스트 이미지 보완 때와 같은 이유로) 스레드풀로 동시에 처리함. 제목은
    "한글 제목 (기존 제목)" 형태로 합치고, 아티스트명은 한글로 교체함(바로 위 주석 참고) —
    실제 국내 음원사이트들의 표기 관례와 동일. 같은 아티스트의 곡이 여러 개면 resolve_korean_
    artist_name의 캐싱(아티스트명 단위) 덕분에 Claude 호출은 사실상 아티스트당 1번만 나감."""
    if not tracks:
        return tracks

    def resolve(track):
        name = track.get("name", "")
        artist = track.get("artist", "")
        # (개선, 2026-10-15) 이름 목록에 없는 국내 가수(예: Suzy)도 잡도록, 아티스트명 변환은
        # 목록 게이트 없이 항상 Claude에게 물어봄 — 국내 가수가 아니면 null로 답하고(프롬프트
        # 예시 참고) 그 null도 180일 캐싱되므로 아티스트당 호출은 사실상 1번뿐. 변환에 성공했다는
        # 건 국내 가수라는 뜻이니, 그 경우엔 제목 보완도 게이트를 건너뛰고 진행함.
        ko_artist = resolve_korean_artist_name(artist, assume_domestic=True)
        is_korean = assume_domestic or bool(ko_artist) or _is_domestic_artist(artist)
        ko_title = resolve_korean_title(artist, name, assume_domestic=is_korean)
        if not ko_title and not ko_artist:
            return track
        updated = dict(track)
        if ko_title:
            updated["name"] = f"{ko_title} ({name})"
        if ko_artist:
            updated["artist"] = ko_artist
        return updated

    if deadline is None:
        with ThreadPoolExecutor(max_workers=10) as executor:
            return list(executor.map(resolve, tracks))

    # deadline(초)이 있으면: 그 안에 끝난 곡만 한글로 바꾸고, 못 끝낸 곡은 원본 그대로 반환.
    # 스레드는 끝까지 돌아서(shutdown(wait=False)) Claude 결과가 Redis에 캐싱됨 → 다음엔 즉시 적용.
    executor = ThreadPoolExecutor(max_workers=10)
    futures = [executor.submit(resolve, t) for t in tracks]
    wait(futures, timeout=deadline)
    executor.shutdown(wait=False)
    results = []
    for track, future in zip(tracks, futures):
        try:
            results.append(future.result(timeout=0) if future.done() else track)
        except Exception:
            results.append(track)
    return results


# (2026-12-18) Last.fm이 API 키 소유자에게 Pro 구독을 요구하기 시작해(error 33, HTTP 403) 검색 계열이
# 전부 실패함 — track.search / artist.search만 Deezer 검색 API(키 불필요)로 대체하고, 호출부가 기대하는
# Last.fm 응답 모양(results.trackmatches.track / results.artistmatches.artist)으로 바꿔서 돌려줌.
# 그래서 /search, /search-suggest, 자동완성 후보 선택, AI 추측 검증 등 기존 호출부는 수정 없이 동작함.
# 환경변수 SEARCH_VIA_DEEZER=0이면 예전처럼 Last.fm을 직접 호출(Pro 복구 시 롤백용).
SEARCH_VIA_DEEZER = os.getenv("SEARCH_VIA_DEEZER", "1") != "0"
DEEZER_ARTIST_SEARCH_URL = "https://api.deezer.com/search/artist"
DEEZER_EMPTY_PICTURE_HASH = "d41d8cd98f00b204e9800998ecf8427e"  # 이미지 없을 때 Deezer가 주는 빈 이미지 해시


def _deezer_get(url: str, q: str, limit: int) -> list:
    try:
        res = requests.get(url, params={"q": q, "limit": limit}, timeout=5)
    except requests.exceptions.RequestException as e:
        print(f"[deezer-search] 요청 타임아웃/연결 실패 q={q!r}: {e}")
        raise HTTPException(status_code=504, detail="Deezer API 응답 지연")
    if res.status_code != 200:
        print(f"[deezer-search] 요청 실패 ({res.status_code}) q={q!r}: {res.text[:200]}")
        raise HTTPException(status_code=res.status_code, detail="Deezer API 요청 실패")
    res.encoding = "utf-8"
    data = res.json()
    if data.get("error"):  # Deezer는 한도 초과 등도 200 + error로 내려줌
        print(f"[deezer-search] API 오류 q={q!r}: {data['error']}")
        raise HTTPException(status_code=503, detail="Deezer API 오류")
    return data.get("data") or []


def _deezer_image_list(url: Optional[str]) -> list:
    if not url or DEEZER_EMPTY_PICTURE_HASH in url:
        return []
    return [{"#text": url, "size": "extralarge"}]


def _search_via_deezer(params: dict):
    method = params["method"]
    limit = int(params.get("limit", 10))
    if method == "track.search":
        track = params.get("track", "")
        artist = (params.get("artist") or "").strip()
        items = []
        # Deezer는 검색어 일치도 순이라 무명 동명곡이 앞에 오고 유명곡("하루하루" 빅뱅)이 밀림 —
        # 후보를 넉넉히 받아 Deezer 인기 점수(rank) 내림차순으로 다시 정렬한 뒤 limit개만 사용
        fetch = min(max(limit * 3, 25), 50)
        if artist:
            items = _deezer_get(DEEZER_TRACK_SEARCH_URL, f'artist:"{artist}" track:"{track}"', fetch)
            if not items:
                # Deezer는 아티스트 표기가 달라("Baek Yerin" ↔ "Yerin Baek", 한글 등록) 정확 검색이 자주 비므로
                # 느슨하게 재검색하되, 엉뚱한 곡("IU eight" → Creed의 "I'm Eighteen")이 잡히지 않게 검증함:
                # 아티스트 이름이 (어순 무시) 비슷하거나, 곡명이 거의 같을 때만 통과
                loose = _deezer_get(DEEZER_TRACK_SEARCH_URL, f"{artist} {track}".strip(), fetch)
                want_artist, want_title = artist.lower(), track.lower()
                items = [
                    it for it in loose
                    if fuzz.token_sort_ratio(((it.get("artist") or {}).get("name") or "").lower(), want_artist) >= 70
                    or fuzz.token_sort_ratio((it.get("title_short") or it.get("title") or "").lower(), want_title) >= 85
                ]
        else:
            items = _deezer_get(DEEZER_TRACK_SEARCH_URL, track.strip(), fetch)
        if artist:
            items = items[:limit]  # 곡+아티스트 지정 검색은 Deezer의 일치도 순서를 그대로(인기순으로 섞으면 엉뚱한 인기곡이 앞섬)
        else:
            items = sorted(items, key=lambda it: it.get("rank") or 0, reverse=True)[:limit]
        tracks = [
            {
                "name": it.get("title_short") or it.get("title") or "",
                "artist": (it.get("artist") or {}).get("name", ""),
                "listeners": str(it.get("rank") or 0),  # Deezer 인기 점수(청취자 수 대신 정렬용)
                "url": it.get("link"),
                "image": _deezer_image_list((it.get("album") or {}).get("cover_xl")),
            }
            for it in items
            if it.get("title")
        ]
        return {"results": {"trackmatches": {"track": tracks}}}
    artists = [
        {
            "name": it.get("name", ""),
            "mbid": "",
            "listeners": str(it.get("nb_fan") or 0),
            "url": it.get("link"),
            "image": _deezer_image_list(it.get("picture_xl")),
        }
        for it in _deezer_get(DEEZER_ARTIST_SEARCH_URL, params.get("artist", ""), limit)
        if it.get("name")
    ]
    return {"results": {"artistmatches": {"artist": artists}}}


def lastfm_get(params: dict):
    """Last.fm API 공통 호출 헬퍼. OAuth 없이 api_key만 있으면 read 메서드 사용 가능.

    (속도 개선, 2026-10-04) "무드 곡 불러오는 데 30초나 걸린다"는 제보로 원인을 추적하다가,
    이 함수가 파일 안 다른 requests.get 호출들(iTunes/유튜브/LRCLIB 등은 전부 timeout=3~5초)과
    달리 타임아웃이 아예 없었던 걸 발견 — Last.fm이 순간적으로 느려지면 이 호출 하나가 수십 초를
    그냥 먹어버릴 수 있고, discover_by_mood 경로에서 tag.getTopTracks/_resolve_curated_tracks(큐레이션
    보충)의 track.search가 전부 이 함수를 거치므로 체감 지연의 실제 범인일 가능성이 가장 높음.
    타임아웃/연결 실패를 기존 "Last.fm API 요청 실패"와 같은 HTTPException으로 변환해서, 이미
    HTTPException만 잡고 있던 호출부(예: _resolve_single_curated_track)들이 그대로 정상 동작하게 함.
    """
    if SEARCH_VIA_DEEZER and params.get("method") in ("track.search", "artist.search"):
        return _search_via_deezer(params)
    # (2026-11-18) 로그에 요청 파라미터를 찍을 때 api_key가 평문으로 같이 출력되던 문제 — 로그용 사본에선 키를 뺌
    log_params = {**params, "format": "json"}
    params = {
        **params,
        "api_key": LASTFM_API_KEY,
        "format": "json",
    }
    try:
        res = requests.get(LASTFM_BASE_URL, params=params, timeout=5)
    except requests.exceptions.RequestException as e:
        print(f"[lastfm] 요청 타임아웃/연결 실패 params={log_params}: {e}")
        raise HTTPException(status_code=504, detail="Last.fm API 응답 지연")
    if res.status_code != 200:
        print(f"[lastfm] 요청 실패 ({res.status_code}) params={log_params}: {res.text[:200]}")
        raise HTTPException(status_code=res.status_code, detail="Last.fm API 요청 실패")
    # Last.fm 응답이 charset을 안 알려줘서 requests가 인코딩을 잘못 추측하는 경우가 있음 -> UTF-8로 고정
    res.encoding = "utf-8"
    data = res.json()
    if "error" in data:
        # "국내 인기 차트" 행이 화면에서 통째로 안 뜨는 문제를 진단하기 위해 추가.
        # geo.getTopTracks에 country 값이 Last.fm이 인식 못 하는 국가명이면 여기서 에러가 나는데,
        # 프론트는 .catch()로 조용히 빈 배열 처리하니 백엔드 터미널에 안 찍히면 원인을 알 방법이 없었음.
        print(f"[lastfm] API 오류 params={log_params}: {data}")
        raise HTTPException(status_code=400, detail=data.get("message", "Last.fm API 오류"))
    return data


LASTFM_PLACEHOLDER_HASH = "2a96cbd8b46e442fc41c2b86b821562f"

TOPIC_SUFFIX_PATTERN = re.compile(r"\s*[-–]\s*Topic\s*$", re.IGNORECASE)


def _clean_artist_name(name: str) -> str:
    """
    유튜브가 공식 채널 없는 아티스트에게 자동으로 만들어주는 "아티스트명 - Topic" 채널 이름이,
    Last.fm 쪽 크라우드소싱 데이터에도(특히 케이팝) 그대로 아티스트명으로 잘못 들어간 경우가
    실사용 중 발견됨(예: "aespa - Topic", "IVE - Topic") — 화면에 그대로 노출되고, 이 이름으로
    iTunes 이미지 검색을 하면 매칭이 안 돼서 카드 썸네일이 빈 음표 아이콘으로 뜨는 원인도 됐음.
    Last.fm 응답이든 유튜브 채널명이든, 아티스트명을 쓰는 모든 자리에서 이 접미사를 제거함.
    """
    if not name:
        return name
    return TOPIC_SUFFIX_PATTERN.sub("", name).strip()


def best_image(images: list) -> Optional[str]:
    """
    Last.fm 이미지 배열에서 가장 큰 이미지를 골라 반환.
    주의: 실제 이미지가 없을 때 Last.fm은 빈 문자열이 아니라 자체 기본 플레이스홀더
    이미지(회색 별 아이콘) URL을 내려줌. 이 URL은 파일명 해시가 항상 고정돼있어서
    ("2a96cbd8b46e442fc41c2b86b821562f"), 이걸 걸러내지 않으면 "이미지가 있다"고
    착각해서 iTunes 폴백으로 넘어가지 않는 문제가 있었음.
    """
    if not images:
        return None
    for img in reversed(images):
        url = img.get("#text")
        if url and LASTFM_PLACEHOLDER_HASH not in url:
            return url
    return None


def fetch_itunes_artwork(artist_name: str, track_name: str) -> Optional[str]:
    """
    Last.fm은 몇 년 전부터 '트랙(곡)' 단위 앨범 이미지를 거의 안 줌 (아티스트 이미지는 있어도
    곡 커버는 라이선스 문제로 빠진 케이스가 대부분). 그래서 Apple의 iTunes Search API(키 불필요, 무료)로
    같은 아티스트+곡명을 검색해서 앨범 커버를 보완해온다.
    """
    try:
        res = requests.get(
            "https://itunes.apple.com/search",
            params={"term": f"{artist_name} {track_name}", "entity": "song", "limit": 1},
            timeout=3,
        )
        if res.status_code != 200:
            print(f"[itunes] {artist_name} - {track_name}: 상태코드 {res.status_code}")
            return None
        results = res.json().get("results", [])
        if not results:
            print(f"[itunes] {artist_name} - {track_name}: 검색 결과 없음")
            return None
        artwork = results[0].get("artworkUrl100")
        if not artwork:
            print(f"[itunes] {artist_name} - {track_name}: artworkUrl100 없음")
            return None
        # iTunes가 기본으로 주는 100x100 썸네일 대신 더 큰 해상도로 교체
        return artwork.replace("100x100bb", "600x600bb")
    except Exception as e:
        # 이미지 보완은 부가 기능 — 실패해도 트랙 자체는 그대로 보여줘야 함 (장애 격리)
        print(f"[itunes] {artist_name} - {track_name}: 예외 발생 - {e}")
        return None


DEEZER_TRACK_SEARCH_URL = "https://api.deezer.com/search/track"


def _name_keys(name: str) -> list:
    """비교용 이름 조각들 — "A2O & A2O LITE", "ILLIT (아일릿)"처럼 여러 표기가 섞인 이름을 나눠서
    각각 비교함. 0/o는 같은 글자로 봄("A20 LITE"로 잘못 적힌 "A2O LITE" 같은 경우)."""
    parts = re.split(r"\(|\)|&|,|\bfeat\.?|\bx\b|\bwith\b", name.lower())
    keys = [re.sub(r"[^0-9a-z가-힣]", "", p).replace("0", "o") for p in parts + [name.lower()]]
    return [k for k in keys if k]


def _deezer_artist_matches(requested: str, found: str) -> bool:
    req_keys, found_keys = _name_keys(requested), _name_keys(found)
    for a in req_keys:
        for b in found_keys:
            short, long_ = sorted((a, b), key=len)
            if len(short) >= 2 and long_.startswith(short):
                return True
            if fuzz.ratio(a, b) >= 80:
                return True
    return False


def _has_hangul(s: str) -> bool:
    return bool(re.search(r"[가-힣]", s))


def _deezer_search_first_track(artist_name: str, track_name: str) -> Optional[dict]:
    try:
        res = requests.get(
            DEEZER_TRACK_SEARCH_URL, params={"q": f"{artist_name} {track_name}", "limit": 1}, timeout=4
        )
        if res.status_code != 200:
            print(f"[deezer-track] {artist_name} - {track_name}: 상태코드 {res.status_code}")
            return None
        items = res.json().get("data") or []
    except Exception as e:
        print(f"[deezer-track] {artist_name} - {track_name}: 예외 - {e}")
        return None
    return items[0] if items else None


def deezer_official_artist_name(artist_name: str) -> Optional[str]:
    """한글 아티스트명("리센느") -> Deezer 공식명("RESCENE"). 곡 검색은 한글명으로 안 되지만
    아티스트 검색은 한글로도 잘 매칭돼서, 공식명을 얻어 곡 검색을 다시 하는 데 씀."""
    cache_key = f"deezer-artist-name:v1:{artist_name.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached.get("name")
    try:
        res = requests.get(DEEZER_ARTIST_SEARCH_URL, params={"q": artist_name, "limit": 1}, timeout=4)
        if res.status_code != 200:
            print(f"[deezer-artist-name] {artist_name}: 상태코드 {res.status_code}")
            return None
        items = res.json().get("data") or []
    except Exception as e:
        print(f"[deezer-artist-name] {artist_name}: 예외 - {e}")
        return None
    name = items[0].get("name", "").strip() if items else None
    ttl = TRACK_IMAGE_CACHE_TTL_SECONDS if name else TRACK_IMAGE_NEGATIVE_CACHE_TTL_SECONDS
    set_cached(cache_key, {"name": name}, ttl=ttl)
    return name or None


def fetch_deezer_track_cover(artist_name: str, track_name: str) -> Optional[str]:
    """
    iTunes·Last.fm 다음의 3순위 곡 이미지. iTunes가 429/403으로 거절할 때가 잦아서 추가함.
    Deezer는 한글 아티스트명("리센느")으로는 곡 검색이 거의 안 돼서, 그럴 땐 아티스트 검색으로
    공식명("RESCENE")을 얻어 한 번 더 검색함. 결과 1위가 다른 가수의 같은 제목 곡("TWS plot twist"
    -> Med "The Plot Twist")일 때가 있어서 아티스트·제목을 확인함.
    """
    item = _deezer_search_first_track(artist_name, track_name)
    if item:
        url = _deezer_cover_if_match(item, artist_name, track_name)
        if url:
            return url
    if _has_hangul(artist_name) or not item:
        official = deezer_official_artist_name(artist_name)
        if official and official.lower() != artist_name.lower().strip():
            retry = _deezer_search_first_track(official, track_name)
            if retry:
                return _deezer_cover_if_match(retry, official, track_name)
    return None


def _deezer_cover_if_match(item: dict, artist_name: str, track_name: str) -> Optional[str]:
    found_artist = item.get("artist", {}).get("name", "")
    found_title = item.get("title", "")
    title_score = fuzz.partial_ratio(found_title.lower(), track_name.lower())
    if _deezer_artist_matches(artist_name, found_artist):
        ok = title_score >= 60
    elif _has_hangul(artist_name) != _has_hangul(found_artist):
        # 한글/영문 표기가 달라 이름 비교가 안 되는 경우("리센느" vs "RESCENE")는 제목이 거의 같을 때만 인정
        ok = title_score >= 90
    else:
        ok = False
    if not ok:
        print(f"[deezer-track] {artist_name} - {track_name}: 불일치로 버림({found_artist} - {found_title})")
        return None
    url = item.get("album", {}).get("cover_big")
    # 커버가 없는 앨범은 해시 자리가 빈 기본 이미지 주소(".../cover//500x500...")를 줌
    if not url or "/cover//" in url:
        return None
    return url


def fetch_itunes_artist_artwork(artist_name: str) -> Optional[str]:
    """
    "인기 아티스트" 카드용 이미지 보완. Last.fm은 아티스트 프로필 이미지를 몇 년 전부터
    거의 안 주고(대부분 빈 배열), iTunes Search API도 아티스트 자체의 인물 사진은 안 줌
    (entity=musicArtist 응답엔 이미지 필드가 아예 없음) — 그래서 그 아티스트의 대표 앨범
    커버(entity=album, 첫 번째 결과)를 대신 보여주는 절충안을 씀. 엄밀히는 "얼굴 사진"이
    아니라 "대표작 커버"라는 한계가 있지만, 빈 회색 원보다는 훨씬 낫다는 판단.
    """
    try:
        res = requests.get(
            "https://itunes.apple.com/search",
            params={"term": artist_name, "entity": "album", "limit": 1},
            timeout=3,
        )
        if res.status_code != 200:
            return None
        results = res.json().get("results", [])
        if not results:
            return None
        artwork = results[0].get("artworkUrl100")
        if not artwork:
            return None
        return artwork.replace("100x100bb", "600x600bb")
    except Exception as e:
        print(f"[itunes] 아티스트 이미지 조회 실패 ({artist_name}): {e}")
        return None


TRACK_IMAGE_CACHE_TTL_SECONDS = 60 * 60 * 24 * 30  # 30일 — 앨범 커버는 사실상 안 바뀌니 길게 캐싱
# (§51) 이미지를 못 찾은 경우("url": None)까지 30일 캐싱해버리면, iTunes 요청 폭주로 한 번
# 실패한 게 그대로 한 달 동안 "이 곡은 이미지 없음"으로 굳어버리는 부작용이 있었음(아래 §51 참고).
# 실패는 짧게만 캐싱해서 곧 재시도되게 함.
TRACK_IMAGE_NEGATIVE_CACHE_TTL_SECONDS = 60 * 30  # 30분


def _track_image_cache_key(artist_name: str, track_name: str) -> str:
    # v3: Deezer를 3순위로 추가(iTunes가 429/403으로 거절하고 Last.fm에도 없을 때 빈 이미지가 많았음)
    # v4: 한글 아티스트명이면 Deezer 공식명으로 곡 검색을 한 번 더 함
    return f"track-image:v4:{artist_name.lower().strip()}:{track_name.lower().strip()}"


def cached_track_image(artist_name: str, track_name: str) -> Optional[str]:
    """(2026-11-18) 캐시에 있는 곡 이미지만 돌려줌 — 외부 호출 없음(별칭표 즉시 응답용)."""
    return (get_cached(_track_image_cache_key(artist_name, track_name)) or {}).get("url")


def resolve_track_image(artist_name: str, track_name: str, images: list) -> Optional[str]:
    """
    "카드 이미지가 그냥 가수 프로필 사진처럼 보인다"는 피드백으로 우선순위를 바꿈 — 원래는
    Last.fm 이미지를 먼저 쓰고 없을 때만 iTunes로 보완했는데, Last.fm의 이미지 배열은 실제로는
    특정 싱글/앨범 커버가 아니라 그 아티스트의 범용 프로모 사진인 경우가 많음(크라우드소싱이라
    곡 단위로 정확한 커버를 안 붙여둔 게 대부분). 반면 iTunes Search API는 검색어에 맞는 실제
    발매 커버를 주는 경우가 훨씬 많아서, iTunes를 먼저 시도하고 실패할 때만 Last.fm으로 폴백함.

    (§48) iTunes Search API는 비공식적으로 짧은 시간에 너무 많이 부르면 응답이 비거나 느려지는
    사례가 실제로 있었음 — "다음 트랙" 큐처럼 한 번의 요청에서 후보 수십 곡의 이미지를 한꺼번에
    조회하면, 앞쪽 몇 곡은 이미지가 뜨는데 뒤쪽으로 갈수록 이미지가 안 뜨는 패턴이 관찰됨(요청
    순서상 나중에 불린 곡들이 몰려서 걸린 것으로 추정). 같은 곡은 검색/차트/추천/무드/다음 트랙
    큐 등 여러 엔드포인트에서 반복해서 조회되는 경우가 많으므로, 한 번 찾은 이미지는 Redis에
    캐싱해서 재사용 — 같은 곡을 다시 조회할 땐 iTunes를 아예 안 부르게 됨.
    """
    cache_key = _track_image_cache_key(artist_name, track_name)
    cached = get_cached(cache_key)
    if cached is not None:
        return cached.get("url")

    itunes_image = fetch_itunes_artwork(artist_name, track_name)
    image = itunes_image or best_image(images) or fetch_deezer_track_cover(artist_name, track_name)
    # 곡 커버를 끝내 못 구했으면 음표 아이콘 대신 그 아티스트의 Deezer 사진을 대신 보여줌.
    # (resolve_artist_image는 내부에서 곡 이미지를 다시 부르므로 순환을 피하려고 Deezer 사진만 직접 조회)
    used_artist_photo = False
    if not image:
        pic_key = f"deezer-artist-pic:v1:{artist_name.lower().strip()}"
        pic_cached = get_cached(pic_key)
        if pic_cached is not None:
            image = pic_cached.get("url")
        else:
            image = fetch_deezer_artist_picture(artist_name)
            # 같은 아티스트의 곡 여러 개가 한꺼번에 조회돼도 Deezer를 한 번만 부르게 캐싱
            set_cached(pic_key, {"url": image},
                       ttl=TRACK_IMAGE_CACHE_TTL_SECONDS if image else TRACK_IMAGE_NEGATIVE_CACHE_TTL_SECONDS)
        used_artist_photo = bool(image)
    # (§51) 찾았을 때만 길게(30일) 캐싱하고, 못 찾았을 때는 짧게(30분)만 캐싱 — iTunes 호출이
    # 몰려서 일시적으로 실패한 것뿐인데 그걸 "이 곡은 이미지가 없다"고 한 달씩 확정 지어버리면
    # 안 되기 때문. BLACKPINK/Lisa/JISOO처럼 이미지가 확실히 있어야 할 메이저 아티스트 곡들이
    # 그룹째로 이미지가 안 뜨는 걸 발견해서 원인을 추적하다가 찾음 — 캐싱을 추가한 직후 iTunes
    # 요청이 몰렸던 시점에 실패한 결과가 그대로 30일 캐싱되어 버렸던 것.
    if used_artist_photo:
        # 아티스트 사진은 진짜 앨범 커버가 아니므로 짧게(6시간)만 캐싱 — iTunes가 풀리면 곧 진짜 커버로 교체됨
        ttl = 60 * 60 * 6
    else:
        ttl = TRACK_IMAGE_CACHE_TTL_SECONDS if image else TRACK_IMAGE_NEGATIVE_CACHE_TTL_SECONDS
    set_cached(cache_key, {"url": image}, ttl=ttl)
    return image


def track_image(track: dict) -> Optional[str]:
    # artist.getTopTracks/tag.getTopTracks 같은 대부분의 Last.fm 응답은 track["artist"]가
    # {"name": ...} 형태의 dict인데, track.search만 예외적으로 문자열을 줘서 별도 처리(resolve_track_image)로 분리함.
    # "- Topic" 접미사(_clean_artist_name)를 먼저 걷어내야 iTunes 검색 매칭률이 올라감.
    artist_name = _clean_artist_name(track["artist"]["name"])
    return resolve_track_image(artist_name, track["name"], track.get("image", []))


@app.get("/")
def root():
    return {"message": "Unbeat API 실행 중 (Last.fm 기반)"}


# 헬스체크/업타임 모니터링 전용. DB·Redis·외부 API를 전혀 건드리지 않고 프로세스가 살아있으면
# 즉시 200을 반환 — playlist-service의 /healthz(HealthController)와 같은 취지.
@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok"}


@app.get("/track-image")
def get_track_image(artist: str, track: str):
    """보관함의 즐겨찾기/재생목록 곡처럼 이미지 없이 저장된 곡을 열 때 프론트가 한 곡씩 물어봄.
    순서는 resolve_track_image 그대로(iTunes -> Last.fm -> Deezer -> 아티스트 사진)이고 결과도 거기서 캐싱됨."""
    return {"image": resolve_track_image(_clean_artist_name(artist), track, [])}


@app.get("/auth/me")
def auth_me(authorization: Optional[str] = Header(default=None)):
    """
    로그인 연동(ROADMAP 5-2) 확인용 엔드포인트. 프론트가 로그인 후 이걸 호출해서 토큰이
    실제로 백엔드에서 검증되는지 확인할 수 있음 — 나중에 게이미피케이션 등 "로그인 필수"
    기능이 생기면 여기 쓰인 것과 같은 get_user_from_auth_header() 패턴을 재사용하면 됨.
    로그인은 선택 기능이라 토큰이 없어도 401이 아니라 "로그인 안 함" 응답을 줌.
    """
    user = get_user_from_auth_header(authorization)
    if not user:
        return {"logged_in": False}
    return {"logged_in": True, **user}


DEEZER_ARTIST_SEARCH_URL = "https://api.deezer.com/search/artist"


def _deezer_artist_search(query: str, limit: int = 1) -> Optional[list]:
    """Deezer 아티스트 검색(키 불필요). 실패(상태코드/네트워크/타임아웃 4초)면 None, 결과 없음이면 []."""
    try:
        res = requests.get(DEEZER_ARTIST_SEARCH_URL, params={"q": query, "limit": limit}, timeout=4)
        if res.status_code != 200:
            print(f"[deezer-artist] {query}: 상태코드 {res.status_code}")
            return None
        return res.json().get("data") or []
    except Exception as e:
        print(f"[deezer-artist] {query}: 예외 - {e}")
        return None


def _deezer_picture(item: dict) -> Optional[str]:
    url = (item or {}).get("picture_big")
    # 사진이 없는 아티스트는 해시 자리가 빈 기본 이미지 주소(".../artist//500x500...")를 줌
    if not url or "/artist//" in url:
        return None
    return url


def fetch_deezer_artist_picture(artist_name: str) -> Optional[str]:
    """
    Last.fm엔 아티스트 사진이 거의 없어서 Deezer 공개 API(키 불필요)의 아티스트 사진을 씀.
    예전엔 유튜브 채널 프로필 이미지를 썼는데 search.list가 호출당 쿼터 100이라 교체함.
    "빅뱅"->BIGBANG, "아일릿"->ILLIT처럼 한글 검색어도 맞는 아티스트로 매칭되는 걸 확인함.
    """
    items = _deezer_artist_search(artist_name, limit=1)
    return _deezer_picture(items[0]) if items else None


def fetch_top_track_cover(artist_name: str) -> Optional[str]:
    """Deezer에서 사진을 못 찾았을 때의 대체 이미지 — 그 아티스트 인기곡 1위의 앨범 커버."""
    try:
        data = lastfm_get({"method": "artist.getTopTracks", "artist": artist_name, "limit": 1})
        tracks = data.get("toptracks", {}).get("track", [])
    except HTTPException:
        return None
    return track_image(tracks[0]) if tracks else None


def _artist_image_cache_key(artist_name: str) -> str:
    return f"artist-image:v2:{artist_name.lower().strip()}"


def cached_artist_image(artist_name: str) -> Optional[str]:
    """(2026-11-18) 캐시에 있는 아티스트 이미지만 돌려줌 — 외부 호출 없음(별칭표 즉시 응답용)."""
    return (get_cached(_artist_image_cache_key(artist_name)) or {}).get("url")


def resolve_artist_image(artist_name: str) -> Optional[str]:
    # 찾았을 때만 30일, 못 찾았을 때는 30분만 캐싱(§51과 같은 이유 — 일시적 실패가 굳지 않게)
    cache_key = _artist_image_cache_key(artist_name)
    cached = get_cached(cache_key)
    if cached is not None:
        return cached.get("url")
    image = fetch_deezer_artist_picture(artist_name) or fetch_top_track_cover(artist_name)
    ttl = TRACK_IMAGE_CACHE_TTL_SECONDS if image else TRACK_IMAGE_NEGATIVE_CACHE_TTL_SECONDS
    set_cached(cache_key, {"url": image}, ttl=ttl)
    return image


def _fill_artist_images(artists: list) -> None:
    """검색 결과 아티스트 중 사진이 없는 항목을 Deezer 사진(실패 시 인기곡 앨범 커버)으로 채움(제자리 수정)."""
    targets = [a for a in artists[:5] if not a.get("image")]
    if not targets:
        return
    with ThreadPoolExecutor(max_workers=5) as executor:
        images = list(executor.map(lambda a: resolve_artist_image(a["name"]), targets))
    for a, img in zip(targets, images):
        if img:
            a["image"] = img


@app.get("/search-artist")
def search_artist(artist_name: str, x_session_id: Optional[str] = Header(default=None)):
    cache_key = f"search-artist:v4:{artist_name.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        if x_session_id:
            log_event(x_session_id, "search", artist_name, result_count=len(cached["artists"]))
        return {**cached, "cached": True}

    data = lastfm_get({
        "method": "artist.search",
        "artist": artist_name,
        "limit": 5,
    })
    matches = data.get("results", {}).get("artistmatches", {}).get("artist", [])
    artists = [
        {
            "name": item["name"],
            "mbid": item.get("mbid"),
            "image": best_image(item.get("image", [])),
            "listeners": item.get("listeners"),
        }
        for item in matches
    ]

    # 사진이 없는 아티스트는 Deezer 사진(실패 시 인기곡 1위 앨범 커버)으로 채움
    targets = [a for a in artists if not a["image"]]
    if targets:
        with ThreadPoolExecutor(max_workers=5) as executor:
            thumbs = list(executor.map(lambda a: resolve_artist_image(a["name"]), targets))
        for a, t in zip(targets, thumbs):
            if t:
                a["image"] = t

    result = {"artists": artists}
    set_cached(cache_key, result)

    if x_session_id:
        log_event(x_session_id, "search", artist_name, result_count=len(artists))

    return {**result, "cached": False}


@app.get("/search-suggest")
def search_suggest(q: str):
    """
    검색창에 한 글자씩 칠 때마다 보여줄 자동완성 후보(유튜브 뮤직 검색창처럼 "numb"만 쳐도
    "Numb Little Bug" 같은 후보가 뜨게 해달라는 요청으로 추가). 기존 /search는 오타 교정,
    AI 추측, 유튜브 폴백에 iTunes 이미지 리졸브까지 포함된 "정확한 최종 결과"용이라 매
    키 입력마다 부르기엔 너무 무겁고 느림 — 그래서 이미지 리졸브 없이 이름만 빠르게 주는
    가벼운 전용 엔드포인트로 분리함. 세션 로그(log_event)도 실제 검색이 아니라 타이핑
    중간값이라 남기지 않음(/search가 최종 제출 시 이미 남김).
    """
    trimmed = q.strip()
    if len(trimmed) < 2:
        return {"tracks": [], "artists": []}

    # 후보 목록은 최신성보다 응답 속도가 중요하고, 같은 접두어를 여러 사용자가 반복 입력할
    # 가능성이 높아서(예: "아이" -> "아이유") /search(1시간)보다 훨씬 긴 TTL을 씀.
    # v2(2026-12-18): Deezer 전환 + 별칭표 후보 합치기 — 예전(Last.fm 실패/Deezer 단독) 캐시 결과를 쓰지 않게 버전 올림
    cache_key = f"search-suggest:v3:{trimmed.lower()}"
    cached = get_cached(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    # (2026-12-18) 외부 검색(Deezer)은 곡이 로마자 제목("Haru Haru")으로만 등록된 경우 한글 접두어로 못 찾음 —
    # 별칭표(한글 제목/아티스트 별칭 포함)에서 먼저 후보를 뽑아 맨 앞에 두고, 외부 검색 결과를 뒤에 붙임.
    catalog_tracks = _catalog_suggest_tracks(trimmed, limit=4)

    external_ok = True
    tracks, artists = [], []
    try:
        track_data = lastfm_get({"method": "track.search", "track": trimmed, "limit": 8})
        track_matches = track_data.get("results", {}).get("trackmatches", {}).get("track", [])
        tracks = [
            {"name": item["name"], "artist": _clean_artist_name(item.get("artist", ""))}
            for item in track_matches
            if not _is_junk_track_match(item)
        ]

        artist_data = lastfm_get({"method": "artist.search", "artist": trimmed, "limit": 5})
        artist_matches = artist_data.get("results", {}).get("artistmatches", {}).get("artist", [])
        artists = [item["name"] for item in artist_matches if not _is_junk_artist_match(item)][:4]
    except HTTPException:
        # 외부 검색이 실패해도 별칭표 후보는 보여줌(실패 결과는 캐시하지 않음)
        external_ok = False

    # Deezer는 퍼지 매칭이라 검색어와 글자가 안 겹치는 결과("하루하" → 아티스트 "하루틈"의 다른 곡)도 줌 —
    # 자동완성은 입력한 글자가 제목/아티스트에 실제로 들어 있는 것만 남김(공백·대소문자·기호는 무시)
    qkey = normalize_key(trimmed)
    seen = {(normalize_key(t["name"]), normalize_key(t["artist"])) for t in catalog_tracks}
    merged = list(catalog_tracks)
    for t in tracks:
        key = (normalize_key(t["name"]), normalize_key(t["artist"]))
        if qkey not in key[0] and qkey not in key[1] and qkey not in (key[1] + key[0]):
            continue  # 제목 / 아티스트 / "아티스트 제목" 어디에도 입력 글자가 없으면 제외
        if key not in seen:
            seen.add(key)
            merged.append(t)
    tracks = merged[:6]

    result = {"tracks": tracks, "artists": artists}
    if external_ok:
        set_cached(cache_key, result, ttl=60 * 60 * 6)
    return {**result, "cached": False}


def normalize_key(s: str) -> str:
    return ALIAS_CATALOG_NORMALIZE(s or "")


def _catalog_suggest_tracks(q: str, limit: int = 4) -> list:
    """별칭표 곡 중 제목(한글/영문) 또는 '아티스트 + 제목'이 검색어로 시작하는 곡을 청취자 수 순으로 반환."""
    key = normalize_key(q)
    if len(key) < 2:
        return []
    scored = []
    for t in ALIAS_CATALOG.tracks.values():
        artist = ALIAS_CATALOG.display_name(t["artist_id"])
        titles = [x for x in (t.get("ko_title"), t.get("title")) if x]
        names = titles + [f"{artist} {x}" for x in titles]
        if any(normalize_key(n).startswith(key) for n in names):
            try:
                listeners = int(t.get("listeners") or 0)
            except (TypeError, ValueError):
                listeners = 0
            scored.append((listeners, {"name": t.get("ko_title") or t["title"], "artist": artist}))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:limit]]


def _search_exact_pick(q: str, artist: str, x_session_id: Optional[str]):
    """자동완성에서 "곡 + 아티스트" 후보를 직접 골랐을 때의 검색 — 곡명만으로 /search를 돌리면
    같은 제목의 다른 곡(예: "Meteor" 수십 개)과 이름이 비슷한 엉뚱한 아티스트가 훨씬 많이 떠서,
    사용자가 고른 바로 그 곡이 묻혔음(2026-10-22 피드백). 아티스트까지 넘겨서 그 곡을 맨 앞에,
    아티스트 카드는 그 아티스트 하나를 맨 앞에 둠."""
    cache_key = f"search-pick:v4:{artist.lower().strip()}:{q.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        if x_session_id:
            log_event(x_session_id, "search", q, result_count=len(cached["artists"]) + len(cached["tracks"]))
            push_search_history(x_session_id, q, image=_first_search_thumbnail(cached["artists"], cached["tracks"]))
        return {**cached, "cached": True}

    executor = ThreadPoolExecutor(max_workers=1)
    artist_future = executor.submit(lastfm_get, {"method": "artist.search", "artist": artist, "limit": 5})
    executor.shutdown(wait=False)
    track_data = lastfm_get({"method": "track.search", "track": q, "artist": artist, "limit": 10})
    tracks = _build_track_results(track_data.get("results", {}).get("trackmatches", {}).get("track", []))

    def _norm(s: str) -> str:
        return re.sub(r"[^0-9a-z가-힣]", "", (s or "").lower())

    want_artist = _norm(artist)
    want_name = _norm(q)

    def _is_exact(t: dict) -> bool:
        # 한글 보완이 붙으면 "한글 (원제)"로 바뀌므로 원제/보완 둘 다 포함 여부로 판단
        same_artist = want_artist and (want_artist in _norm(t.get("artist", "")) or _norm(t.get("artist", "")) in want_artist)
        same_name = want_name and want_name in _norm(t.get("name", ""))
        return bool(same_artist and same_name)

    exact = [t for t in tracks if _is_exact(t)]
    rest = [t for t in tracks if not _is_exact(t) and want_artist and want_artist in _norm(t.get("artist", ""))]
    tracks = exact + rest or tracks  # 하나도 안 맞으면 원래 결과 그대로

    try:
        artist_matches = artist_future.result().get("results", {}).get("artistmatches", {}).get("artist", [])
    except HTTPException:
        artist_matches = []
    artists = _build_artist_results(artist_matches)
    artists.sort(key=lambda a: 0 if _norm(a["name"]) == want_artist else 1)
    artists = artists[:1] if artists and _norm(artists[0]["name"]) == want_artist else artists

    _fill_artist_images(artists)

    result = {
        "artists": artists,
        "tracks": tracks,
        "tagTracks": [],
        "correctedArtistName": None,
        "aiGuessedQuery": None,
        "youtubeFallbackUsed": False,
    }
    set_cached(cache_key, result)
    if x_session_id:
        log_event(x_session_id, "search", q, result_count=len(artists) + len(tracks))
        push_search_history(x_session_id, q, image=_first_search_thumbnail(artists, tracks))
    return {**result, "cached": False}


# ---------------------------------------------------------------------------------------------
# (한글 검색 개선, 2026-11-16) 보조 검색 소스
# Last.fm은 스크로블 기반이라 "메테오"(창모 METEOR의 한글 발음)처럼 한글 표기로 찾는 곡을 못 찾음.
# 실측(검색어 10개): iTunes Search API는 키 없이 쓸 수 있고, 기본(US) 스토어의 entity=song이 한글
# 별칭까지 색인하고 있어서 메테오→CHANGMO "METEOR", 체포하겠어→ILLIT "You're Under Arrest",
# 얼음들→AKMU "Melted", 빌었어→CHANGMO "wish"를 1위로 줌. 반면 country=KR 스토어는 한국에서
# 음원 판매를 안 해서 song 검색이 항상 0건(뮤직비디오만 나옴) — 대신 KR의 musicArtist 검색은
# 메테오→CHANGMO처럼 아티스트를 잘 줌. Deezer는 한글 제목이 정확히 같을 때만 맞고(아름다워 O)
# 발음 표기(메테오 X, 체포하겠어 X)는 못 찾아서, iTunes가 429 등으로 막혔을 때의 예비로만 씀.
# 호출 비용 통제: 한글 검색어 + Last.fm 결과가 "부실"할 때만 부르고, 검색어 단위로 6시간 캐싱.
# iTunes가 429를 주면 1분간 iTunes 호출을 멈춤(resolve_track_image의 이미지 조회와 같은 한도를 공유하므로).
AUX_SEARCH_CACHE_TTL_SECONDS = 60 * 60 * 6
AUX_SEARCH_NEGATIVE_CACHE_TTL_SECONDS = 60 * 30
ITUNES_COOLDOWN_KEY = "itunes-search-cooldown"
ITUNES_COOLDOWN_SECONDS = 60
AUX_TRACK_LIMIT = 6
AUX_MIN_TRACKS = 3  # 한글 검색어인데 Last.fm 곡이 이보다 적으면 "부실"로 봄
# 노래방/MR 반주 음원은 원곡을 찾는 검색에 방해만 됨(빌었어 → "모두의MR", "KY Noraebang")
AUX_JUNK_ARTIST_PATTERN = re.compile(r"noraebang|karaoke|노래방|\bMR\b|모두의MR|tj media", re.IGNORECASE)
AUX_JUNK_TITLE_PATTERN = re.compile(r"\binst(rumental)?\b|\bMR\b|karaoke|노래방", re.IGNORECASE)


def _norm_key(s: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", (s or "").lower())


def _strip_paren(s: str) -> str:
    """'창모 (Changmo)' -> '창모', '체포하겠어 (You're Under Arrest)' -> '체포하겠어' (괄호가 앞에만 있으면 그대로)."""
    stripped = re.sub(r"\s*[\(\[].*?[\)\]]", "", s or "").strip()
    return stripped or (s or "")


def _track_dedupe_key(track: dict) -> tuple:
    artist = _norm_key(_strip_paren(track.get("artist", ""))) or _norm_key(track.get("artist", ""))
    name = _norm_key(_strip_paren(track.get("name", ""))) or _norm_key(track.get("name", ""))
    return (artist, name)


def _dedupe_tracks(tracks: list) -> list:
    """같은 곡의 표기 변형을 하나로(앞에 온 것 유지). (2026-11-18) 버려지는 쪽의 인기 신호(청취자 수, 소스별 순위)는
    남는 쪽에 합침 — Last.fm과 iTunes에서 같은 곡을 찾았으면 두 소스 신호를 다 써서 정렬 점수를 냄."""
    kept: dict = {}
    out = []
    for t in tracks:
        key = _track_dedupe_key(t)
        prev = kept.get(key)
        if prev is None:
            kept[key] = t
            out.append(t)
            continue
        _merge_track_signals(prev, t)
    return out


def _merge_track_signals(into: dict, other: dict) -> None:
    """같은 곡으로 판단된 other의 인기 신호를 into에 합침: 소스별 순위는 더 높은 쪽, 청취자/조회수는 큰 쪽."""
    for field, total_field in (("_lastfmPos", "_lastfmTotal"), ("_itunesPos", "_itunesTotal")):
        if other.get(field) is not None and (into.get(field) is None or other[field] < into[field]):
            into[field], into[total_field] = other[field], other.get(total_field)
    if other.get("_youtubeViews") is not None and (into.get("_youtubeViews") or 0) < other["_youtubeViews"]:
        into["_youtubeViews"] = other["_youtubeViews"]
    try:
        if int(other.get("listeners") or 0) > int(into.get("listeners") or 0):
            into["listeners"] = other["listeners"]
    except (TypeError, ValueError):
        pass


def _artist_keys(name: str) -> set:
    """'ILLIT (아일릿)'은 'ILLIT'·'아일릿'과 같은 아티스트 — 전체/괄호 앞/괄호 안을 모두 키로 씀(프론트 규칙과 동일)."""
    keys = {_norm_key(name)}
    m = re.match(r"^(.*?)\s*\((.*?)\)\s*$", name or "")
    if m:
        keys |= {_norm_key(m.group(1)), _norm_key(m.group(2))}
    return {k for k in keys if k}


def _dedupe_artists(artists: list) -> list:
    seen, out = set(), []
    for a in artists:
        keys = _artist_keys(a.get("name", ""))
        if keys & seen:
            continue
        seen |= keys
        out.append(a)
    return out


def _query_in_track(query: str, track: dict) -> bool:
    """검색어가 곡 제목/아티스트에 들어있는지. 띄어쓰기로 나뉜 검색어("뉴진스 하입보이")는 각 단어가
    아티스트+제목 어딘가에 모두 있으면 포함으로 봄."""
    tokens = [_norm_key(tok) for tok in (query or "").split()]
    tokens = [tok for tok in tokens if tok]
    if not tokens:
        return False
    haystack = _norm_key(track.get("artist", "")) + "\n" + _norm_key(track.get("name", ""))
    if len(tokens) == 1:
        return tokens[0] in _norm_key(track.get("name", "")) or tokens[0] in _norm_key(track.get("artist", ""))
    return all(tok in haystack for tok in tokens)


def _korean_results_poor(q: str, artists: list, tracks: list, artist_found: bool = False) -> bool:
    """한글 검색어에 대한 Last.fm 결과가 부실한지: 곡이 AUX_MIN_TRACKS개 미만이거나, 곡 제목/아티스트에도
    아티스트 이름에도 검색어가 전혀 안 들어있으면(= 검색어와 무관한 결과뿐이면) 부실로 봄.
    artist_found: 공식 아티스트(_resolve_official_korean_artist)를 찾았으면 이름이 "RIIZE"처럼 검색어를 안 담아도
    관련 아티스트가 있는 것으로 봄."""
    if not HANGUL_PATTERN.search(q):
        return False
    if len(tracks) < AUX_MIN_TRACKS:
        return True
    relevant_track = any(_query_in_track(q, t) for t in tracks)
    relevant_artist = artist_found or any(_norm_key(q) in _norm_key(a.get("name", "")) for a in artists)
    return not (relevant_track or relevant_artist)


def _itunes_cooling_down() -> bool:
    return get_cached(ITUNES_COOLDOWN_KEY) is not None


def _itunes_search(params: dict) -> Optional[list]:
    """iTunes 검색 1회. 실패(429/네트워크)면 None, 결과 없음이면 []."""
    if _itunes_cooling_down():
        return None
    try:
        res = requests.get("https://itunes.apple.com/search", params=params, timeout=4)
    except Exception as e:
        print(f"[aux-search] iTunes 예외 {params.get('term')!r}: {e}")
        return None
    if res.status_code != 200:
        print(f"[aux-search] iTunes 상태코드 {res.status_code} {params.get('term')!r}")
        if res.status_code in (403, 429):
            set_cached(ITUNES_COOLDOWN_KEY, {"status": res.status_code}, ttl=ITUNES_COOLDOWN_SECONDS)
        return None
    try:
        return res.json().get("results", [])
    except ValueError:
        return None


def _deezer_aux_tracks(q: str) -> Optional[list]:
    """iTunes가 막혔을 때만 쓰는 예비. Deezer는 발음 표기를 못 맞추니 검색어가 제목/아티스트에
    그대로 들어있는 곡만 남김(엉뚱한 결과를 섞지 않기 위함)."""
    try:
        res = requests.get(DEEZER_TRACK_SEARCH_URL, params={"q": q, "limit": 15}, timeout=4)
        if res.status_code != 200:
            print(f"[aux-search] Deezer 상태코드 {res.status_code} {q!r}")
            return None
        items = res.json().get("data") or []
    except Exception as e:
        print(f"[aux-search] Deezer 예외 {q!r}: {e}")
        return None
    out = []
    for item in items:
        track = {
            "name": item.get("title") or "",
            "artist": _clean_artist_name((item.get("artist") or {}).get("name") or ""),
            "listeners": None,
            "url": item.get("link"),
            "image": (item.get("album") or {}).get("cover_xl") or (item.get("album") or {}).get("cover_big"),
        }
        if (track["name"] and _query_in_track(q, track) and not AUX_JUNK_ARTIST_PATTERN.search(track["artist"])
                and not AUX_JUNK_TITLE_PATTERN.search(track["name"])):
            out.append(track)
    return out


def _aux_search(q: str) -> dict:
    """보조 소스(iTunes, 막히면 Deezer)로 곡/아티스트를 찾음. 결과 형식은 /search의 tracks/artists와 동일.
    반환: {"tracks": [...], "artists": [...], "source": "itunes"|"deezer"|None}. 검색어 단위 6시간 캐싱."""
    cache_key = f"search-aux:v4:{q.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        print(f"[aux-search] '{q}' -> 캐시 재사용 (source={cached.get('source')})")
        return cached

    with ThreadPoolExecutor(max_workers=2) as executor:
        song_future = executor.submit(_itunes_search, {"term": q, "entity": "song", "limit": 12})
        artist_future = executor.submit(
            _itunes_search, {"term": q, "country": "KR", "entity": "musicArtist", "lang": "ko_kr", "limit": 5}
        )
        songs, itunes_artists = song_future.result(), artist_future.result()

    source = None
    tracks: list = []
    artists: list = []
    if songs is not None:
        source = "itunes"
        for item in songs:
            artist = _clean_artist_name(item.get("artistName") or "")
            name = item.get("trackName") or ""
            if not artist or not name or AUX_JUNK_ARTIST_PATTERN.search(artist) or AUX_JUNK_TITLE_PATTERN.search(name):
                continue
            artwork = item.get("artworkUrl100")
            tracks.append({
                "name": name,
                "artist": artist,
                "listeners": None,
                "url": item.get("trackViewUrl"),
                "image": artwork.replace("100x100bb", "600x600bb") if artwork else None,
            })
        tracks = _dedupe_tracks(tracks)
        if tracks:
            # 1위 곡과 관련된 곡만 남김(같은/피처링 아티스트이거나 검색어가 들어간 곡) — iTunes는 가사·별칭까지
            # 느슨하게 매칭해서 뒤쪽엔 무관한 곡("빌었어" → San E "Road to Success")이 섞여 옴.
            top_keys = {k for k in _artist_keys(tracks[0]["artist"]) if len(k) >= 2}
            tracks = [tracks[0]] + [
                t for t in tracks[1:]
                if _query_in_track(q, t)
                or any(k in _norm_key(t["artist"]) or k in _norm_key(t["name"]) for k in top_keys)
            ]
        tracks = tracks[:AUX_TRACK_LIMIT]
        # 아티스트는 "곡 결과 상위 3개의 아티스트로도 나온" 경우만 채택 — KR musicArtist는 별칭 매칭이라
        # 무관한 동명이인(메테오 → "Meteor Kim", "구창모")도 섞여 오기 때문. 곡 결과가 없으면 1위만 채택.
        top_song_artist_keys = set()
        for t in tracks[:3]:
            for part in re.split(r"\s*(?:&|,|feat\.?)\s*", t["artist"]):
                top_song_artist_keys |= _artist_keys(part)
        for item in (itunes_artists or [])[:5]:
            name = _clean_artist_name(item.get("artistName") or "")
            if not name or _looks_like_video_title(name):
                continue
            if (tracks and _artist_keys(name) & top_song_artist_keys) or (not tracks and not artists):
                artists.append({"name": name, "mbid": None, "image": None, "listeners": None})
        artists = _dedupe_artists(artists)[:2]
    else:
        deezer_tracks = _deezer_aux_tracks(q)
        if deezer_tracks is not None:
            source = "deezer"
            tracks = _dedupe_tracks(deezer_tracks)[:AUX_TRACK_LIMIT]

    # 신뢰 여부(신뢰하면 AI 추측(§53)/유튜브 폴백을 건너뜀):
    # - iTunes: 곡 검색이 가사·별칭까지 느슨하게 매칭해서 "댓댓" → Avril Lavigne "What the Hell"처럼 엉뚱한
    #   1위가 오기도 함. KR 아티스트 검색 결과가 1위 곡의 아티스트와 일치할 때만 신뢰(메테오 → 곡도 아티스트도
    #   CHANGMO). 아래 _aux_search_localized에서 한글 제목 보완 후 검색어가 제목에 들어가면 추가로 신뢰.
    # - Deezer(iTunes가 막혔을 때의 예비): 검색어가 들어간 커버/리믹스("뉴진스 하입보이 x 트로트 Ver.")도 섞여
    #   와서 제목이 검색어와 정확히 같은 곡이 있을 때만 신뢰.
    q_exact = _norm_key(q)
    if source == "itunes":
        trusted = bool(tracks) and bool(artists)
    else:
        trusted = any(_norm_key(_strip_paren(t["name"])) == q_exact for t in tracks)
    result = {"tracks": tracks, "artists": artists, "source": source, "trusted": trusted}
    print(f"[aux-search] '{q}' -> source={source}, trusted={trusted}, tracks={[(t['artist'], t['name']) for t in tracks]}, "
          f"artists={[a['name'] for a in artists]}")
    if source is not None:  # 429/네트워크 실패는 캐싱 안 함(§51 원칙 — 일시 장애를 굳히지 않음)
        # Deezer 결과는 iTunes가 일시적으로 막혀서 받은 대체값이라 짧게만(30분) 캐싱 — 곧 iTunes로 다시 시도
        good = (tracks or artists) and source == "itunes"
        set_cached(cache_key, result,
                   ttl=AUX_SEARCH_CACHE_TTL_SECONDS if good else AUX_SEARCH_NEGATIVE_CACHE_TTL_SECONDS)
    return result


def _aux_search_localized(q: str) -> dict:
    """_aux_search 결과에 아티스트명/제목 한글 보완을 적용("CHANGMO" -> "창모", "You're Under Arrest" ->
    "체포하겠어 (You're Under Arrest)"). 보완 전 원본을 캐싱해두고 여기서 매번 적용하는 이유: 3초 안에
    못 끝낸 한글 보완이 영문 그대로 6시간 캐시에 굳지 않게 하려고(보완 결과 자체는 ko-title/ko-artist에 캐싱됨)."""
    raw = _aux_search(q)
    tracks = _apply_korean_titles([dict(t) for t in raw["tracks"]], deadline=3.0) if raw["tracks"] else []
    artists = []
    for a in raw["artists"]:
        ko = resolve_korean_artist_name(a["name"], assume_domestic=True)
        artists.append({**a, "name": ko or a["name"]})
    trusted = raw.get("trusted", False)
    if not trusted and raw["source"] == "itunes" and tracks:
        # 1위 곡 아티스트의 곡 중에 검색어가 제목에 들어간 게 있으면(한글 제목 보완 "Melted" → "얼음들 (Melted)"
        # 포함) iTunes 매칭이 맞은 것. 다른 아티스트의 커버("뉴진스 하입보이 x 트로트 Ver.")는 근거로 안 씀.
        top_keys = _artist_keys(tracks[0]["artist"])
        trusted = any(_query_in_track(q, t) and _artist_keys(t["artist"]) & top_keys for t in tracks)
    return {"tracks": tracks, "artists": artists, "source": raw["source"], "trusted": trusted}


def _drop_title_as_artist(q: str, artists: list, tracks: list) -> tuple:
    """검색어가 곡 제목인 게 분명할 때(검색어와 제목이 같은 곡이 있을 때), 그 제목이 아티스트 칸에 들어간
    오염 데이터를 걸러냄 — "체포하겠어" 검색 시 아티스트 "체포하겠어", 곡 "체포하겠어 - 아일릿(ILLIT)"처럼
    아티스트/제목이 뒤바뀐 스크로블. 셀프 타이틀 곡(아티스트명 = 곡명)은 그 아티스트 본인의 곡이라 남김."""
    q_key = _norm_key(q)
    if not q_key or not HANGUL_PATTERN.search(q):
        return artists, tracks
    title_owners = {
        _norm_key(t.get("artist", "")) for t in tracks
        if _norm_key(_strip_paren(t.get("name", ""))) == q_key and _norm_key(t.get("artist", "")) != q_key
    }
    if not title_owners:
        return artists, tracks
    artists = [a for a in artists if _norm_key(a.get("name", "")) != q_key]
    tracks = [t for t in tracks if _norm_key(t.get("artist", "")) != q_key]
    return artists, tracks


def _rank_by_query(q: str, tracks: list) -> list:
    """한글 검색어가 제목/아티스트에 들어있는 곡을 위로(안정 정렬이라 그 안의 기존 순서는 유지)."""
    if not _norm_key(q) or not HANGUL_PATTERN.search(q):
        return tracks
    return sorted(tracks, key=lambda t: 0 if _query_in_track(q, t) else 1)


# ---------------------------------------------------------------------------
# (2026-11-18) 곡 제목 독립 검색 — "인디고" 검색 시 아티스트 인디고의 곡만 나오고, 정작 사용자가 찾던
# 저스디스(JUSTHIS) 등의 "IndiGO"는 안 나오던 문제. 원인: (1) 곡 후보가 Last.fm track.search(q) 한 번뿐인데
# Last.fm이 그 자리를 동명 아티스트의 곡으로 채움, (2) 한글 "인디고"로는 영문 제목 "IndiGO"에 매칭될 길이 없음,
# (3) 결과가 "부실"하지 않다고 판정돼 iTunes 보조 검색(_aux_search)도 안 불림.
# 그래서 아티스트 검색 결과와 무관하게 곡 제목 검색을 따로 돌림:
#   - Last.fm track.search(로마자 검색어, 50개) — 키는 기존 LASTFM_API_KEY, 추가 비용 없음
#   - iTunes Search API song 검색(country=KR, 원문/로마자) — 키 불필요, 기존 쿨다운(_itunes_search) 공유
# 로마자 변환은 외부 API 없이 국어의 로마자 표기법 규칙으로 직접 함(아래 _romanize_hangul). 변환이 틀릴 수
# 있으니("라이즈" -> "raijeu") 원래 검색어 결과를 대체하지 않고, 제목이 일치하는 곡을 "추가"만 함.
# 한글 검색어의 로마자 일치 곡은 국내 아티스트 곡만 채택 — 한글로 "인디고"를 친 사람이 찾는 건 88rising의
# "Indigo"(청취자 19만)가 아니라 국내 곡일 가능성이 높고, 해외 동명 곡까지 넣으면 "메테오" -> 이탈리아
# 가수의 "METEO"처럼 기존에 잘 되던 검색어 위로 엉뚱한 곡이 올라옴.
# Claude 같은 유료 API는 이 경로에서 새로 부르지 않음 — 한글 제목/아티스트명은 이미 캐시에 있는 것만 적용.
TITLE_SEARCH_CACHE_TTL_SECONDS = 60 * 60 * 6
TITLE_SEARCH_PARTIAL_CACHE_TTL_SECONDS = 60 * 30  # 일부 소스(주로 iTunes 403/429)가 실패했을 땐 짧게만
TITLE_SEARCH_FETCH_DEADLINE_SECONDS = 3.5  # 외부 검색 호출들을 기다리는 최대 시간(넘으면 끝난 것만 씀)
TITLE_SEARCH_IMAGE_DEADLINE_SECONDS = 2.0  # 커버 이미지 조회 최대 대기(못 끝내면 이미지 없이 내려줌)
TITLE_SEARCH_WAIT_SECONDS = 6.0  # /search 본체가 이 작업 전체를 기다리는 최대 시간
TITLE_SEARCH_LASTFM_LIMIT = 50  # "indigo"는 해외 동명 곡이 많아 JUSTHIS "IndiGO"가 28위쯤에 있음
TITLE_SEARCH_ITUNES_LIMIT = 25
TITLE_SEARCH_MAX_TRACKS = 6

_RR_INITIALS = ["g", "kk", "n", "d", "tt", "r", "m", "b", "pp", "s", "ss", "", "j", "jj", "ch", "k", "t", "p", "h"]
_RR_MEDIALS = ["a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa", "wae", "oe", "yo", "u", "wo", "we", "wi",
               "yu", "eu", "ui", "i"]
_RR_FINALS = ["", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "l", "l", "l", "p", "l", "m", "p", "p", "t", "t",
              "ng", "t", "t", "k", "t", "p", "t"]
# 받침 뒤에 'ㅇ'으로 시작하는 음절이 오면 받침이 다음 음절 첫소리로 넘어감(연음): "음악" -> "eumak"
_RR_LIAISON = {1: "g", 2: "kk", 4: "n", 7: "d", 8: "r", 16: "m", 17: "b", 19: "s", 20: "ss", 22: "j", 23: "ch",
               24: "k", 25: "t", 26: "p", 27: ""}


def _romanize_hangul(text: str) -> str:
    """국어의 로마자 표기법 기본 규칙(+연음)으로 한글을 로마자로 바꿈. "인디고" -> "indigo", "메테오" -> "meteo".
    외래어 원래 철자를 복원하는 건 아니라서 "라이즈" -> "raijeu"처럼 틀릴 수 있음 — 그래서 검색어 "추가"용으로만 씀."""
    syllables = []
    for ch in text:
        code = ord(ch) - 0xAC00
        syllables.append((code // 588, (code % 588) // 28, code % 28) if 0 <= code < 11172 else ch)
    out = []
    for i, syl in enumerate(syllables):
        if isinstance(syl, str):
            out.append(syl)
            continue
        initial, medial, final = syl
        prev = syllables[i - 1] if i > 0 else None
        if initial == 11 and isinstance(prev, tuple) and prev[2] in _RR_LIAISON:
            pass  # 첫소리는 앞 음절 받침이 넘어와서 이미 붙어 있음
        elif initial == 5 and isinstance(prev, tuple) and _RR_FINALS[prev[2]] == "l":
            out.append("l")  # ㄹㄹ -> ll ("빨래" -> ppallae)
        else:
            out.append(_RR_INITIALS[initial])
        out.append(_RR_MEDIALS[medial])
        nxt = syllables[i + 1] if i + 1 < len(syllables) else None
        if final and isinstance(nxt, tuple) and nxt[0] == 11 and final in _RR_LIAISON:
            out.append(_RR_LIAISON[final])
        else:
            out.append(_RR_FINALS[final])
    return "".join(out)


def _romanized_query(q: str) -> Optional[str]:
    """띄어쓰기 없는 순수 한글 검색어만 로마자 검색어를 만듦(외래어 제목 "인디고"/"메테오" 같은 경우가 목적 —
    "블랙핑크 뚜두뚜두"처럼 여러 단어인 검색어는 로마자로 바꿔도 맞을 일이 거의 없어서 호출을 아낌)."""
    q = (q or "").strip()
    if not q or " " in q or not re.fullmatch(r"[가-힣0-9]+", q):
        return None
    roman = _romanize_hangul(q)
    return roman if len(roman) >= 3 else None


def _fold_title(s: str) -> str:
    """_norm_key + 악센트 제거("Índigo" -> "indigo"). 한글은 NFKD로 자모 분해됐다가 NFC로 다시 합쳐짐."""
    decomposed = unicodedata.normalize("NFKD", s or "")
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return _norm_key(unicodedata.normalize("NFC", stripped))


def _title_tier(title: str, key: str, min_contains_len: int) -> Optional[int]:
    """제목이 key와 정확히 같으면 0, key를 포함하면 1, 아니면 None. 괄호 부가정보("(feat. ...)")는 빼고도 비교.
    "포함"은 영상 제목형("RIIZE 라이즈 'Insomnia' MV")이면 인정 안 함 — 위로 끌어올리면 오히려 결과가 나빠짐."""
    if not key:
        return None
    full = _fold_title(title)
    core = _fold_title(_strip_paren(title)) or full
    if key in (core, full):
        return 0
    if len(key) >= min_contains_len and key in full and not _looks_like_video_title(title):
        return 1
    return None


def _is_domestic_track_artist(artist: str) -> bool:
    """국내 아티스트 판별(_is_domestic_artist 확장): 한글 이름/로마자 목록 + 한글 표기 매핑 + 이미 캐시된 한글 이름.
    캐시 조회만 하고 Claude는 부르지 않음."""
    if not artist:
        return False
    if _is_domestic_artist(artist) or artist.strip().lower() in KOREAN_ARTIST_NAME_OVERRIDES:
        return True
    cached = get_cached(_korean_artist_cache_key(artist))
    return bool(cached and cached.get("name"))


def _track_title_match(q_key: str, roman_key: Optional[str], track: dict) -> Optional[int]:
    """검색어(원문)와 제목 일치 등급. 원문으로 안 맞으면 로마자로 비교하되, 로마자 일치는 국내 아티스트 곡만 인정."""
    title = track.get("name") or ""
    tier = _title_tier(title, q_key, min_contains_len=2)
    if tier is not None:
        return tier
    if roman_key:
        tier = _title_tier(title, roman_key, min_contains_len=4)
        if tier is not None and _is_domestic_track_artist(track.get("artist") or ""):
            return tier
    return None


# ---------------------------------------------------------------------------
# (2026-11-18) 검색 곡 정렬 점수. 전엔 Last.fm이 준 순서(텍스트 관련도 순) 그대로라 인기곡이 위로 안 올라왔음.
#
#   최종 점수 = 제목 일치 가산점 + 인기 점수 + SERVICE_BONUS_WEIGHT × 서비스 가산점 − 영상 제목형 감점
#   (제목 일치 가산점 × 보정 배율 — 아티스트를 확실히 찾았을 때 다른 가수 동명 곡만, TITLE_BONUS_POP_REF_LISTENERS 참고)
#
#   제목 일치 가산점: 제목 == 검색어(원문 또는 로마자) → 1.0, 제목이 검색어를 포함 → 0.5, 아니면 0
#                     (로마자 일치는 국내 아티스트 곡만 인정 — _track_title_match 참고)
#   인기 점수(0~1)  : 곡에 "있는" 신호만으로 낸 가중 평균  Σ(wᵢ·sᵢ) / Σwᵢ  (신호가 하나도 없으면 0)
#                     × 0.6 (RANK_ONLY_FACTOR) — 청취자/조회수 같은 절대 신호 없이 순위 신호만 있을 때
#       신호                       정규화(0~1)                                   가중치 w
#       lastfm_listeners  Last.fm 곡 청취자 수   log10(1+n) / log10(1+1,000,000)  (100만명 이상 1.0)   0.45
#       youtube_views     유튜브 조회수          log10(1+n) / log10(1+1,000,000,000) (10억회 이상 1.0) 0.25
#       itunes_rank       iTunes KR 검색 순위    1 - 순위/결과수  (1위 1.0)                            0.20
#       lastfm_rank       Last.fm 검색 순위      1 - 순위/결과수  (1위 1.0)                            0.10
#   - 청취자/조회수는 로그 스케일: 국내 곡은 수십~수만, 해외 히트곡은 수십만이라 선형이면 국내 곡이 전부 0 근처로 뭉개짐.
#   - "있는 신호만" 평균: iTunes에서만 찾은 곡은 청취자 수가 없는데, 없는 신호를 0으로 치면 그런 곡이 늘 바닥으로 감.
#     대신 순위는 "그 검색 결과 안에서" 상대값이라 iTunes 1위면 무조건 1.0이 됨 — 순위만 있는 곡은 0.6을 곱해서
#     청취자 수가 실제로 많은 곡(예: JUSTHIS "IndiGO" 2.4만명)을 iTunes 1위라는 이유만으로 앞지르지 못하게 함.
#   - 가산점(1.0/0.5)이 인기 점수 범위(0~1)와 같은 크기라, 제목이 정확히 맞는 곡은 거의 항상 위에 오고, 포함 일치는
#     인기 점수가 0.5 이상 차이 나는 비일치 곡에는 밀릴 수 있음(= "제목 일치가 우선이지만 인기도 반영").
#   - 유튜브 조회수: 지금은 값을 가져오는 경로가 없음(조회수를 얻으려면 YouTube API 쿼터를 새로 써야 해서 안 붙임).
#     곡 dict에 "_youtubeViews"를 넣어주는 경로가 생기면 자동으로 반영됨.
#   - 서비스 가산점(0~1): 나중에 우리 서비스 클릭/재생 수를 넣을 자리. 지금은 항상 0(_service_bonus 참고).
#   - 영상 제목형 감점(0.3): 제목이 "RIIZE 라이즈 'Talk Saxy' MV"처럼 뮤비/직캠/라이브 영상 제목이면 뺌. 인기 신호를 넣고
#     나서 "라이즈" 검색에서 이런 항목(청취자 103명)이 진짜 곡 "Insomnia"(6명)보다 위로 올라오는 걸 실측으로 확인해서 추가.
# 신호는 곡 dict의 "_"로 시작하는 내부 필드로 들고 다니다가(_dedupe_tracks가 중복 곡의 신호를 합침), 응답 직전에
# _strip_internal_fields로 지움 — 프론트 응답 형식은 그대로.
TITLE_EXACT_BONUS = 1.0
TITLE_CONTAINS_BONUS = 0.5
# (2026-11-18) 제목 일치 가산점 보정: 한글 검색어로 아티스트가 확실히 찾아졌을 때(_resolve_official_korean_artist 성공),
# 그 아티스트가 아닌 다른 가수의 "동명 곡"은 가산점을 청취자 수에 비례해서만 줌:
#   보정 배율 = min(1, Last.fm 청취자 수 / TITLE_BONUS_POP_REF_LISTENERS)   (청취자 수를 모르면 0)
# "라이즈" -> 고그냥 "라이즈"(청취자 6명)는 배율 0.002라 RIIZE 곡 아래로, "인디고" -> 저스디스 "IndiGO"(23,944명)는
# 배율 1이라 그대로 1위. 인기도 점수(로그 스케일 + 검색 순위)에 비례시키면 고그냥 곡이 Last.fm 검색 1위라서 인기도가
# 0.30으로 높게 잡혀 여전히 1위였음 — 그래서 실제 청취자 수에 선형 비례. 아티스트 본인 곡은 보정하지 않음.
# 영문 검색어("Hype Boy")는 같은 이름의 Last.fm 아티스트가 있어도 "확실히 찾음"으로 보지 않음(뉴진스 곡이 밀려나는 것 방지).
TITLE_BONUS_POP_REF_LISTENERS = 3000
POPULARITY_WEIGHTS = {
    "lastfm_listeners": 0.45,
    "youtube_views": 0.25,
    "itunes_rank": 0.20,
    "lastfm_rank": 0.10,
}
LISTENERS_LOG_CAP = 1_000_000
YOUTUBE_VIEWS_LOG_CAP = 1_000_000_000
SERVICE_BONUS_WEIGHT = 0.5
RANK_ONLY_FACTOR = 0.6
ABSOLUTE_POPULARITY_SIGNALS = ("lastfm_listeners", "youtube_views")
VIDEO_TITLE_PENALTY = 0.3
TRACK_SIGNAL_FIELDS = ("_lastfmPos", "_lastfmTotal", "_itunesPos", "_itunesTotal", "_youtubeViews")


def _log_norm(value, cap: int) -> Optional[float]:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    return min(1.0, math.log10(1 + n) / math.log10(1 + cap))


def _rank_norm(pos, total) -> Optional[float]:
    try:
        pos, total = int(pos), int(total)
    except (TypeError, ValueError):
        return None
    if total <= 0 or pos < 0:
        return None
    return max(0.0, 1 - pos / total)


def popularity_signals(track: dict) -> dict:
    """곡이 가진 인기 신호를 0~1로 정규화해서 {신호명: 값}으로 반환. 값이 없는 신호는 아예 빠짐."""
    signals = {
        "lastfm_listeners": _log_norm(track.get("listeners"), LISTENERS_LOG_CAP) if track.get("listeners") not in (None, "") else None,
        "youtube_views": _log_norm(track.get("_youtubeViews"), YOUTUBE_VIEWS_LOG_CAP) if track.get("_youtubeViews") is not None else None,
        "itunes_rank": _rank_norm(track.get("_itunesPos"), track.get("_itunesTotal")),
        "lastfm_rank": _rank_norm(track.get("_lastfmPos"), track.get("_lastfmTotal")),
    }
    return {k: v for k, v in signals.items() if v is not None}


def popularity_score(signals: dict, weights: Optional[dict] = None) -> float:
    """있는 신호만으로 낸 가중 평균(0~1). 신호가 없으면 0. 절대 신호(청취자/조회수) 없이 순위뿐이면 × RANK_ONLY_FACTOR."""
    weights = weights or POPULARITY_WEIGHTS
    total_w = sum(weights[k] for k in signals if k in weights)
    if total_w <= 0:
        return 0.0
    score = sum(weights[k] * v for k, v in signals.items() if k in weights) / total_w
    if not any(k in signals for k in ABSOLUTE_POPULARITY_SIGNALS):
        score *= RANK_ONLY_FACTOR
    return score


def title_match_bonus(tier: Optional[int]) -> float:
    return {0: TITLE_EXACT_BONUS, 1: TITLE_CONTAINS_BONUS}.get(tier, 0.0)


def video_title_penalty(title: str) -> float:
    """곡 제목이 영상 제목형(MV/직캠/라이브/공식영상 표기, 따옴표 2개 이상)이면 감점. _looks_like_video_title과 달리
    쉼표/길이 규칙은 안 씀 — "Love, Me" 같은 정상 곡 제목이 걸리기 때문."""
    title = title or ""
    if VIDEO_TITLE_ARTIST_PATTERN.search(title) or len(re.findall(r"['\"‘’“”]", title)) >= 2:
        return VIDEO_TITLE_PENALTY
    return 0.0


def _service_bonus(track: dict) -> float:
    """우리 서비스 클릭/재생 수 가산점(0~1) 자리. 지금은 0.
    붙일 때: 예) 곡별 재생 수를 Redis/DB에서 읽어 _log_norm(plays, 캡)으로 0~1로 만들어 반환하면 됨 —
    점수식의 SERVICE_BONUS_WEIGHT가 곱해져 더해짐. 호출이 많으니 곡마다 DB를 치지 말고 한 번에 읽어 캐싱할 것."""
    return 0.0


def title_bonus_scale(track: dict, confirmed_artist_keys: Optional[set]) -> float:
    """제목 일치 가산점 보정 배율(위 TITLE_BONUS_POP_REF_LISTENERS 주석). 아티스트가 확실하지 않으면 1(보정 없음)."""
    if not confirmed_artist_keys:
        return 1.0
    if _artist_identity_keys(track.get("artist") or "") & confirmed_artist_keys:
        return 1.0  # 찾은 아티스트 본인 곡
    try:
        listeners = int(track.get("listeners") or 0)
    except (TypeError, ValueError):
        listeners = 0
    return min(1.0, listeners / TITLE_BONUS_POP_REF_LISTENERS)


def track_rank_score(track: dict, tier: Optional[int], service_bonus_fn=_service_bonus, title_scale: float = 1.0) -> dict:
    """곡 하나의 정렬 점수와 그 내역. 정렬뿐 아니라 로그/디버깅용으로 내역을 같이 돌려줌.
    title_scale: 제목 일치 가산점 보정 배율(title_bonus_scale) — 기본 1이라 기존 호출은 그대로."""
    signals = popularity_signals(track)
    pop = popularity_score(signals)
    title = round(title_match_bonus(tier) * title_scale, 4)
    try:
        service = max(0.0, min(1.0, float(service_bonus_fn(track) or 0.0)))
    except Exception as e:  # 가산점 계산 실패가 검색을 깨면 안 됨
        print(f"[search-rank] 서비스 가산점 계산 실패(0으로 처리): {e}")
        service = 0.0
    penalty = video_title_penalty(track.get("name") or "")
    total = title + pop + SERVICE_BONUS_WEIGHT * service - penalty
    return {"total": round(total, 4), "title": title, "title_scale": round(title_scale, 4), "popularity": round(pop, 4),
            "service": service, "penalty": penalty, "signals": {k: round(v, 3) for k, v in signals.items()}}


def _rank_tracks(q: str, tracks: list, service_bonus_fn=_service_bonus, log: bool = False,
                 confirmed_artist_keys: Optional[set] = None) -> list:
    """검색 곡을 track_rank_score 내림차순으로 정렬(동점이면 기존 순서 유지).
    confirmed_artist_keys: 확실히 찾은 아티스트의 이름 키 — 있으면 다른 가수 동명 곡의 제목 가산점을 보정."""
    q_key = _fold_title(q)
    if not tracks:
        return tracks
    roman = _romanized_query(q)
    roman_key = _fold_title(roman) if roman else None
    scored = []
    for idx, t in enumerate(tracks):
        tier = _track_title_match(q_key, roman_key, t) if q_key else None
        scale = title_bonus_scale(t, confirmed_artist_keys) if tier is not None else 1.0
        scored.append((track_rank_score(t, tier, service_bonus_fn, title_scale=scale), idx, t))
    scored.sort(key=lambda x: (-x[0]["total"], x[1]))
    if log:
        for score, _, t in scored:
            print(f"[search-rank] '{q}' {score['total']:.3f} = 제목 {score['title']}(배율 {score['title_scale']}) + 인기 {score['popularity']:.3f} "
                  f"+ 서비스 {SERVICE_BONUS_WEIGHT}×{score['service']} - 감점 {score['penalty']} | 신호 {score['signals']} | {t.get('artist')} - {t.get('name')}")
    return [t for _, _, t in scored]


def _annotate_positions(tracks: list, pos_field: str, total_field: str) -> list:
    """소스가 준 순서를 신호로 남김(이미 있으면 유지 — 같은 곡이 여러 번 거쳐도 처음 소스 순위를 씀)."""
    total = len(tracks)
    for i, t in enumerate(tracks):
        if t.get(pos_field) is None:
            t[pos_field] = i
            t[total_field] = total
    return tracks


def _strip_internal_fields(tracks: list) -> list:
    return [{k: v for k, v in t.items() if not k.startswith("_")} for t in tracks]


def _apply_cached_korean_names(tracks: list) -> list:
    """_apply_korean_titles와 같은 표기("한글 제목 (원제)", 한글 아티스트명)를 쓰되 캐시/고정 매핑만 사용(Claude 호출 없음)."""
    out = []
    for t in tracks:
        artist, name = t.get("artist") or "", t.get("name") or ""
        updated = dict(t)
        if artist and not HANGUL_PATTERN.search(artist):
            ko_artist = KOREAN_ARTIST_NAME_OVERRIDES.get(artist.strip().lower())
            if not ko_artist:
                cached = get_cached(_korean_artist_cache_key(artist))
                ko_artist = cached.get("name") if cached else None
            if ko_artist and ko_artist.lower() != artist.strip().lower():
                updated["artist"] = ko_artist
        if name and artist and not HANGUL_PATTERN.search(name):
            cached = get_cached(_korean_title_cache_key(artist, name))
            ko_title = cached.get("title") if cached else None
            if ko_title:
                updated["name"] = f"{ko_title} ({name})"
        out.append(updated)
    return out


def _title_search_candidates(q: str, roman: Optional[str]) -> list:
    """곡 제목 검색 원본 후보(제목이 원문/로마자와 맞는 것만, 국내 여부 판단 전). 검색어 단위 캐싱.
    각 외부 호출은 따로 격리 — 하나가 실패/지연돼도 나머지 결과로 진행하고, 전부 실패하면 빈 목록."""
    # v2: 후보에 소스별 순위 신호(_lastfmPos/_itunesPos) 추가 — v1 캐시엔 없어서 정렬 점수가 달라짐
    cache_key = f"search-title:v2:{q.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached.get("candidates") or []

    executor = ThreadPoolExecutor(max_workers=3)
    jobs = {"itunes": executor.submit(
        _itunes_search, {"term": q, "country": "KR", "entity": "song", "limit": TITLE_SEARCH_ITUNES_LIMIT})}
    if roman:
        jobs["lastfm-roman"] = executor.submit(
            lastfm_get, {"method": "track.search", "track": roman, "limit": TITLE_SEARCH_LASTFM_LIMIT})
        jobs["itunes-roman"] = executor.submit(
            _itunes_search, {"term": roman, "country": "KR", "entity": "song", "limit": TITLE_SEARCH_ITUNES_LIMIT})
    wait(list(jobs.values()), timeout=TITLE_SEARCH_FETCH_DEADLINE_SECONDS)
    executor.shutdown(wait=False)

    q_key = _fold_title(q)
    roman_key = _fold_title(roman) if roman else None
    raw: list = []
    ok_sources = 0
    for source, future in jobs.items():
        if not future.done():
            print(f"[title-search] '{q}' {source} 시간 초과 — 건너뜀")
            continue
        try:
            data = future.result(timeout=0)
        except Exception as e:  # Last.fm HTTPException(504 등)/네트워크 오류 — 이 소스만 건너뜀
            print(f"[title-search] '{q}' {source} 실패(건너뜀): {getattr(e, 'detail', e)}")
            continue
        if data is None:  # _itunes_search: 403/429/네트워크 실패 또는 쿨다운 중
            continue
        ok_sources += 1
        # 소스가 준 순서(_lastfmPos/_itunesPos)를 인기 신호로 남김 — 필터 전 원래 순위 기준(track_rank_score 참고)
        if source == "lastfm-roman":
            items = data.get("results", {}).get("trackmatches", {}).get("track", [])
            for pos, item in enumerate(items):
                raw.append({
                    "name": item.get("name") or "",
                    "artist": _clean_artist_name(item.get("artist") or ""),
                    "listeners": item.get("listeners"),
                    "url": item.get("url"),
                    "image": None,
                    "lastfmImages": item.get("image", []),
                    "_lastfmPos": pos,
                    "_lastfmTotal": len(items),
                })
        else:
            for pos, item in enumerate(data):
                artwork = item.get("artworkUrl100")
                raw.append({
                    "name": item.get("trackName") or "",
                    "artist": _clean_artist_name(item.get("artistName") or ""),
                    "listeners": None,
                    "url": item.get("trackViewUrl"),
                    "image": artwork.replace("100x100bb", "600x600bb") if artwork else None,
                    "lastfmImages": [],
                    "_itunesPos": pos,
                    "_itunesTotal": len(data),
                })

    candidates = []
    for t in raw:
        if not t["name"] or not t["artist"]:
            continue
        if AUX_JUNK_ARTIST_PATTERN.search(t["artist"]) or AUX_JUNK_TITLE_PATTERN.search(t["name"]):
            continue
        tier = _title_tier(t["name"], q_key, 2)
        if tier is None and roman_key:
            tier = _title_tier(t["name"], roman_key, 4)
        if tier is None or _is_junk_track_match(t):
            continue
        candidates.append(t)

    if ok_sources:
        ttl = TITLE_SEARCH_CACHE_TTL_SECONDS if ok_sources == len(jobs) else TITLE_SEARCH_PARTIAL_CACHE_TTL_SECONDS
        set_cached(cache_key, {"candidates": candidates}, ttl=ttl)
    print(f"[title-search] '{q}' roman={roman!r} 소스 {ok_sources}/{len(jobs)} 성공, 제목 일치 후보 {len(candidates)}개")
    return candidates


def _title_search_tracks(q: str) -> list:
    """곡 제목 독립 검색 결과(최대 TITLE_SEARCH_MAX_TRACKS곡, /search의 tracks와 같은 형식). 실패해도 예외 없이 []."""
    try:
        roman = _romanized_query(q)
        candidates = _title_search_candidates(q, roman)
        if not candidates:
            return []

        # 같은 아티스트가 "JUSTHIS"와 "저스디스 (JUSTHIS)"로 따로 등록된 경우가 많음 — 한글 표기가 붙은 쪽에서
        # 별칭을 모아 로마자 이름도 국내 아티스트로 알아보고(국내 판별 목록에 없는 가수도 잡힘) 한글 이름으로 통일.
        alias_to_korean = {}
        for t in candidates:
            if HANGUL_PATTERN.search(t["artist"]):
                ko_name = _strip_paren(t["artist"])
                if HANGUL_PATTERN.search(ko_name):
                    for k in _artist_keys(t["artist"]):
                        alias_to_korean.setdefault(k, ko_name)
        merged = {}
        for t in candidates:
            ko_name = next((alias_to_korean[k] for k in _artist_keys(t["artist"]) if k in alias_to_korean), None)
            track = {**t, "artist": ko_name or t["artist"]}
            key = (_norm_key(track["artist"]), _fold_title(_strip_paren(track["name"])) or _fold_title(track["name"]))
            prev = merged.get(key)
            if prev is None:
                merged[key] = track
                continue
            # 같은 곡의 표기 변형 — 대표 표기는 청취자 수 많은 쪽, 인기 신호(소스별 순위 등)와 이미지는 양쪽을 합침
            try:
                track_is_primary = int(track.get("listeners") or 0) > int(prev.get("listeners") or 0)
            except (TypeError, ValueError):
                track_is_primary = False
            primary, other = (track, prev) if track_is_primary else (prev, track)
            _merge_track_signals(primary, other)
            primary["image"] = primary.get("image") or other.get("image")
            primary["lastfmImages"] = primary.get("lastfmImages") or other.get("lastfmImages")
            merged[key] = primary

        ranked = _rank_tracks(q, list(merged.values()))
        q_key = _fold_title(q)
        roman_key = _fold_title(roman) if roman else None
        # 제목이 맞는 곡만 추림(국내가 아닌 로마자 일치 등은 제목 가산점을 못 받아 여기서 빠짐)
        selected = [t for t in ranked if _track_title_match(q_key, roman_key, t) is not None][:TITLE_SEARCH_MAX_TRACKS]
        if not selected:
            return []

        # 커버 이미지: iTunes 결과는 이미 있음. Last.fm 결과만 기존 resolve_track_image(캐시 우선)로 보완하되 최대
        # TITLE_SEARCH_IMAGE_DEADLINE_SECONDS만 기다림 — 못 끝낸 건 이미지 없이 내려주고 다음 검색부터 캐시로 채워짐.
        executor = ThreadPoolExecutor(max_workers=min(len(selected), 6))
        futures = {
            i: executor.submit(resolve_track_image, t["artist"], t["name"], t.get("lastfmImages") or [])
            for i, t in enumerate(selected) if not t.get("image")
        }
        if futures:
            wait(list(futures.values()), timeout=TITLE_SEARCH_IMAGE_DEADLINE_SECONDS)
        executor.shutdown(wait=False)
        out = []
        for i, t in enumerate(selected):
            image = t.get("image")
            future = futures.get(i)
            if future is not None and future.done():
                try:
                    image = future.result(timeout=0)
                except Exception:
                    image = None
            out.append({"name": t["name"], "artist": t["artist"], "listeners": t.get("listeners"),
                        "url": t.get("url"), "image": image,
                        **{f: t[f] for f in TRACK_SIGNAL_FIELDS if t.get(f) is not None}})
        out = _apply_cached_korean_names(out)
        print(f"[title-search] '{q}' -> 추가 후보 {[(t['artist'], t['name'], t['listeners']) for t in out]}")
        return out
    except Exception as e:
        # 부가 기능 — 무슨 일이 있어도 /search 본체는 기존 결과로 계속 진행
        print(f"[title-search] '{q}' 처리 중 예외(무시하고 진행): {e}")
        return []


# ---------------------------------------------------------------------------
# (2026-11-18) 한글 검색어의 "공식 아티스트" 찾기 — 아티스트 후보를 Last.fm artist.search에만 의존해서, 한글 표기와
# 최신 K팝에 약한 Last.fm이 "RIIZE 라이즈 'D" 같은 영상 제목형 가짜 항목이나 "키스오브라이프"(82명, 사진 없음) 같은
# 조각난 별칭 항목만 주던 문제. 수동 목록(KNOWN_KOREAN_ARTIST_NAMES 등)으로 땜질하던 걸 일반화함:
#   1) Last.fm 결과 안의 별칭 표기("RIIZE (라이즈)", "KISS OF LIFE 키스오브라이프", "혁오 hyukoh")에서
#      "한글 부분 == 검색어"인 항목의 로마자 부분을 공식 이름 후보로 뽑음(청취자 수로 가중) — 수동 목록 불필요.
#   2) Deezer 아티스트 검색(검색어 그대로 + 위 로마자 후보)과 iTunes KR musicArtist 검색 결과 중, 이름이 검색어(한글
#      부분)나 로마자 후보와 맞는 것을 공식 아티스트로 채택(Deezer 팬 수 최대). Deezer는 "라이즈" -> "Ryze"처럼
#      발음만 비슷한 엉뚱한 아티스트를 1위로 주기도 해서, 근거(별칭/한글 일치) 없이 1위를 그대로 믿지 않음.
#   3) 공식 이름은 Deezer(사진 포함) > iTunes > Last.fm 별칭의 원래 표기 순. 같은 아티스트의 Last.fm 별칭 항목들은
#      공식 항목 하나로 합치고 청취자 수를 합산(프론트가 1위의 50% 미만 아티스트를 숨기므로 합산값으로 표시 보장).
# 기존 수동 목록은 안전장치로만 남김(로마자 후보가 Last.fm에서 하나도 안 나올 때 KOREAN_ARTIST_NAME_OVERRIDES의
# 로마자 이름을 후보로 씀). Claude 같은 유료 API는 부르지 않음.
OFFICIAL_ARTIST_CACHE_TTL_SECONDS = 60 * 60 * 24
OFFICIAL_ARTIST_NEGATIVE_CACHE_TTL_SECONDS = 60 * 30
OFFICIAL_ARTIST_FETCH_DEADLINE_SECONDS = 3.5
OFFICIAL_ARTIST_WAIT_SECONDS = 7.0
# 한글 검색어에서 아티스트 이름으로 보기 어려운 표기: 따옴표(곡명 인용), MV, 유튜브 자동 채널 "Topic", 직캠 등.
# 영문 검색어엔 안 씀(Guns N' Roses 같은 정상 이름이 있어서) — 한국 아티스트 이름엔 따옴표가 거의 없음.
FAKE_KOREAN_ARTIST_PATTERN = re.compile(r"['\"‘’“”]|\bM/?V\b|\bTopic\b|\(4K\)|직캠|fancam|\b\d{6}\b", re.IGNORECASE)


def _hangul_latin_keys(name: str) -> tuple:
    """'RIIZE (라이즈)' -> ('라이즈', 'riize'). 한글만 모은 키와 나머지(영문/숫자)만 모은 키."""
    hangul = "".join(re.findall(r"[가-힣]", name or ""))
    latin = _norm_key(re.sub(r"[가-힣]", "", name or ""))
    return hangul, latin


def _artist_identity_keys(name: str) -> set:
    """같은 아티스트 판별용 키: _artist_keys(전체/괄호 앞/괄호 안) + 한글 부분 + 로마자 부분."""
    hangul, latin = _hangul_latin_keys(name)
    return _artist_keys(name) | {k for k in (hangul, latin) if len(k) >= 2}


def _is_fake_korean_artist(name: str) -> bool:
    return bool(FAKE_KOREAN_ARTIST_PATTERN.search(name or "")) or _looks_like_video_title(name or "")


def _latin_display(name: str) -> str:
    """'RIIZE (라이즈)' -> 'RIIZE', 'KISS OF LIFE 키스오브라이프' -> 'KISS OF LIFE'."""
    return re.sub(r"\s+", " ", re.sub(r"[가-힣()\[\]]", " ", name or "")).strip(" -,/")


def _resolve_official_korean_artist(q: str, fallback_latin: Optional[str] = None) -> Optional[dict]:
    """한글 검색어의 공식 아티스트. 반환: {"artist": {name, mbid, image, listeners}, "keys": [같은 아티스트 키들]} 또는 None.
    외부 호출은 각각 격리(실패/지연 시 그 소스만 빠짐)하고, 무슨 일이 있어도 예외를 밖으로 안 던짐."""
    q_key = _norm_key(q)
    if not q_key or not HANGUL_PATTERN.search(q):
        return None
    cache_key = f"search-official-artist:v1:{q.lower().strip()}"
    try:
        cached = get_cached(cache_key)
        if cached is not None:
            return cached.get("result")

        executor = ThreadPoolExecutor(max_workers=3)
        jobs = {
            "lastfm": executor.submit(lastfm_get, {"method": "artist.search", "artist": q, "limit": 10}),
            "deezer": executor.submit(_deezer_artist_search, q, 10),
            "itunes": executor.submit(
                _itunes_search, {"term": q, "country": "KR", "entity": "musicArtist", "lang": "ko_kr", "limit": 5}),
        }
        wait(list(jobs.values()), timeout=OFFICIAL_ARTIST_FETCH_DEADLINE_SECONDS)
        executor.shutdown(wait=False)
        results, failed = {}, []
        for source, future in jobs.items():
            try:
                results[source] = future.result(timeout=0) if future.done() else None
            except Exception as e:
                print(f"[official-artist] '{q}' {source} 실패(건너뜀): {getattr(e, 'detail', e)}")
                results[source] = None
            if results[source] is None:
                failed.append(source)

        # 1) Last.fm 별칭 항목에서 로마자 공식 이름 후보 모으기(청취자 수 가중)
        lastfm_matches = ((results.get("lastfm") or {}).get("results", {}) or {}).get("artistmatches", {}).get("artist", [])
        belonging = []  # 같은 아티스트로 보이는 Last.fm 항목들(가짜 제외)
        alias_weight, alias_display = {}, {}
        for item in lastfm_matches:
            name = item.get("name") or ""
            if _is_fake_korean_artist(name) or _is_junk_artist_match(item):
                continue
            hangul, latin = _hangul_latin_keys(name)
            if hangul != q_key:
                continue
            belonging.append(item)
            if len(latin) >= 2:
                listeners = int(item.get("listeners") or 0)
                if listeners >= alias_weight.get(latin, -1):
                    alias_display[latin] = _latin_display(name)
                alias_weight[latin] = alias_weight.get(latin, 0) + listeners
        if not alias_weight and fallback_latin:  # 안전장치: 수동 목록의 로마자 이름
            alias_weight[_norm_key(fallback_latin)] = 0
            alias_display[_norm_key(fallback_latin)] = fallback_latin
        aliases = sorted(alias_weight, key=lambda k: -alias_weight[k])

        def name_matches(name: str) -> bool:
            hangul, latin = _hangul_latin_keys(name)
            keys = _artist_identity_keys(name)
            return hangul == q_key or bool(keys & set(aliases)) or (latin and latin in aliases)

        # 2) Deezer/iTunes에서 근거가 있는 후보만 채택
        deezer_items = [d for d in (results.get("deezer") or []) if name_matches(d.get("name") or "")]
        if not deezer_items and aliases:
            extra = _deezer_artist_search(alias_display[aliases[0]], 5) or []
            deezer_items = [d for d in extra if _norm_key(d.get("name") or "") in aliases]
        itunes_names = [
            _clean_artist_name(i.get("artistName") or "") for i in (results.get("itunes") or [])
        ]
        itunes_match = next((n for n in itunes_names if n and name_matches(n)), None)
        if not deezer_items and not aliases and itunes_names and itunes_names[0]:
            # Last.fm에 아무 근거가 없는 새 아티스트: iTunes KR 1위를 Deezer에서 같은 이름으로 다시 찾아 교차 확인
            confirm = _deezer_artist_search(itunes_names[0], 3) or []
            deezer_items = [d for d in confirm if _norm_key(d.get("name") or "") == _norm_key(itunes_names[0])]
            if deezer_items:
                itunes_match = itunes_names[0]

        best_deezer = max(deezer_items, key=lambda d: int(d.get("nb_fan") or 0)) if deezer_items else None
        if best_deezer:
            official_name = (best_deezer.get("name") or "").strip()
        elif itunes_match:
            official_name = itunes_match
        elif aliases:
            official_name = alias_display[aliases[0]]
        else:
            official_name = None

        result = None
        if official_name:
            keys = {q_key, _norm_key(official_name)} | set(aliases) | _artist_identity_keys(official_name)
            top_lastfm = max(belonging, key=lambda i: int(i.get("listeners") or 0)) if belonging else {}
            result = {
                "artist": {
                    "name": official_name,
                    "mbid": top_lastfm.get("mbid") or None,
                    "image": _deezer_picture(best_deezer) if best_deezer else None,
                    "listeners": str(sum(int(i.get("listeners") or 0) for i in belonging)),
                },
                "keys": sorted(k for k in keys if k),
                "counted": sorted({_norm_key(i.get("name") or "") for i in belonging}),  # 청취자 합산에 이미 넣은 항목
                "source": "deezer" if best_deezer else ("itunes" if itunes_match == official_name else "lastfm-alias"),
            }
        print(f"[official-artist] '{q}' aliases={aliases[:3]} deezer={[d.get('name') for d in deezer_items][:3]} "
              f"itunes={itunes_match!r} -> {result and (result['artist']['name'], result['source'])} (실패 소스: {failed})")
        ttl = OFFICIAL_ARTIST_CACHE_TTL_SECONDS if (result and not failed) else OFFICIAL_ARTIST_NEGATIVE_CACHE_TTL_SECONDS
        if result or len(failed) < len(jobs):  # 전부 실패했으면 캐싱 안 함(일시 장애를 굳히지 않음)
            set_cached(cache_key, {"result": result}, ttl=ttl)
        return result
    except Exception as e:
        print(f"[official-artist] '{q}' 처리 중 예외(무시하고 진행): {e}")
        return None


def _merge_official_artist(q: str, official: Optional[dict], artists: list) -> list:
    """공식 아티스트를 맨 앞에 두고, 같은 아티스트의 Last.fm 별칭 항목은 거기에 합침(청취자 수 합산).
    한글 검색어면 영상 제목형 가짜 아티스트("RIIZE 라이즈 'D", "... - Topic")도 여기서 걸러냄."""
    if not HANGUL_PATTERN.search(q or ""):
        return artists
    artists = [a for a in artists if not _is_fake_korean_artist(a.get("name") or "")]
    if not official:
        return artists
    keys = set(official["keys"])
    merged = dict(official["artist"])
    others, belonging_listeners = [], {}
    for a in artists:
        if _artist_identity_keys(a.get("name") or "") & keys:
            belonging_listeners[a["name"]] = int(a.get("listeners") or 0)
            merged["mbid"] = merged.get("mbid") or a.get("mbid")
            merged["image"] = merged.get("image") or a.get("image")
        else:
            others.append(a)
    total = int(merged.get("listeners") or 0)
    counted = set(official.get("counted") or [])
    for name, n in belonging_listeners.items():  # 공식 해석 때 이미 합산한 항목은 다시 안 더함
        if _norm_key(name) not in counted:
            total += n
    top_other = max((int(a.get("listeners") or 0) for a in others), default=0)
    merged["listeners"] = str(max(total, top_other))
    return [merged] + others


def _drop_swapped_scrobbles(q: str, official: Optional[dict], tracks: list) -> list:
    """공식 아티스트를 찾은 한글 검색어에서, 아티스트/제목이 뒤바뀐 스크로블과 영상 제목형 항목을 걸러냄.
    곡 후보를 30곡으로 늘리자 "hype boy – 뉴진스", "Impossible – RIIZE ライズ 라이즈", "Kiss of Life – KISS OF LIFE
    (키스오브라이프)"처럼 제목 칸에 아티스트 이름이 들어간 항목이 들어와, 제목 일치 가산점으로 1위에 오르고
    _drop_title_as_artist가 진짜 뉴진스 곡을 전부 지우는 문제가 실측으로 나옴.
    뒤바뀜 판정: 제목의 한글 부분이 검색어(=아티스트명)와 같고, 아티스트 칸이 공식 아티스트이거나 공식 아티스트의
    다른 곡 제목과 같을 때. 다른 가수가 검색어와 같은 제목으로 낸 곡("고그냥 – 라이즈")은 남김."""
    if not official or not HANGUL_PATTERN.search(q or ""):
        return tracks
    q_key = _norm_key(q)
    keys = set(official["keys"])
    official_titles = {
        _norm_key(_strip_paren(t.get("name") or "")) for t in tracks
        if _artist_identity_keys(t.get("artist") or "") & keys
    }
    out = []
    for t in tracks:
        artist, name = t.get("artist") or "", t.get("name") or ""
        title_is_artist_name = _hangul_latin_keys(name)[0] == q_key
        artist_is_official = bool(_artist_identity_keys(artist) & keys)
        swapped = title_is_artist_name and (artist_is_official or _norm_key(_strip_paren(artist)) in official_titles)
        # 쉼표 규칙(_looks_like_video_title)은 안 씀 — "A, B" 협업곡 아티스트 표기가 정상적으로 많음
        fake_artist = bool(FAKE_KOREAN_ARTIST_PATTERN.search(artist)) or bool(re.match(r"^[♪♩♬♫★☆▶]", artist))
        # 방송 클립("으르렁 (원곡: EXO) (RIIZE - Growl), MBC 250130 방송")도 후보가 늘면서 상위로 올라와서 같이 거름
        broadcast_clip = bool(re.search(r"\b\d{6}\s*방송", name))
        if swapped or fake_artist or broadcast_clip:
            print(f"[search-swapped-filter] 걸러짐({'뒤바뀜' if swapped else ('가짜 아티스트' if fake_artist else '방송 클립')}): "
                  f"{artist!r} - {name!r}")
            continue
        out.append(t)
    return out


# (2026-11-18) 곡 후보 확대: Last.fm track.search를 8곡 -> 30곡으로 받고, 같은 정렬 점수(_rank_tracks)로 정렬한 뒤
# 상위 SEARCH_TRACK_RESULT_LIMIT곡만 내려줌. 8곡일 땐 인기곡이 후보에 아예 못 들어오는 경우가 많았음.
# 이미지/Claude 한글 보완은 앞 SEARCH_TRACK_ENRICH_LIMIT곡(예전과 같은 8곡)에만 — 유료 호출 수는 예전과 같음.
SEARCH_TRACK_CANDIDATE_LIMIT = 30
SEARCH_TRACK_ENRICH_LIMIT = 8
SEARCH_TRACK_RESULT_LIMIT = 10
SEARCH_TRACK_IMAGE_DEADLINE_SECONDS = 2.5


def _fill_track_images(tracks: list) -> list:
    """정렬 후 살아남은 곡 중 이미지 조회를 미뤄둔 것("_imageArgs")만 resolve_track_image로 채움(최대 2.5초 대기 —
    못 끝낸 곡은 이미지 없이 내려주고, 조회는 백그라운드로 끝나 캐시에 남음)."""
    targets = [(i, t) for i, t in enumerate(tracks) if t.get("_imageArgs") and not t.get("image")]
    if not targets:
        return tracks
    executor = ThreadPoolExecutor(max_workers=min(len(targets), 10))
    futures = {i: executor.submit(resolve_track_image, *t["_imageArgs"]) for i, t in targets}
    wait(list(futures.values()), timeout=SEARCH_TRACK_IMAGE_DEADLINE_SECONDS)
    executor.shutdown(wait=False)
    for i, future in futures.items():
        if future.done():
            try:
                tracks[i]["image"] = future.result(timeout=0)
            except Exception:
                pass
    return tracks


# (2026-11-18) 별칭표(alias 카탈로그) — 검색어가 backend/catalog/catalog.json의 별칭과 정확히 같으면(정규화 후) 외부 호출
# 없이 즉시 응답(search_catalog.py 주석 참고). 서버 시작 시 한 번만 읽음 — 파일이 없거나 깨져도 빈 카탈로그가 되어
# 모든 검색이 기존 파이프라인으로 감. 별칭표를 고친 뒤엔 서버를 재시작해야 반영됨.
# 응답의 "source"("catalog"/"pipeline")는 측정용 표시 필드 — 프론트는 모르는 필드를 무시하므로 영향 없음.
# 캐시 키는 따로 안 둠: 별칭표 조회 자체가 메모리 사전 조회라 Redis보다 빠르고, 기존 search:vNN 캐시보다 앞에서 처리됨.
ALIAS_CATALOG = load_catalog()
_search_log_executor = ThreadPoolExecutor(max_workers=2)


# (2026-11-18) 표시 이름과 조회용 이름 분리 — 같은 사람이 아티스트 칸엔 "IU", 곡 목록엔 "아이유"로 다르게 보이던 문제.
#   표시 이름(display): 화면용. 한글 이름이 있으면 한글, 없으면 영문 그대로(YOASOBI)
#   정식 이름(official): 응답의 officialName(새 필드) — 외부/다른 클라이언트용 공식 표기
#   조회용 이름(lookup): 아티스트 페이지/추천에서 Last.fm에 실제로 넘기는 이름. 별칭표 생성기가 아티스트마다 고른 값
#     ("아이유"로 조회하면 한글 제목, "IU"로 조회하면 영문 제목 / "라이즈"는 방송 클립이 섞이고 "RIIZE"는 깨끗함)
# 응답 키는 그대로(name은 표시 이름으로) + displayName/officialName/artistOfficialName 추가 — 프론트 호환.
# 별칭표(메모리)와 이미 있는 캐시만 봄 — 외부 호출/유료 API 없음.
def artist_names(name: str) -> dict:
    """이름 하나 -> {"id", "display", "official", "lookup"}. 별칭표에 있으면 그 값, 없으면 고정 매핑/캐시된 한글명."""
    found = ALIAS_CATALOG.find_artist(name)
    if found:
        return found
    clean = (name or "").strip()
    ko = KOREAN_ARTIST_NAME_OVERRIDES.get(clean.lower())
    if not ko and clean and not HANGUL_PATTERN.search(clean):
        ko = (get_cached(_korean_artist_cache_key(clean)) or {}).get("name")  # 캐시만 — Claude 호출 없음
    display = ko if ko and HANGUL_PATTERN.search(ko) else clean
    return {"id": None, "display": display, "official": clean, "lookup": clean}


def _with_track_display(tracks: list) -> list:
    """곡의 artist를 아티스트 칸과 같은 표시 이름으로 + artistOfficialName 추가. 별칭표에 없는 아티스트는 기존 표기 유지
    (파이프라인이 이미 한글 보완을 한 값이라 바꾸지 않음)."""
    out = []
    for t in tracks or []:
        n = artist_names(t.get("artistOfficialName") or t.get("artist") or "")
        out.append({**t, "artist": n["display"] if n["id"] else t.get("artist"), "artistOfficialName": n["official"]})
    return out


def _with_display_names(resp: dict, q: str = "") -> dict:
    """/search 응답(별칭표/파이프라인 공통)의 아티스트·곡 이름을 같은 규칙으로. 캐시된 응답에도 매번 적용(캐시 자체는 안 바꿈)."""
    official_hint = None
    if q and HANGUL_PATTERN.search(q):
        # 한글 검색어로 찾은 공식 아티스트(_resolve_official_korean_artist, 캐시만 확인): 별칭표에 없어도 검색어 자체가
        # 그 아티스트의 한글 이름(별칭의 한글 부분 == 검색어인 것만 채택하는 로직이라)
        cached = get_cached(f"search-official-artist:v1:{q.lower().strip()}") or {}
        official_hint = ((cached.get("result") or {}).get("artist") or {}).get("name")
    artists = []
    for a in resp.get("artists") or []:
        n = artist_names(a.get("officialName") or a.get("name") or "")
        display = n["display"]
        if n["id"] is None and official_hint and a.get("name") == official_hint and display == n["official"]:
            display = q.strip()
        artists.append({**a, "name": display, "displayName": display, "officialName": n["official"]})
    return {**resp, "artists": artists, "tracks": _with_track_display(resp.get("tracks"))}


def _log_search_async(x_session_id: Optional[str], q: str, artists: list, tracks: list) -> None:
    """검색 로그/최근 검색어 저장을 응답 뒤로 미룸 — 별칭표 응답의 목표(100ms 이하)를 DB 왕복이 깎아먹지 않게."""
    if not x_session_id:
        return

    def run():
        try:
            log_event(x_session_id, "search", q, result_count=len(artists) + len(tracks))
            push_search_history(x_session_id, q, image=_first_search_thumbnail(artists, tracks))
        except Exception as e:
            print(f"[catalog] 검색 로그 저장 실패(무시): {e}")

    _search_log_executor.submit(run)


def _search_from_catalog(q: str, x_session_id: Optional[str] = None) -> Optional[dict]:
    """별칭표에 있으면 /search와 같은 형식의 응답, 없거나 조회 중 오류면 None(기존 파이프라인으로 진행).
    이미지는 별칭표에 저장된 값, 없으면 기존 이미지 캐시(Redis)만 확인 — 외부 이미지 조회는 하지 않음."""
    try:
        hit = ALIAS_CATALOG.lookup(q, artist_image=cached_artist_image, track_image=cached_track_image)
    except Exception as e:
        print(f"[catalog] '{q}' 조회 실패 — 기존 파이프라인으로 진행: {e}")
        return None
    if hit is None:
        return None
    print(f"[catalog] '{q}' 별칭표 일치: 아티스트 {hit['matched']['artists']}, 곡 {hit['matched']['tracks']}")
    _log_search_async(x_session_id, q, hit["artists"], hit["tracks"])
    return {
        "artists": hit["artists"],
        "tracks": hit["tracks"],
        "tagTracks": [],
        "correctedArtistName": None,
        "aiGuessedQuery": None,
        "youtubeFallbackUsed": False,
        "cached": False,
        "source": "catalog",
    }


def _apply_related_tracks(result: dict, q: str) -> dict:
    """(2026-11-19) 곡 목록 아래가 같은 곡의 변형(Feat./Inst.)과 같은 아티스트 곡으로만 채워지던 문제 — 변형은 한 곡으로
    합치고, 별칭표에 있는 아티스트면 남는 자리를 "비슷한 아티스트"(related_artists.json)의 곡으로 채움. 실패하면 원본 그대로."""
    try:
        tracks = result.get("tracks") or []
        if not tracks:
            return result
        lead = ALIAS_CATALOG.find_artist(tracks[0].get("artistOfficialName") or tracks[0].get("artist") or "")
        if not lead or not ALIAS_CATALOG.related.get(lead["id"]):
            return result
        names = {ALIAS_CATALOG_NORMALIZE(n) for n in (lead["display"], lead["official"], lead["lookup"]) if n}
        cap = 6 if ALIAS_CATALOG_NORMALIZE(q) in names else 3  # 아티스트 이름 검색이면 그 곡을 더 많이, 곡 검색이면 적게
        new_tracks = ALIAS_CATALOG.diversify(tracks, lead["id"], cap, 10, track_image=cached_track_image)
        return {**result, "tracks": new_tracks}
    except Exception as e:
        print(f"[related] '{q}' 비슷한 곡 채우기 실패(무시): {e}")
        return result


@app.get("/search")
def search(q: str, artist: Optional[str] = None, x_session_id: Optional[str] = Header(default=None)):
    if artist and artist.strip():
        # (2026-11-23) 자동완성에서 "곡 + 아티스트"를 골라 들어오면 같은 곡의 버전(Acoustic/M/V/영문표기)만 줄줄이 나오고
        # 아래가 비슷한 곡으로 안 채워지던 문제("하루하루" 빅뱅). 별칭표에 그 곡이 그 아티스트로 있으면 별칭표 결과(원곡 +
        # 비슷한 곡 채우기)를 쓰고, 없으면 기존 결과에 변형 합치기/비슷한 곡 채우기만 적용. 실패하면 원래 결과 그대로.
        try:
            picked = ALIAS_CATALOG.find_artist(artist.strip())
            cat = _search_from_catalog(q.strip(), x_session_id) if picked else None
            if cat and cat.get("tracks"):
                lead = ALIAS_CATALOG.find_artist(cat["tracks"][0].get("artistOfficialName") or cat["tracks"][0].get("artist") or "")
                if lead and lead["id"] == picked["id"]:
                    return _with_display_names(_apply_related_tracks(cat, q), q)
        except Exception as e:
            print(f"[catalog] 자동완성 선택 검색의 별칭표 조회 실패(무시): {e}")
        return _with_display_names(_apply_related_tracks(_search_exact_pick(q.strip(), artist.strip(), x_session_id), q), q)
    catalog_result = _search_from_catalog(q, x_session_id)
    if catalog_result is not None:
        return _with_display_names(_apply_related_tracks(catalog_result, q), q)
    result = {**_search_by_query(q, x_session_id), "source": "pipeline"}
    # (2026-11-18) 영문 제목 단독 검색("leo"): 별칭표에 정규화 제목이 같은 곡이 정확히 1곡이면 맨 위에 추가(중복 제거).
    # 응답 단계에서 처리 — 파이프라인 캐시는 그대로, 별칭표를 고치면 서버 재시작만으로 반영됨.
    pinned = ALIAS_CATALOG.unique_title_track(q, track_image=cached_track_image)
    if pinned:
        key = _track_dedupe_key(pinned)
        # 별칭표 곡이 맨 위에 올라온 검색이면 그 곡의 아티스트 카드를 맨 앞에 두고, 아래 긴 꼬리(동명 무명곡)는 5곡까지만
        # — "leo"에서 유우리를 찾는데 VIXX 레오 카드와 무명곡 수십 개가 먼저 보이던 문제.
        result["tracks"] = ([pinned] + [t for t in result.get("tracks") or [] if _track_dedupe_key(t) != key])[:5]
        card = ALIAS_CATALOG.artist_card(pinned.get("artistOfficialName") or "", cached_artist_image)
        if card:
            card_key = ALIAS_CATALOG_NORMALIZE(card["name"])
            result["artists"] = [card] + [
                a for a in result.get("artists") or [] if ALIAS_CATALOG_NORMALIZE(a.get("name", "")) != card_key
            ]
    # (2026-11-22) "졸업"처럼 별칭이 여러 곡에 걸려 단정하지 못하는 검색어는, 후보 곡들(달담/브로콜리너마저)을 맨 위에 같이 보여줌
    try:
        amb = ALIAS_CATALOG.ambiguous_tracks(q, track_image=cached_track_image)
        if amb:
            amb_keys = {_track_dedupe_key(t) for t in amb}
            result["tracks"] = amb + [t for t in result.get("tracks") or [] if _track_dedupe_key(t) not in amb_keys]
    except Exception as e:
        print(f"[catalog] 모호 별칭 후보 추가 실패(무시): {e}")
    result["artists"] = _drop_title_named_artists(q, result.get("artists") or [], result.get("tracks") or [])
    return _with_display_names(_apply_related_tracks(result, q), q)


def _drop_title_named_artists(q: str, artists: list, tracks: list) -> list:
    """(2026-11-18) 곡 제목을 쳤는데 같은 이름의 무명 "아티스트"가 카드로 뜨던 문제("프리텐더"). 검색어와 이름이 같은
    아티스트가 청취자 2,000명 미만이고, 상위 곡 5개 중 제목에 검색어가 들어간 곡이 있으면 곡 검색으로 보고 카드를 뺌."""
    key = ALIAS_CATALOG_NORMALIZE(q)
    if not key or not artists:
        return artists
    title_hit = any(key in ALIAS_CATALOG_NORMALIZE(t.get("name", "")) for t in tracks[:5])
    if not title_hit:
        return artists
    kept = []
    for a in artists:
        try:
            listeners = int(a.get("listeners") or 0)
        except (TypeError, ValueError):
            listeners = 0
        if ALIAS_CATALOG_NORMALIZE(a.get("name", "")) == key:
            if ALIAS_CATALOG.find_artist(a.get("officialName") or a.get("name") or ""):
                kept.append(a)  # 별칭표에 있는 진짜 아티스트("인디고")는 이름이 곡 제목과 같아도 유지
                continue
            if listeners < 2000:
                continue
            # (2026-11-19) "키 작은 꼬마 이야기"처럼 곡 제목과 같은 이름의 가짜 아티스트가 청취자 수가 많아 남던 문제 —
            # 위 상위 곡 중 제목이 검색어와 정확히 같고 아티스트가 다른 곡이 있으면 곡 검색으로 보고 카드를 뺌.
            if any(ALIAS_CATALOG_NORMALIZE(t.get("name", "")) == key
                   and ALIAS_CATALOG_NORMALIZE(t.get("artist", "")) != key for t in tracks[:3]):
                continue
        elif key in ALIAS_CATALOG_NORMALIZE(a.get("name", "")) and listeners < 50000:
            # (2026-11-20) "졸업" → "방탄소년단들의 졸업", "들의 졸업 (Graduation)"처럼 곡/앨범 제목이 이름에 들어간
            # 가짜 "아티스트"가 카드로 뜨던 문제. 별칭표에 없는 무명 아티스트면 곡 검색으로 보고 카드를 뺌.
            if not ALIAS_CATALOG.find_artist(a.get("officialName") or a.get("name") or ""):
                continue
        kept.append(a)
    return kept


def _search_by_query(q: str, x_session_id: Optional[str] = None):
    """
    통합 검색: 아티스트 이름뿐 아니라 곡 제목으로도 찾을 수 있게 artist.search와
    track.search를 같이 호출해서 합쳐 반환. 기존 /search-artist는 아티스트 전용이라
    "노래 제목은 기억나는데 아티스트는 모르는" 상황을 못 다뤘음 — 실사용 흐름에 맞춰 확장.
    """
    # v2: §31에서 트랙 이미지 우선순위를 Last.fm→iTunes에서 iTunes→Last.fm으로 뒤집었는데,
    # 이 캐시 키를 안 바꾸면 그 전에 저장된 캐시가 만료(기본 1시간)될 때까지 옛날 이미지가
    # 계속 나감 — [[학습노트 29번]]에서 이미 겪은 "캐시 키 버전 관리" 문제와 같은 케이스.
    # v3: 쓰레기 아티스트 매치 필터링(_is_junk_artist_match, §45) 추가로 같은 이유 재적용.
    # v4: 띄어쓰기 없는 한글 검색어에 PyKoSpacing 교정 재시도(§45) 추가로 같은 이유 재적용 —
    # 이 캐시 키를 안 올리면 예전에 "결과 없음"으로 저장된 검색어들이 새 폴백을 안 타고 그대로 나감.
    # v5: 쓰레기 아티스트 판별을 "청취자 수만으로" 단순화(§50)해서 같은 이유로 재적용 — 이 키를
    # 안 올리면 예전에 걸러지지 않고 캐싱된 쓰레기 아티스트가 캐시 만료 전까지 그대로 나감.
    # v6: 띄어쓰기 없는 영문 검색어에 wordninja 교정 재시도(§52) 추가로 같은 이유 재적용 — 이 키를
    # 안 올리면 예전에 "결과 없음"으로 캐싱된 영문 검색어들이 새 폴백을 안 타고 그대로 나감.
    # v7: Claude Haiku 기반 검색어 추측 폴백(§53) 추가로 같은 이유 재적용 — 이 키를 안 올리면
    # 예전에 "결과 없음"으로 캐싱된 검색어들이 새 AI 폴백을 안 타고 그대로 나감.
    # v8: 트랙 검색에도 쓰레기 필터(_is_junk_track_match, §54) 추가로 같은 이유 재적용 — 이 키를
    # 안 올리면 예전에 팬캠/방송클립 쓰레기가 섞인 채로 캐싱된 결과가 그대로 나가고, §53 AI
    # 폴백도 여전히 발동을 못 함.
    # v9: 로직 자체는 안 바뀌었지만(§55 디버그 로그만 추가), "동암역 2번 출구"처럼 이미 "결과
    # 없음"으로 캐싱된 검색어를 강제로 다시 계산시켜서 새로 추가한 진단 로그를 터미널에서 볼 수
    # 있게 하려고 버전업 — 평소엔 로직이 안 바뀌면 버전업 안 하는 게 원칙이지만, 이번엔 "캐싱된
    # 빈 결과를 무효화해서 다시 실행시켜야 진단이 된다"는 실용적 이유로 예외적으로 올림.
    # v10: 진단 결과(§55) 트랙 쓰레기 필터를 청취자 수 임계값 -> 패턴 기반으로 재설계하고, AI
    # 폴백 트리거 조건을 "트랙이 아예 없을 때"에서 "있어도 전부 저신뢰(청취자 100명 미만)일 때"로
    # 넓힘 — 같은 이유로 재적용(예전에 저신뢰 트랙만 있는 채로 캐싱된 검색어들이 새 로직을 안
    # 타고 그대로 나가는 걸 막기 위함).
    # v11: (§56) "신뢰도" 판단이 청취자 수만 보고 검색어와의 관련성을 안 봐서, "동암역 2번 출구"
    # 검색 시 전혀 다른 곡("신풍역 2번 출구 블루스", 청취자 318명)이 인기 있다는 이유만으로
    # 전체를 "신뢰함"으로 오판해 AI 폴백이 스킵되던 버그 수정 — rapidfuzz partial_ratio로 검색어
    # 관련성까지 같이 봄. 같은 이유로 재적용(예전에 이 버그로 잘못 "신뢰함"으로 캐싱된 검색어들이
    # 새 로직을 안 타고 그대로 나가는 걸 막기 위함).
    # v12: (§57) AI 폴백이 "아티스트만 맞고 곡은 무관한" Last.fm 결과를 그대로 검증 통과시키던
    # 버그 수정(추측 곡명과 결과 곡명 사이 유사도까지 확인) + AI 폴백 캐싱을 함수 내부에서
    # 호출부로 옮기고 검증 성공/실패에 따라 TTL을 다르게 줌(90일/1일, §51과 동일한 네거티브
    # 캐시 원칙). 같은 이유로 재적용 — 예전에 잘못된 AI 추측이 섞인 채로 캐싱된 검색어들이
    # 새 로직을 안 타고 그대로 나가는 걸 막기 위함.
    # v13: (§58) v12로도 못 막은 사고 — 트랙 추측이 검증 실패했는데도, 그 트랙을 부른다고 AI가
    # 지목한 아티스트("싸이")가 원래 유명해서 Last.fm에 당연히 존재하니 "아티스트 검증 성공"으로
    # 둔갑해 완전히 무관한 아티스트 카드가 뜨고 검증됨=True로 90일 캐싱까지 되던 버그 수정 —
    # 아티스트 단독 검증은 AI가 애초에 트랙 추측을 안 했을 때만 시도하도록 좁힘. 같은 이유로
    # 재적용 — 예전에 이 버그로 잘못 캐싱된 검색어들이 새 로직을 안 타고 그대로 나가는 걸 막기 위함.
    # v14: (§59) Last.fm + AI 폴백까지 다 실패했을 때 쓰는 유튜브 검색 폴백 신규 추가
    # (`youtubeFallbackUsed` 응답 필드 추가) — 스키마가 바뀌었으니 재적용.
    # v15: v14로 처음 라이브 테스트했을 때, §58에서 고친 AI 폴백 로직 자체는 새로 실행됐지만
    # 그 안에서 참조하는 중첩 캐시(`search-ai-fallback:v1:...`)가 §58 수정 전 값을 그대로 갖고
    # 있어서 잘못된 결과가 나왔고, 그 잘못된 결과가 이 v14 캐시에 그대로 저장돼버림 — 안쪽
    # 캐시(v2로 버전업, 위 주석 참고)만 올리고 바깥쪽을 안 올리면 이미 오염된 v14 캐시가
    # 남아있어서 다시 검색해도 여전히 틀린 결과가 나감. 중첩 캐시를 고칠 땐 바깥쪽도 같이
    # 올려야 한다는 걸 이번에 직접 겪음.
    # v16: 한글 아티스트 후보 교정 score_cutoff 60→65로 상향(바로 아래 주석 참고, "위대한 쇼맨
    # ost"→"위너" 오교정 수정) — 이 키를 안 올리면 예전에 잘못 교정된 채로 캐싱된 검색어들이
    # 새 로직을 안 타고 그대로 나감.
    # v17: 트랙 쓰레기 필터에 "단체 무대"(댄스 서바이벌 방송 커버 무대 영상) 키워드 추가(§54와
    # 같은 원칙) — 이 키를 안 올리면 예전에 이 쓰레기가 안 걸러진 채로 캐싱된 검색어들이 그대로 나감.
    # v18: 장르/연대 키워드로 보이는 검색어("2010년대 kpop")는 AI 단일곡 추측/유튜브 단일곡 폴백을
    # 건너뛰고 바로 태그 기반 "모음"(tagTracks)만 쓰도록 변경 — 이 키를 안 올리면 예전에 AI가 엉뚱한
    # 곡 하나를 추측해서 "검색된 곡"에 그 한 곡만 뜨던 채로 캐싱된 검색어들이 그대로 나감.
    # v19: 장르+연대 태그를 합칠 때 순차로 다 채우고 넘어가던 걸 라운드로빈으로 바꿈(바로 아래
    # 주석 참고, "2010년대 kpop" 결과가 전부 서구 팝이던 문제 수정) — 이 키를 안 올리면 예전에
    # 한쪽 태그가 독식한 채로 캐싱된 검색어들이 그대로 나감.
    # v20: (버그 수정, 2026-10-14) "블랙핑크 뚜두뚜두"처럼 "아티스트명 + 한글로 옮겨 적은 곡명"을
    # 같이 치면, 아티스트 파트("블랙핑크")는 위 KNOWN_KOREAN_ARTIST_NAMES 교정으로 쉽게 찾아져서
    # artists가 비지 않는데, track.search는 합쳐진 문자열("블랙핑크 뚜두뚜두") 그대로를 찾아서
    # Last.fm엔 그런 제목의 곡이 없으니 0건 — 그런데 AI 추측 폴백(§53)이 `not artists`일 때만
    # 발동하도록 짜여있어서, 아티스트가 이미 찾아졌다는 이유로 정작 필요한 "곡 추측"이 아예
    # 스킵되는 게 원인이었음(실사용 중 발견). "아티스트는 맞는데 그 자체가 검색어 전체는 아님"을
    # 구분해서(corrected_artist_name이 원래 검색어와 다르면 = 뒤에 곡명으로 보이는 말이 더 있다는
    # 뜻) 그 경우엔 아티스트가 이미 있어도 트랙 추측 폴백을 같이 시도하도록 조건을 넓힘 — 이 키를
    # 안 올리면 예전에 "곡 없음"으로 캐싱된 이런 조합 검색어들이 새 로직을 안 타고 그대로 나감.
    # v21: (버그 수정, 2026-10-14) 바로 아래 AI 폴백 중첩 캐시를 v2→v3로 올린 것과 같은 이유 —
    # _build_track_results에 한글 제목 보완이 추가됐는데, 이 바깥쪽 캐시도 과거에 한글 제목 없이
    # 채워진 결과를 그대로 들고 있을 수 있어서 같이 버전업.
    # v22: 한글 제목 파싱 버그 수정(ko-title v2, 아래 search-ai-fallback v4와 동일한 이유)으로 같이 버전업
    # v25: (버그 수정, 2026-10-14) 제목은 한글로 나오는데 아티스트명은 여전히 로마자(BLACKPINK
    # 등)로 남는 버그 발견 — _apply_korean_titles에 아티스트명 보완(resolve_korean_artist_name)
    # 추가했으니 과거 캐시 무효화를 위해 버전업(v23/v24 버전 번호는 실제로 안 쓰였음 — 직전
    # 중간 수정 때 혼선으로 건너뜀, 동작엔 영향 없음).
    # v31: (2026-11-16) 영상 제목형 가짜 아티스트 필터, 정규화 중복 제거, 한글 검색어 보조 소스(iTunes)
    # 추가 — 이 키를 안 올리면 "메테오"처럼 예전에 쓰레기 결과로 캐싱된 검색어가 새 로직을 안 탐.
    # v32: (2026-11-18) 한글 아티스트 오교정(라이즈->헤이즈) 수정 — 안 올리면 잘못 교정된 결과가 캐시에 남음.
    # v33: 라이즈 등 로마자 등록 그룹은 로마자 이름으로 검색(가짜 영상 제목형 아티스트 방지)
    # v34: (2026-11-18) 곡 제목 독립 검색(Last.fm 로마자 + iTunes KR) 병합과 제목 일치 우선 정렬 추가 — 안 올리면
    # "인디고"처럼 아티스트 곡으로만 채워진 채 캐싱된 결과가 새 로직을 안 탐.
    # v35: (2026-11-18) 소스별 인기 신호를 합친 정렬 점수(track_rank_score)로 곡 순서를 정함 — 안 올리면 옛 순서가 남음.
    # v36: (2026-11-18) 한글 검색어의 공식 아티스트(Deezer/iTunes/Last.fm 별칭) 병합, 곡 후보 8 -> 30곡 후 상위 10곡.
    # v37: (2026-11-18) 아티스트를 확실히 찾았을 때 다른 가수 동명 곡의 제목 가산점을 청취자 수에 비례해 보정 — 안 올리면 옛 순서가 남음.
    # v38: (2026-11-18) 영문 제목 단독 검색에 별칭표 유일 곡 추가(응답 단계 처리지만 전후 비교를 위해 버전업)
    cache_key = f"search:v38:{q.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        if x_session_id:
            # .get()으로 방어: tagTracks 필드 추가 전에 캐싱된 옛 응답에도 안전하게 대응
            # (스키마를 바꿀 때 캐시 키를 버전업 안 해도 되도록, 없는 키는 없는 대로 취급).
            total = len(cached["artists"]) + len(cached["tracks"]) + len(cached.get("tagTracks", []))
            log_event(x_session_id, "search", q, result_count=total)
            push_search_history(x_session_id, q, image=_first_search_thumbnail(cached["artists"], cached["tracks"]))
        return {**cached, "cached": True}

    # 한글 검색어는 먼저 자체 후보 목록에서 "정확한 철자"를 찾아 그걸로 검색한다 —
    # Last.fm의 artist.search는 부분 문자열까지 매치해주는데, 이름에 우연히 같은 글자가
    # 섞인 저품질/중복 아티스트 페이지(예: "IU (아이우)", 청취자 2명)가 먼저 걸리는 걸
    # 실제로 확인함. 그래서 "결과가 없을 때만 교정 시도"가 아니라, 한글이면 아예 먼저
    # 후보 목록으로 검증된 철자를 쓰고, 그 다음에야 Last.fm 원본 검색어로 넘어간다.
    #
    # (버그 수정) "위대한 쇼맨 ost"(영화 OST를 찾으려던 검색)가 엉뚱하게 "위너"로 교정되던 문제 —
    # score_cutoff=60이 너무 낮아서, WRatio가 부분 문자열 겹침에 후한 점수를 줌("위대한"의 "위" 한
    # 글자만 겹쳐도 60점). 로컬에서 rapidfuzz로 실측한 결과, 진짜 오타/축약 케이스("아이위"→"아이유",
    # "블핑"→"블랙핑크" 등)는 전부 66.67점 이상인 반면, 이런 무관한 오탐(이 케이스, 그리고 실제
    # 유명 아티스트 "지드래곤"이 "있지"로 잘못 교정되는 것도 같은 원인으로 새로 발견함)은 정확히
    # 60.0점에 몰려있어서 65로 올리면 기존 정상 케이스는 그대로 두고 이 둘을 걸러낼 수 있음을 확인.
    # 참고로 짧은 후보 이름이 검색어에 그대로 부분 문자열로 포함되는 경우(예: "제니퍼 로렌스"→"제니")는
    # 90점까지도 나와서 점수 조정만으로 완전히 막을 순 없음 — 실사용 중 이런 사례가 실제로 보고되면
    # 그때 추가 규칙(길이 비율 등)을 고려. 이 매치가 실패하면 artist_matches가 비어서, 아래 §53 AI
    # 폴백까지 정상적으로 넘어갈 수 있게 됨(전엔 "위너"로 잘못 매치돼서 AI 폴백 자체가 스킵됐었음).
    corrected_artist_name = None
    effective_artist_query = q
    if HANGUL_PATTERN.search(q):
        # (버그 수정, 2026-11-18) "라이즈"가 후보 목록에 없어서 철자가 비슷한 "헤이즈"로 잘못 교정되던
        # 문제 — 한글 표기 매핑(KOREAN_ARTIST_NAME_OVERRIDES)에 있는 이름도 후보에 함께 넣어서, 정확히
        # 일치하는 이름은 교정 없이 그대로 검색되게 함(정확 일치가 가장 높은 점수라 오교정이 안 됨).
        known_names = list(
            dict.fromkeys(KNOWN_KOREAN_ARTIST_NAMES + list(KOREAN_ARTIST_NAME_OVERRIDES.values()) + EXTRA_KOREAN_ARTIST_NAMES)
        )
        match = fuzzy_process.extractOne(q, known_names, score_cutoff=65)
        if match and match[0] != q:
            effective_artist_query = match[0]
            corrected_artist_name = match[0]
        # (2026-11-18) "라이즈"를 Last.fm에 한글 그대로 검색하면 "RIIZE 라이즈 'D" 같은 영상 제목형
        # 가짜 아티스트가 먼저 나오고 진짜 "RIIZE"는 안 나옴 — 로마자로 등록된 그룹은 알려진 로마자
        # 이름으로 검색함. 한글로 검색해도 잘 나오는 기존 목록(KNOWN_KOREAN_ARTIST_NAMES)은 건드리지 않음.
        if effective_artist_query not in KNOWN_KOREAN_ARTIST_NAMES:
            for latin, ko in KOREAN_ARTIST_NAME_OVERRIDES.items():
                if ko == effective_artist_query:
                    effective_artist_query = latin
                    break

    # (속도 개선, 2026-10-22) track.search는 artist.search 결과와 무관(검색어 q만 사용)하므로
    # 미리 백그라운드로 던져놓고 아티스트 쪽과 동시에 기다림 — Last.fm 왕복 1회분 단축.
    _search_executor = ThreadPoolExecutor(max_workers=1)
    track_future = _search_executor.submit(
        lastfm_get, {"method": "track.search", "track": q, "limit": SEARCH_TRACK_CANDIDATE_LIMIT}
    )
    _search_executor.shutdown(wait=False)

    # (2026-11-18) 한글 검색어면 공식 아티스트 찾기도 아티스트 검색과 동시에 시작(_resolve_official_korean_artist 주석).
    # 수동 목록의 로마자 이름(effective_artist_query가 바뀐 경우)은 Last.fm 별칭이 하나도 없을 때의 안전장치로만 넘김.
    official_future = None
    if HANGUL_PATTERN.search(q):
        _official_executor = ThreadPoolExecutor(max_workers=1)
        official_future = _official_executor.submit(
            _resolve_official_korean_artist, q, effective_artist_query if effective_artist_query != q else None
        )
        _official_executor.shutdown(wait=False)

    # (2026-11-18) 곡 제목 독립 검색도 아티스트 검색과 무관하니 같이 미리 던져둠(위 _title_search_tracks 주석 참고).
    # 장르/연대 판별로 건너뛰지 않음 — _extract_genre_tag가 "인디고"를 "인디"(indie)로 잡아버려서, 정작 고치려던
    # 검색어가 제외됐었음. 진짜 장르 검색어("2010년대 kpop")는 제목이 일치하는 곡이 없으니 추가되는 것도 없음.
    _title_executor = ThreadPoolExecutor(max_workers=1)
    title_future = _title_executor.submit(_title_search_tracks, q)
    _title_executor.shutdown(wait=False)

    artist_data = lastfm_get({"method": "artist.search", "artist": effective_artist_query, "limit": 5})
    artist_matches = artist_data.get("results", {}).get("artistmatches", {}).get("artist", [])

    # 그래도 결과가 없고(한글 후보 목록에도 없었고) 영문이면, Last.fm 자체 오타 교정을 한 번 더 시도
    if not artist_matches and not HANGUL_PATTERN.search(q):
        try:
            correction_data = lastfm_get({"method": "artist.getcorrection", "artist": q})
            correction = correction_data.get("corrections", {}).get("correction")
            corrected_name = None
            if isinstance(correction, dict):
                corrected_name = correction.get("artist", {}).get("name")
            if corrected_name and corrected_name.lower() != q.lower():
                corrected_artist_name = corrected_name
                retry_data = lastfm_get({"method": "artist.search", "artist": corrected_name, "limit": 5})
                artist_matches = retry_data.get("results", {}).get("artistmatches", {}).get("artist", [])
        except Exception as e:
            # 오타 교정은 부가 기능 — 실패해도 검색 자체(빈 결과)는 그대로 진행 (장애 격리)
            print(f"[search-correction] '{q}' 교정 시도 실패 (무시하고 진행): {e}")

    artists = _build_artist_results(artist_matches)
    official_artist = None
    if official_future is not None:
        try:
            official_artist = official_future.result(timeout=OFFICIAL_ARTIST_WAIT_SECONDS)
        except Exception as e:
            print(f"[official-artist] '{q}' 대기 초과/실패 — 기존 아티스트 결과로 진행: {e!r}")
        artists = _merge_official_artist(q, official_artist, artists)

    track_data = track_future.result()
    track_matches = track_data.get("results", {}).get("trackmatches", {}).get("track", [])
    tracks = _build_track_results(track_matches, enrich_limit=SEARCH_TRACK_ENRICH_LIMIT)
    tracks = _drop_swapped_scrobbles(q, official_artist, tracks)

    # 아티스트/곡 둘 다 하나도 못 찾았고, 띄어쓰기가 하나도 없는 한글 검색어라면(§45) —
    # Last.fm 자체가 한글 띄어쓰기에 민감해서("꽃이피고지듯이"는 0건, "꽃이 피고 지듯이"는
    # 정상적으로 찾아지는 걸 직접 확인함) PyKoSpacing으로 교정한 문자열로 한 번만 더 시도.
    # 원래 검색어로 이미 뭔가 찾았으면 굳이 재시도하지 않음(정확한 조건 우선, 없을 때만 넓히는
    # 기존 폴백 패턴, [[학습노트 26번]]과 같은 원칙).
    # (§52) 위 한글 교정과 똑같은 문제가 영문 검색어("thatthat")에서도 실제로 발견됨 — 유명한
    # 곡("That That", 싸이 & 슈가)인데도 띄어쓰기를 빼면 Last.fm이 전혀 무관한 결과로 채움.
    # 한글이면 PyKoSpacing, 아니면 wordninja로 교정 — 둘 다 같은 재시도 로직을 공유함.
    corrected_spacing_query = None
    if not artists and not tracks and " " not in q:
        if HANGUL_PATTERN.search(q):
            corrected_spacing_query = _correct_korean_spacing(q)
        else:
            corrected_spacing_query = _correct_english_spacing(q)
        if corrected_spacing_query:
            retry_artist_data = lastfm_get({"method": "artist.search", "artist": corrected_spacing_query, "limit": 5})
            artists = _build_artist_results(
                retry_artist_data.get("results", {}).get("artistmatches", {}).get("artist", [])
            )
            retry_track_data = lastfm_get({"method": "track.search", "track": corrected_spacing_query, "limit": 8})
            tracks = _build_track_results(
                retry_track_data.get("results", {}).get("trackmatches", {}).get("track", [])
            )

    # (§53) 위 두 교정으로도 못 찾았으면 — 스페이싱 문제가 아니라 아예 다른 표기 체계(예: "댓댓"
    # 처럼 곡명을 한글 발음으로 옮겨 적은 경우)일 수 있어서 Claude Haiku에게 마지막으로 추측을
    # 맡김. quick-picks(§38)와 동일한 원칙: 모델이 준 아티스트/곡명을 그대로 믿지 않고 Last.fm에
    # 실제로 검색해서 진짜 있는 곡인지 재검증한 뒤에만 결과로 채택 — 모델이 지어낸 곡을 그대로
    # 내보내는 사고를 막기 위함. 재검증까지 실패하면(모델이 헛소리를 했거나 ANTHROPIC_API_KEY가
    # 없으면) 조용히 빈 결과 그대로 둠 — 검색 자체가 AI 키 유무에 좌우되면 안 되기 때문.
    # (§55) 원래는 "트랙이 하나도 없을 때만" AI 폴백을 돌렸는데, 위 쓰레기 필터 재설계에서 설명한
    # 것처럼 청취자 수로 완벽하게 걸러지지 않는 애매한 매치(패턴엔 안 걸리지만 신뢰하기엔 애매한
    # 항목)가 있으면 tracks가 비어있지 않아 AI 폴백 자체가 스킵되는 문제가 있었음. 그래서 "완전히
    # 없을 때"뿐 아니라 "있어도 전부 청취자 수가 낮아 신뢰도가 낮을 때"도 AI 폴백을 추가로 시도
    # 하도록 조건을 넓힘 — AI가 더 확실한 후보(청취자 수 많은 정식 트랙)를 찾으면 그걸 맨 앞에
    # 두고, 기존 저신뢰 트랙은 뒤에 남겨둠(완전히 지우지 않음 — AI도 못 찾으면 이거라도 보여주는
    # 게 아무것도 없는 것보단 나음).
    # (§56 버그 수정) 위 "청취자 수만으로" 신뢰도를 판단하는 로직에 실제 구멍이 있었음 — "동암역
    # 2번 출구" 검색 시 Last.fm이 "역 2번 출구"라는 부분 문자열이 겹치는 완전히 다른 곡("신풍역
    # 2번 출구 블루스", 장범준, 청취자 318명)을 매치시켰는데, 이 곡 하나가 청취자 100명을 넘긴다는
    # 이유만으로 전체 결과가 "신뢰할 만함"으로 판정돼 AI 폴백이 아예 스킵됨 — 정작 사용자가 찾던
    # 곡과는 전혀 다른 곡인데도. 청취자 수(인기도)와 검색어 관련성(진짜 찾던 곡이 맞는지)은 서로
    # 다른 축이라는 걸 놓쳤던 것 — 아무리 인기 있어도 검색어와 안 닮았으면 신뢰할 이유가 없음.
    # rapidfuzz로 검색어와 트랙명 사이의 문자열 유사도까지 같이 봐서, "인기도 O, 관련성 O"인
    # 트랙이 하나라도 있을 때만 신뢰하도록 수정.
    # 유사도 함수는 token_sort_ratio가 아니라 partial_ratio를 씀 — 로컬에서 직접 비교해보니
    # token_sort_ratio는 "동암역 2번 출구 (feat. ...)"(진짜 정답, 부가 정보가 붙어 토큰 수가
    # 늘어남)에 50점을 주고 "상수역 2번 출구"(가짜, 역 이름만 다름)엔 77.8점을 줘서 오히려
    # 가짜가 더 높게 나오는 역전 현상이 있었음. partial_ratio(부분 문자열 정렬 기반)는 검색어가
    # 트랙명에 그대로("...(feat...)"처럼 뒤에 뭔가 붙어도) 포함되는 진짜 정답엔 94~100점을 주고,
    # 글자 수는 비슷해도 핵심 단어(역 이름)가 다른 가짜엔 77.8~87.5점을 줘서 훨씬 잘 갈림 —
    # 90점을 기준으로 잡아 이 둘을 구분함.
    # (한글 검색 개선, 2026-11-16) 표기만 다른 중복("창모"/"창모 (Changmo)"/"창모(Changmo)")을 먼저 정리하고,
    # 한글 검색어인데 Last.fm 결과가 부실하면(_korean_results_poor) 보조 소스(iTunes, 막히면 Deezer)를
    # 불러 합침. 이게 AI 추측(§53)/유튜브 폴백(§59)보다 먼저라서, 보조 소스가 곡을 찾으면 둘 다 안 부름
    # (Claude/유튜브 쿼터 비용이 늘지 않음). 장르/연대 검색("2010년대 kpop")은 태그 모음용이라 제외.
    # 부실 판단은 중복 제거 "전" 개수로 함 — 같은 곡의 표기 변형만 4개 온 경우("빌었어")는 Last.fm이 곡을
    # 잘 찾은 것이라 보조 소스를 부를 필요가 없음.
    lastfm_poor = _korean_results_poor(q, artists, tracks, artist_found=bool(official_artist))
    # (2026-11-18) 여기까지의 곡은 전부 Last.fm 검색 결과 — 그 순서를 정렬 점수의 lastfm_rank 신호로 남김
    _annotate_positions(tracks, "_lastfmPos", "_lastfmTotal")
    if official_artist:
        # 검색어가 공식 아티스트 이름으로 확인됐으면 "검색어는 곡 제목"이라는 가정(_drop_title_as_artist)을 적용하지 않음 —
        # 다른 가수의 동명 곡 하나 때문에 그 아티스트의 곡이 전부 지워지는 걸 막음
        artists, tracks = _dedupe_artists(artists), _dedupe_tracks(tracks)
    else:
        artists, tracks = _drop_title_as_artist(q, _dedupe_artists(artists), _dedupe_tracks(tracks))
    aux_track_found = False
    is_tag_like_query = bool(_extract_genre_tag(q) or _extract_decade_tag(q))
    if not is_tag_like_query and lastfm_poor:
        aux = _aux_search_localized(q)
        if aux["source"] == "itunes":
            _annotate_positions(aux["tracks"], "_itunesPos", "_itunesTotal")  # iTunes 순위 → itunes_rank 신호
        if aux["tracks"] and aux["trusted"]:
            aux_track_found = True
            # Last.fm이 부실한 상황이니 보조 소스 곡을 앞에 두고, 검색어가 제목/아티스트에 들어간 곡을 위로.
            # (Last.fm 결과가 멀쩡할 땐 순서를 건드리지 않음 — 커버/영상 제목이 검색어를 포함해서 위로 올라오는 걸 방지)
            tracks = _rank_by_query(q, _dedupe_tracks(aux["tracks"] + tracks))
        elif aux["tracks"]:
            # 신뢰 못 하는 보조 결과는 뒤에만 붙임 — AI 추측이 그대로 돌고, 검증된 추측이 있으면 맨 앞에 옴
            tracks = _dedupe_tracks(tracks + aux["tracks"])
        if aux["artists"] and aux["trusted"]:
            q_key = _norm_key(q)
            lastfm_artist_relevant = bool(official_artist) or any(q_key in _norm_key(a.get("name", "")) for a in artists)
            # 기존 아티스트가 검색어와 무관하면 보조 소스 아티스트로 교체(프론트는 청취자 수 1위의 50% 미만을
            # 숨기는데 보조 소스엔 청취자 수가 없어서, 섞어두면 정작 맞는 아티스트가 가려짐)
            artists = _dedupe_artists(artists + aux["artists"]) if lastfm_artist_relevant else aux["artists"]

    # (2026-11-18) 곡 제목 독립 검색 결과를 합치고, 제목이 검색어(원문/로마자)와 같거나 포함하는 곡을 위로.
    # 아티스트 칸은 건드리지 않음("인디고" 검색 시 아티스트 인디고는 그대로). 기다림은 최대 TITLE_SEARCH_WAIT_SECONDS —
    # 넘기면 이번 응답엔 빼고(작업은 백그라운드로 끝나 캐시에 남음) 기존 결과로 진행.
    title_exact_found = False
    if title_future is not None:
        try:
            title_tracks = title_future.result(timeout=TITLE_SEARCH_WAIT_SECONDS)
        except Exception as e:
            print(f"[title-search] '{q}' 대기 초과/실패 — 이번 응답에선 제외: {e!r}")
            title_tracks = []
        if title_tracks:
            tracks = _dedupe_tracks(title_tracks + tracks)
            q_key = _fold_title(q)
            roman = _romanized_query(q)
            roman_key = _fold_title(roman) if roman else None
            title_exact_found = any(_track_title_match(q_key, roman_key, t) == 0 for t in title_tracks)
    # (2026-11-18) 곡 순서 = 정렬 점수(제목 일치 가산점 + 소스별 인기 신호 가중 평균 + 서비스 가산점) 내림차순.
    # 계산식/가중치는 track_rank_score 위 주석 참고. 아래 AI 추측/유튜브 폴백 곡은 "결과가 부실할 때의 정답 후보"라
    # 점수와 무관하게 맨 앞에 붙임(기존 동작 유지).
    tracks = _rank_tracks(q, tracks, log=True,
                          confirmed_artist_keys=set(official_artist["keys"]) if official_artist else None)
    # (2026-11-18) 후보를 30곡까지 늘렸으니 점수 상위 SEARCH_TRACK_RESULT_LIMIT곡만 남기고, 미뤄둔 이미지를 채움
    tracks = _fill_track_images(tracks[:SEARCH_TRACK_RESULT_LIMIT])

    TRACK_CONFIDENCE_LISTENER_THRESHOLD = 100
    TRACK_QUERY_SIMILARITY_THRESHOLD = 90

    def _track_matches_query_well(track: dict) -> bool:
        listeners_ok = int(track.get("listeners") or 0) >= TRACK_CONFIDENCE_LISTENER_THRESHOLD
        similarity = fuzz.partial_ratio(q.lower(), (track.get("name") or "").lower())
        return listeners_ok and similarity >= TRACK_QUERY_SIMILARITY_THRESHOLD

    tracks_low_confidence = not tracks or not any(_track_matches_query_well(t) for t in tracks)
    if aux_track_found:
        # 보조 소스는 청취자 수가 없어 위 기준으론 항상 "저신뢰"가 되지만, iTunes가 한글 별칭으로 매칭해준
        # 정식 발매곡(또는 제목이 정확히 같은 Deezer 곡)이라 신뢰함 — 그래야 AI 추측/유튜브 폴백이 불필요하게 안 불림.
        tracks_low_confidence = False
    if title_exact_found:
        # 제목이 검색어와 정확히 같은 실존 곡(Last.fm/iTunes)을 찾았으면 AI 추측/유튜브 폴백이 필요 없음
        tracks_low_confidence = False
    print(f"[search-confidence] '{q}' -> tracks_low_confidence={tracks_low_confidence}, "
          f"tracks={[(t.get('artist'), t.get('name'), t.get('listeners')) for t in tracks]}")

    # (버그 수정) "2010년대 kpop"처럼 장르/연대 키워드로 보이는 검색어를 여기서 미리 판별해둠 —
    # 원래는 이 판별을 함수 맨 아래(§32 태그 검색 블록)에서만 했는데, 그러면 AI 폴백(§53)이 먼저
    # 실행돼서 "이 장르/연대에서 아무 곡 하나"를 억지로 추측해버림(예: "2010년대 kpop" -> AI가
    # "싸이 강남스타일" 한 곡만 추측해서 "검색된 곡"에 그 한 곡만 뜨고, 정작 원하는 "여러 곡 모음"인
    # tagTracks는 그 밑에 묻혀서 사용자가 못 보고 지나침). 장르/연대 키워드가 감지되면 "특정 한 곡"을
    # 찾는 게 아니라 "모음"을 원하는 검색이라고 보고, AI 단일곡 추측/유튜브 단일곡 폴백을 아예
    # 건너뛰고 곧바로 아래 tagTracks 태그 검색 결과를 쓰도록 함.
    genre_tag = _extract_genre_tag(q)
    decade_tag = _extract_decade_tag(q)
    is_genre_or_decade_query = bool(genre_tag or decade_tag)
    # (§57) 캐싱을 여기(호출부)에서 관리 — 검증 성공/실패에 따라 TTL을 다르게 줌. 검증까지
    # 성공한 추측은 90일(같은 검색어면 누가 다시 검색해도 Claude/Last.fm 재호출 없이 바로 재사용),
    # 실패했으면(모델이 헛짚었거나 카탈로그에 없거나) 1일로 짧게 — §51에서 이미 겪은 원칙("네거티브
    # 캐시는 짧게, 안 그러면 잘못된 결과가 오래 고정됨")을 이 캐시 레이어에도 동일 적용. 캐시
    # 히트면 Claude 호출도 Last.fm 재검증 호출도 전혀 안 나가서 비용이 완전히 0임.
    AI_FALLBACK_CACHE_TTL_SUCCESS = 60 * 60 * 24 * 90
    AI_FALLBACK_CACHE_TTL_FAILURE = 60 * 60 * 24 * 1
    # v2: (§58) 트랙 추측이 실패해도 "아티스트만이라도" 검증되면 검증됨=True로 캐싱하던 버그가
    # 있었음(유명 아티스트는 관련성과 무관하게 거의 항상 검증 통과) — 이 캐시는 /search 본체의
    # cache_key(v14)와 별개의 독립된 캐시 레이어라서, /search 쪽 버전을 올려도 여긴 안 올리면
    # 예전에 잘못 "검증됨=True"로 캐싱된 값이 새 로직을 안 타고 그대로 재사용됨 — 실제로 이
    # 문제로 §58 수정이 반영 안 되는 걸 라이브에서 직접 겪음. 중첩 캐시는 바깥쪽 캐시 키를
    # 올려도 안쪽 캐시가 별도로 살아있다는 걸 놓치기 쉬우니 앞으로 주의할 것.
    # (v20) "블랙핑크 뚜두뚜두"처럼 아티스트는 찾았지만 그게 검색어 전체는 아닌 경우(뒤에 곡명으로
    # 보이는 말이 더 붙어있는 경우) — artists가 안 비어있어도 트랙 추측 폴백을 같이 시도해야 함.
    query_has_extra_beyond_artist = bool(corrected_artist_name) and q.strip().lower() != corrected_artist_name.lower()
    ai_guessed_query = None
    if (not artists or query_has_extra_beyond_artist) and tracks_low_confidence and not is_genre_or_decade_query:
        # v3: (버그 수정, 2026-10-14) _build_track_results가 한글 제목 보완(_apply_korean_titles)을
        # 포함하도록 바뀌었는데, 이 캐시는 그 함수의 "결과물"을 90일(검증 성공 시)까지 그대로
        # 얼려서 저장하는 레이어라 — 코드 수정 전에 이미 한 번 채워진 캐시가 있으면 그 안의 트랙
        # 이름엔 한글 제목이 없는 채로 90일간 고정됨(바로 위 §58 주석에서 이미 겪은 "중첩 캐시
        # 버전 안 올리면 새 로직이 반영 안 된다"는 문제와 똑같은 패턴). 그래서 이 안쪽 캐시도
        # 같이 버전업.
        # v4: ko-title 캐시 키를 v2로 올린 것과 같은 이유로 같이 버전업 (한글 제목 파싱 버그 수정)
        ai_fallback_cache_key = f"search-ai-fallback:v10:{q.lower().strip()}"
        cached_fallback = get_cached(ai_fallback_cache_key)
        if cached_fallback is not None:
            print(f"[search-ai-fallback] '{q}' -> 캐시된 결과 재사용(호출 없음), 검증됨={cached_fallback.get('verified')}")
            cached_tracks = cached_fallback.get("tracks") or []
            cached_artists = cached_fallback.get("artists") or []
            if cached_tracks:
                existing_keys = {(t["artist"].lower(), t["name"].lower()) for t in cached_tracks}
                remaining = [t for t in tracks if (t["artist"].lower(), t["name"].lower()) not in existing_keys]
                tracks = cached_tracks + remaining
            if cached_artists:
                artists = cached_artists
            ai_guessed_query = cached_fallback.get("ai_guessed_query")
        else:
            guess = _ai_guess_query(q)
            guessed_artist = (guess or {}).get("artist")
            guessed_track = (guess or {}).get("track")
            print(f"[search-ai-fallback] '{q}' -> AI 추측: artist={guessed_artist!r}, track={guessed_track!r}")
            result_tracks: list = []
            result_artists: list = []
            if guessed_artist or guessed_track:
                if guessed_track:
                    verify_track_data = lastfm_get({"method": "track.search", "track": guessed_track, "artist": guessed_artist or "", "limit": 5})
                    verified_tracks = _build_track_results(
                        verify_track_data.get("results", {}).get("trackmatches", {}).get("track", [])
                    )
                    # (§57 버그 수정) Last.fm track.search의 artist 파라미터는 엄격한 필터가 아니라
                    # 느슨한 힌트라, "아티스트는 맞는데 곡은 완전히 무관한" 결과가 그대로 검증을
                    # 통과해버리는 사고가 실제로 발생함 — AI가 "싸이 - 동암역 2번 출구"로 추측했는데
                    # 정작 검증 결과로 싸이의 "아름다운 이별 2", "Sleepless" 등 완전 무관한 곡들이
                    # 뜬 걸 라이브로 확인. "아티스트가 맞다"와 "그 아티스트의 그 곡이 맞다"는 다른
                    # 얘기라는 걸 놓쳤던 것 — Last.fm이 돌려준 곡 이름이 AI가 추측한 곡명과 실제로
                    # 닮았는지까지 partial_ratio로 한 번 더 확인해서, 이름이 안 닮은 매치는 버림.
                    verified_tracks = [
                        t for t in verified_tracks
                        if fuzz.partial_ratio(guessed_track.lower(), t["name"].lower()) >= 80
                    ]
                    if verified_tracks:
                        # 검증된 AI 추측 결과를 맨 앞에 두고, 기존 저신뢰 트랙 중 중복만 제거해서 뒤에 이어붙임
                        existing_keys = {(t["artist"].lower(), t["name"].lower()) for t in verified_tracks}
                        remaining = [
                            t for t in tracks
                            if (t["artist"].lower(), t["name"].lower()) not in existing_keys
                        ]
                        tracks = verified_tracks + remaining
                        ai_guessed_query = f"{guessed_artist} {guessed_track}".strip() if guessed_artist else guessed_track
                        result_tracks = verified_tracks
                    else:
                        print(f"[search-ai-fallback] '{q}' -> Last.fm 재검증 실패(트랙): '{guessed_artist} - {guessed_track}'와 이름이 닮은 매치를 못 찾음 (카탈로그에 없거나, 아티스트만 맞고 곡은 무관한 결과였음)")
                # (§58 버그 수정) 원래는 "트랙 추측이 실패하면" 아티스트만이라도 검증해서 보여주는
                # 로직이었는데, 이게 실제로 사고를 냄 — "동암역 2번 출구"에 대해 AI가 "싸이 - 강남역
                # 1번 출구"로 완전히 틀린 추측을 하고 트랙 검증엔 실패했는데도, "싸이"라는 아티스트
                # 자체는 워낙 유명해서 Last.fm에 당연히 존재하니까 이 아티스트 검증은 "성공"으로
                # 처리돼버려서, 검색과 전혀 무관한 "싸이" 아티스트 카드들이 화면에 뜨고 그게 90일
                # 검증됨=True로 캐싱까지 되는 사고로 이어짐. "아티스트가 실존한다"는 것과 "그 아티스트가
                # 이 검색어와 관련 있다"는 건 전혀 다른 얘기인데, 유명 아티스트는 거의 항상 존재
                # 자체는 참이라 이 구분이 없으면 사실상 검증이 무의미해짐(§57에서 트랙에 겪은 것과
                # 같은 종류의 문제). 그래서 이 아티스트 단독 검증은 "AI가 애초에 트랙 추측 자체를
                # 안 했을 때"(= 진짜로 아티스트 검색이라고 판단한 경우)만 시도하도록 좁힘 — 트랙을
                # 추측했는데 그게 틀렸으면, 아티스트만이라도 보여주지 말고 그냥 전체를 실패로 처리.
                if guessed_artist and not guessed_track and not artists:
                    verify_artist_data = lastfm_get({"method": "artist.search", "artist": guessed_artist, "limit": 5})
                    verified_artists = _build_artist_results(
                        verify_artist_data.get("results", {}).get("artistmatches", {}).get("artist", [])
                    )
                    if verified_artists:
                        artists = verified_artists
                        ai_guessed_query = guessed_artist
                        result_artists = verified_artists
                    else:
                        print(f"[search-ai-fallback] '{q}' -> Last.fm 재검증 실패(아티스트): '{guessed_artist}'를 Last.fm에서 못 찾음")

            verified_ok = bool(result_tracks or result_artists)
            ttl = AI_FALLBACK_CACHE_TTL_SUCCESS if verified_ok else AI_FALLBACK_CACHE_TTL_FAILURE
            set_cached(ai_fallback_cache_key, {
                "tracks": result_tracks,
                "artists": result_artists,
                "ai_guessed_query": ai_guessed_query,
                "verified": verified_ok,
            }, ttl=ttl)
            print(f"[search-ai-fallback] '{q}' -> 결과 캐싱함 (검증됨={verified_ok}, TTL={'90일' if verified_ok else '1일'})")

    # (§59) Last.fm(§45/§52 교정 포함) + AI 추측 재검증(§53/§57/§58)까지 다 실패했으면 — Last.fm
    # 카탈로그 자체에 이 곡이 없을 가능성이 높음("동암역 2번 출구" 라이브 진단으로 실제 확인).
    # 진짜 마지막 수단으로 유튜브 자체 검색을 시도 — Last.fm의 크라우드소싱 카탈로그보다 훨씬
    # 넓은 인덱스라 여기선 찾을 확률이 있음. Last.fm 정식 매칭이 아니라 "비검증" 결과라는 걸
    # `youtubeFallbackUsed` 플래그로 명시해서 프론트가 구분해서 보여줄 수 있게 함.
    youtube_fallback_used = False
    if not artists and tracks_low_confidence and not ai_guessed_query and not is_genre_or_decade_query:
        yt_result = _youtube_raw_query_search(q)
        if yt_result:
            youtube_track = {
                "name": yt_result["name"] or q,
                "artist": yt_result["artist"] or "알 수 없음",
                "listeners": None,
                "url": f"https://www.youtube.com/watch?v={yt_result['videoId']}",
                "image": f"https://i.ytimg.com/vi/{yt_result['videoId']}/hqdefault.jpg",
                "videoId": yt_result["videoId"],
            }
            existing_keys = {(t["artist"].lower(), t["name"].lower()) for t in tracks}
            if (youtube_track["artist"].lower(), youtube_track["name"].lower()) not in existing_keys:
                tracks = [youtube_track] + tracks
            youtube_fallback_used = True
            print(f"[search-youtube-fallback] '{q}' -> 유튜브 폴백 결과 사용: {youtube_track['artist']} - {youtube_track['name']} (videoId={yt_result['videoId']})")
        else:
            print(f"[search-youtube-fallback] '{q}' -> 유튜브에서도 못 찾음(또는 YOUTUBE_API_KEY 없음)")

    # "2010년대 kpop"처럼 아티스트/곡 이름이 아니라 장르·연대 키워드로 검색하는 경우 보완.
    # 검색어를 그대로 아티스트/곡 이름으로 못 찾을 때가 대부분이라, 두 태그(장르/연대)로 각각
    # 조회해서 합침 — Last.fm은 태그 하나만 받는 API라 "장르 AND 연대"처럼 엄밀하게 좁히진 못하고,
    # 둘 중 하나라도 걸리면 후보로 넣는 느슨한(OR에 가까운) 매칭임. 이 결과는 "정확히 이 곡을
    # 찾겠다"는 목적이 아니라 무드 탐색과 같은 "둘러보기" 성격이라, 다른 둘러보기 목록과 동일하게
    # 가사 있는 곡만 걸러서 내려줌(검색 자체와는 별개 취급).
    # (genre_tag/decade_tag는 위에서 is_genre_or_decade_query 판별용으로 이미 추출해둠 — 재사용)
    #
    # (버그 수정) "2010년대 kpop"을 검색했더니 결과가 전부 서구 팝이고 케이팝이 하나도 안 보인다는
    # 지적 — 원래는 decade_tag("2010s") 후보를 다 채운 뒤에야 genre_tag("k-pop") 후보를 뒤에
    # 덧붙이는 순서였는데, Last.fm 이용자층이 서구권에 훨씬 많아서 "2010s" 태그 하나만으로도 가사
    # 있는 곡 15개가 이미 다 채워져버려 genre_tag 후보가 최종 목록에 들어갈 기회 자체가 없었음 —
    # "OR 매칭"이라던 의도와 달리 사실상 "먼저 채운 태그가 결과를 독식"하는 구조였음. 두 태그의
    # 후보 목록을 각각 따로 모은 뒤 하나씩 번갈아 섞어서(라운드로빈), 둘 다 있는 경우 최종 결과에
    # 골고루 섞이도록 수정.
    tag_tracks = []
    if genre_tag or decade_tag:
        seen = {(t["artist"].lower(), t["name"].lower()) for t in tracks}
        tag_candidate_lists = [_tag_top_tracks(tag, 30) for tag in filter(None, [genre_tag, decade_tag])]
        candidates = []
        for i in range(max((len(lst) for lst in tag_candidate_lists), default=0)):
            for lst in tag_candidate_lists:
                if i >= len(lst):
                    continue
                track = lst[i]
                key = (track["artist"].lower(), track["name"].lower())
                if key not in seen:
                    candidates.append(track)
                    seen.add(key)
        tag_tracks = _filter_tracks_with_lyrics(candidates, 15)
        print(f"[search-tag-tracks] '{q}' -> genre_tag={genre_tag!r}, decade_tag={decade_tag!r}, "
              f"원본 후보 {len(candidates)}개 -> 가사 필터 통과 {len(tag_tracks)}개")

    _fill_artist_images(artists)
    tracks = _strip_internal_fields(_dedupe_tracks(tracks))  # 정렬용 내부 신호(_lastfmPos 등)는 응답/캐시에서 뺌

    result = {
        "artists": artists,
        "tracks": tracks,
        "tagTracks": tag_tracks,
        "correctedArtistName": corrected_artist_name,
        "aiGuessedQuery": ai_guessed_query,
        "youtubeFallbackUsed": youtube_fallback_used,
    }
    set_cached(cache_key, result)

    if x_session_id:
        log_event(x_session_id, "search", q, result_count=len(artists) + len(tracks) + len(tag_tracks))
        push_search_history(x_session_id, q, image=_first_search_thumbnail(artists, tracks))

    return {**result, "cached": False}


@app.get("/recommend")
def recommend_by_artist(artist_name: str, x_session_id: Optional[str] = Header(default=None)):
    """(2026-11-18) 한글 표시 이름("아이유")으로 와도 조회용 이름으로 바꿔 조회 — artist_names 주석 참고."""
    resp = _recommend_by_artist(artist_names(artist_name)["lookup"], x_session_id)
    return {**resp, "tracks": _with_track_display(resp.get("tracks"))}


def _recommend_by_artist(artist_name: str, x_session_id: Optional[str] = None):
    # v3: 한글 아티스트명 보완(_apply_korean_titles) 추가로 버전업
    cache_key = f"recommend:v6:{artist_name.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        if x_session_id:
            log_event(x_session_id, "recommend_click", artist_name, result_count=len(cached["tracks"]))
        return {**cached, "cached": True}

    # "추천도 둘러보는 목록이니 가사 있는 곡만" — 유사 아티스트/아티스트당 곡 수를 늘려 후보를
    # 넉넉히(최대 40) 모은 뒤, 가사 있는 곡만 걸러서 이전과 비슷한 체감 개수(15)로 자름.
    similar = lastfm_get({
        "method": "artist.getSimilar",
        "artist": artist_name,
        "limit": 8,
    })
    related_artists = similar.get("similarartists", {}).get("artist", [])

    tracks = []
    for artist in related_artists:
        top_tracks = lastfm_get({
            "method": "artist.getTopTracks",
            "artist": artist["name"],
            "limit": 5,
        })
        track_list = top_tracks.get("toptracks", {}).get("track", [])
        for track in track_list:
            tracks.append({
                "name": track["name"],
                "artist": _clean_artist_name(track["artist"]["name"]),
                "listeners": track.get("listeners"),
                "url": track.get("url"),
                "image": track_image(track),
            })

    # 국내 힙합 등 Last.fm에 "유사 아티스트" 데이터 자체가 없는 경우가 실제로 있음
    # (예: 김하온) — related_artists가 비어서 tracks도 비면, 완전히 빈 화면 대신
    # 같은 아티스트의 다른 인기곡이라도 "관련 항목"에 보여줌.
    if not tracks:
        own_top = lastfm_get({
            "method": "artist.getTopTracks",
            "artist": artist_name,
            "limit": 15,
        })
        track_list = own_top.get("toptracks", {}).get("track", [])
        for track in track_list:
            tracks.append({
                "name": track["name"],
                "artist": _clean_artist_name(track["artist"]["name"]),
                "listeners": track.get("listeners"),
                "url": track.get("url"),
                "image": track_image(track),
            })

    tracks = _filter_tracks_with_lyrics(tracks, 15)
    tracks = _apply_korean_titles(tracks)

    result = {"tracks": tracks}
    set_cached(cache_key, result)

    if x_session_id:
        log_event(x_session_id, "recommend_click", artist_name, result_count=len(tracks))

    return {**result, "cached": False}


_JUNK_TRACK_RE = re.compile(
    r"[@|]|\(4K\)|\bMV\b|M/V|official|fancam|직캠|인기가요|inkigayo|뮤직뱅크|음악중심|엠카운트다운|"
    r"live clip|performance video|teaser|reaction|\bshorts\b",
    re.IGNORECASE,
)


def _fetch_artist_top_raw(artist_name: str, limit: int) -> list:
    """Last.fm artist.getTopTracks 원본 목록. 아티스트를 못 찾으면(에러) 빈 목록."""
    try:
        data = lastfm_get({"method": "artist.getTopTracks", "artist": artist_name, "limit": limit})
        return data.get("toptracks", {}).get("track", [])
    except HTTPException as e:
        print(f"[artist-top-tracks] '{artist_name}' artist.getTopTracks 실패(빈 결과로 처리): {e.detail}")
        return []


def _clean_top_tracks(tracks: list) -> list:
    """유튜브 영상 제목 같은 가짜 곡(\"@인기가요\", \"(4K)\" 등)과 제목만 다른 중복을 걸러냄."""
    seen = set()
    out = []
    for t in tracks:
        name = t.get("name", "")
        if _JUNK_TRACK_RE.search(name):
            continue
        key = re.sub(r"[^0-9a-z가-힣]", "", name.lower())
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


@app.get("/artist-top-tracks")
def artist_top_tracks(
    artist_name: str,
    limit: int = 15,
    lyrics_only: bool = True,
    x_session_id: Optional[str] = Header(default=None),
):
    """(2026-11-18) 아티스트 페이지: "아이유"/"IU"/"아이유 (IU)" 어느 이름으로 와도 같은 조회용 이름 -> 같은 곡과 캐시."""
    resp = _artist_top_tracks(artist_names(artist_name)["lookup"], limit, lyrics_only, x_session_id)
    return {**resp, "tracks": _with_track_display(resp.get("tracks"))}


def _artist_top_tracks(
    artist_name: str,
    limit: int = 15,
    lyrics_only: bool = True,
    x_session_id: Optional[str] = Header(default=None),
):
    """
    (§61) "검색해도 검색된 곡 말고는 다 똑같다, 유튜브 뮤직처럼 검색한 것과 관련된 곡이 홈에도
    떴으면 좋겠다"는 요청으로 추가. 검색 시 홈 화면의 "지금 인기 있는 곡"/"인기 아티스트"처럼
    검색과 무관한 고정 섹션 대신, 검색한 아티스트 본인의 다른 인기곡으로 채우는 용도.

    `/recommend`와 헷갈리기 쉬운데 의도적으로 다른 엔드포인트 — `/recommend`는 `artist.getSimilar`로
    "비슷한 아티스트들"의 곡을 모으고(그 아티스트 데이터가 없으면 그제야 본인 곡으로 폴백), 이건
    처음부터 끝까지 그 아티스트 "본인"의 `artist.getTopTracks`만 씀. 검색 맥락에서 사용자가 원하는
    건 "이 아티스트와 비슷한 다른 아티스트"가 아니라 "이 아티스트의 다른 곡"이라는 좁고 명확한
    의도라서, 기존 엔드포인트를 재활용하지 않고 분리함.
    """
    # v3: 한글 제목 보완 파싱 버그 수정(ko-title v2)으로 같이 버전업 — 안 올리면 버그로
    # title=None이었던 예전 캐시가 그대로 재사용됨
    # 아티스트 상세 화면은 곡을 더 많이(limit), 가사 필터 없이(lyrics_only=false) 달라고 요청함
    limit = max(5, min(limit, 40))
    cache_key = f"artist-top-tracks:v10:{artist_name.lower().strip()}:{limit}:{int(lyrics_only)}"
    cached = get_cached(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    # (추가 수정) 라이브 확인 중 이 섹션이 그냥 안 뜨는 문제 발견 — track.search의 artist 파라미터는
    # 느슨한 힌트라 검색 결과 트랙의 artist 필드가 "싸이"처럼 Last.fm이 정식 아티스트 페이지로
    # 인식 안 하는 표기일 수 있는데, artist.getTopTracks는 정확한 아티스트명이 필요해서 여기서
    # "Artist not found" 에러가 나면 lastfm_get()이 HTTPException을 던져 그대로 500급으로 죽고
    # 있었음(§60에서 겪은 것과 같은 패턴). 실패해도 빈 목록으로 취급하고 로그를 남겨서, 다음에
    # 이 로그로 정확한 원인(진짜 아티스트 자체가 없는 건지, 표기 문제인지)을 확인할 수 있게 함.
    raw_tracks = _fetch_artist_top_raw(artist_name, max(30, limit + 10))
    if not raw_tracks:
        # "빅뱅"처럼 한글 표기가 Last.fm에선 "BIGBANG" 같은 다른 이름으로 등록된 경우가 많아서,
        # 아티스트 검색 결과의 다른 표기로 최대 3번 더 시도함(첫 번째로 곡이 나오는 이름을 씀)
        try:
            cand = lastfm_get({"method": "artist.search", "artist": artist_name, "limit": 5})
            names = [
                m["name"]
                for m in cand.get("results", {}).get("artistmatches", {}).get("artist", [])
                if m.get("name") and m["name"].lower() != artist_name.lower()
            ]
        except HTTPException:
            names = []
        for alt in names[:3]:
            raw_tracks = _fetch_artist_top_raw(alt, max(30, limit + 10))
            if raw_tracks:
                print(f"[artist-top-tracks] '{artist_name}' -> 대체 표기 '{alt}'로 조회")
                break

    print(f"[artist-top-tracks] '{artist_name}' -> Last.fm 원본 {len(raw_tracks)}곡")

    # (속도 개선) 예전엔 원본 30~50곡 전부의 이미지를 한 곡씩 순서대로 찾아서(곡마다 iTunes 등
    # 외부 호출) 아티스트에 따라 매우 느렸음. 이미지는 거르고 자른 뒤 최종 목록에 대해서만,
    # 그것도 병렬로 찾음.
    tracks = []
    for track in raw_tracks:
        tracks.append({
            "name": track["name"],
            "artist": _clean_artist_name(track["artist"]["name"]),
            "listeners": track.get("listeners"),
            "url": track.get("url"),
            "image": None,
            "_raw": track,
        })

    # "둘러보기" 목적의 목록이라 가사 있는 곡만 걸러서 내려줌(§44와 동일 원칙, 검색 자체와는 별개 취급)
    tracks = _clean_top_tracks(tracks)
    if lyrics_only:
        tracks = _filter_tracks_with_lyrics(tracks, limit)
    else:
        tracks = tracks[:limit]

    def _fill_image(t: dict) -> dict:
        raw = t.pop("_raw", None)
        try:
            t["image"] = track_image(raw) if raw else None
        except Exception:
            t["image"] = None
        return t

    with ThreadPoolExecutor(max_workers=10) as executor:
        tracks = list(executor.map(_fill_image, tracks))
    tracks = _apply_korean_titles(tracks)
    print(f"[artist-top-tracks] '{artist_name}' -> 가사 필터 통과 {len(tracks)}곡")

    result = {"tracks": tracks}
    set_cached(cache_key, result)

    if x_session_id:
        log_event(x_session_id, "artist_top_tracks_view", artist_name, result_count=len(tracks))

    return {**result, "cached": False}


# (§57) 캐싱 위치를 이 함수 안에서 호출부(search())로 옮김 — 원래는 여기서 "모델이 준 추측
# 자체"만 보고 캐싱해서, 검증(Last.fm 재확인)까지 성공했는지 여부와 무관하게 항상 같은 90일
# TTL이 붙었음. 문제는 모델이 헛다리(예: "동암역 2번 출구"를 엉뚱하게 "싸이"로 추측)를 짚어도
# 그 잘못된 추측이 그대로 90일 동안 고정된다는 것 — §51에서 이미 겪은 "네거티브 캐시는 짧게"
# 원칙과 똑같은 문제가 이 캐시 레이어에도 있었던 것. 검증 성공/실패를 아는 건 호출부라서,
# 캐싱 책임 자체를 호출부로 옮기고 이 함수는 "Claude 호출"만 순수하게 담당하도록 정리함.
def _ai_guess_query(q: str) -> Optional[dict]:
    """
    (§53) 검색이 정확한 검색어/띄어쓰기 교정(§45, §52)까지 다 실패했을 때 쓰는 마지막 수단.
    "댓댓"(That That의 한글 발음 표기)처럼 스페이싱 문제가 아니라 아예 다른 표기 체계(발음 전사,
    줄임말, 오타 등)라 규칙 기반으로는 못 잡는 경우를 위해, Claude Haiku에게 "사용자가 실제로
    찾으려던 곡이 뭘지" 추측을 받음. quick-picks(§38)와 똑같은 원칙 적용: 모델의 추측을 그대로
    믿지 않고, 호출한 쪽(search())에서 Last.fm에 실제로 존재하는지 재검증한 뒤에만 결과로 씀 —
    모델이 지어낸 곡을 그대로 내보내는 사고를 막기 위함. 캐싱은 이 함수가 아니라 호출부에서
    검증 결과까지 포함해서 함(§57 참고).
    """
    if not ANTHROPIC_API_KEY:
        return None

    prompt = f"""음악 스트리밍 앱에서 사용자가 다음과 같이 검색했는데 아무 결과도 못 찾았어: "{q}"

사용자가 실제로 찾으려던 곡을 추측해줘. 띄어쓰기가 빠졌거나, 발음을 한글로 옮겨 적었거나
(예: "댓댓" → "That That"), 줄임말이거나, 오타일 수 있어. 확신이 없어도 가장 그럴듯한 추측
하나를 줘. 다른 설명 없이 JSON 객체로만 답해줘. 형식: {{"artist": "아티스트명", "track": "곡명"}}"""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        message = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=150,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_text = message.content[0].text.strip()
    except Exception as e:
        print(f"[anthropic] 검색어 추측 요청 실패: {e}")
        return None

    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.startswith("json"):
            raw_text = raw_text[4:]
        raw_text = raw_text.strip()

    try:
        guess = json.loads(raw_text)
        if not isinstance(guess, dict):
            guess = {}
    except json.JSONDecodeError as e:
        print(f"[anthropic] 검색어 추측 JSON 파싱 실패: {e} / 원문: {raw_text[:200]}")
        guess = {}

    return guess


YOUTUBE_RAW_SEARCH_CACHE_TTL_SECONDS = 60 * 60 * 24 * 14  # 성공 시 14일 — /youtube-search(§28)와 동일 기준
YOUTUBE_RAW_SEARCH_NEGATIVE_CACHE_TTL_SECONDS = 60 * 60 * 24 * 1  # 실패 시 1일 (§51/§57과 동일한 네거티브 캐시 원칙)


def _youtube_raw_query_search(q: str) -> Optional[dict]:
    """
    (§59) Last.fm 자체 검색(§45/§52) + AI 추측 재검증(§53/§57/§58)까지 다 실패했을 때 쓰는 진짜
    마지막 수단. Last.fm은 사용자가 실제로 재생/스크로블한 기록으로 채워지는 크라우드소싱
    카탈로그라, "동암역 2번 출구"처럼 정식 발매는 됐지만 인지도가 낮은 곡은 아예 등록이 안 돼
    있을 수 있음(§55/§56/§58에서 실사용으로 확인) — 반면 유튜브는 업로드된 모든 영상이 검색
    대상이라 훨씬 넓은 인덱스이고, 사용자가 유튜브 뮤직에서 "댓댓"에 자동완성이 바로 뜨는 걸
    직접 확인한 것도 같은 이유(유튜브 자체 검색엔 이런 제약이 없음). Last.fm 메타데이터(청취자
    수, 정식 아티스트명 등) 없이 유튜브 영상 하나로 "비검증" 재생만 가능한 결과를 만들어 반환 —
    호출부(search())에서 이 결과를 "Last.fm 정식 매칭이 아니다"라고 구분해서 표시해야 함.

    비용 통제: /youtube-search(§28, 100유닛/회, 하루 한도 100회)와 같은 API를 쓰지만, 이건 검색
    자체가 아니라 "검색까지 다 실패했을 때"만 도달하는 마지막 수단이라 호출 빈도가 훨씬 낮음.
    검색어(q) 단위로 캐싱(성공 14일 / 실패 1일)해서 같은 검색어 재검색은 쿼터를 다시 안 씀.
    """
    if not YOUTUBE_API_KEY:
        return None

    cache_key = f"youtube-raw-search:{q.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached or None  # 실패 캐시는 {}로 저장돼 있어서 재호출 없이 바로 None 반환

    try:
        res = requests.get(YOUTUBE_SEARCH_URL, params={
            "part": "snippet",
            "type": "video",
            "maxResults": 1,
            "q": q,
            "key": YOUTUBE_API_KEY,
        }, timeout=5)
        if res.status_code != 200:
            print(f"[search-youtube-fallback] '{q}' 요청 실패 ({res.status_code}): {res.text[:200]}")
            return None  # 할당량 초과 등 일시적 장애는 캐싱 안 함(§51과 동일 원칙 — 장애를 영구화하지 않기 위함)
        items = res.json().get("items", [])
    except Exception as e:
        print(f"[search-youtube-fallback] '{q}' 요청 예외: {e}")
        return None

    if not items:
        set_cached(cache_key, {}, ttl=YOUTUBE_RAW_SEARCH_NEGATIVE_CACHE_TTL_SECONDS)
        return None

    item = items[0]
    video_id = item["id"]["videoId"]
    title = item.get("snippet", {}).get("title", "")
    channel_title = item.get("snippet", {}).get("channelTitle", "")
    artist, name = _parse_youtube_music_title(title, channel_title)

    result = {"videoId": video_id, "artist": artist, "name": name}
    set_cached(cache_key, result, ttl=YOUTUBE_RAW_SEARCH_CACHE_TTL_SECONDS)
    return result


class AiQuickPickFavorite(BaseModel):
    artist: str
    name: str


class AiQuickPicksRequest(BaseModel):
    favorites: list[AiQuickPickFavorite]


AI_QUICK_PICKS_COUNT = 15  # 홈 화면 "빠른 선곡" 그리드 칸 수에 맞춤 (가로 스크롤 도입 후 9→15로 증량)
AI_QUICK_PICKS_FAVORITES_CAP = 20  # 프롬프트가 너무 길어지지 않게 즐겨찾기 목록을 이만큼으로 제한


@app.post("/quick-picks/ai")
def ai_quick_picks(payload: AiQuickPicksRequest, x_session_id: Optional[str] = Header(default=None)):
    """
    "빠른 선곡"을 즐겨찾기 목록 기반 LLM 추천으로 채움. 기존 artist.getSimilar 방식(§37)은
    즐겨찾기 중 아티스트 하나만 무작위로 골라 그 아티스트와 비슷한 다른 아티스트들을 넓히는
    방식이라 "취향 전체"를 보진 못했는데, 여기서는 즐겨찾기 목록 전체를 LLM에게 한 번에 보여주고
    새로운 곡을 추천받음 — 대신 모델이 실제로 존재하지 않는 곡을 지어낼 위험이 있어서, 추천받은
    "아티스트 - 곡" 각각을 Last.fm track.search로 재검증해서 실존이 확인된 곡만 통과시킨다
    (모델이 곡을 새로 만들어내게 하지 않고, "이름표만 받고 실제 데이터는 우리 쪽에서 다시 채우는" 방식
    — 존재하지 않는 곡을 그대로 내보내는 사고를 막기 위한 의도적 설계).
    """
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY가 설정되지 않았습니다")
    if not payload.favorites:
        raise HTTPException(status_code=400, detail="즐겨찾기한 곡이 없습니다")

    # 비용 통제: 세션+날짜 단위로 캐싱해서 새로고침할 때마다 실제 LLM 호출이 나가지 않게 함
    # (즐겨찾기는 자주 안 바뀌니까 하루 한 번이면 충분하다는 판단 — 호출당 약 $0.002~0.003).
    # v2: 이미지 유튜브 썸네일 폴백(§39) 추가로 계산 로직이 바뀌어서 캐시 키 버전업.
    # v3: 가로 스크롤 UI 도입에 맞춰 개수를 9→15로 늘려서 또 한 번 버전업
    # (오늘 이미 저장된 옛 캐시가 9곡짜리 그대로 나가는 걸 막기 위함 — [[학습노트 36번]]과 같은 이유).
    cache_key = f"quick-picks-ai:v4:{x_session_id or 'anon'}:{date.today().isoformat()}"
    cached = get_cached(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    favorites = payload.favorites[:AI_QUICK_PICKS_FAVORITES_CAP]
    favorites_text = "\n".join(f"- {f.artist} - {f.name}" for f in favorites)

    prompt = f"""다음은 한 사용자가 즐겨찾기한 곡 목록이야:
{favorites_text}

이 취향을 바탕으로, 사용자가 좋아할 만한 새로운 곡을 {AI_QUICK_PICKS_COUNT * 2}개 추천해줘.
반드시 실제로 존재하는 곡이어야 하고, 위 목록에 이미 있는 곡은 추천에서 제외해줘.
다른 설명 없이 JSON 배열로만 답해줘. 형식: [{{"artist": "아티스트명", "track": "곡명"}}, ...]"""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        message = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_text = message.content[0].text.strip()
    except Exception as e:
        print(f"[anthropic] 추천 요청 실패: {e}")
        raise HTTPException(status_code=502, detail="AI 추천 요청에 실패했습니다")

    # 모델이 가끔 ```json 코드블록으로 감싸서 주는 경우가 있어서 벗겨냄
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.startswith("json"):
            raw_text = raw_text[4:]
        raw_text = raw_text.strip()

    try:
        suggestions = json.loads(raw_text)
    except json.JSONDecodeError as e:
        print(f"[anthropic] JSON 파싱 실패: {e} / 원문: {raw_text[:300]}")
        raise HTTPException(status_code=502, detail="AI 추천 응답을 해석하지 못했습니다")

    seen = {(f.artist.lower().strip(), f.name.lower().strip()) for f in favorites}
    tracks = []
    for item in suggestions:
        if len(tracks) >= AI_QUICK_PICKS_COUNT:
            break
        if not isinstance(item, dict):
            continue
        artist = str(item.get("artist", "")).strip()
        track_name = str(item.get("track", "")).strip()
        if not artist or not track_name:
            continue
        key = (artist.lower(), track_name.lower())
        if key in seen:
            continue

        # 모델이 지어낸(존재하지 않는) 곡일 수 있으니, Last.fm track.search로 실제 존재 여부와
        # 정확한 메타데이터(청취자 수, 정식 아티스트명 등)를 다시 조회해서 검증한다.
        try:
            search_data = lastfm_get({"method": "track.search", "track": track_name, "artist": artist, "limit": 1})
        except HTTPException:
            continue
        matches = search_data.get("results", {}).get("trackmatches", {}).get("track", [])
        if not matches:
            continue
        match = matches[0]
        matched_artist = _clean_artist_name(match.get("artist", ""))
        matched_key = (matched_artist.lower(), match["name"].lower())
        if matched_key in seen:
            continue
        seen.add(key)
        seen.add(matched_key)

        image = resolve_track_image(matched_artist, match["name"], match.get("image", []))

        tracks.append({
            "name": match["name"],
            "artist": matched_artist,
            "listeners": match.get("listeners"),
            "url": match.get("url"),
            "image": image,
        })

    result = {"tracks": tracks}
    set_cached(cache_key, result, ttl=60 * 60 * 24)  # 하루 — 캐시 키의 날짜 단위와 의미를 맞춤

    if x_session_id:
        log_event(x_session_id, "quick_picks_ai", "", result_count=len(tracks))

    return {**result, "cached": False}


SIMILAR_TRACKS_RAW_CAP = 40  # 가사 필터로 걸러질 걸 감안해서, 후보 자체는 이만큼 넉넉히 모아둠
# (§48) 원래 15였는데, "다음 트랙 큐를 눌러서 곡을 바꿀 때마다 목록이 계속 늘어나는 게 어색하다,
# 처음부터 많이 나오게 할 수 없냐"는 피드백으로 25로 올림 — 프론트 이어붙이기(§47) 로직
# 덕분에 첫 호출부터 큐가 훨씬 꽉 차 보이고, 최대치(프론트 MAX_QUEUE_SIZE=40)까지도 이어붙이기
# 한두 번이면 도달함. 너무 크게 올리지 않은 이유는 아래 이미지 리졸브 비용과 직결되기 때문.
SIMILAR_TRACKS_FINAL_COUNT = 25  # 가사 있는 곡만 걸러낸 뒤 큐에 실제로 담을 개수
SIMILAR_TRACKS_CACHE_VERSION = "v15"  # similar_tracks()와 next-tracks override 등록/삭제 엔드포인트가 같이 참조함. v10: 한글 제목/아티스트명 보완(_apply_korean_titles) 추가로 버전업

# (§84) Last.fm 유사곡/유사 아티스트 결과가 이보다 적으면 AI 폴백을 추가로 돌림. "도요한"처럼
# artist.getSimilar가 결과 1개만 던지는 경우가 실사용 중 발견돼서 추가 — 그 1개 결과도 그대로
# 쓰면(§46/§81에서 계속 봐온) 엉뚱한 아티스트일 위험이 크니, 너무 적을 땐 아예 보충이 필요하다고 봄.
AI_NEXT_TRACK_FALLBACK_MIN_COUNT = 5
AI_NEXT_TRACK_FALLBACK_COUNT = 8  # Claude에게 요청할 추천 개수


def _curated_catalog_pool() -> list[tuple[str, str, str]]:
    """
    CURATED_DOMESTIC_MOOD_TRACKS 전체를 (아티스트, 곡명, 무드) 평탄화한 목록. 같은 곡이 여러
    무드에 걸쳐 등록돼 있으면 처음 나온 무드만 대표로 남김(프롬프트에 중복 안 보이게).
    매 요청마다 새로 만들어도 손해 없을 정도로 가벼움(총 100여 곡 수준)이라 따로 캐싱 안 함.
    """
    seen = set()
    pool = []
    for mood, pairs in CURATED_DOMESTIC_MOOD_TRACKS.items():
        for pool_artist, pool_track in pairs:
            key = (pool_artist.lower().strip(), pool_track.lower().strip())
            if key in seen:
                continue
            seen.add(key)
            pool.append((pool_artist, pool_track, mood))
    return pool


def _ai_next_track_fallback(artist: str, track: str, exclude: set) -> list[dict]:
    """
    (§84) "수작업으로 모든 곡에 다 등록해줄 수는 없는데, Last.fm 데이터가 얇은 인디 곡은
    여전히 엉뚱한 결과가 나온다"는 문제를 풀기 위한 마지막 폴백. §83 수작업 override와 달리
    모든 곡을 미리 등록해둘 순 없으니, 우리가 이미 검증해둔 CURATED_DOMESTIC_MOOD_TRACKS
    전체 목록을 Claude Haiku에게 보여주고 **그 목록 안에서만** 지금 재생 중인 곡과 어울리는
    걸 고르게 함. "빠른 선곡"(/quick-picks/ai)과 달리 모델이 새 곡을 지어내게 하지 않음 —
    지어낸 곡을 Last.fm으로 재검증하는 대신, 애초에 "검증된 목록 중에서 고르기"로 범위를
    제한해서 환각 위험 자체를 없앰(그래도 응답에 목록 밖 곡이 섞여 오면 아래에서 걸러냄).
    """
    if not ANTHROPIC_API_KEY:
        return []

    pool = _curated_catalog_pool()
    if not pool:
        return []

    pool_lookup = {(a.lower().strip(), t.lower().strip()): (a, t) for a, t, _mood in pool}
    pool_text = "\n".join(f"- {a} - {t} ({mood})" for a, t, mood in pool)

    prompt = f"""지금 "{artist} - {track}"를 재생 중이야.

아래는 우리 서비스에 이미 등록돼서 검증된 곡 목록이야(괄호 안은 무드 태그):
{pool_text}

위 목록 중에서, 지금 재생 중인 곡과 장르/분위기가 잘 어울려서 "다음 트랙"으로 이어 틀기
좋은 곡을 {AI_NEXT_TRACK_FALLBACK_COUNT}개 골라줘. 반드시 위 목록에 있는 곡만 골라야 하고,
목록에 없는 곡을 새로 만들어내면 안 돼. 지금 재생 중인 곡 자체는 제외해줘.
다른 설명 없이 JSON 배열로만 답해줘. 형식: [{{"artist": "아티스트명", "track": "곡명"}}, ...]"""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        message = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_text = message.content[0].text.strip()
    except Exception as e:
        print(f"[anthropic] 다음 트랙 폴백 요청 실패: {e}")
        return []

    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.startswith("json"):
            raw_text = raw_text[4:]
        raw_text = raw_text.strip()

    try:
        suggestions = json.loads(raw_text)
    except json.JSONDecodeError as e:
        print(f"[anthropic] 다음 트랙 폴백 JSON 파싱 실패: {e} / 원문: {raw_text[:300]}")
        return []

    picked_pairs = []
    for item in suggestions:
        if not isinstance(item, dict):
            continue
        picked_artist = str(item.get("artist", "")).strip()
        picked_track = str(item.get("track", "")).strip()
        key = (picked_artist.lower(), picked_track.lower())
        if key not in pool_lookup:
            continue  # 목록 밖 곡을 답했으면 환각으로 보고 버림 — 검증 없이는 못 내보냄
        if key in exclude:
            continue
        exclude.add(key)
        picked_pairs.append(pool_lookup[key])

    return _resolve_curated_tracks(picked_pairs)


AI_FREE_NEXT_TRACK_COUNT = 14


def _ai_free_next_track_fallback(artist: str, track: str, exclude: set) -> list[dict]:
    """
    (2026-10-25) 권오선처럼 Last.fm 데이터가 거의 없는 래퍼/발라드 곡에서, 위 §84 폴백이 "검증된 큐레이션
    목록(힙합 아티스트가 거의 없음) 안에서만" 고르다 보니 아이유/Crush 같은 엉뚱한 곡이 다음 트랙으로 나오던
    문제 — 이번엔 모델이 목록 제약 없이 "같은 장르/씬의 실제 곡"을 직접 추천하게 하고, 환각을 막기 위해
    추천된 곡을 전부 Last.fm track.search로 다시 검증(_resolve_curated_tracks)해서 실존하는 곡만 통과시킴.
    """
    if not ANTHROPIC_API_KEY:
        return []

    prompt = f"""지금 "{artist} - {track}"를 재생 중이야.

이 곡과 장르와 분위기가 같은 곡을 "다음 트랙"으로 이어 틀려고 해. 같은 씬(예: 한국 힙합 래퍼의 곡이면 다른 한국
래퍼들의 곡, 한국 발라드면 비슷한 한국 발라드, 해외 곡이면 비슷한 해외 곡)에서 실제로 존재하는 곡을
{AI_FREE_NEXT_TRACK_COUNT}개 추천해줘. 장르가 다르거나 인기만 많은 아무 곡이나 넣지 마. 같은 아티스트는 최대 2곡까지만
넣고, 지금 재생 중인 곡 자체는 제외해줘. 곡 제목과 아티스트명은 정확한 공식 표기로 적어줘.
다른 설명 없이 JSON 배열로만 답해줘. 형식: [{{"artist": "아티스트명", "track": "곡명"}}, ...]"""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        message = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_text = message.content[0].text.strip()
    except Exception as e:
        print(f"[anthropic] 다음 트랙 자유 추천 요청 실패: {e}")
        return []

    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.startswith("json"):
            raw_text = raw_text[4:]
        raw_text = raw_text.strip()

    try:
        suggestions = json.loads(raw_text)
    except json.JSONDecodeError as e:
        print(f"[anthropic] 다음 트랙 자유 추천 JSON 파싱 실패: {e} / 원문: {raw_text[:300]}")
        return []

    picked_pairs = []
    for item in suggestions:
        if not isinstance(item, dict):
            continue
        picked_artist = str(item.get("artist", "")).strip()
        picked_track = str(item.get("track", "")).strip()
        if not picked_artist or not picked_track:
            continue
        key = (picked_artist.lower(), picked_track.lower())
        if key in exclude:
            continue
        exclude.add(key)
        picked_pairs.append((picked_artist, picked_track))

    return _resolve_curated_tracks(picked_pairs)


# (2026-10-25) 장르 게이트 — Last.fm 유사 아티스트가 장르가 전혀 다른 아티스트를 섞어주는 문제(래퍼
# 곡 다음에 아이유 등)를 곡/사용자 수와 상관없이 자동으로 걸러내기 위한 검증. 시드 아티스트와 후보
# 아티스트의 Last.fm 상위 태그를 단어 단위로 비교해서, 양쪽 다 태그가 있는데 겹치는 단어가 하나도
# 없으면 탈락시킴(태그가 없으면 판단 불가라 통과). "korean", "seen live" 같은 범용 태그는 비교에서 뺌.
_GENERIC_TAG_TOKENS = {
    "korean", "korea", "south", "k", "seen", "live", "favorites", "favourites", "favorite", "male",
    "female", "vocalists", "vocalist", "singer", "songwriter", "00s", "10s", "20s", "90s", "80s",
    "70s", "60s", "good", "best", "awesome", "love", "loved", "beautiful", "music", "artist", "my",
    "all", "kpop", "pop", "asian", "j", "japanese", "american", "british", "english", "usa", "uk",
}
# 서로 같은 계열로 취급할 단어들(한쪽이 "hip-hop", 다른 쪽이 "rap"만 달아도 겹친다고 봄).
_TAG_TOKEN_ALIASES = {
    "hip": "hiphop", "hop": "hiphop", "hiphop": "hiphop", "rap": "hiphop", "trap": "hiphop",
    "rnb": "rnb", "r&b": "rnb", "soul": "rnb", "ballad": "ballad", "ballads": "ballad",
    "indie": "indie", "folk": "indie", "acoustic": "indie", "rock": "rock", "punk": "rock",
    "metal": "rock", "alternative": "rock", "electronic": "electronic", "edm": "electronic",
    "dance": "electronic", "house": "electronic", "jazz": "jazz",
}


def _artist_genre_tokens(artist_name: str) -> set:
    cache_key = f"artist-genre-tokens:v1:{artist_name.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        return set(cached)
    tokens: set = set()
    try:
        data = lastfm_get({"method": "artist.getTopTags", "artist": artist_name})
        tags = data.get("toptags", {}).get("tag", [])[:6]
        for t in tags:
            try:
                if int(t.get("count") or 0) < 15:
                    continue
            except (TypeError, ValueError):
                continue
            for word in re.split(r"[^0-9a-zA-Z&가-힣]+", (t.get("name") or "").lower()):
                if not word or word in _GENERIC_TAG_TOKENS:
                    continue
                tokens.add(_TAG_TOKEN_ALIASES.get(word, word))
    except Exception:
        pass  # 태그 조회 실패 — 빈 집합(판단 불가 → 통과)
    set_cached(cache_key, sorted(tokens), ttl=60 * 60 * 24 * 7)
    return tokens


def _filter_by_genre_gate(seed_artist: str, tracks: list) -> list:
    seed_tokens = _artist_genre_tokens(seed_artist)
    if not seed_tokens:
        return tracks
    names = sorted({t["artist"] for t in tracks if t.get("artist")})
    if not names:
        return tracks
    with ThreadPoolExecutor(max_workers=min(len(names), 8)) as executor:
        token_map = dict(zip(names, executor.map(_artist_genre_tokens, names)))
    kept = []
    for t in tracks:
        cand = token_map.get(t.get("artist"), set())
        if not cand or (cand & seed_tokens):
            kept.append(t)
        else:
            print(f"[similar-tracks] 장르 불일치로 제외: {t.get('artist')} - {t.get('name')} (시드 {seed_artist} {sorted(seed_tokens)} vs {sorted(cand)})")
    return kept


@app.get("/similar-tracks")
def similar_tracks(
    artist: str,
    track: str,
    allow_youtube: bool = True,
    x_session_id: Optional[str] = Header(default=None),
):
    """(2026-11-18) 재생 중인 곡의 아티스트가 한글 표시 이름이어도 조회용 이름으로 — artist_names 주석 참고."""
    # 관리자가 등록한 "다음 트랙" 오버라이드는 등록할 때 쓴 이름이 키라서, 원래 이름으로 등록된 게 있으면 원래 이름 그대로
    has_override = get_cached(_next_track_override_key(artist, track)) is not None
    lookup = artist if has_override else artist_names(artist)["lookup"]
    resp = _similar_tracks(lookup, track, allow_youtube, x_session_id)
    return {**resp, "tracks": _with_track_display(resp.get("tracks"))} if isinstance(resp, dict) else resp


def _similar_tracks(
    artist: str,
    track: str,
    allow_youtube: bool = True,
    x_session_id: Optional[str] = None,
):
    """
    미니 플레이어 "다음 트랙" 자동 재생 큐용. "유튜브 뮤직처럼 지금 듣는 곡이랑 비슷한 곡을
    계속 이어서 틀어줬으면 좋겠다"는 피드백으로 추가 — 곡이 끝나면 프론트가 이 목록의
    맨 앞 곡으로 자동 재생을 이어감(app/page.tsx의 handleTrackEnded).

    track.getSimilar(이 곡과 비슷한 곡)를 우선 쓰고, 결과가 부족하면(케이팝/국힙처럼 트랙 단위
    유사곡 데이터 자체가 빈약한 경우가 실제로 있음 — /recommend와 같은 한계) artist.getSimilar로
    비슷한 아티스트를 찾아 그 아티스트들의 인기곡으로 보충함(완전히 비었을 때만이 아니라, 트랙
    기반 결과가 적을 때도 같이 섞어서 큐가 너무 짧아지지 않게 함) — /recommend의 폴백과 같은 패턴.

    (§46) 재생 중인 아티스트 이름만으로 artist.getSimilar를 부르면, 그 이름을 쓰는 완전히
    다른 동명이인으로 잘못 매칭되는 경우를 실제로 발견함 — 예: 오디션 프로그램에서 "꽃이 피고
    지듯이"를 리메이크한 "Hanz"로 조회했더니, 노르웨이 칠합 프로듀서 "Hanz"(청취자 12만명)의
    유사 아티스트(전혀 무관한 장르)가 나옴. 청취자 수 격차나 장르 태그로는 이 오매칭을 구분할
    방법이 없었음(원래 인기 아티스트도 곡 하나보다 아티스트 전체 청취자가 훨씬 많은 게 정상이라
    그 격차 자체가 신호가 안 됨). 대신 같은 제목의 다른 버전들(track.search, 아티스트 무관)
    중 가장 많이 들은 아티스트를 찾아서, 유사 아티스트 조회는 그 아티스트 이름으로 대신 함 —
    커버/리메이크 버전이 원곡보다 Last.fm 데이터가 빈약한 건 흔한 패턴이라, 더 잘 알려진
    버전의 아티스트가 장르적으로 훨씬 신뢰할 만한 유사 아티스트 그래프를 갖고 있을 가능성이 큼.
    """
    # v5: (§60) Last.fm 후보가 하나도 없을 때 유튜브 "이 아티스트의 다른 곡"으로 채우는 폴백 추가
    # — 스키마/로직이 바뀌었으니 재적용(예전에 빈 목록으로 캐싱된 아티스트들이 새 폴백을 안 타고
    # 그대로 나가는 걸 막기 위함).
    # v6: "원래 아티스트가 검색 결과에 아예 없을 때만" 대표 버전으로 대체하도록 조건을 좁힌 1차 시도
    # — 근데 Last.fm이 아티스트명을 한글/영문 중 하나로만 줘서(예: "Bolbbalgan4" 입력에 검색 결과는
    # "볼빨간사춘기") 이름 문자열 비교 자체가 항상 실패해 효과가 없었음(§81). v7: 이름 비교 대신
    # 원래 아티스트명으로 artist.getSimilar를 직접 호출해보고 결과가 있으면 그대로 쓰는 방식으로
    # 재작성 — 표기가 뭐든 Last.fm이 그 이름을 인식하기만 하면 됨. v6 때 이미 잘못 캐싱된 것도 무효화.
    # v8(§83): 수작업 "다음 트랙" override 체크를 맨 앞에 추가 — 이 키가 바뀐 게 아니라 분기 자체가
    # 새로 생긴 거라, 예전에 override 없이 캐싱된 결과가 override 등록 후에도 그대로 나가지 않도록
    # 버전업. v9(§84): Last.fm 결과가 빈약할 때 Claude Haiku 폴백(큐레이션 목록 중에서만 고름)
    # 추가 — 로직이 또 바뀌었으니 재버전업. (버전 문자열을 SIMILAR_TRACKS_CACHE_VERSION 상수로
    # 뺀 이유: override 등록/삭제 엔드포인트에서도 같은 캐시 키를 지워야 하는데, 문자열을 따로
    # 하드코딩해두면 다음에 또 버전을 올릴 때 한 군데를 깜빡하기 쉬움 — 실제로 이번에도 처음엔
    # 그렇게 3군데 중 2군데만 고치고 지나갈 뻔함.)
    cache_key = f"similar-tracks:{SIMILAR_TRACKS_CACHE_VERSION}:{artist.lower().strip()}:{track.lower().strip()}"  # v4: 최종 개수 15→25 증량 + 이미지 지연 리졸브로 변경(§48). v3: 대표 버전 아티스트로 유사 아티스트 조회하도록 변경(§46)
    cached = get_cached(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    # (§83) 운영자가 수작업으로 등록해둔 "다음 트랙" 매핑이 있으면 Last.fm을 아예 안 부르고
    # 그걸 그대로 씀. §81까지 고쳐도 "여행"처럼 제목이 흔한 인디 곡은 Last.fm 데이터 자체가
    # 얇아서(§82에서 확인한 ListenBrainz/Deezer도 마찬가지) 언제든 다시 장르 불일치가 재발할
    # 수 있는데, 이 수작업 매핑은 외부 데이터에 전혀 의존하지 않아서 그 문제 자체가 안 생김.
    # 가사 수동 등록(/lyrics/override)과 같은 패턴 — 오디오 파일은 전혀 안 건드리고, "이 곡
    # 다음엔 이 곡"이라는 텍스트 정보만 직접 저장해둠.
    override_pairs = get_cached(_next_track_override_key(artist, track))
    if override_pairs:
        resolved = _resolve_curated_tracks([(p["artist"], p["track"]) for p in override_pairs])
        result = {"tracks": resolved[:SIMILAR_TRACKS_FINAL_COUNT], "source": "manual_override"}
        set_cached(cache_key, result, ttl=60 * 60 * 24 * 7)  # 수작업 등록이라 자주 안 바뀜 — 1주일
        return {**result, "cached": False}

    seen = {(artist.lower().strip(), track.lower().strip())}  # 지금 재생 중인 곡 자체는 큐에서 제외
    tracks = []

    # (§48) 이미지 조회(iTunes 호출)를 여기서 바로 하지 않고 "_lastfm_images"에 원본 이미지
    # 배열만 잠깐 담아둠 — 최종적으로 큐에 남는 건 최대 40개 원시 후보 중 가사 필터를 통과한
    # SIMILAR_TRACKS_FINAL_COUNT(25)개뿐인데, 예전엔 그 필터링 전에 40개 전부의 이미지를
    # 미리 조회해서 정작 안 쓰이는 15곡어치 iTunes 호출이 낭비되고 있었음. 필터를 통과한
    # 후보만 나중에 한 번에 resolve_track_image()로 이미지를 채움 — 캐시(§48)와 합쳐지면
    # 한 번의 요청에서 iTunes를 부르는 횟수가 최대 40회에서 최대 25회로 줄어듦.
    def add_track(item):
        name = item.get("name")
        raw_artist_name = item["artist"]["name"] if isinstance(item.get("artist"), dict) else item.get("artist")
        artist_name = _clean_artist_name(raw_artist_name) if raw_artist_name else raw_artist_name
        if not name or not artist_name:
            return
        key = (artist_name.lower().strip(), name.lower().strip())
        if key in seen:
            return
        seen.add(key)
        tracks.append({
            "name": name,
            "artist": artist_name,
            "listeners": item.get("playcount") or item.get("listeners"),
            "url": item.get("url"),
            "image": None,
            "_lastfm_images": item.get("image", []),
        })

    # (§60 추가 수정) lastfm_get()은 Last.fm이 "Track not found"(error 6) 같은 정상적인 실패
    # 응답을 줘도 HTTPException을 던져서 엔드포인트 전체가 400으로 죽어버림 — §59 유튜브 폴백으로만
    # 존재하는 곡(예: "Dom" - "동암역 2번출구")은 애초에 Last.fm에 없는 게 당연한데, 그럴 때마다
    # 여기서 바로 죽어서 정작 아래에 이미 구현해둔 §60 유튜브 대체 폴백까지 도달을 못 하고 있었음.
    # 이 곡을 못 찾은 건 "결과가 없는" 정상 케이스로 취급해서 빈 목록으로 계속 진행하도록 함.
    try:
        data = lastfm_get({
            "method": "track.getSimilar",
            "artist": artist,
            "track": track,
            "limit": 10,
        })
        for item in data.get("similartracks", {}).get("track", []):
            add_track(item)
    except HTTPException as e:
        print(f"[similar-tracks] '{artist} - {track}' track.getSimilar 실패(빈 결과로 처리): {e.detail}")

    # 트랙 단위 유사곡이 없거나 적으면(예: 10곡 미만) 아티스트 단위로 보충 — "다음 트랙" 개수가
    # 아티스트마다 들쭉날쭉해지는 걸(어떤 곡은 9개, 어떤 곡은 없음) 막기 위해 항상 넉넉히 채워둠.
    if len(tracks) < SIMILAR_TRACKS_RAW_CAP:
        # 유사 아티스트 조회에 쓸 이름을 정함 — 기본은 지금 재생 중인 아티스트 그대로지만,
        # Last.fm이 그 이름 자체를 모르면(커버/리메이크 등) 같은 제목의 다른(더 많이 들은)
        # 버전으로 바꿔서 오매칭 위험을 줄임(§46).
        #
        # (버그 수정, 2026-10-07, 2차) "여행"(Bolbbalgan4)처럼 제목이 흔한 단어 하나뿐인 곡에서,
        # 전혀 무관한 영어 인디/이모밴드로 "다음 트랙"이 채워지는 걸 실사용 중 발견. 처음엔
        # "원래 아티스트가 검색 결과에 있으면 안 바꾼다"로 고쳤는데도 재현됨 — Last.fm이 track.search
        # 결과의 아티스트명을 한글("볼빨간사춘기")로 주는데, 우리 큐레이션엔 영문("Bolbbalgan4")으로
        # 적혀있어서 문자열 비교 자체가 실패했던 것(같은 아티스트인데 표기가 달라 "못 찾음"으로 오판).
        # 이름 비교로 "같은 아티스트인지" 판단하는 대신, **원래 아티스트 이름으로 artist.getSimilar를
        # 먼저 직접 호출해보고, 그게 비어있을 때만** 대표 버전 찾기로 넘어가도록 바꿈 — 표기가 뭐든
        # Last.fm이 그 이름 자체를 인식하기만 하면(대부분의 경우) 원래 아티스트를 그대로 쓰게 됨.
        expand_artist_name = artist
        similar_artists_data = None
        try:
            similar_artists_data = lastfm_get({"method": "artist.getSimilar", "artist": artist, "limit": 6})
            if not similar_artists_data.get("similarartists", {}).get("artist"):
                similar_artists_data = None  # 원래 아티스트로는 결과가 비어서 아래 대체 로직으로
        except HTTPException:
            similar_artists_data = None

        if similar_artists_data is None:
            # 원래 아티스트 이름 자체를 Last.fm이 모르는 경우(커버/리메이크 등)에만 여기로 옴 —
            # 같은 제목의 다른(더 많이 들은) 버전을 찾아 그 아티스트로 대신 조회
            try:
                versions_data = lastfm_get({"method": "track.search", "track": track, "limit": 10})
                versions = versions_data.get("results", {}).get("trackmatches", {}).get("track", [])

                def _listeners(v):
                    try:
                        return int(v.get("listeners") or 0)
                    except (TypeError, ValueError):
                        return 0

                best_version = max(versions, key=_listeners, default=None)
                if best_version and _listeners(best_version) > 0:
                    best_artist_name = _clean_artist_name(best_version.get("artist", ""))
                    if best_artist_name and best_artist_name.lower().strip() != artist.lower().strip():
                        expand_artist_name = best_artist_name
            except Exception as e:
                # 대표 버전 조회는 부가 기능 — 실패해도 원래 아티스트로 그냥 진행 (장애 격리)
                print(f"[similar-tracks] '{artist} - {track}' 대표 버전 조회 실패 (원래 아티스트로 진행): {e}")

        # (§60 추가 수정) expand_artist_name이 바뀌었으면(위에서 못 찾은 경우) 그 이름으로 다시 조회 —
        # Last.fm에 없는 아티스트(예: "Dom")면 artist.getSimilar도 HTTPException을 던져서 여기서
        # 죽어버리는데, 이때도 빈 결과로 취급하고 §60 유튜브 폴백까지 내려가게 함.
        try:
            if similar_artists_data is None:
                similar_artists_data = lastfm_get({
                    "method": "artist.getSimilar",
                    "artist": expand_artist_name,
                    "limit": 6,
                })
            related_artists = similar_artists_data.get("similarartists", {}).get("artist", [])

            # (2026-10-25, "다음 트랙이 채워지는 게 느리다" 피드백) 유사 아티스트별 인기곡 조회를 한 명씩
            # 순서대로 하던 걸(최대 6번 연속 호출) 동시에 부르도록 바꿈. 순서는 원래 유사도 순을 그대로 유지.
            def _fetch_top_tracks(related_name: str):
                try:
                    return lastfm_get({
                        "method": "artist.getTopTracks",
                        "artist": related_name,
                        "limit": 4,
                    })
                except HTTPException:
                    return {}

            related_names = [r["name"] for r in related_artists]
            if related_names:
                with ThreadPoolExecutor(max_workers=min(len(related_names), 6)) as executor:
                    top_tracks_list = list(executor.map(_fetch_top_tracks, related_names))
                for top_tracks in top_tracks_list:
                    if len(tracks) >= SIMILAR_TRACKS_RAW_CAP:
                        break
                    for item in top_tracks.get("toptracks", {}).get("track", []):
                        add_track(item)
        except HTTPException as e:
            print(f"[similar-tracks] '{expand_artist_name}' artist.getSimilar 실패(빈 결과로 처리): {e.detail}")

    # "다음 트랙 큐도 가사 있는 곡만 나왔으면 좋겠다"는 요청으로, 위에서 넉넉히 모아둔 후보
    # (최대 40개) 중 가사가 실제로 있는 곡만 걸러서 최종 개수(25개)까지 자름.
    # (2026-10-25) 장르 게이트 — 가사 필터(LRCLIB 조회라 무거움) 전에 먼저 걸러서 낭비도 줄임.
    tracks = _filter_by_genre_gate(artist, tracks[:SIMILAR_TRACKS_RAW_CAP])
    tracks = _filter_tracks_with_lyrics(tracks, SIMILAR_TRACKS_FINAL_COUNT)

    # (§84) 여기까지 모은 게 너무 적으면("도요한"처럼 artist.getSimilar가 결과 1개만 주는 경우
    # 등) Claude Haiku 폴백으로 보충 — 바로 아래 유튜브 "이 아티스트의 다른 곡" 폴백보다 먼저
    # 시도함. 장르가 맞는 "다른 아티스트" 곡이, 장르 상관없이 "같은 아티스트의 다른 영상"보다
    # 다음 트랙으로는 더 낫다고 판단해서 순서를 이렇게 둠. 수작업 override(§83)가 이미 있는
    # 곡이면 이 함수 자체가 호출 안 됨(맨 위에서 override를 찾으면 바로 return하므로).
    if len(tracks) < AI_NEXT_TRACK_FALLBACK_MIN_COUNT:
        # (2026-10-25) 1순위: 장르/씬이 같은 곡을 자유롭게 추천받고 Last.fm으로 검증. 그래도 모자라면(검증에서 많이
        # 탈락하는 경우 등) 기존 큐레이션 목록 기반 폴백으로 보충.
        ai_tracks = _ai_free_next_track_fallback(artist, track, seen)
        tracks.extend(ai_tracks)
        if len(tracks) < AI_NEXT_TRACK_FALLBACK_MIN_COUNT:
            tracks.extend(_ai_next_track_fallback(artist, track, seen))

    # (§60) Last.fm 유사곡/유사 아티스트 확장 + 위 AI 폴백까지 다 돌려도 후보가 하나도 없으면 — 이 아티스트가
    # Last.fm 카탈로그 자체에 없는 경우일 가능성이 높음(§59의 유튜브 검색 폴백으로 재생된 곡에서
    # 특히 흔함, 예: "Dom" - "동암역 2번출구"). 이땐 유튜브에서 같은 아티스트명으로 검색해서 그
    # 아티스트의 다른 영상들로 큐를 채움 — 엄밀히는 "비슷한 곡"이 아니라 "이 아티스트의 다른 곡"
    # 이지만, 완전히 빈 화면보단 재생 연속성 측면에서 나음. 이 폴백은 위 가사 필터를 일부러 안
    # 씀 — 그 필터는 "둘러보기" 목적의 목록에만 적용한다는 원칙(§44)인데, 애초에 Last.fm/LRCLIB에
    # 데이터가 없는 아티스트라 가사 필터를 걸면 무조건 다 걸러져서 필터 자체가 무의미해짐.
    # allow_youtube=false: 보관함 "오늘의 믹스"가 후보 풀을 모을 때처럼 유튜브 쿼터를 쓰면 안 되는 호출.
    # 이때 빈 결과는 캐싱하지 않음 — 캐싱하면 미니 플레이어(allow_youtube=true)가 같은 키로 빈 결과를 받게 됨.
    if not tracks and not allow_youtube:
        return {"tracks": [], "cached": False}
    if not tracks and YOUTUBE_API_KEY:
        try:
            res = requests.get(YOUTUBE_SEARCH_URL, params={
                "part": "snippet",
                "type": "video",
                "maxResults": 8,
                "q": artist,
                "key": YOUTUBE_API_KEY,
            }, timeout=5)
            if res.status_code == 200:
                for item in res.json().get("items", []):
                    video_id = item.get("id", {}).get("videoId")
                    if not video_id:
                        continue
                    snippet = item.get("snippet", {})
                    yt_artist, yt_name = _parse_youtube_music_title(
                        snippet.get("title", ""), snippet.get("channelTitle", "")
                    )
                    key = (yt_artist.lower().strip(), yt_name.lower().strip())
                    if key in seen:
                        continue
                    seen.add(key)
                    tracks.append({
                        "name": yt_name,
                        "artist": yt_artist,
                        "listeners": None,
                        "url": f"https://www.youtube.com/watch?v={video_id}",
                        "image": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                        "videoId": video_id,
                    })
                    if len(tracks) >= SIMILAR_TRACKS_FINAL_COUNT:
                        break
            else:
                print(f"[similar-tracks-youtube-fallback] '{artist}' 요청 실패 ({res.status_code})")
        except Exception as e:
            print(f"[similar-tracks-youtube-fallback] '{artist}' 요청 예외: {e}")
    else:
        # (§48) 필터를 통과해 실제로 큐에 남을 곡들만 이제 이미지를 채움 — add_track에서 미뤄둔 이유 참고.
        # 유튜브 폴백 트랙은 위에서 이미 image/videoId를 다 채워서 여기 해당 안 됨. (§84) AI 폴백
        # 트랙도 _resolve_curated_tracks가 이미 이미지를 채워서 반환하므로("_lastfm_images" 키
        # 자체가 없음) 다시 조회하지 않고 건너뜀 — 안 그러면 이미 받아온 이미지를 버리고 불필요한
        # iTunes 재조회가 한 번 더 나감.
        # (2026-10-25) 이미지 조회(iTunes)도 25곡을 한 곡씩 순서대로 하던 걸 동시에 부르게 함.
        pending = [t for t in tracks if "_lastfm_images" in t]

        def _fill_image(t):
            t["image"] = resolve_track_image(t["artist"], t["name"], t.pop("_lastfm_images", []))

        if pending:
            with ThreadPoolExecutor(max_workers=min(len(pending), 10)) as executor:
                list(executor.map(_fill_image, pending))

    # (버그 수정, 2026-10-14) 다른 트랙 목록 엔드포인트(top_chart, artist_top_tracks,
    # _build_track_results, discover_by_mood, recommend_by_artist)에는 이미 한글 제목/아티스트명
    # 보완(_apply_korean_titles)을 적용했는데 "다음 트랙" 큐(이 엔드포인트)만 빠져있었음 —
    # MiniPlayer 자동재생 큐에도 그대로 로마자 표기 제목/아티스트가 나오던 버그.
    tracks = _apply_korean_titles(tracks)

    result = {"tracks": tracks}
    set_cached(cache_key, result)

    return {**result, "cached": False}


# 확장 재생 화면 "가사" 탭용. Genius API는 라이선스 문제로 가사 원문을 안 주고, YouTube Data API엔
# 애초에 가사 필드가 없어서(둘 다 사전 조사로 확인함) 계속 보류하던 기능이었는데, LRCLIB(lrclib.net)이
# 크라우드소싱된 가사를 API 키 없이 무료로 제공한다는 걸 확인해서 대신 붙임. 동기화 가사(syncedLyrics,
# LRC 타임스탬프 포함)가 있으면 그걸 우선 쓰고, 없으면 일반 가사(plainLyrics)로 폴백.
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"

# LRCLIB이 다 실패했을 때(4단계 폴백까지 다 시도해도 못 찾을 때) 시도하는 마지막 자동 소스.
# LRCLIB과 달리 "크라우드소싱 데이터를 자유롭게 재배포하겠다"고 명시된 서비스가 아니라, 어디서
# 가사를 모으는지 공식적으로 안 밝혀진 무료 API — 저작권 측면에서 LRCLIB만큼 깨끗하다고 말하긴
# 어려운 회색지대. "가사/추천이 이 사이트의 핵심이라 빈 곳을 최대한 줄이고 싶다"는 요청으로,
# 개인 포트폴리오 프로젝트 수준에서 감수 가능한 리스크로 판단하고 추가함(상업 서비스라면 안 썼을 것).
# 동기화(LRC) 가사는 안 주고 일반 텍스트만 줌.
LYRICS_OVH_URL = "https://api.lyrics.ovh/v1"
LYRICS_CACHE_TTL_SECONDS = 60 * 60 * 24 * 30  # 30일 — 한 번 등록된 가사는 사실상 안 바뀜


def _first_lyrics_match(candidates, duration=None):
    """
    여러 버전(라이브/리믹스/앨범별/Inst. 표기 오류 등)이 검색될 수 있는데, 인스트루멘탈이
    아니고 가사가 있는 후보 중 동기화 가사(syncedLyrics)가 있는 걸 최우선으로 고름 —
    없으면 일반 가사(plainLyrics)만 있는 첫 후보로 폴백.

    원래는 후보 목록 순서대로 "가사가 있으면(동기화든 일반이든) 그냥 첫 번째"를 썼는데,
    실사용 중(아이유 "라일락") 동기화 가사가 있는 후보가 검색 결과에 분명 있는데도 목록
    앞쪽에 plainLyrics만 있는 후보가 먼저 걸려서, 하이라이트/가사 클릭 이동이 하나도 동작
    안 하는 곡을 발견함 — LRCLIB 응답 순서가 아니라 "동기화 가사 유무"를 기준으로 우선순위를
    바꿔서 해결.
    """
    valid = [c for c in candidates if not c.get("instrumental") and (c.get("syncedLyrics") or c.get("plainLyrics"))]
    synced = [c for c in valid if c.get("syncedLyrics")]
    # (2026-11-25) 같은 곡도 LRCLIB에 앨범/라이브/콘서트별로 여러 버전이 있고 버전마다 가사 시작 시각이 다름
    # (빅뱅 "하루하루": 스튜디오 256초 vs 2014 콘서트 294초, 같은 줄이 수 초~십수 초 어긋남). 재생 중인 영상의
    # 길이를 알면 길이가 가장 비슷한 버전을 골라 "가사가 소리보다 먼저/늦게 넘어가는" 문제를 줄임.
    # 길이를 모르거나 후보에 길이 정보가 없으면 예전처럼 첫 번째 동기화 후보.
    if duration and synced:
        with_dur = [c for c in synced if isinstance(c.get("duration"), (int, float)) and c.get("duration")]
        if with_dur:
            return min(with_dur, key=lambda c: abs(c["duration"] - duration))
    synced_match = synced[0] if synced else None
    return synced_match or (valid[0] if valid else None)


def _strip_title_annotations(title: str) -> str:
    # "(Prod. by BewhY)", "(Feat. ...)", "(Inst.)"처럼 프로듀서/피처링/버전 표기가 제목에 붙어있으면
    # 가사 DB에 등록된 "정식 제목"과 안 맞을 때가 있어서, 괄호/대괄호 안 내용을 다 떼고 한 번 더 검색함.
    cleaned = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title)
    return re.sub(r"\s+", " ", cleaned).strip()


def _search_lrclib(params: dict, duration=None):
    # (속도 개선, 2026-10-04) 이것도 lastfm_get과 같은 이유로 타임아웃이 없었음 — 게다가
    # _lookup_lyrics는 실패할 때마다 이 함수를 최대 4번 "순차로" 재시도하므로(정확 매칭 →
    # 자유 검색 → 표기 제거 후 정확 매칭 → 자유 검색), LRCLIB이 잠깐이라도 느려지면 한 곡의
    # 가사 확인 자체가 몇 분까지도 걸릴 수 있었음. 무드 탐색은 후보 수십 곡을 한꺼번에
    # _lyrics_availability_map으로 확인하니, 스레드풀 안 여러 작업이 동시에 이 지연을 겪으면서
    # "무드 하나 불러오는 데 30초" 체감으로 이어진 것으로 보임. 다른 LRCLIB 폴백(lyrics.ovh,
    # timeout=4)과 맞춰 타임아웃을 주고, 실패/타임아웃이면 그냥 "이 방법으로는 못 찾음"으로
    # 처리해서 다음 폴백 단계로 빠르게 넘어가게 함.
    try:
        res = requests.get(LRCLIB_SEARCH_URL, params=params, timeout=4)
    except requests.exceptions.RequestException as e:
        print(f"[lyrics] LRCLIB 요청 타임아웃/연결 실패 params={params}: {e}")
        return None
    if res.status_code != 200:
        print(f"[lyrics] LRCLIB 요청 실패 ({res.status_code}) params={params}: {res.text[:200]}")
        return None
    return _first_lyrics_match(res.json(), duration)


def _search_lyrics_ovh(artist: str, track: str) -> Optional[str]:
    """LRCLIB이 다 실패했을 때만 호출되는 마지막 자동 폴백. 못 찾으면(404) 그냥 None — 실패해도
    가사 탭 자체는 "찾지 못했어요" 안내로 조용히 넘어가야 하니 예외를 여기서 다 삼킴."""
    try:
        res = requests.get(f"{LYRICS_OVH_URL}/{quote(artist)}/{quote(track)}", timeout=4)
        if res.status_code != 200:
            return None
        lyrics = res.json().get("lyrics", "").strip()
        return lyrics or None
    except Exception as e:
        print(f"[lyrics-ovh] {artist} - {track}: 예외 발생 - {e}")
        return None


def _lyrics_override_key(artist: str, track: str) -> str:
    return f"lyrics-override:{artist.lower().strip()}:{track.lower().strip()}"


def _lyrics_blocklist_key(artist: str, track: str) -> str:
    """저작권자 삭제 요청(takedown) 대응용 영구 차단 목록. lyrics-override:와 별개 네임스페이스로
    두는 이유는, override(운영자가 직접 등록한 정상 가사)와 takedown(내려야 하는 가사)이 섞이면
    안 되기 때문 — 둘 다 있을 일은 거의 없지만, 있다면 takedown이 항상 이겨야 함."""
    return f"lyrics-blocklist:{artist.lower().strip()}:{track.lower().strip()}"


def _lookup_lyrics(artist: str, track: str, duration: Optional[int] = None) -> dict:
    """
    /lyrics 엔드포인트와, "가사 있는 곡만 보여주기" 필터(_filter_tracks_with_lyrics) 둘 다
    여기서 공유. 캐시(30일)를 그대로 재사용하기 때문에, 필터링 과정에서 한 번 확인된 곡은
    실제로 그 곡의 가사 탭을 열 때도 다시 LRCLIB을 안 부르고 캐시에서 바로 나감.

    저작권자 삭제 요청이 들어와 차단 목록(lyrics-blocklist:)에 올라간 곡은 override나 LRCLIB/
    lyrics.ovh 결과가 뭐든 상관없이 항상 "못 찾음"으로 취급 — 그래서 다른 모든 검사보다 먼저 확인함.
    (§44, "포트폴리오 프로젝트라 위법 여부가 불안하다"는 피드백으로, 회색지대 소스를 계속 쓰는 대신
    최소한 저작권자가 실제로 문제 삼으면 즉시 내릴 수 있는 대응 체계를 만들어둠.)

    수동으로 등록해둔 가사(lyrics-override:, TTL 없음)가 있으면 LRCLIB 조회 자체를 건너뛰고
    그걸 최우선으로 반환함 — "검색해서 어렵게 다시 찾아 들은 곡인데 가사가 없으면 아쉽다"는
    피드백으로 추가한 /lyrics/request(요청 남기기) + /lyrics/override(직접 등록) 흐름의 결과물.

    "최대한 많은 곡에서 가사가 나왔으면 좋겠다"는 요청으로, 한 번 실패해도 바로 포기하지 않고
    점점 느슨한 조건으로 최대 4단계까지 재시도함 — /similar-tracks, /recommend에서 쓰던 것과
    같은 "정확한 조건으로 먼저 찾고, 없으면 범위를 넓혀 재시도" 폴백 패턴.

    (속도 개선, 2026-10-04) 원래는 1->2->3->4단계를 순서대로 "실패해야 다음 시도"했는데, LRCLIB이
    느려지는 순간엔 최악의 경우 4번 연속으로 몇 초씩(각 호출 최대 4초 타임아웃) 기다려야 해서
    무드 탐색처럼 수십 곡을 한꺼번에 확인하는 경로에서 체감 지연이 컸음("웹에서 봤을 땐 빨랐는데
    왜 이러냐"는 제보 — 사실 그때그때 LRCLIB 응답 속도에 따라 들쭉날쭉했던 것). 결과 우선순위
    (더 엄격한 조건 우선)는 그대로 유지하면서, 4가지 조회를 동시에 쏴서 가장 느린 것 1개만
    기다리면 되도록 변경 — 다른 곳(이미지 조회, 가사 가용성 체크)에서 이미 쓰던 ThreadPoolExecutor
    패턴 재사용.
    """
    if get_cached(_lyrics_blocklist_key(artist, track)) is not None:
        return {"found": False, "syncedLyrics": None, "plainLyrics": None, "takenDown": True}

    override = get_cached(_lyrics_override_key(artist, track))
    if override is not None:
        return override

    # v2: lyrics.ovh 폴백(§43) 추가로 "못 찾음" 판정 로직이 바뀌어서 캐시 키 버전업 —
    # 안 그러면 예전에 "못 찾음"으로 저장된 결과가 새 폴백을 시도도 안 해보고 그대로 나감
    # ([[학습노트 36번]]과 같은 이유).
    # 재생 길이를 아는 요청은 길이(3초 단위로 묶음)별로 따로 캐시 — 같은 곡도 영상 길이에 따라 맞는 버전이 다름
    duration_bucket = int(duration) // 3 if duration and duration > 0 else None
    cache_key = f"lyrics:v3:{artist.lower().strip()}:{track.lower().strip()}:{duration_bucket}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    # 1) 원래 제목 정확 매칭, 2) 원래 제목 자유 검색(정확 매칭 후보가 전부 인스트루멘탈로 등록돼
    # 있던 경우가 실제로 있었음), 3)/4) "(Prod. ...)"/"(Feat. ...)" 같은 부가 표기를 뗀 제목으로
    # 정확 매칭 → 자유 검색. cleaned_track이 원래 제목과 같으면(뗄 표기가 없으면) 3)/4)는 아예
    # 안 쏴서 불필요한 요청을 피함 — list 순서 = 우선순위(앞쪽일수록 더 엄격한 조건).
    cleaned_track = _strip_title_annotations(track)
    has_cleaned = bool(cleaned_track) and cleaned_track.lower() != track.lower()
    queries = [{"track_name": track, "artist_name": artist}, {"q": f"{artist} {track}"}]
    if has_cleaned:
        queries.append({"track_name": cleaned_track, "artist_name": artist})
        queries.append({"q": f"{artist} {cleaned_track}"})

    with ThreadPoolExecutor(max_workers=len(queries)) as executor:
        results = list(executor.map(lambda q: _search_lrclib(q, duration if duration and duration > 0 else None), queries))
    match = next((r for r in results if r is not None), None)

    if match is None:
        # 3) LRCLIB 4단계를 다 실패해야만 시도하는 마지막 자동 폴백(§43) — 동기화 가사는 없고
        #    일반 텍스트만 주지만, "아예 없는 것"보다는 나음.
        ovh_lyrics = _search_lyrics_ovh(artist, track)
        if ovh_lyrics:
            result = {"found": True, "syncedLyrics": None, "plainLyrics": ovh_lyrics}
        else:
            result = {"found": False, "syncedLyrics": None, "plainLyrics": None}
    else:
        result = {
            "found": True,
            "syncedLyrics": match.get("syncedLyrics"),
            "plainLyrics": match.get("plainLyrics"),
        }

    set_cached(cache_key, result, ttl=LYRICS_CACHE_TTL_SECONDS)
    return result


@app.get("/lyrics")
def get_lyrics(artist: str, track: str, duration: Optional[int] = None):
    # duration: 재생 중인 영상 길이(초). 주면 길이가 비슷한 가사 버전을 고름(선택)
    return _lookup_lyrics(artist, track, duration)


# "검색해서 어렵게 다시 찾아 들은 곡인데 하필 가사가 없으면 아쉽다"는 피드백으로 추가.
# LRCLIB에 없는 곡을 자동으로 긁어올 방법은 없으니(스크래핑은 라이선스 위반), 대신
# "요청 남기기 → 운영자가 직접 가사를 구해서 수동 등록" 최소한의 파이프라인을 만듦.
ADMIN_SECRET = os.getenv("ADMIN_SECRET")


@app.post("/lyrics/request")
def request_lyrics(artist: str, track: str, x_session_id: Optional[str] = Header(default=None)):
    """
    가사 탭의 "가사 올려주세요" 버튼용. 요청 자체를 별도 테이블 없이 기존 이벤트 로깅
    파이프라인(MariaDB events 테이블, AARRR 분석에 쓰던 것과 같은 곳)에 새 이벤트 타입으로
    남김 — 나중에 "어떤 곡이 얼마나 요청됐는지" 같은 것도 같은 파이프라인으로 집계 가능.
    """
    if x_session_id:
        log_event(x_session_id, "lyrics_request", f"{artist} - {track}")
    return {"requested": True}


class LyricsOverrideRequest(BaseModel):
    artist: str
    track: str
    plain_lyrics: str
    synced_lyrics: Optional[str] = None


@app.post("/lyrics/override")
def add_lyrics_override(
    payload: LyricsOverrideRequest,
    x_admin_secret: Optional[str] = Header(default=None),
):
    """
    /lyrics/request로 쌓인 요청을 보고, 운영자가 직접 구한 가사를 수동으로 등록하는 엔드포인트.
    이 프로젝트엔 로그인/권한 체계가 아예 없어서(세션ID 기반 익명 사용자만 존재) 정식 인증
    대신 .env의 비밀값(ADMIN_SECRET)과 대조하는 최소한의 접근 제한만 걸어둠 — 실서비스라면
    관리자 로그인/역할 기반 권한이 필요하지만, 본인만 로컬에서 쓸 용도라 이 정도로 충분하다고
    판단한 의도적인 스코프 축소.
    LRCLIB 캐시(30일 TTL)와는 별도 네임스페이스(lyrics-override:, TTL 없음)에 저장하고,
    `_lookup_lyrics`가 이 값을 최우선으로 확인하므로 등록 즉시 가사 탭/필터 양쪽에 반영됨.

    원래는 artist/track/plain_lyrics/synced_lyrics를 전부 쿼리 파라미터로 받았는데,
    실제 가사 관리자 화면([[학습노트 42번]])을 만들면서 곡 하나의 가사 전체(보통 수백~수천자)를
    URL 쿼리스트링에 욱여넣으면 브라우저/서버의 URL 길이 제한에 걸릴 수 있다는 걸 깨달아서,
    JSON 바디로 받도록 바꿈 — 텍스트가 긴 필드는 쿼리 파라미터가 아니라 바디로 보내야 한다는
    사례로 남겨둠.
    """
    if not ADMIN_SECRET or x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="권한이 없어요.")

    result = {"found": True, "syncedLyrics": payload.synced_lyrics, "plainLyrics": payload.plain_lyrics}
    set_cached(_lyrics_override_key(payload.artist, payload.track), result, ttl=None)
    return result


class LyricsTakedownRequest(BaseModel):
    artist: str
    track: str


@app.post("/admin/lyrics/takedown")
def takedown_lyrics(
    payload: LyricsTakedownRequest,
    x_admin_secret: Optional[str] = Header(default=None),
):
    """
    저작권자(또는 그 대리인)가 실제로 삭제를 요청했을 때 쓰는 대응 엔드포인트. lyrics.ovh처럼
    출처가 불투명한 회색지대 소스를 쓰는 대신, 문제가 실제로 제기되면 즉시 내리고 다시는 자동으로
    안 뜨게 만드는 최소한의 notice-and-takedown 체계로 넣음(§44).

    수동 등록(override)과 LRCLIB/lyrics.ovh 조회 캐시를 둘 다 지우고, 영구 차단 목록에 올려서
    이후 어떤 소스가 뭘 찾아오든 `_lookup_lyrics`가 항상 "못 찾음"으로 취급하게 만듦 — 캐시만
    지우면 다음 조회 때 lyrics.ovh가 똑같은 걸 다시 찾아올 수 있어서 그것만으론 부족함.
    """
    if not ADMIN_SECRET or x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="권한이 없어요.")

    delete_cached(_lyrics_override_key(payload.artist, payload.track))
    delete_cached(f"lyrics:v2:{payload.artist.lower().strip()}:{payload.track.lower().strip()}")
    set_cached(_lyrics_blocklist_key(payload.artist, payload.track), {"blocked": True}, ttl=None)
    return {"takenDown": True}


@app.get("/admin/lyrics-requests")
def list_lyrics_requests(x_admin_secret: Optional[str] = Header(default=None)):
    """
    가사 관리자 화면용 — "가사 올려주세요"로 쌓인 요청 중 아직 처리(override 등록) 안 된 것만
    골라서 보여줌. artist_name 컬럼이 "아티스트 - 곡명" 문자열로 합쳐져 있어서(로깅 시점 포맷,
    " - " 구분자를 앞에서부터 한 번만 잘라 분리 — 아티스트명 자체에 " - "가 들어간 극소수 케이스는
    잘못 분리될 수 있다는 한계는 있음, 실사용 중 발견하면 아티스트/곡명을 처음부터 분리 저장하는
    방식으로 바꿀 것), 각각에 대해 이미 lyrics-override 캐시가 있는지 확인해서 있으면(=이미 처리됨)
    목록에서 제외함.
    """
    if not ADMIN_SECRET or x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="권한이 없어요.")

    rows = get_lyrics_requests()
    pending = []
    for row in rows:
        parts = row["artist_name"].split(" - ", 1)
        if len(parts) != 2:
            continue
        artist, track = parts[0].strip(), parts[1].strip()
        if get_cached(_lyrics_override_key(artist, track)) is not None:
            continue  # 이미 등록된 요청은 처리 목록에서 제외
        if get_cached(_lyrics_blocklist_key(artist, track)) is not None:
            continue  # 저작권 삭제 요청으로 차단된 곡은 "처리 대기"가 아니라 의도적으로 뺀 것
        pending.append({
            "artist": artist,
            "track": track,
            "requestCount": row["request_count"],
            "lastRequestedAt": row["last_requested_at"].isoformat() if row["last_requested_at"] else None,
        })
    return {"requests": pending}


# (§83) "다음 트랙" 수작업 매핑 — 오디오 분석/협업 필터링이 라이선스·데이터 문제로 다 막혀있는
# 상황에서, 가사 수동 등록(/lyrics/override)과 같은 방식으로 "이 곡 다음엔 이 곡을 틀어달라"는
# 걸 운영자가 직접 입력해서 저장해두는 기능. 외부 API 결과를 검증/보정하는 게 아니라 아예
# Last.fm을 거치지 않으므로, Last.fm/ListenBrainz 둘 다 데이터가 얇은 인디 곡(§82)에서도
# 장르 불일치가 원천적으로 안 생김. 오디오 파일은 전혀 안 건드림 — 재생은 그대로 유튜브
# 임베드가 담당하고, 여기 저장하는 건 "아티스트/곡명" 텍스트 쌍뿐임.
def _next_track_override_key(artist: str, track: str) -> str:
    return f"next-track-override:{artist.lower().strip()}:{track.lower().strip()}"


class NextTrackPair(BaseModel):
    artist: str
    track: str


class NextTrackOverrideRequest(BaseModel):
    artist: str
    track: str
    next_tracks: list[NextTrackPair]


@app.post("/next-tracks/override")
def add_next_tracks_override(
    payload: NextTrackOverrideRequest,
    x_admin_secret: Optional[str] = Header(default=None),
):
    """
    (artist, track)이 재생 중일 때 similar_tracks()가 Last.fm 대신 바로 쓸 "다음 트랙" 목록을
    등록/덮어씀. TTL 없이 영구 저장(가사 override와 동일한 방식) — 곡 자체가 바뀌는 게 아니니
    만료시킬 이유가 없음. 등록/수정할 때마다 관리자 페이지 목록에 뜨도록 인덱스에도 추가함.
    """
    if not ADMIN_SECRET or x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="권한이 없어요.")
    if not payload.next_tracks:
        raise HTTPException(status_code=400, detail="다음 트랙을 최소 1개 이상 입력해주세요.")

    pairs = [{"artist": p.artist.strip(), "track": p.track.strip()} for p in payload.next_tracks]
    set_cached(_next_track_override_key(payload.artist, payload.track), pairs, ttl=None)
    add_next_track_override_index(payload.artist.strip(), payload.track.strip())
    # 이미 재생 흐름에서 캐싱된 예전(override 없던 시절) similar-tracks 결과가 남아있으면
    # 등록 직후에도 그 캐시가 먼저 걸려서 바로 반영이 안 됨 — 즉시 지워서 다음 요청부터 반영되게 함.
    delete_cached(f"similar-tracks:{SIMILAR_TRACKS_CACHE_VERSION}:{payload.artist.lower().strip()}:{payload.track.lower().strip()}")
    return {"saved": True, "count": len(pairs)}


@app.delete("/next-tracks/override")
def delete_next_tracks_override(
    artist: str,
    track: str,
    x_admin_secret: Optional[str] = Header(default=None),
):
    if not ADMIN_SECRET or x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="권한이 없어요.")
    delete_cached(_next_track_override_key(artist, track))
    remove_next_track_override_index(artist.strip(), track.strip())
    delete_cached(f"similar-tracks:{SIMILAR_TRACKS_CACHE_VERSION}:{artist.lower().strip()}:{track.lower().strip()}")
    return {"deleted": True}


@app.get("/admin/next-track-overrides")
def list_next_tracks_overrides(x_admin_secret: Optional[str] = Header(default=None)):
    """관리자 페이지에 "지금까지 등록된 매핑" 목록을 보여주기 위한 조회용 엔드포인트."""
    if not ADMIN_SECRET or x_admin_secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="권한이 없어요.")

    entries = []
    for pair in list_next_track_overrides():
        artist, track = pair.get("artist", ""), pair.get("track", "")
        next_tracks = get_cached(_next_track_override_key(artist, track)) or []
        entries.append({"artist": artist, "track": track, "nextTracks": next_tracks})
    entries.sort(key=lambda e: (e["artist"].lower(), e["track"].lower()))
    return {"overrides": entries}


LYRICS_FILTER_MAX_WORKERS = 12  # 후보 여러 곡의 가사 유무를 순차로 물어보면 느려서, 스레드풀로 동시에 확인
# (원래 8이었는데, 무드 탐색이 국내/해외 후보를 따로따로 필터링하면서 체감 속도가 느려진 걸 계기로
# 12로 올림 — LRCLIB이 못 찾은 곡은 4단계 폴백을 다 시도해야 해서 개별 조회가 은근히 오래 걸림)


def _lyrics_availability_map(tracks: list) -> dict:
    """
    여러 트랙의 가사 유무를 스레드풀로 동시에 확인해서 {(artist, name): found} 형태로 돌려줌.
    국내/해외처럼 후보를 그룹으로 나눠 각각 필터링해야 하는 곳에서, 그룹별로 따로 이 작업을
    돌리면(순차 실행) 시간이 배로 늘어나므로 — 전체 후보를 한 번에 합쳐 이 함수로 조회한 뒤
    그룹별로 결과만 나눠 쓰는 식으로 병렬성을 최대한 활용하는 게 핵심 (discover_by_mood 참고).
    """
    if not tracks:
        return {}

    pairs = [(t["artist"], t["name"]) for t in tracks]

    def check(pair):
        artist, name = pair
        return pair, _lookup_lyrics(artist, name).get("found", False)

    availability = {}
    with ThreadPoolExecutor(max_workers=LYRICS_FILTER_MAX_WORKERS) as executor:
        for pair, found in executor.map(check, pairs):
            availability[pair] = found
    return availability


def _filter_tracks_with_lyrics(tracks: list, limit: int) -> list:
    """
    "차트/추천처럼 둘러보는 목록엔 가사 있는 곡만 나왔으면 좋겠다"는 요청으로 추가.
    검색 결과에는 일부러 안 씀 — 사용자가 정확히 그 곡 제목으로 검색했는데 가사가 없다는
    이유로 결과에서 빠지면 "분명 검색했는데 왜 안 나오지"로 느껴질 수 있어서, 검색은 그대로
    전부 보여주고 차트/추천/무드 탐색/다음 트랙 큐처럼 "발견"이 목적인 목록에만 적용함.
    호출하는 쪽에서 필요한 개수(limit)보다 넉넉히 많은 후보를 미리 받아와야 함 — 그중 실제로
    가사가 있는 곡만 골라서 최종 개수를 맞추는 방식이라, 후보가 적으면 필터 후 목록이 짧아짐.
    """
    if not tracks:
        return tracks
    availability = _lyrics_availability_map(tracks)
    filtered = [t for t in tracks if availability.get((t["artist"], t["name"]))]
    return filtered[:limit]


@app.get("/recent-searches")
def recent_searches(x_session_id: Optional[str] = Header(default=None)):
    """
    검색창 드롭다운용 '최근 검색' 목록. 분석용 이벤트 로그(MariaDB)가 아니라 Redis에
    세션별로 저장한 UI 전용 목록에서 가져옴 — 사용자가 지워도 분석 데이터는 안 건드리게
    의도적으로 분리함(자세한 이유는 cache.py의 push_search_history 주석 참고).
    로그인이 없어서 세션ID 기준으로만 조회 가능 — 세션ID가 없으면 빈 목록을 반환한다.
    """
    if not x_session_id:
        return {"queries": []}
    return {"queries": get_search_history(x_session_id)}


@app.delete("/recent-searches")
def delete_recent_search(q: str, x_session_id: Optional[str] = Header(default=None)):
    """드롭다운에서 특정 검색어 하나만 지움 (휴지통 버튼)."""
    if x_session_id:
        remove_search_history(x_session_id, q)
    return {"removed": q}


class RecentPlayRequest(BaseModel):
    artist: str
    track: str
    url: Optional[str] = None
    image: Optional[str] = None


@app.post("/recent-plays")
def record_recent_play(payload: RecentPlayRequest, x_session_id: Optional[str] = Header(default=None)):
    """
    (§49) 홈 화면 "다시 듣기" 섹션용 최근 재생 기록. 원래 이 섹션이 즐겨찾기 목록을 그대로
    보여줬는데, "즐겨찾기는 사이드바에 이미 따로 있는데 다시 듣기도 즐겨찾기를 보여주면
    중복 아니냐"는 지적을 받고 진짜 "최근에 재생 시작한 곡" 기록으로 바꿈. 프론트가 클릭
    시점이 아니라 유튜브 플레이어가 실제로 재생을 시작한 시점(handleActuallyPlaying)에
    호출 — 즐겨찾기 markOpened와 같은 신호를 재사용.
    """
    if not x_session_id:
        return {"recorded": False}
    push_recent_play(x_session_id, payload.artist, payload.track, payload.url, payload.image)
    return {"recorded": True}


@app.get("/recent-plays")
def list_recent_plays(x_session_id: Optional[str] = Header(default=None)):
    if not x_session_id:
        return {"tracks": []}
    # 프론트 Track 타입과 필드를 맞추려고 listeners를 null로 채워서 내려줌
    # (재생 기록엔 청취자 수 개념이 없어서 애초에 저장 안 함).
    tracks = [{**t, "listeners": None} for t in get_recent_plays(x_session_id)]
    return {"tracks": tracks}


def _tag_top_tracks(tag: str, limit: int) -> list:
    """
    (무드 조회 지연 수정) 원래 이미지(iTunes 우선 조회)를 후보 하나씩 순차로 처리했는데,
    discover_by_mood가 이 함수를 50개짜리로 부르다 보니 iTunes가 429/403으로 막히기 시작하면
    50번을 하나씩 기다리며 그대로 다 거쳐야 해서 무드 하나 조회에 십수 초씩 걸리는 문제가
    있었음(사용자가 "슬픔"/"잔잔한" 무드에서 화면이 멈춘 것처럼 느낀 원인). top_artists()와
    같은 패턴(ThreadPoolExecutor)으로 이미지 조회만 병렬화해서 대기 시간을 크게 줄임 —
    이미지가 여전히 iTunes 쪽에서 막혀 있으면 개별 요청은 여전히 실패하지만(그 곡은 이미지
    없이 표시), 전체 50곡을 순서대로 기다리지 않아도 되게 함.
    """
    # (2026-12-18) Last.fm이 태그 조회도 Pro 구독을 요구해(403) 이 호출이 막힘 — 예외가 그대로 올라가면
    # 무드 추천/감성일기가 곡 하나 없이 통째로 실패하므로, 빈 목록을 돌려줘서 호출부가 직접 고른
    # 큐레이션 목록(Deezer 검색으로 매칭)만으로 이어가게 함.
    try:
        data = lastfm_get({
            "method": "tag.getTopTracks",
            "tag": tag,
            "limit": limit,
        })
    except HTTPException as e:
        print(f"[tag-top-tracks] Last.fm 태그 조회 실패({e.status_code}) tag={tag!r} — 큐레이션 목록으로 대체")
        return []
    track_list = data.get("tracks", {}).get("track", [])
    built = [
        {
            "name": track["name"],
            "artist": _clean_artist_name(track["artist"]["name"]),
            # tag.getTopTracks는 청취자 수를 안 줘서(태그 인기 랭킹만 줌) listeners는 비워둠
            "listeners": None,
            "url": track.get("url"),
        }
        for track in track_list
    ]
    with ThreadPoolExecutor(max_workers=10) as executor:
        images = list(executor.map(track_image, track_list))
    for item, image in zip(built, images):
        item["image"] = image
    return built


# (§63/§64 이어서 발견) "집중"이랑 "신나는"의 국내 결과가 완전히 똑같이 뜬다는 지적으로 원인 파악:
# Last.fm은 한국 아티스트에 대한 무드 태깅(study/party 등) 데이터가 거의 없어서, 국내 후보가
# 6곡 미만이면 무드와 무관한 "k-pop" 고정 인기 차트로 채우고 있었음 — 그 차트 자체가 거의
# 안 바뀌니 결과적으로 대부분의 무드에서 국내 쪽이 똑같은 목록으로 덮이는 문제였음.
# "이런 기본 기능이 안 되면 왜 쓰냐"는 정당한 지적을 받고, Last.fm 태그 데이터에 기대는 대신
# 무드별로 실제 어울리는 국내 곡을 직접 골라 상황에 맞는 폴백을 우선 쓰도록 바꿈. 노래 자체는
# 한 번 만들어둔 목록이라 취향에 안 맞으면 이 딕셔너리만 고치면 됨 — 실제 사용해보면서 다듬을 것.
CURATED_DOMESTIC_MOOD_TRACKS: dict[str, list[tuple[str, str]]] = {
    "workout": [
        ("BTS", "Fire"),
        ("BLACKPINK", "How You Like That"),
        ("ITZY", "DALLA DALLA"),
        ("(G)I-DLE", "TOMBOY"),
        ("Stray Kids", "God's Menu"),
        ("aespa", "Next Level"),
        ("NCT DREAM", "Hot Sauce"),
        ("ZICO", "Any Song"),
        ("BIGBANG", "BANG BANG BANG"),
        ("PSY", "GANGNAM STYLE"),
    ],
    # (보충, 2026-10-07) 아래 "sad" 전면 감사 중, 같은 fuzzy-match 위험(§81 하단 참고)이 chill도
    # 안고 있는 걸 확인 — 원래 8곡뿐이라 전부 매칭에 성공해도 RESULT_SIZE(10)에 못 미쳐서 k-pop
    # 폴백이 항상 발동하는 구조였음. Last.fm에 실제로 질의해서 통과한 곡만 추가해 12곡으로 보충.
    "chill": [
        ("IU", "Through the Night"),
        ("Standing Egg", "오래된 노래"),
        ("Melomance", "선물"),
        ("Crush", "Beautiful"),
        ("DEAN", "instagram"),
        ("Zion.T", "양화대교"),
        ("Suzy", "Yes No Maybe"),
        ("Heize", "헤픈 우연"),
        ("IU", "가을 아침"),
        ("Epik High", "Love Story"),
        ("DAY6", "한 페이지가 될 수 있도록"),
        ("IU", "금요일에 만나요"),
    ],
    # (보충, 2026-10-07) chill과 같은 이유 — 8곡 중 "Lucy - 고래야"는 Last.fm fuzzy-match
    # 검증에서 실패(엉뚱한 곡으로 치환됨)해서 제외하고, 통과한 곡으로 14곡까지 보충.
    "study": [
        ("IU", "Palette"),
        ("Epik High", "우산"),
        ("AKMU", "얼음들"),
        ("Sam Kim", "Make Up"),
        ("Suran", "Wine"),
        ("Crush", "Oasis"),
        ("Paul Kim", "안녕"),
        ("IU", "가을 아침"),
        ("Epik High", "Love Story"),
        ("IU", "금요일에 만나요"),
        ("Melomance", "선물"),
        ("Standing Egg", "오래된 노래"),
        ("DEAN", "instagram"),
        ("Zion.T", "양화대교"),
    ],
    # (보충, 2026-10-07) chill/study와 같은 이유로 8곡 → 19곡으로 보충(party는 전부 메이저
    # 타이틀곡이라 매칭 자체는 다 통과했지만, 곡 수 자체가 RESULT_SIZE에 못 미쳤던 구조적 문제).
    "party": [
        ("TWICE", "Fancy"),
        ("BLACKPINK", "DDU-DU DDU-DU"),
        ("BTS", "Dynamite"),
        ("ITZY", "WANNABE"),
        ("SEVENTEEN", "Very Nice"),
        ("MOMOLAND", "BBoom BBoom"),
        ("EXID", "Up & Down"),
        ("Girls' Generation", "Gee"),
        ("BLACKPINK", "Kill This Love"),
        ("TWICE", "Cheer Up"),
        ("ITZY", "LOCO"),
        ("NewJeans", "Super Shy"),
        ("LE SSERAFIM", "ANTIFRAGILE"),
        ("aespa", "Spicy"),
        ("Red Velvet", "Psycho"),
        ("EXO", "Love Shot"),
        ("Brown Eyed Girls", "Abracadabra"),
        ("SISTAR", "Touch my Body"),
        ("KARD", "Oh NaNa"),
    ],
    "mellow": [
        ("IU", "Blueming"),
        ("Jung Seung Hwan", "헤어지자 말해요"),
        ("Sondia", "그대라는 시"),
        ("Kim Feel", "청춘"),
        ("Jannabi", "주저하는 연인들을 위해"),
        ("Kwon Jinah", "Feeling"),
        # (2026-10-06) "잔잔한" 무드가 4곡밖에 안 뜬다는 피드백으로 보충 — 다른 무드(workout 10개
        # 등)에 비해 이 목록이 유독 적게 등록돼 있던 게 원인 중 하나였음
        ("10cm", "폰서트"),
        ("Nell", "기억을 걷는 시간"),
        ("AKMU", "다섯 손가락"),
        ("Jung Seung Hwan", "너였다면"),
        # (2026-10-06, 추가 보충) k-pop 무관 곡 보충 기준을 RESULT_SIZE로 낮추면서(바로 위 함수
        # 참고) 이 목록이 10곡뿐이면 재방문해도 매번 같은 10곡만 섞여 나오는 문제가 생김 —
        # 데모용이 아니라 실사용자(지인 등)에게 보여줄 거라 변주 폭도 챙기기로 하고 10곡 더 추가.
        ("Younha", "우산"),
        ("Sung Si Kyung", "두 사람"),
        ("Davichi", "안녕이라고 말하지마"),
        ("Naul", "눈물 먹고 자라나"),
        ("Lee Juck", "다행이다"),
        ("Yoon Jong Shin", "환생"),
        ("Park Jung Hyun", "미아"),
        ("Lee Sora", "바람이 분다"),
        ("Kim Yeon Woo", "여전히 아름다운지"),
        ("Lyn", "진심"),
    ],
    # (전면 교체, 2026-10-07) 사용자가 "슬픔" 무드에서 Gee(소녀시대)/Supernova(aespa)처럼
    # 전혀 안 슬픈 K-팝 히트곡이 섞여 나온다고 지적 — 원인 조사하면서 10곡 중 4곡(Sam Kim-Breathe,
    # Ben-너를 사랑하고 있어, Heize-저녁 하늘, Gummy-미안해 미워해)이 실제론 Last.fm fuzzy-match
    # 검증에서 실패(엉뚱한 곡으로 치환되거나 제외)해서 국내 후보가 6곡까지 줄어들고, 그 결과
    # discover_by_mood의 "국내 곡이 RESULT_SIZE(10) 미만이면 k-pop 인기차트로 보충" 로직이
    # 발동하면서 무드랑 무관한 k-pop 히트곡이 섞여 들어간 것(§80 driving 버그와 동일 패턴).
    # 실패한 4곡은 제목/표기를 못 찾는 경우라 제외하고, Last.fm에 실제로 질의해서 통과한 곡으로
    # 16곡까지 다시 구성. "Ben - 너를 사랑하고 있어"는 실제 제목이 달라서 실패했던 거라 "열애중"으로
    # 교체해서 다시 넣음.
    "sad": [
        ("Ailee", "I Will Show You"),
        ("Baek Yerin", "Square"),
        ("Kim Bum Soo", "보고 싶다"),
        ("IU", "eight"),
        ("Lee Hi", "한숨"),
        ("Park Hyo Shin", "야생화"),
        ("Sung Si Kyung", "두 사람"),
        ("Davichi", "안녕이라고 말하지마"),
        ("Kim Yeon Woo", "여전히 아름다운지"),
        ("K.Will", "이러지마 제발"),
        ("Baek Ji Young", "사랑안해"),
        ("SG Wannabe", "내사람"),
        ("Jo Sung Mo", "가시나무"),
        ("Yoon Jong Shin", "오래전 그날"),
        ("Ben", "열애중"),
        ("IU", "너의 의미"),
    ],
    # (부분 교체, 2026-10-07) "sad" 감사와 같은 때 발견 — 10곡 중 2곡(Crush-morning, Epik High-
    # 본능적으로)이 fuzzy-match 검증 실패. 제외하고 통과한 곡으로 12곡까지 보충.
    "love": [
        ("Zion.T", "No Make Up"),
        ("Baekhyun", "UN Village"),
        ("DAY6", "I Like You"),
        ("Taeyeon", "Fine"),
        ("Jonghyun", "Lonely"),
        ("IU", "Love Poem"),
        ("Paul Kim", "모든 날, 모든 순간"),
        ("10cm", "사랑은 은하수 다방에서"),
        ("IU", "좋은 날"),
        ("Baekhyun", "Candy"),
        ("DAY6", "예뻤어"),
        ("Taeyeon", "Rain"),
    ],
    # (전면 교체, 2026-10-07) 기존 10곡 중 실제로 "그 제목 그대로" Last.fm에 걸리는 건
    # 3곡(노래방에서/Rush Hour/아메리카노)뿐이었고, 나머지 7곡은 바로 위 CURATED_TRACK_MATCH_THRESHOLD
    # 버그 때문에 전혀 다른 곡으로 치환되고 있었음(§79 라이브 테스트 중 발견 — "우리가 쏜 화살은
    # 어디로 갔을까"가 그 사례). Last.fm track.search에 실제로 질의해서 제목이 정확히(또는 거의)
    # 일치하는 것만 추려서 19곡으로 다시 구성 — 사용자가 레퍼런스로 든 "볼빨간사춘기 - 여행" 포함.
    "driving": [
        ("Jang Beom June", "노래방에서"),
        ("Crush", "Rush Hour"),
        ("10cm", "아메리카노"),
        ("Bolbbalgan4", "여행"),
        ("Jannabi", "주저하는 연인들을 위해"),
        ("10cm", "폰서트"),
        ("10cm", "사랑은 은하수 다방에서"),
        ("Crush", "beautiful"),
        ("Hyukoh", "comes and goes"),
        ("Bolbbalgan4", "우주를 줄게"),
        ("AKMU", "어떻게 이별까지 사랑하겠어"),
        ("Sam Kim", "Make Up"),
        ("Crush", "Sometimes"),
        ("Melomance", "선물"),
        ("Lee Juck", "다행이다"),
        ("Jung Seung Hwan", "너였다면"),
        ("Yoon Jong Shin", "좋니"),
        ("Paul Kim", "비"),
        ("IU", "밤편지"),
    ],
}


# (2026-11-19) 감성일기/무드 추천이 "폴킴·자이언티·아이유" 위주로만 나오고 곡도 무드당 10~20곡뿐이라
# 같은 곡이 반복된다는 피드백 — 무드별 큐레이션을 인디/밴드/싱어송라이터까지 넓혀서 풀을 키움
# (한로로, 볼빨간사춘기, 악동뮤지션, 잔나비, 검정치마, 새소년, 혁오, 이무진 등).
# 곡명/표기가 Last.fm과 안 맞으면 _resolve_single_curated_track의 유사도 검증에서 그 곡만 조용히
# 빠지므로(엉뚱한 곡이 섞이진 않음) 일부가 탈락해도 괜찮음 — 안 뜨는 곡은 여기서 빼거나 표기를 고치면 됨.
_CURATED_EXTRA: dict[str, list[tuple[str, str]]] = {
    "chill": [
        ("HANRORO", "입춘"), ("Bolbbalgan4", "나의 사춘기에게"), ("AKMU", "시간과 낙엽"),
        ("Jannabi", "뜨거운 여름밤은 가고 남은 건 볼품없지만"), ("The Black Skirts", "Everything"),
        ("SE SO NEON", "파도"), ("Busker Busker", "여수 밤바다"), ("Roy Kim", "봄봄봄"),
        ("Jukjae", "별 보러 가자"), ("Lee Mujin", "에피소드"), ("Kwon Jinah", "끝"),
        ("Baek Yerin", "Maybe It's Not Our Fault"), ("Hyukoh", "Panda Bear"), ("Lucid Fall", "오 사랑아"),
    ],
    "study": [
        ("HANRORO", "정류장"), ("Bolbbalgan4", "Some"), ("AKMU", "소우주"),
        ("Jannabi", "가을밤에 든 생각"), ("The Black Skirts", "기다린만큼, 더"),
        ("SE SO NEON", "난춘"), ("Hyukoh", "Wi Ing Wi Ing"), ("Jukjae", "나랑 같이 걸을래"),
        ("Lee Mujin", "청춘만화"), ("Standing Egg", "Little Star"), ("Kwon Jinah", "운이 좋았지"),
        ("Busker Busker", "처음 느낌 그대로"), ("Sunwoojunga", "도망가자"),
    ],
    "mellow": [
        ("HANRORO", "사랑하게 될 거야"), ("Bolbbalgan4", "좋다고 말해"), ("AKMU", "후라이의 꿈"),
        ("Jannabi", "슬픔이여 안녕"), ("The Black Skirts", "Antifreeze"), ("Hyukoh", "Paul"),
        ("Jukjae", "별 보러 가자"), ("Roy Kim", "Home"), ("Baek Yerin", "그어줘"),
        ("Lee Mujin", "신호등"), ("Kim Feel", "나비"), ("Standing Egg", "Lonely"),
        ("Busker Busker", "벚꽃 엔딩"), ("Jaurim", "스물다섯, 스물하나"),
    ],
    "sad": [
        ("HANRORO", "비틀비틀 짝짜꿍"), ("Bolbbalgan4", "나만 봄"), ("AKMU", "낙하"),
        ("Jannabi", "나의 기쁨 나의 노래"), ("Hyukoh", "Tomboy"), ("Kwon Jinah", "끝"),
        ("Baek Yerin", "Bye bye my blue"), ("DAY6", "한 페이지가 될 수 있도록"), ("Lee Mujin", "이별 노래"),
        ("Crush", "잊어버리지마"), ("Zion.T", "눈"), ("Epik High", "Fly Me to the Moon"),
        ("BTS", "봄날"), ("10cm", "그라데이션"),
    ],
    "love": [
        ("HANRORO", "사랑하게 될 거야"), ("Bolbbalgan4", "썸 탈거야"), ("AKMU", "200%"),
        ("Jannabi", "슬픔이여 안녕"), ("The Black Skirts", "Everything"), ("10cm", "스토커"),
        ("Roy Kim", "봄봄봄"), ("Busker Busker", "벚꽃 엔딩"), ("Lee Mujin", "신호등"),
        ("DAY6", "Congratulations"), ("Heize", "비도 오고 그래서"), ("Jukjae", "나랑 같이 걸을래"),
    ],
    "party": [
        ("Bolbbalgan4", "썸 탈거야"), ("AKMU", "200%"), ("AKMU", "Hello"), ("Hyukoh", "Tomboy"),
        ("Jaurim", "일탈"), ("10cm", "스토커"), ("Jessi", "Nunu Nana"), ("Hyuna", "Bubble Pop!"),
        ("ZICO", "SPOT!"), ("IU", "Celebrity"), ("Lee Mujin", "신호등"), ("QWER", "고민중독"),
        ("Silica Gel", "NO PAIN"), ("Busker Busker", "벚꽃 엔딩"),
    ],
    "workout": [
        ("Jessi", "Nunu Nana"), ("Hyuna", "Bubble Pop!"), ("CL", "The Baddest Female"),
        ("Epik High", "Fly"), ("Stray Kids", "Back Door"), ("Silica Gel", "NO PAIN"),
        ("Jaurim", "일탈"), ("Hyukoh", "Tomboy"), ("QWER", "고민중독"), ("AKMU", "200%"),
    ],
    "driving": [
        ("HANRORO", "입춘"), ("Jannabi", "뜨거운 여름밤은 가고 남은 건 볼품없지만"),
        ("The Black Skirts", "Everything"), ("Hyukoh", "Wi Ing Wi Ing"), ("AKMU", "시간과 낙엽"),
        ("Busker Busker", "벚꽃 엔딩"), ("Lee Mujin", "신호등"), ("Bolbbalgan4", "나의 사춘기에게"),
        ("SE SO NEON", "파도"), ("Jukjae", "별 보러 가자"), ("QWER", "고민중독"),
        # (2026-11-22) 출퇴근길은 감성 인디 위주로 — 카탈로그에 있는 달담/유다빈밴드/최유리/YB 곡 추가
        ("달담", "졸업"), ("달담", "청춘기수"), ("달담", "반딧불이"), ("달담", "여름도둑"),
        ("유다빈밴드", "좋지 아니한가"), ("유다빈밴드", "항해"), ("유다빈밴드", "LETTER"),
        ("유다빈밴드", "오늘은 잠에 들 거예요"), ("유다빈밴드", "우리의 밤"),
        ("최유리", "숲"), ("최유리", "잘 지내자, 우리"), ("최유리", "밤, 바다"), ("최유리", "동그라미"),
        ("YB", "나는 나비"), ("YB", "너를 보내고"),
    ],
}
for _mood, _extra in _CURATED_EXTRA.items():
    _have = {(a.lower(), t.lower()) for a, t in CURATED_DOMESTIC_MOOD_TRACKS.get(_mood, [])}
    for _a, _t in _extra:
        if (_a.lower(), _t.lower()) not in _have:
            CURATED_DOMESTIC_MOOD_TRACKS.setdefault(_mood, []).append((_a, _t))
            _have.add((_a.lower(), _t.lower()))


# (버그 수정, 2026-10-07) "출퇴근길" 무드 실사용 중 전혀 엉뚱한 곡("Kim Dong Ryul - 감수성"을
# 큐레이션에 넣었는데 실제로는 "우리가 쏜 화살은 어디로 갔을까"가 뜨는 등)이 섞여 나오는 걸 발견.
# 원인: Last.fm의 한국 인디/발라드 곡 색인이 성겨서, track.search가 의도한 제목을 못 찾으면
# "그나마 비슷한" 게 아니라 그 아티스트의 아무 인기곡이나 1등으로 반환하는 경우가 많았음(검증
# 없이 결과 1개만 받아서 그대로 썼던 게 문제) — rapidfuzz로 실제 테스트해보니 제대로 된 매칭은
# 전부 유사도 50점 이상, 엉뚱한 매칭은 전부 14점 이하로 깔끔하게 갈려서, 그 사이인 40점을
# 기준으로 잡음.
CURATED_TRACK_MATCH_THRESHOLD = 40


def _resolve_single_curated_track(pair: tuple[str, str]) -> Optional[dict]:
    """_resolve_curated_tracks가 스레드풀로 병렬 호출하는 단일 (아티스트, 곡명) 처리 단위."""
    artist, track_name = pair
    cache_key = f"curated-track:v6:{artist.lower()}:{track_name.lower()}"  # v5: 느슨한 재검색으로 잘못 매칭된 캐시 제거
    cached_track = get_cached(cache_key)
    if cached_track is not None:
        return cached_track
    try:
        # limit=1 대신 5개를 받아서, 검색어와 가장 가까운 제목을 고를 수 있게 함
        # (기존엔 1개만 받아서 그게 틀려도 걸러낼 방법이 없었음)
        search_data = lastfm_get(
            {"method": "track.search", "track": track_name, "artist": artist, "limit": 5}
        )
    except HTTPException:
        return None
    matches = search_data.get("results", {}).get("trackmatches", {}).get("track", [])
    if not matches:
        return None

    best_match, best_score = None, -1.0
    for candidate in matches:
        score = fuzz.token_sort_ratio(candidate.get("name", "").lower(), track_name.lower())
        if score > best_score:
            best_match, best_score = candidate, score

    if best_match is None or best_score < CURATED_TRACK_MATCH_THRESHOLD:
        # 큐레이션에 적어둔 곡을 Last.fm에서 못 찾았다는 뜻 — 엉뚱한 곡을 섞어 내보내느니
        # 이 한 곡만 조용히 빠지는 게 나음(이 무드의 다른 큐레이션 항목들은 정상 진행됨)
        print(f"[curated-track] 매칭 실패(유사도 {best_score:.0f}, 제외): {artist} - {track_name}")
        return None

    match = best_match
    matched_artist = _clean_artist_name(match.get("artist", ""))
    image = resolve_track_image(matched_artist, match["name"], match.get("image", []))
    resolved_track = {
        "name": match["name"],
        "artist": matched_artist,
        "listeners": match.get("listeners"),
        "url": match.get("url"),
        "image": image,
    }
    # 큐레이션 목록은 코드 수정 전엔 안 바뀌니 일반 태그 캐시(보통 몇 시간~하루)보다
    # 길게 1주일 캐싱 — Last.fm/iTunes 호출을 그만큼 아낌.
    set_cached(cache_key, resolved_track, ttl=60 * 60 * 24 * 7)
    return resolved_track


def _resolve_curated_tracks(pairs: list[tuple[str, str]]) -> list[dict]:
    """
    CURATED_DOMESTIC_MOOD_TRACKS의 (아티스트, 곡명) 쌍을 Last.fm track.search로 실제
    메타데이터(청취자 수/이미지/url)까지 채워서 반환. 곡 하나하나를 다시 검색하는 거라
    _resolve_single_curated_track 결과를 캐싱해서, 같은 무드를 다시 조회할 때 Last.fm/iTunes를
    다시 안 부르게 함(get_ai_quick_picks의 track.search 검증 패턴과 동일).

    (속도 개선, 2026-10-04) "신나는 무드 곡 불러오는 데 로딩이 길다"는 제보 — 원인은 이 함수가
    pairs(무드당 5~10곡)를 하나씩 순차로 처리하고 있었던 것. 대부분의 무드는 Last.fm 태그
    데이터가 한국 아티스트엔 부족해서(§63/§64 참고) 거의 매번 이 큐레이션 폴백을 타는데, 캐시가
    없는 곡마다 Last.fm track.search + iTunes 이미지 조회가 순서대로 기다려지면서 체감 지연의
    가장 큰 원인이었음. `_tag_top_tracks`의 이미지 병렬 조회, `_lyrics_availability_map`의 가사
    병렬 확인과 같은 패턴(ThreadPoolExecutor)으로 바꿔서, 캐시 없는 곡들도 한꺼번에 조회하도록
    수정 — 순서는 executor.map이 입력 순서를 보존하므로 그대로 유지됨.
    """
    if not pairs:
        return []
    with ThreadPoolExecutor(max_workers=min(len(pairs), 10)) as executor:
        results = list(executor.map(_resolve_single_curated_track, pairs))

    resolved = []
    seen = set()
    for track in results:
        if track is None:
            continue
        key = (track["artist"].lower(), track["name"].lower())
        if key in seen:
            continue
        seen.add(key)
        resolved.append(track)
    return resolved


OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
# 날씨는 자주 안 바뀌니 30분 캐싱 — Open-Meteo 호출 자체도 좌표당 매번 하지 않게 됨.
CONTEXT_MOOD_CACHE_TTL = 60 * 30

# CURATED_DOMESTIC_MOOD_TRACKS의 태그 키(영문) <-> 화면에 보여줄 한글 라벨.
# MoodChips.tsx의 MOODS는 4개(운동/신나는/슬픔/출퇴근길)만 칩으로 보여주지만, 나머지 4개
# (chill/study/mellow/love)도 큐레이션 데이터 자체는 이미 있어서 여기(컨텍스트 추천)서 재활용함
# — §30에서 "나중에 다른 기능에 재활용할 가능성 열어둠"이라고 적어뒀던 바로 그 데이터.
MOOD_LABELS_KO = {
    "workout": "운동",
    "party": "신나는",
    "sad": "슬픔",
    "driving": "출퇴근길",
    "chill": "잔잔한",
    "study": "위로",  # (2026-11-20) 키는 그대로 두고 화면 표기만 "집중" → "위로" — 큐레이션이 차분한 곡 위주라 위로가 더 맞음
    "mellow": "휴식",
    "love": "설렘",
}


@app.on_event("startup")
def _warm_mood_pools_on_startup():
    """서버가 (재)시작된 직후 첫 감성일기/무드 요청이 느리지 않게, 무드별 곡 풀을 백그라운드에서
    미리 만들어 캐시에 채워둠. 무료 서버는 재시작이 잦아서 첫 요청이 풀 생성(수 초~십수 초)을
    통째로 떠안던 문제. 실패해도 서비스에는 영향 없음(그냥 첫 요청 때 만들어짐)."""
    import threading
    import time

    def run():
        for tag in list(MOOD_LABELS_KO.keys()):
            try:
                discover_by_mood(tag, x_session_id=None)
            except Exception as e:
                print(f"[warmup] 무드 풀 미리 채우기 실패({tag}): {e}")
            time.sleep(0.5)

    threading.Thread(target=run, daemon=True, name="mood-warmup").start()


def _map_weather_to_mood(weathercode: int, temp_c: float) -> tuple[str, str]:
    """
    Open-Meteo의 WMO 날씨 코드(https://open-meteo.com/en/docs 참고) + 기온을
    기존 CURATED_DOMESTIC_MOOD_TRACKS 무드 태그로 매핑. 자의적인 매핑이라 실사용
    피드백 받으면서 계속 다듬을 예정 — 일단은 한국에서 흔한 날씨-감성 연상을 따름
    (비 오면 슬픔, 첫눈 오면 설렘 등).
    """
    if weathercode in (0, 1):  # 맑음/대체로 맑음
        if temp_c >= 30:
            return "workout", f"맑고 더워요 ({round(temp_c)}°C)"
        if temp_c >= 22:
            return "party", f"맑고 화창해요 ({round(temp_c)}°C)"
        if temp_c < 8:
            return "chill", f"맑지만 쌀쌀해요 ({round(temp_c)}°C)"
        return "driving", f"맑고 선선해요 ({round(temp_c)}°C)"
    if weathercode in (2, 3):  # 구름 조금/흐림
        return "study", f"구름이 낀 날이에요 ({round(temp_c)}°C)"
    if weathercode in (45, 48):  # 안개
        return "mellow", "안개가 꼈어요"
    if weathercode in (71, 73, 75, 77, 85, 86):  # 눈
        return "love", "눈이 내리고 있어요"
    if weathercode in (95, 96, 99):  # 뇌우
        return "sad", "천둥번개가 치고 있어요"
    # 그 외(이슬비/비/소나기 등 51~67, 80~82)는 전부 비로 묶어서 처리
    return "sad", "비가 내리고 있어요"


@app.get("/context-mood")
def context_mood(lat: float, lon: float, x_session_id: Optional[str] = Header(default=None)):
    """
    (Phase 5-3, 2026-10-08) GPS 좌표 + 실시간 날씨로 무드를 자동 추천하는 "컨텍스트 인식 탐색".
    로그인 불필요 — 좌표는 이 요청 처리에만 쓰고 서버에 저장하지 않음(프라이버시).
    discover_by_mood()를 그대로 재사용해서 실제 트랙 목록을 받아옴(새 추천 로직을 또
    만들지 않음 — 무드 태그만 날씨로 자동 선택해주는 셈).
    """
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise HTTPException(status_code=400, detail="올바르지 않은 좌표예요.")

    # 프라이버시: 소수점 2자리(대략 1km 단위)로 반올림 — "동네 날씨" 수준이면 충분하고
    # 정밀 위치를 보관/추적할 이유가 없음. 캐시 키로도 재사용되니 비슷한 위치끼리는
    # Open-Meteo를 매번 다시 호출 안 해도 됨.
    lat_r = round(lat, 2)
    lon_r = round(lon, 2)

    cache_key = f"context-mood:v1:{lat_r}:{lon_r}"
    cached = get_cached(cache_key)
    if cached is not None:
        if x_session_id:
            log_event(x_session_id, "context_mood_browse", cached["moodTag"])
        return {**cached, "cached": True}

    try:
        res = requests.get(
            OPEN_METEO_FORECAST_URL,
            params={"latitude": lat_r, "longitude": lon_r, "current_weather": "true"},
            timeout=5,
        )
        res.raise_for_status()
        current = res.json()["current_weather"]
    except Exception as e:
        print(f"[context-mood] Open-Meteo 요청 실패: {e}")
        raise HTTPException(status_code=502, detail="날씨 정보를 가져오지 못했어요.")

    weathercode = int(current.get("weathercode", 0))
    temp_c = float(current.get("temperature", 15))
    mood_tag, description = _map_weather_to_mood(weathercode, temp_c)

    # x_session_id=None으로 호출 — discover_by_mood 내부의 mood_browse 이벤트 로깅과
    # 중복되지 않게, 컨텍스트 추천용 이벤트(context_mood_browse)는 이 함수에서 따로 남김.
    mood_result = discover_by_mood(mood_tag, x_session_id=None)

    result = {
        "moodTag": mood_tag,
        "moodLabel": MOOD_LABELS_KO.get(mood_tag, mood_tag),
        "description": description,
        "temperature": temp_c,
        "domesticTracks": mood_result["domesticTracks"],
        "internationalTracks": mood_result["internationalTracks"],
    }
    set_cached(cache_key, result, ttl=CONTEXT_MOOD_CACHE_TTL)
    if x_session_id:
        total = len(result["domesticTracks"]) + len(result["internationalTracks"])
        log_event(x_session_id, "context_mood_browse", mood_tag, result_count=total)
    return {**result, "cached": False}


class DiaryReflectionRequest(BaseModel):
    text: str


DIARY_TEXT_MAX_LENGTH = 500  # 프롬프트 비용/남용 방지용 상한


@app.post("/diary-reflection")
def diary_reflection(
    payload: DiaryReflectionRequest,
    include_tracks: bool = True,
    x_session_id: Optional[str] = Header(default=None),
):
    """
    (Phase 5-3, 2026-10-08) "감정 다이어리" — 사용자가 오늘 하루/기분을 자유 텍스트로 적으면
    Claude Haiku가 읽고 (1) 짧은 공감/위로 메시지, (2) 그 감정에 어울리는 무드 태그를 돌려줌.
    무드 태그는 기존 discover_by_mood()에 그대로 태워서 실제 추천곡까지 함께 내려줌 —
    컨텍스트 인식 탐색(날씨 기반)과 같은 무드 엔진을 재사용하되, 입력이 날씨 코드가 아니라
    사용자가 직접 쓴 자유 텍스트라서 실제 개인화 신호가 더 강함(§87에서 지적된 "그냥 무드칩을
    자동으로 고른 것"에 불과하다는 한계를 메시지 생성 쪽에서 보완하는 셈).

    로그인 불필요, 서버에 일기 원문을 저장하지 않음(프라이버시) — 프론트가 각자 기기의
    localStorage에 기록을 남기는 기존 즐겨찾기/플레이리스트와 같은 패턴. 이벤트 로그에도
    원문 대신 결과 무드 태그만 남김.
    """
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY가 설정되지 않았습니다")

    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="일기 내용이 비어있어요.")
    if len(text) > DIARY_TEXT_MAX_LENGTH:
        raise HTTPException(status_code=400, detail=f"일기는 {DIARY_TEXT_MAX_LENGTH}자 이하로 적어주세요.")

    # 키 옆에 한글 뜻을 같이 줘서(예: study(위로)) 모델이 라벨 의미에 맞게 고르게 함
    allowed_tags = ", ".join(f"{k}({v})" for k, v in MOOD_LABELS_KO.items())
    prompt = f"""다음은 한 사용자가 오늘 쓴 짧은 감정 일기야:
"{text}"

이 사람의 감정을 공감하며 짧고 따뜻한 위로/응원 메시지를 2~4문장으로 써줘.
진단하거나 섣부른 조언을 늘어놓지 말고, 그냥 곁에서 들어주는 느낌으로 써줘.
혹시 일기 내용에서 자해나 위기 신호가 느껴지면, 스스로 해결하려 들지 말고 믿을 수 있는
사람이나 전문가에게 이야기해보길 부드럽게 권하는 문장을 한 줄 포함해줘.

그리고 이 감정과 가장 잘 어울리는 무드 태그를 다음 중 하나만 골라줘: {allowed_tags}

다른 설명 없이 JSON으로만 답해줘. 형식: {{"message": "...", "moodTag": "..."}}"""

    try:
        # 타임아웃을 안 두면 AI 응답이 멈췄을 때 프론트가 끝없이 기다리다 "응답을 받지 못했어요"가 뜸.
        # 12초 안에 안 오면 빨리 실패시키고(프론트가 자동 재시도), 내부 재시도는 1번만.
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=12.0, max_retries=1)
        message = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=300,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_text = message.content[0].text.strip()
    except Exception as e:
        print(f"[anthropic] 감정 다이어리 요청 실패: {e}")
        raise HTTPException(status_code=502, detail="AI 응답 요청에 실패했어요.")

    # 모델이 가끔 ```json 코드블록으로 감싸서 주는 경우가 있어서 벗겨냄
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.startswith("json"):
            raw_text = raw_text[4:]
        raw_text = raw_text.strip()

    try:
        parsed = json.loads(raw_text)
        healing_message = str(parsed.get("message", "")).strip()
        mood_tag = str(parsed.get("moodTag", "")).strip()
    except (json.JSONDecodeError, AttributeError) as e:
        print(f"[anthropic] 감정 다이어리 JSON 파싱 실패: {e} / 원문: {raw_text[:300]}")
        raise HTTPException(status_code=502, detail="AI 응답을 해석하지 못했어요.")

    if not healing_message:
        raise HTTPException(status_code=502, detail="AI가 빈 응답을 돌려줬어요.")
    mood_tag = mood_tag.split("(")[0].strip()  # 모델이 "study(위로)"처럼 라벨까지 붙여 답해도 키만 취함
    if mood_tag not in MOOD_LABELS_KO:
        # 한글 라벨("위로")로 답한 경우도 키로 되돌림
        mood_tag = next((k for k, v in MOOD_LABELS_KO.items() if v == mood_tag), "chill")  # 그래도 못 맞추면 무난한 기본값

    # (체감 속도 개선, 2026-10-19) include_tracks=false면 추천곡 조회를 건너뛰고 공감 메시지와
    # 무드 태그만 먼저 돌려줌 — 프론트가 메시지를 바로 보여주고, 곡 목록은 기존
    # /discover-by-mood로 이어서 받아 채움(곡 조회가 느릴 때 "위로받기" 응답 전체가 같이
    # 늦어지던 문제 완화). 기본값 true는 기존 호출과의 호환용.
    if include_tracks:
        mood_result = discover_by_mood(mood_tag, x_session_id=None)
    else:
        mood_result = {"domesticTracks": [], "internationalTracks": []}

    if x_session_id:
        log_event(x_session_id, "diary_reflection", mood_tag)

    return {
        "message": healing_message,
        "moodTag": mood_tag,
        "moodLabel": MOOD_LABELS_KO.get(mood_tag, mood_tag),
        "domesticTracks": mood_result["domesticTracks"],
        "internationalTracks": mood_result["internationalTracks"],
    }


@app.get("/discover-by-mood")
def discover_by_mood(tag: str, x_session_id: Optional[str] = Header(default=None)):
    """
    아티스트를 검색하지 않고도, 무드/상황 태그(예: chill, workout)만으로 인기곡을 보여줌.
    유튜브 뮤직처럼 "검색 없이 홈 화면에서 바로 탐색"하는 흐름을 위한 엔드포인트.
    Last.fm의 tag.getTopTracks는 그 태그가 붙은 곡 중 인기순 상위 곡을 반환함.

    "한국 노래랑 팝송을 구분하고 싶다"는 요청으로, 결과를 국내(domesticTracks)/해외
    (internationalTracks) 두 목록으로 나눠서 내려줌 — 자세한 판별 기준은 _is_domestic_artist 참고.

    (2026-10-06) 두 가지 변경: (1) 가사 유무를 "있어야만 통과"하는 하드 필터에서 "있는 곡을
    우선 보여주되 모자라면 없는 곡도 채우는" 소프트 정렬로 바꿈 — 어차피 §59 유튜브 폴백
    경로에서는 가사 필터를 아예 건너뛰고 있어서 "모든 추천곡에 가사가 있다"는 보장 자체가
    깨져 있었는데, 그 상태에서 "mellow"처럼 애초에 후보가 적은 무드가 필터 때문에 더
    깎여나가는 게(4곡까지 줄어듦) 손해가 더 크다고 판단. (2) 같은 캐시를 계속 받아보면
    "눌러도 맨날 같은 곡"이라는 피드백 — 결과를 그대로 캐싱하는 대신 더 큰 풀(POOL_SIZE)을
    캐싱해두고, 요청마다 거기서 무작위로 최종 개수(RESULT_SIZE)만큼 뽑아 보여주도록 바꿈 —
    같은 캐시 기간 안에서도 클릭할 때마다 다른 조합이 나오게 됨("빠른 선곡"의 프론트 셔플과
    같은 아이디어를 여기선 백엔드 풀 캐싱 쪽에 적용).
    """
    RESULT_SIZE = 10
    POOL_SIZE = 20
    # (2026-11-19) 국내 풀은 더 크게 — 큐레이션을 넓힌 만큼 매번 다른 조합이 나오게
    DOMESTIC_POOL_SIZE = 45

    # 캐시 키 버전: v2는 국내/해외 분리(응답 스키마 변경). v3은 이미지 우선순위 반전(§31).
    # v4는 국내 폴백을 무드별 큐레이션 목록으로 바꾼 변경(§63/§64). v5는 하드 필터→소프트
    # 정렬 + "최종 결과" 대신 "더 큰 풀"을 캐싱하는 구조로 바뀐 변경 — 응답 의미 자체가
    # 달라져서(캐시된 게 그대로 나가는 게 아니라 매번 그 안에서 재추출됨) 버전업 필요.
    # v6: k-pop 무관 곡 보충 발동 기준을 POOL_SIZE→RESULT_SIZE로 낮춘 변경(바로 아래 주석 참고,
    # "잔잔한"에 Pink Venom/FANCY 같은 곡이 섞이던 버그 수정) — 이 키를 안 올리면 예전에 오염된
    # 채로 캐싱된 풀(특히 mellow)이 TTL 끝날 때까지 그대로 나감.
    # v7: mellow 큐레이션 목록을 10곡→20곡으로 늘린 변경(CURATED_DOMESTIC_MOOD_TRACKS 참고,
    # 변주 폭 확보용) — 캐시 키(v6)만 보고 "로직은 안 바뀌었으니 자동 반영될 것"이라고 착각했다가
    # 실제로는 v6 때 이미 10곡짜리 풀이 캐싱돼 있어서 20곡으로 안 늘어나는 걸 라이브로 확인함.
    # 데이터(큐레이션 목록) 변경도 로직 변경과 똑같이 캐시 무효화 대상이라는 걸 다시 확인한 케이스.
    # v8: _resolve_single_curated_track에 매칭 검증 추가 + driving 목록 전면 교체(§79) — 이전
    # 버전 때 잘못 매칭된 채로 캐싱된 풀(curated-track:v1 캐시 기반)이 안 섞이도록 재버전업.
    # v9: "sad"에서 Gee/Supernova 같은 무관 k-pop이 섞이는 버그 발견 후 전체 무드 감사 — sad/love/
    # study/chill/party 큐레이션 목록을 실제 Last.fm 매칭 검증 거쳐 재구성(아래 딕셔너리 주석 참고).
    # v14(2026-12-18): Last.fm 태그 조회 실패 시 큐레이션만으로 채우도록 바뀜 — 예전 풀이 안 섞이게 버전업
    cache_key = f"discover-by-mood:v17:{tag.lower().strip()}"
    pool = get_cached(cache_key)

    if pool is None:
        # /chart와 같은 이유로, 풀을 채우기 위해 더 많이(50곡) 받아온 뒤 국내/해외로 나눔.
        candidates = _tag_top_tracks(tag, 50)

        domestic, international = [], []
        for track in candidates:
            (domestic if _is_domestic_artist(track["artist"]) else international).append(track)

        # Last.fm의 무드/장르 태그는 서구 팝 위주로 편향돼 있어서, 후보를 아무리 늘려도
        # 국내 곡이 하나도 안 걸리는 태그가 실제로 있음 — 이 경우 무드별로 직접 골라둔
        # CURATED_DOMESTIC_MOOD_TRACKS로 보충함.
        if len(domestic) < DOMESTIC_POOL_SIZE:
            seen = {(t["artist"].lower(), t["name"].lower()) for t in domestic}
            curated_pairs = CURATED_DOMESTIC_MOOD_TRACKS.get(tag.lower().strip(), [])
            curated_resolved = _resolve_curated_tracks(curated_pairs)
            # (2026-11-22) 직접 고른 곡이 충분하면(15곡 이상) Last.fm 태그에서 딸려온 국내 곡은 섞지 않음 —
            # "출퇴근길인데 노래가 별로"라는 피드백. 태그 곡은 무드와 무관하게 인기곡이 섞이는 경우가 많았음.
            if len(curated_resolved) >= 15:
                domestic = []
                seen = set()
            for track in curated_resolved:
                key = (track["artist"].lower(), track["name"].lower())
                if key not in seen:
                    domestic.append(track)
                    seen.add(key)

            # (버그 수정, 2026-10-06) 원래 여기 기준도 POOL_SIZE(20)였는데, "잔잔한" 라이브 확인 중
            # Pink Venom/FANCY/The Boys/Supernova처럼 전혀 안 잔잔한 k-pop 히트곡이 결과에 그대로
            # 섞여 나오는 걸 발견함 — mellow 큐레이션 목록이 10곡뿐이라 1(태그)+2(큐레이션)를 합쳐도
            # 20개에 못 미쳐서, "큐레이션 목록 자체가 아예 없는 무드"를 위한 최후 수단이었던 이
            # k-pop 보충이 "큐레이션은 있지만 짧은" mellow 같은 무드에도 매번 발동해버렸던 것.
            # 기준을 RESULT_SIZE(한 번에 보여줄 최소 개수)로 낮춰서, 큐레이션으로 이미 충분히
            # 채워진 무드는 더 이상 무관한 곡으로 오염되지 않게 함 — 대신 그런 무드는 풀이
            # RESULT_SIZE에 가깝게 작아져서 재방문 시 변주 효과는 줄어들 수 있음(장르 정확도 우선).
            if len(domestic) < RESULT_SIZE:
                for track in _tag_top_tracks("k-pop", 30):
                    key = (track["artist"].lower(), track["name"].lower())
                    if key not in seen:
                        domestic.append(track)
                        seen.add(key)

        # 국내/해외를 따로따로 _filter_tracks_with_lyrics()에 넘기면 스레드풀 병렬 조회가 두 번
        # 순차로 도는 셈이라 체감 속도가 느려짐 — 후보를 합쳐서 한 번의 병렬 조회로 끝낸 뒤
        # 그 결과만 국내/해외로 다시 나누는 방식으로 대기 시간을 절반 가까이 줄임.
        availability = _lyrics_availability_map(domestic + international)
        # 가사 있는 곡이 앞에 오도록 안정 정렬(원래 인기순은 그대로 유지)만 하고, 없다고
        # 탈락시키진 않음 — 모자라면 가사 없는 곡도 풀에 포함됨.
        domestic.sort(key=lambda t: not availability.get((t["artist"], t["name"]), False))
        international.sort(key=lambda t: not availability.get((t["artist"], t["name"]), False))

        pool = {
            "domesticPool": domestic[:DOMESTIC_POOL_SIZE],
            "internationalPool": international[:POOL_SIZE],
        }
        # 풀이 완전히 비었으면(외부 검색 장애 등) 캐시하지 않음 — 빈 결과가 TTL 동안 그대로 나가는 걸 방지
        if pool["domesticPool"] or pool["internationalPool"]:
            set_cached(cache_key, pool)

    domestic_pool = pool["domesticPool"]
    international_pool = pool["internationalPool"]
    # (2026-10-29) 국내:해외 = 7:3 — "한국인 중심 서비스인데 팝송이 더 많이 나온다"는 피드백.
    # 예전엔 국내/해외를 각각 RESULT_SIZE(10)곡씩 뽑아서 화면에 같은 비중으로 보였음. 국내 풀이
    # 모자라면(큐레이션이 짧은 무드) 모자란 만큼 해외로 채워서 총 10곡은 유지함.
    domestic_n = min(7, len(domestic_pool))
    international_n = min(RESULT_SIZE - domestic_n, len(international_pool))
    # 같은 가수가 한 번에 여러 곡 나오지 않게 가수당 최대 2곡까지만(풀을 섞은 뒤 앞에서부터 채움)
    shuffled = random.sample(domestic_pool, len(domestic_pool))
    per_artist: dict[str, int] = {}
    domestic_tracks = []
    for t in shuffled:
        a = t["artist"].lower()
        if per_artist.get(a, 0) >= 2:
            continue
        per_artist[a] = per_artist.get(a, 0) + 1
        domestic_tracks.append(t)
        if len(domestic_tracks) >= domestic_n:
            break
    international_tracks = random.sample(international_pool, international_n)
    # (버그 수정, 2026-10-14) 무드 추천(감성 카드 diary_reflection/context_mood도 이 함수를
    # 그대로 재사용함)에 한글 아티스트명 보완이 빠져있었음 — 제목은 국내 발라드/인디 가수는
    # Last.fm에 이미 한글로 등록된 경우가 많아 멀쩡해 보였는데, 아티스트명은 (인지도 낮은
    # 가수일수록) 여전히 로마자로만 나와서 헷갈린다는 라이브 피드백으로 발견. 캐싱된 pool
    # 자체가 아니라 매 요청 최종 결과에만 적용해서 별도 캐시 버전업 불필요(풀 캐시와 무관).
    # international_tracks는 resolve_korean_artist_name 내부에서 _is_domestic_artist로 어차피
    # 걸러지니 굳이 안 거쳐도 되지만, 명시적으로 domestic만 거쳐 불필요한 호출을 아예 줄임.
    # 한글 보완은 최대 6초만 기다림 — 못 끝낸 곡은 원본 표기로 먼저 내려주고, 스레드는 계속 돌아 캐시에 남김
    # (속도 개선, 2026-11-22) 6초 → 3초: 감성일기가 이 시간만큼 더 기다리던 구간. 못 끝낸 곡은 원본 표기로 내려감
    domestic_tracks = _apply_korean_titles(domestic_tracks, assume_domestic=True, deadline=3.0)

    if x_session_id:
        total = len(domestic_tracks) + len(international_tracks)
        log_event(x_session_id, "mood_browse", tag, result_count=total)

    return {"domesticTracks": domestic_tracks, "internationalTracks": international_tracks}


@app.get("/mix-pool")
def mix_pool(domestic: int = 24, international: int = 24):
    """오늘의 믹스 후보 — 별칭표(메모리)에서 국내/해외 곡을 무작위로 뽑아 줌. 외부 API를 부르지 않아 빠르고
    유튜브/Last.fm 호출 한도도 쓰지 않음. 아티스트당 2곡까지."""
    try:
        return ALIAS_CATALOG.random_mix(max(1, min(domestic, 60)), max(1, min(international, 60)))
    except Exception as e:
        print(f"[mix-pool] 별칭표에서 뽑기 실패: {e}")
        return {"domesticTracks": [], "internationalTracks": []}


@app.get("/chart")
def top_chart(country: Optional[str] = None):
    """
    홈 화면 중앙에 검색/무드 선택 없이도 기본으로 채워둘 인기 차트.
    멜론(최신앨범/인기있어요), 유튜브 뮤직(맞춤 믹스)은 홈에 들어가자마자 곡이 떠 있는데
    우리 서비스는 그게 없어서 첫 화면이 비어 보인다는 피드백 반영.
    country가 없으면 Last.fm chart.getTopTracks(전체 서비스 글로벌 차트),
    country가 있으면 geo.getTopTracks(그 나라에서 인기 있는 곡)를 씀 — 뒤이어 홈 화면을
    "글로벌 차트"/"국내 차트" 여러 행으로 나눠 보여달라는 피드백에서 추가된 파라미터.
    세션과 무관하게 모두에게 같은 결과라 캐시 키도 세션 없이 전역(국가별)으로만 씀.
    """
    # v2: 이미지 우선순위 변경(§31) 캐시 무효화 — 안 그러면 카드마다 같은 아티스트 프로필
    # 사진이 반복되는 옛 캐시가 만료 전까지 계속 나감(실사용 중 발견).
    # v3: 한글 제목 보완 파싱 버그 수정(ko-title v2)으로 같이 버전업
    cache_key = f"chart:top-tracks:v9:{country.lower()}" if country else "chart:top-tracks:v9"
    cached = get_cached(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    # "차트는 둘러보는 목록이니 가사 있는 곡만 나왔으면 좋겠다"는 요청으로, 최종 10곡을
    # 채우기 위해 일부러 더 많이(30곡) 받아온 뒤 가사가 있는 곡만 걸러서 10곡으로 자름.
    FETCH_LIMIT = 30
    FINAL_COUNT = 10

    if country:
        data = lastfm_get({
            "method": "geo.getTopTracks",
            "country": country,
            "limit": FETCH_LIMIT,
        })
    else:
        data = lastfm_get({
            "method": "chart.getTopTracks",
            "limit": FETCH_LIMIT,
        })
    track_list = data.get("tracks", {}).get("track", [])
    tracks = [
        {
            "name": track["name"],
            "artist": _clean_artist_name(track["artist"]["name"]),
            "listeners": track.get("listeners"),
            "url": track.get("url"),
            "image": track_image(track),
        }
        for track in track_list
    ]
    tracks = _filter_tracks_with_lyrics(tracks, FINAL_COUNT)
    tracks = _apply_korean_titles(tracks)

    result = {"tracks": tracks}
    set_cached(cache_key, result)

    return {**result, "cached": False}


@app.get("/chart/artists")
def top_artists():
    """
    홈 화면 '인기 아티스트' 행 — 스포티파이 홈의 '인기 아티스트' 섹션 참고.
    Last.fm chart.getTopArtists는 태그/국가와 무관한 전체 서비스 인기 아티스트 랭킹.
    """
    cache_key = "chart:top-artists:v2"  # v2: 이미지 우선순위 변경(§31) 캐시 무효화
    cached = get_cached(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    data = lastfm_get({
        "method": "chart.getTopArtists",
        "limit": 10,
    })
    artist_list = data.get("artists", {}).get("artist", [])

    # "인기 아티스트 카드가 죄다 회색 원이다"는 피드백 — Last.fm에 이미지가 없으면
    # iTunes로 보완함(트랙 이미지와 같은 이유). 아티스트 수만큼 순차로 조회하면 느려서
    # 스레드풀로 동시에 확인.
    def resolve_artist_image(item):
        lastfm_image = best_image(item.get("image", []))
        if lastfm_image:
            return lastfm_image
        return fetch_itunes_artist_artwork(item["name"])

    with ThreadPoolExecutor(max_workers=10) as executor:
        images = list(executor.map(resolve_artist_image, artist_list))

    artists = [
        {
            "name": item["name"],
            "mbid": item.get("mbid"),
            "image": image,
            "listeners": item.get("listeners"),
        }
        for item, image in zip(artist_list, images)
    ]

    result = {"artists": artists}
    set_cached(cache_key, result)

    return {**result, "cached": False}


YOUTUBE_SEARCH_CACHE_TTL_SECONDS = 60 * 60 * 24 * 14  # 14일. 같은 곡의 대표 영상은 거의 안 바뀌고,
# YouTube Data API 검색은 호출당 100 유닛(일일 무료 할당량 10,000 유닛=하루 100번)이라 최대한 아껴 씀.


YOUTUBE_ISO8601_DURATION_PATTERN = re.compile(
    r"P(?:\d+D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?"
)
# 재생 버튼이 매칭하는 영상은 원곡 싱글이어야 하는데, 제목/채널명이 흔한 단어거나 덜 알려진
# 곡이면 유튜브 검색 1등이 몇 시간짜리 "노래모음"/"플레이리스트" 영상으로 잘못 걸리는 걸
# 실사용 중 발견함(§5-2 테스트 중, Standing Egg "나 오늘따라" 재생 시 514분짜리 외국어 영상이
# 재생된 사례). 대부분의 정식 싱글은 10분을 안 넘으므로, 이보다 길면 "모음/믹스"일 가능성이
# 높다고 보고 걸러냄 — 리믹스/라이브 버전처럼 좀 긴 정상 영상까지 넉넉히 포함하려고 10분으로 잡음.
YOUTUBE_MAX_SONG_DURATION_SECONDS = 10 * 60


def _parse_youtube_duration_seconds(iso8601: str) -> Optional[int]:
    match = YOUTUBE_ISO8601_DURATION_PATTERN.fullmatch(iso8601 or "")
    if not match:
        return None
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds


_YT_BAD_TITLE_KEYWORDS = (
    "live", "라이브", "축제", "직캠", "fancam", "cover", "커버", "무대", "콘서트", "concert", "공연",
    "reaction", "리액션", "playlist", "플레이리스트", "모음", "1시간", "inst.", "instrumental", "mr ",
    "karaoke", "노래방", "teaser", "티저", "shorts", "#shorts", "교차편집", "응원법", "대학", "festival",
    "sped up", "slowed", "nightcore", "8d", "리믹스", "remix",
)
_YT_GOOD_TITLE_KEYWORDS = (
    "official audio", "official video", "official music video", "official mv", "m/v", "mv", "audio",
    "lyrics", "lyric video", "가사", "공식", "official",
)


def _score_youtube_candidate(artist: str, track: str, video_title: str, channel_title: str) -> int:
    """유튜브 검색 후보 점수 — 높을수록 '원곡 음원/공식 뮤비'일 가능성이 큼."""
    title = (video_title or "").lower()
    channel = (channel_title or "").lower()
    want_artist = (artist or "").lower().strip()
    want_track = (track or "").lower().strip()
    score = 0
    if channel.endswith("- topic") or channel.endswith(" topic"):
        score += 5  # 유튜브가 음반사 음원으로 자동 생성하는 채널 — 원곡일 확률이 가장 높음
    if "vevo" in channel or "official" in channel or "records" in channel or "entertainment" in channel:
        score += 3
    if want_artist and (want_artist in channel or want_artist in title):
        score += 2
    if want_track and want_track in title:
        score += 2
    if any(k in title for k in _YT_GOOD_TITLE_KEYWORDS):
        score += 2
    # 사용자가 곡 제목에 live/remix 등을 직접 넣었다면(요청 자체가 그 버전) 감점 키워드에서 제외
    bad_hits = [k for k in _YT_BAD_TITLE_KEYWORDS if k in title and k not in want_track]
    score -= 4 * len(bad_hits)
    return score


# ---------------------------------------------------------------------------------------------
# (2026-11-16) 하이라이트(후렴) 힌트 — 유튜브 "가장 많이 다시 본 구간(most replayed)" 히트맵 사용.
# 가사가 없는 곡(한국 곡 다수)은 기존 순서(싱크 가사 → 일반 가사 추정 → 곡 길이 28%)에서 결국 비율 규칙으로
# 떨어져 엉뚱한 구간이 잡혔음. 오디오를 받아 분석하는 건 서버 부담/약관 문제가 있어서, yt-dlp로 영상
# "메타데이터만"(download=False, process=False → 포맷 선택/다운로드 단계 자체를 안 탐) 읽어 info["heatmap"]
# (구간별 start_time/end_time/value 0~1)에서 사람들이 가장 많이 다시 들은 구간을 후렴 후보로 씀.
# YouTube Data API(쿼터)는 안 씀. Render 같은 데이터센터 IP는 유튜브가 막을 수 있어서, 실패/타임아웃은
# 전부 {"start": None, "source": "none"}으로 응답(500 금지) — 프론트는 그때 기존 방식으로 진행.
HIGHLIGHT_HINT_TIMEOUT_SECONDS = 6
HIGHLIGHT_HINT_CACHE_TTL = 60 * 60 * 24 * 7          # 찾았으면 7일
HIGHLIGHT_HINT_NEGATIVE_CACHE_TTL = 60 * 60 * 24      # 없음/실패도 1일 캐싱(재시도 폭주 방지)
HIGHLIGHT_INTRO_FRACTION = 0.08                       # 곡 앞 8%는 인트로로 보고 제외(재생 시작 직후 값이 튐)
HIGHLIGHT_SCAN_WINDOW_SECONDS = 30                    # 후렴 길이 ≈ 30~40초 가정
HIGHLIGHT_MIN_SECONDS, HIGHLIGHT_MAX_SECONDS = 30, 40
HIGHLIGHT_BASELINE_SECONDS = 45                       # 추세 제거용 기준선: ±45초 이웃 value의 중앙값
HIGHLIGHT_MIN_PROMINENCE = 0.05                       # 기준선보다 평균 이만큼도 안 튀어나오면 봉우리 없음으로 봄
YOUTUBE_VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
# yt-dlp 호출은 수 초씩 걸려서 동시에 너무 많이 돌지 않게 전용 풀로 제한. 6초 안에 못 끝나도 작업은
# 계속 돌아 결과를 캐시에 넣음 → 같은 곡 다음 요청부터 즉시 응답.
_highlight_executor = ThreadPoolExecutor(max_workers=4)
_HIGHLIGHT_NONE = {"start": None, "end": None, "source": "none"}


def _highlight_from_heatmap(heatmap: list, duration: Optional[float]) -> Optional[dict]:
    """히트맵에서 후렴 후보 구간을 고름. 히트맵 value는 영상 전체에 걸쳐 시청자 이탈로 점점 내려가는
    추세가 있어서(실측: Shape of You/Uptown Funk는 봉우리 없이 단조 감소), 그냥 "가장 높은 곳"을 고르면
    인트로 직후가 뽑힘. 그래서 ±45초 이웃의 중앙값을 기준선으로 빼서(추세 제거) "주변보다 튀어나온"
    봉우리를 찾고, 그 봉우리가 충분히 뚜렷하지 않으면 None(→ 프론트가 기존 방식으로 진행)."""
    segs = []
    for h in heatmap or []:
        try:
            segs.append((float(h["start_time"]), float(h["end_time"]), float(h["value"])))
        except (KeyError, TypeError, ValueError):
            continue
    if len(segs) < 10:
        return None
    segs.sort()
    duration = float(duration or segs[-1][1])
    # 인트로(앞 8%)와 아웃트로(뒤 8%, 영상 끝으로 갈수록 value가 0으로 떨어짐)는 후보에서 제외
    cand = [s for s in segs if duration * HIGHLIGHT_INTRO_FRACTION <= s[0] <= duration * (1 - HIGHLIGHT_INTRO_FRACTION) - 10]
    if len(cand) < 5:
        return None

    def baseline(i: int) -> float:
        t = cand[i][0]
        near = sorted(v for (s, _, v) in cand if abs(s - t) <= HIGHLIGHT_BASELINE_SECONDS)
        return near[len(near) // 2]

    resid = [v - baseline(i) for i, (_, _, v) in enumerate(cand)]

    # 1) 30초 창의 평균 "튀어나온 정도"가 가장 큰 위치 = 후렴 근방(구간 하나짜리 튐보다 연속으로 높은 곳)
    best_i, best_score = 0, float("-inf")
    for i, (start, _, _) in enumerate(cand):
        window = [resid[j] for j in range(i, len(cand)) if cand[j][0] < start + HIGHLIGHT_SCAN_WINDOW_SECONDS]
        score = sum(window) / len(window)
        if score > best_score:
            best_i, best_score = i, score
    if best_score < HIGHLIGHT_MIN_PROMINENCE:
        return None  # 봉우리가 없거나 약함(단조 감소 곡선) — 아무 데나 고르느니 기존 방식에 맡김

    # 2) 창 안 최고점 기준, 그 절반 이상 튀어나온 "연속 구간"의 시작을 후렴 시작으로(왼쪽으로 이어지면 확장)
    window_idx = [j for j in range(best_i, len(cand)) if cand[j][0] < cand[best_i][0] + HIGHLIGHT_SCAN_WINDOW_SECONDS]
    peak_j = max(window_idx, key=lambda j: resid[j])
    threshold = resid[peak_j] * 0.5
    lo = peak_j
    while lo - 1 >= 0 and resid[lo - 1] >= threshold:
        lo -= 1
    hi = peak_j
    while hi + 1 < len(cand) and resid[hi + 1] >= threshold * 0.8:
        hi += 1
    start = cand[lo][0]
    length = min(max(cand[hi][1] - start, HIGHLIGHT_MIN_SECONDS), HIGHLIGHT_MAX_SECONDS)
    end = min(start + length, duration)
    return {"start": round(start, 1), "end": round(end, 1), "source": "heatmap"}


def _compute_highlight_hint(video_id: str, cache_key: str) -> dict:
    try:
        import yt_dlp  # requirements에 없거나 설치 실패해도 서버 자체는 뜨도록 지연 임포트
    except ImportError:
        print("[highlight-hint] yt-dlp 미설치 — none 반환")
        return dict(_HIGHLIGHT_NONE)
    opts = {
        "skip_download": True,          # 오디오/영상 다운로드 금지 — 메타데이터만
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 5,
        "ignore_no_formats_error": True,  # 포맷을 못 받아도(지역/연령 제한 등) 메타데이터는 계속 읽음
        "extractor_args": {"youtube": {"skip": ["dash", "hls", "translated_subs"]}},
    }
    result = dict(_HIGHLIGHT_NONE)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
        found = _highlight_from_heatmap((info or {}).get("heatmap"), (info or {}).get("duration"))
        if found:
            result = found
        print(f"[highlight-hint] {video_id}: heatmap={'있음' if (info or {}).get('heatmap') else '없음'} -> {result}")
    except Exception as e:
        # 데이터센터 IP 차단("Sign in to confirm you're not a bot"), 삭제된 영상 등 — 전부 none으로 처리
        print(f"[highlight-hint] {video_id}: yt-dlp 실패 — {str(e)[:200]}")
    set_cached(cache_key, result,
               ttl=HIGHLIGHT_HINT_CACHE_TTL if result["source"] == "heatmap" else HIGHLIGHT_HINT_NEGATIVE_CACHE_TTL)
    return result


@app.get("/highlight-hint")
def highlight_hint(video_id: str):
    """유튜브 히트맵 기반 후렴 시작 힌트. 응답: {"start": 초, "end": 초, "source": "heatmap"} 또는
    {"start": null, "end": null, "source": "none"}. 어떤 실패에도 500을 내지 않음."""
    video_id = (video_id or "").strip()
    if not YOUTUBE_VIDEO_ID_PATTERN.match(video_id):
        return dict(_HIGHLIGHT_NONE)  # 임의 URL을 yt-dlp에 넘기지 않도록 형식 검증
    cache_key = f"highlight-hint:v2:{video_id}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached
    try:
        future = _highlight_executor.submit(_compute_highlight_hint, video_id, cache_key)
        return future.result(timeout=HIGHLIGHT_HINT_TIMEOUT_SECONDS)
    except Exception as e:
        # 6초 타임아웃 포함 — 작업은 백그라운드에서 끝까지 돌아 캐시를 채움(다음 요청부터 즉시)
        print(f"[highlight-hint] {video_id}: 응답 지연/실패로 none 반환 ({type(e).__name__})")
        return dict(_HIGHLIGHT_NONE)


@app.get("/youtube-search")
def youtube_search(artist: str, track: str, x_session_id: Optional[str] = Header(default=None)):
    """
    트랙 카드의 '재생' 버튼용 — 아티스트+곡 이름으로 유튜브에서 가장 관련도 높은 영상을 찾아
    videoId만 돌려줌. 프론트는 이 videoId로 사이트 안에 유튜브 iframe을 띄워서, Last.fm 자체 페이지로
    나가지 않고도(우리가 자체 오디오 스트리밍 라이선스는 없으니) 그 자리에서 바로 들을 수 있게 함.

    (버그 수정, 2026-10-07) 원래 검색 결과 1등만 그대로 썼는데, 그 1등이 가끔 몇 시간짜리
    "노래모음"/다른 나라 영상처럼 전혀 엉뚱한 게 걸려도 걸러낼 방법이 없었음(실사용 중 발견 —
    위 YOUTUBE_MAX_SONG_DURATION_SECONDS 주석 참고). search.list는 maxResults를 늘려도
    과금 단가(100유닛)가 그대로라서 5개까지 받아본 뒤, videos.list(건당 1유닛, 훨씬 저렴)로
    길이를 확인해서 "노래 길이"로 보이는 첫 후보를 고르도록 변경 — 전부 너무 길면(필터링이
    오히려 결과를 아예 없애버리는 것보단 낫다고 보고) 원래대로 1등 후보로 폴백함.
    """
    if not YOUTUBE_API_KEY:
        raise HTTPException(status_code=503, detail="YOUTUBE_API_KEY가 설정 안 돼있어요.")

    # v3: (2026-10-25) 라이브/축제 직캠/커버 영상이 걸려서 가사 타이밍이 어긋나던 문제로 후보 점수화를 추가해
    # 예전에 저장된 잘못된 선택이 안 남게 버전업.
    cache_key = f"youtube-search:v3:{artist.lower().strip()}:{track.lower().strip()}"
    cached = get_cached(cache_key)
    if cached is not None:
        if x_session_id:
            log_event(x_session_id, "play_track", f"{artist} - {track}")
        return {**cached, "cached": True}

    res = requests.get(YOUTUBE_SEARCH_URL, params={
        "part": "snippet",
        "type": "video",
        "maxResults": 8,
        "q": f"{artist} {track}",
        "key": YOUTUBE_API_KEY,
    })
    if res.status_code != 200:
        # 할당량 초과 등으로 실패해도 재생 버튼 자체가 죽으면 안 되니, 프론트에서 videoId=null을
        # "이 곡은 재생 못 함"으로 자연스럽게 처리하게 함 (장애 격리 원칙 재사용)
        print(f"[youtube-search] 요청 실패 ({res.status_code}): {res.text[:200]}")
        return {"videoId": None, "cached": False}

    items = res.json().get("items", [])
    candidate_ids = [item["id"]["videoId"] for item in items if item.get("id", {}).get("videoId")]
    video_id = candidate_ids[0] if candidate_ids else None

    if len(candidate_ids) > 1:
        try:
            duration_res = requests.get(YOUTUBE_VIDEOS_URL, params={
                "part": "contentDetails,snippet",
                "id": ",".join(candidate_ids),
                "key": YOUTUBE_API_KEY,
            }, timeout=5)
            if duration_res.status_code == 200:
                detail_by_id = {item["id"]: item for item in duration_res.json().get("items", [])}
                # (2026-10-25) 관련도 1등이 학교 축제/라이브 직캠/커버 영상인 경우가 있어서(예: 잔나비 곡이
                # 인하대 축제 영상으로 재생되고 가사 타이밍도 어긋남), 길이만 보던 걸 제목/채널 점수로 확장:
                # 공식 음원/뮤비/Topic 채널은 가산, 라이브/직캠/커버/모음 등은 감점. 동점이면 검색 관련도
                # 순서(candidate_ids 순서)를 그대로 따름. 노래 길이(10분 이하) 아니면 후보에서 제외.
                best_score = None
                for cid in candidate_ids:
                    detail = detail_by_id.get(cid)
                    if not detail:
                        continue
                    d = _parse_youtube_duration_seconds(detail.get("contentDetails", {}).get("duration", ""))
                    if d is None or d > YOUTUBE_MAX_SONG_DURATION_SECONDS:
                        continue
                    snippet = detail.get("snippet", {})
                    score = _score_youtube_candidate(
                        artist, track, snippet.get("title", ""), snippet.get("channelTitle", "")
                    )
                    if best_score is None or score > best_score:
                        best_score = score
                        video_id = cid
        except requests.RequestException as e:
            # 길이 확인이 실패해도 재생 자체는 막으면 안 되니, 기존처럼 1등 후보로 조용히 진행
            print(f"[youtube-search] 영상 길이 확인 실패(1등 후보로 진행): {e}")

    result = {"videoId": video_id}
    set_cached(cache_key, result, ttl=YOUTUBE_SEARCH_CACHE_TTL_SECONDS)

    if x_session_id:
        log_event(x_session_id, "play_track", f"{artist} - {track}")

    return {**result, "cached": False}


YOUTUBE_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
YOUTUBE_CHART_CACHE_TTL_SECONDS = 60 * 60 * 3  # 3시간
YOUTUBE_TITLE_SEPARATOR_PATTERN = re.compile(r"\s[-–]\s")


def _parse_youtube_music_title(title: str, channel_title: str) -> tuple:
    """
    유튜브 인기 급상승 영상 제목에서 아티스트/곡명을 최대한 나눠봄. Last.fm처럼 깔끔하게
    분리된 필드가 없어서 나온 절충안 — "아티스트 - 곡명" 형태면 그대로 나누고, 그 패턴이
    아니면 채널명을 아티스트로 대신 씀(공식 음악 채널은 아티스트명 그대로인 경우가 많음).
    완벽한 파싱은 아니라서, 제목 형식이 다른 영상은 아티스트/곡명이 부정확할 수 있음.
    """
    cleaned = _strip_title_annotations(title)
    parts = YOUTUBE_TITLE_SEPARATOR_PATTERN.split(cleaned, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return _clean_artist_name(parts[0]), parts[1].strip()
    # 채널명 폴백 — 유튜브 자동 생성 "아티스트명 - Topic" 채널이 그대로 아티스트명이
    # 되지 않도록 접미사를 제거함(실사용 중 "LiSA - Topic"이 그대로 뜨는 걸 확인함).
    return _clean_artist_name(channel_title), cleaned.strip()


def _youtube_trending_request(region_code: str, limit: int, video_category_id: Optional[str]) -> list:
    params = {
        "part": "snippet,statistics",
        "chart": "mostPopular",
        "regionCode": region_code,
        "maxResults": limit,
        "key": YOUTUBE_API_KEY,
    }
    if video_category_id:
        params["videoCategoryId"] = video_category_id

    res = requests.get(YOUTUBE_VIDEOS_URL, params=params)
    if res.status_code != 200:
        print(f"[youtube-chart] 요청 실패 ({res.status_code}, region={region_code}, category={video_category_id}): {res.text[:200]}")
        return []

    tracks = []
    for item in res.json().get("items", []):
        snippet = item.get("snippet", {})
        video_id = item.get("id")
        artist, name = _parse_youtube_music_title(snippet.get("title", ""), snippet.get("channelTitle", ""))
        thumbnails = snippet.get("thumbnails", {})
        image = (
            thumbnails.get("high", {}).get("url")
            or thumbnails.get("medium", {}).get("url")
            or thumbnails.get("default", {}).get("url")
        )
        tracks.append({
            "name": name,
            "artist": artist,
            "listeners": item.get("statistics", {}).get("viewCount"),
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "image": image,
            "videoId": video_id,
        })
    return tracks


def _youtube_trending(region_code: str, limit: int) -> list:
    """
    chart=mostPopular + videoCategoryId(음악)는 지역/시점에 따라 결과가 아예 안 나오는
    경우가 있어서(실사용 중 "국내/해외 인기 급상승" 섹션이 통째로 빈 걸 확인함) — 음악
    카테고리로 먼저 시도하고, 비어 있으면 카테고리 필터 없이 한 번 더 시도함. 카테고리
    없이 받은 결과는 음악이 아닌 영상이 섞일 수 있다는 한계는 있지만, "섹션이 계속
    비어있는 것"보다는 나음(다른 기능에서도 써온 "부족하면 폴백" 원칙과 같은 맥락).
    """
    tracks = _youtube_trending_request(region_code, limit, video_category_id="10")
    if not tracks:
        tracks = _youtube_trending_request(region_code, limit, video_category_id=None)
    return tracks


@app.get("/youtube-chart")
def youtube_chart(region: str = "KR"):
    """
    홈 화면 "인기 급상승" 섹션용. 지금까지 홈 화면 차트/무드 탐색은 전부 Last.fm(크라우드소싱
    태그·스크로블 기반)에만 의존하고 있었는데, 정작 이미 연동해둔 YouTube Data API는
    재생 버튼(/youtube-search)에서만 쓰이고 있었음 — "유튜브 API를 가져왔는데 왜 쓰는 느낌이
    없냐"는 피드백을 받고, videos.list(chart=mostPopular)로 유튜브 실제 트렌딩 데이터를
    가져와 쓰는 엔드포인트를 추가함.

    search.list(/youtube-search, 호출당 100유닛, 하루 100회 한도)와 다르게 이 엔드포인트는
    훨씬 저렴함(part 2개 기준 대략 5유닛) — 캐싱을 걸어도 쿼터 걱정 없이 자주 갱신 가능.
    또 실제로 그 지역에서 지금 보고 있는 영상 기준이라, 아티스트 이름으로 국내/해외를
    추측하던 [[학습노트 29번]]의 휴리스틱과 달리 지역 구분이 정확함(regionCode=KR/US).
    """
    if not YOUTUBE_API_KEY:
        raise HTTPException(status_code=503, detail="YOUTUBE_API_KEY가 설정 안 돼있어요.")

    region_code = region.upper().strip()
    cache_key = f"youtube-chart:{region_code}"
    cached = get_cached(cache_key)
    if cached is not None:
        return {**cached, "cached": True}

    tracks = _youtube_trending(region_code, 15)
    result = {"tracks": tracks}
    set_cached(cache_key, result, ttl=YOUTUBE_CHART_CACHE_TTL_SECONDS)

    return {**result, "cached": False}
