# Unbeat

유튜브 기반으로 음악을 검색하고 재생목록을 만들어 듣는 웹·안드로이드 앱입니다. 검색, 취향 기반 추천, 후렴 하이라이트 미리듣기, 화면이 꺼져도 이어지는 백그라운드 재생을 제공합니다.

- **서비스:** https://unbeat.org
- 무료 서버(Render)를 사용해서 한동안 접속이 없으면 첫 로딩에 30초~1분 정도 걸릴 수 있습니다.

## 주요 기능

| 기능 | 설명 |
|------|------|
| 통합 검색 | 아티스트와 곡을 함께 검색하고, 한글 오타와 띄어쓰기를 교정합니다 |
| 무드·차트 탐색 | 무드 칩(운동, 신나는, 슬픔, 출퇴근길)과 국내·해외 인기 곡 |
| 추천 | 지금 듣는 곡과 비슷한 곡을 이어서 재생(라디오 방식) |
| 후렴 하이라이트 | 동기화 가사에서 반복 구간을 찾아 후렴부터 짧게 미리듣기 |
| 재생목록 | 직접 만들기, 즐겨찾기 태그 기반 자동 생성, 여러 곡 선택 후 이어재생·반복·담기·삭제 |
| 백그라운드 재생 | 안드로이드에서 화면이 꺼져도 재생 (포그라운드 서비스) |
| 회원 | Supabase 로그인, 즐겨찾기와 최근 재생 기록 |

## 구조

```
브라우저 / Android 앱 (Next.js, Capacitor)
        │
        ├─ FastAPI 백엔드 ── 검색, 추천, 차트, 가사, 이벤트 로깅
        │       ├─ Redis (cache-aside 캐시)
        │       └─ MariaDB
        │
        └─ Spring Boot (Kotlin) 재생목록 서비스 ── 즐겨찾기, 재생목록
                └─ MariaDB (제약 조건으로 데이터 정합성 보장)
```

- 검색·추천은 Python(FastAPI), 재생목록·사용자 데이터는 Kotlin(Spring Boot)으로 나눠서 한쪽 장애가 다른 쪽에 번지지 않게 했습니다.
- 인증은 Supabase JWT를 두 백엔드에서 각각 검증합니다.

## 설계 포인트

- **검색 품질:** 곡명·아티스트 표기가 제각각이라 별칭표(alias catalog)로 정규화하고, 원곡과 비슷한 곡을 채우는 검색 파이프라인을 만들었습니다.
- **API 할당량과 속도:** 유튜브 API 일일 할당량(검색 1회 100 단위)을 고려해 Redis cache-aside 캐시를 적용했습니다. 응답 구조를 바꿀 때는 캐시 키 버전을 올려 옛 캐시와 충돌하지 않게 했습니다.
- **백그라운드 재생:** 안드로이드에서 화면이 꺼져도 재생되도록 네이티브 포그라운드 서비스와 화면 없는 WebView로 재생 경로를 분리했습니다.
- **후렴 하이라이트:** 동기화 가사(LRC)에서 반복되는 구간을 찾아 후렴 시작점을 추정합니다.
- **분석 파이프라인:** 이벤트 로그를 MariaDB에서 DuckDB로 적재하고 dbt로 변환했습니다(`data/`). 검색 → 클릭 전환율과 주간 리텐션을 SQL로 확인했습니다.

## 기술 스택

- **Frontend:** TypeScript, Next.js 14, React 18, Tailwind CSS
- **Mobile:** Capacitor (Android)
- **Backend:** Python (FastAPI), Kotlin (Spring Boot, JPA)
- **Data:** MariaDB, Redis, DuckDB, dbt
- **Auth:** Supabase
- **Infra:** Docker, Vercel(프런트), Render(백엔드, 재생목록, DB, Redis)
- **외부 API:** YouTube Data API, Last.fm

## 폴더 구조

```
frontend/          Next.js 앱, Capacitor Android 프로젝트
backend/           FastAPI 서버, 별칭표(catalog), 검색 평가 스크립트
playlist-service/  Spring Boot(Kotlin) 재생목록 서비스, 테스트
data/              DuckDB 적재 스크립트, dbt 모델
db/                MariaDB Dockerfile
render.yaml        Render 배포 설정
```

## 배포

- 프런트엔드는 Vercel에 커밋 시 자동 배포됩니다.
- 백엔드와 재생목록 서비스는 `render.yaml`(Blueprint)로 Render에 배포합니다.
- API 키는 저장소에 두지 않고 배포 환경 변수로 관리합니다.

## 개발

개인 프로젝트 · 설계, 백엔드, 프론트엔드, 앱 빌드, 배포 전체 담당 (학술제 시연, 졸업 논문)
